package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// cachedManifest serves one channel's live playlist with a 1-second TTL.
// Because the manifest is a pure function of the wall clock, one render per
// second serves every concurrent viewer; the same lever the Python origin uses.
type cachedManifest struct {
	snap      *Snapshot
	size      int
	source    string
	mu        sync.Mutex
	revisions *revisionDocument
	expiry    time.Time
	cutover   time.Time
	revision  int64
	body      string
}

var errSnapshotUnavailable = errors.New("no snapshot available")

func (c *cachedManifest) get() (string, int64, bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	if now.Before(c.expiry) {
		return c.body, c.revision, c.cutover.IsZero() || c.cutover.Sub(now) >= time.Second, nil
	}
	var body string
	var revision, cutover int64
	var err error
	switch {
	case c.revisions != nil:
		body, revision, cutover, err = c.revisions.render(now.UnixMicro())
	case c.snap != nil:
		body, err = c.snap.Render(now.UnixMicro(), c.size)
	default:
		err = errSnapshotUnavailable
	}
	if err != nil {
		return "", 0, false, err
	}
	c.body = body
	c.expiry = now.Add(time.Second)
	c.cutover = time.Time{}
	c.revision = revision
	if cutover != 0 {
		c.cutover = time.UnixMicro(cutover)
		if c.cutover.Before(c.expiry) {
			c.expiry = c.cutover
		}
	}
	return body, revision, c.cutover.IsZero() || c.cutover.Sub(now) >= time.Second, nil
}

type server struct {
	channels map[string]*cachedManifest
}

func (s *server) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /channel/{channel}/playlist.m3u8", func(w http.ResponseWriter, r *http.Request) {
		c, ok := s.channels[r.PathValue("channel")]
		if !ok {
			http.Error(w, "unknown channel", http.StatusNotFound)
			return
		}
		body, revision, cacheable, err := c.get()
		if err == ErrNotStarted {
			http.Error(w, "channel not started", http.StatusNotFound)
			return
		} else if err == errSnapshotUnavailable {
			http.Error(w, err.Error(), http.StatusServiceUnavailable)
			return
		} else if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
		maxAge := "0"
		if cacheable {
			maxAge = "1"
		}
		w.Header().Set("Cache-Control", "max-age="+maxAge)
		if revision != 0 {
			w.Header().Set("X-Showrunner-Revision", strconv.FormatInt(revision, 10))
		}
		_, _ = w.Write([]byte(body))
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("ok"))
	})
	return mux
}

// loadChannels loads one snapshot per channel. A directory holds
// <channel>.json files; a single file is served as channel "demo".
func loadChannels(snapshotDir, snapshotFile string, size int) (map[string]*cachedManifest, error) {
	channels := map[string]*cachedManifest{}
	if snapshotDir != "" {
		matches, err := filepath.Glob(filepath.Join(snapshotDir, "*.json"))
		if err != nil {
			return nil, err
		}
		for _, path := range matches {
			channel, err := loadManifest(path, size)
			if err != nil {
				return nil, err
			}
			id := strings.TrimSuffix(filepath.Base(path), ".json")
			channels[id] = channel
		}
		return channels, nil
	}
	channel, err := loadManifest(snapshotFile, size)
	if err != nil {
		return nil, err
	}
	channels["demo"] = channel
	return channels, nil
}

func loadManifest(path string, size int) (*cachedManifest, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var header struct {
		Version int64 `json:"version"`
	}
	if err := json.Unmarshal(data, &header); err != nil {
		return nil, err
	}
	if header.Version != 0 {
		revisions, err := parseRevisions(data)
		return &cachedManifest{revisions: revisions}, err
	}
	snap, err := parseSnapshot(data)
	return &cachedManifest{snap: snap, size: size}, err
}

func main() {
	addr := getenv("SHOWRUNNER_ADDR", ":8100")
	var channels map[string]*cachedManifest
	var err error
	if base := os.Getenv("SHOWRUNNER_CONTROL_URL"); base != "" {
		channels, err = remoteChannels(base, getenv("SHOWRUNNER_CHANNELS", "demo"))
		client := &http.Client{Timeout: 3 * time.Second}
		for _, channel := range channels {
			go channel.poll(context.Background(), client)
		}
	} else {
		channels, err = loadChannels(os.Getenv("SHOWRUNNER_SNAPSHOT_DIR"),
			getenv("SHOWRUNNER_SNAPSHOT", "testdata/snapshot.json"), 6)
	}
	if err != nil {
		log.Fatalf("load snapshots: %v", err)
	}
	if len(channels) == 0 {
		log.Fatal("no channel snapshots found")
	}

	srv := &server{channels: channels}
	log.Printf("showrunner origin listening on %s (%d channel(s))", addr, len(channels))
	log.Fatal(http.ListenAndServe(addr, srv.handler()))
}

func getenv(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
