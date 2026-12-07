package main

import (
	"context"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
)

const maxSnapshotBytes = 128 << 20

var channelID = regexp.MustCompile("^[a-z0-9][a-z0-9_-]{0,63}$")

func remoteChannels(base, ids string) (map[string]*cachedManifest, error) {
	parsed, err := url.Parse(base)
	if err != nil || parsed.Host == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") {
		return nil, fmt.Errorf("invalid SHOWRUNNER_CONTROL_URL")
	}
	channels := make(map[string]*cachedManifest)
	for _, id := range strings.Split(ids, ",") {
		if !channelID.MatchString(id) {
			return nil, fmt.Errorf("invalid channel id %q", id)
		}
		channels[id] = &cachedManifest{source: strings.TrimRight(base, "/") + "/channel/" + id + "/snapshot.json"}
	}
	return channels, nil
}

func (c *cachedManifest) refresh(ctx context.Context, client *http.Client) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, c.source, nil)
	if err != nil {
		return err
	}
	c.mu.Lock()
	if c.revisions != nil {
		request.Header.Set("If-None-Match", fmt.Sprintf("\"%d\"", c.revisions.Version))
	}
	c.mu.Unlock()
	response, err := client.Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode == http.StatusNotModified && request.Header.Get("If-None-Match") != "" {
		return nil
	}
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("control plane returned %d", response.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, maxSnapshotBytes+1))
	if err != nil {
		return err
	}
	if len(data) > maxSnapshotBytes {
		return fmt.Errorf("snapshot exceeds size limit")
	}
	document, err := parseRevisions(data)
	if err != nil {
		return err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.revisions == nil || document.Version > c.revisions.Version {
		c.revisions = document
		c.expiry = time.Time{}
	}
	return nil
}

func (c *cachedManifest) poll(ctx context.Context, client *http.Client) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	var lastError string
	for {
		if err := c.refresh(ctx, client); err != nil {
			if lastError != err.Error() {
				log.Printf("snapshot refresh for %s: %v", c.source, err)
				lastError = err.Error()
			}
		} else {
			lastError = ""
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
