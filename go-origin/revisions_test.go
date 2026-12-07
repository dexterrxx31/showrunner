package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func revisionJSON(t *testing.T) []byte {
	t.Helper()
	old := Snapshot{
		Epoch: "2026-01-01T00:00:00Z", CycleDuration: 3, TargetDuration: 3, WrapDisc: 1,
		Segments: []Segment{{URI: "/segments/old.ts", AssetTitle: "Old", Duration: 3}},
	}
	newCycle := Snapshot{
		Epoch: "2026-01-01T00:00:15Z", CycleDuration: 4, TargetDuration: 4, WrapDisc: 1,
		Segments: []Segment{{URI: "/segments/new.ts", AssetTitle: "New", Duration: 4}},
	}
	document := revisionDocument{Version: 2, WindowSize: 3, TargetDuration: 4, Cycles: []revisionCycle{
		{Revision: 1, Snapshot: old},
		{Revision: 2, Snapshot: newCycle, MediaSequence: 5, DiscontinuitySequence: 4, StartsWithJoin: true},
	}}
	data, err := json.Marshal(document)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestRevisionCutoverRetainsPlaylistTail(t *testing.T) {
	document, err := parseRevisions(revisionJSON(t))
	if err != nil {
		t.Fatal(err)
	}
	cutover := document.Cycles[1].Snapshot.epochMicros
	before, version, next, err := document.render(cutover - 1)
	if err != nil || version != 1 || next != cutover || !strings.Contains(before, "#EXT-X-MEDIA-SEQUENCE:2\n") {
		t.Fatalf("before cutover: revision=%d next=%d err=%v\n%s", version, next, err, before)
	}
	after, version, next, err := document.render(cutover)
	if err != nil || version != 2 || next != 0 || !strings.Contains(after, "#EXT-X-MEDIA-SEQUENCE:3\n") {
		t.Fatalf("at cutover: revision=%d next=%d err=%v\n%s", version, next, err, after)
	}
	if strings.Count(after, "/segments/old.ts") != 2 || !strings.HasSuffix(after, "/segments/new.ts\n") ||
		!strings.Contains(after, "#EXT-X-DISCONTINUITY-SEQUENCE:2\n") ||
		!strings.Contains(after, "#EXT-X-DISCONTINUITY\n#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:00:15.000Z") {
		t.Fatalf("playlist did not retain the expected tail and join:\n%s", after)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestOriginsRefreshAndKeepLastValidatedRevision(t *testing.T) {
	payload := string(revisionJSON(t))
	status := http.StatusOK
	var requestETag string
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		requestETag = r.Header.Get("If-None-Match")
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(payload))}, nil
	})}
	remoteOne := &cachedManifest{source: "http://control/channel/demo/snapshot.json"}
	remoteTwo := &cachedManifest{source: remoteOne.source}
	for _, origin := range []*cachedManifest{remoteOne, remoteTwo} {
		if err := origin.refresh(context.Background(), client); err != nil {
			t.Fatal(err)
		}
	}
	instant := remoteOne.revisions.Cycles[1].Snapshot.epochMicros + 5_000_000
	bodyOne, versionOne, _, errOne := remoteOne.revisions.render(instant)
	bodyTwo, versionTwo, _, errTwo := remoteTwo.revisions.render(instant)
	if errOne != nil || errTwo != nil || bodyOne != bodyTwo || versionOne != 2 || versionTwo != 2 {
		t.Fatalf("origins disagree: revisions %d, %d, errors %v, %v", versionOne, versionTwo, errOne, errTwo)
	}
	status = http.StatusNotModified
	if err := remoteOne.refresh(context.Background(), client); err != nil || requestETag != `"2"` {
		t.Fatalf("conditional refresh sent %q and returned %v", requestETag, err)
	}
	status = http.StatusOK
	payload = `{"version":3,"window_size":5,"target_duration":4,"cycles":[]}`
	if err := remoteOne.refresh(context.Background(), client); err == nil {
		t.Fatal("malformed snapshot was accepted")
	}
	if remoteOne.revisions.Version != 2 {
		t.Fatal("malformed refresh replaced the last good snapshot")
	}
	if _, version, _, err := remoteOne.revisions.render(time.Now().UnixMicro()); err != nil || version != 2 {
		t.Fatalf("last known snapshot is no longer available: revision=%d err=%v", version, err)
	}
}
