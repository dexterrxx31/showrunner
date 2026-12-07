// Package main implements the showrunner manifest origin: a stateless HLS
// origin that serves live media playlists from a precompiled cycle snapshot.
//
// The snapshot is produced by the Python control plane (app/core/snapshot.py).
// This origin re-implements the hot path only: resolve the wall clock to a
// window and render the .m3u8, mirroring app/core/manifest.render_media_playlist
// byte-for-byte. Correctness is pinned by go-origin/testdata/golden.json, which
// is generated from the canonical Python renderer.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"sort"
	"strings"
	"time"
)

// ErrNotStarted is returned when the requested time precedes the channel epoch.
var ErrNotStarted = errors.New("channel not started")

type Segment struct {
	URI          string   `json:"uri"`
	Duration     float64  `json:"duration"`
	AssetID      string   `json:"asset_id"`
	AssetTitle   string   `json:"asset_title"`
	StartOffset  float64  `json:"start_offset"`
	InternalDisc int      `json:"internal_disc"`
	CueOut       *float64 `json:"cue_out"`
	CueIn        bool     `json:"cue_in"`
}

type Snapshot struct {
	Epoch          string    `json:"epoch"`
	CycleDuration  float64   `json:"cycle_duration"`
	TargetDuration int       `json:"target_duration"`
	WrapDisc       int       `json:"wrap_disc"`
	Segments       []Segment `json:"segments"`

	epochMicros   int64
	starts        []float64
	internalTotal int64
}

func LoadSnapshot(path string) (*Snapshot, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return parseSnapshot(data)
}

func parseSnapshot(data []byte) (*Snapshot, error) {
	var s Snapshot
	if err := json.Unmarshal(data, &s); err != nil {
		return nil, err
	}
	if err := s.prepare(); err != nil {
		return nil, err
	}
	return &s, nil
}

func (s *Snapshot) prepare() error {
	t, err := time.Parse(time.RFC3339, s.Epoch)
	if err != nil {
		return fmt.Errorf("parse epoch: %w", err)
	}
	s.epochMicros = t.UTC().UnixMicro()
	if len(s.Segments) == 0 || s.TargetDuration <= 0 || s.CycleDuration < 1e-6 || s.CycleDuration > 1e9 ||
		s.WrapDisc < 0 || s.WrapDisc > 1 || s.Segments[0].StartOffset != 0 || s.Segments[0].InternalDisc != 0 {
		return fmt.Errorf("invalid snapshot cycle")
	}
	s.starts = make([]float64, len(s.Segments))
	s.internalTotal = 0
	nextStart := 0.0
	for i := range s.Segments {
		segment := s.Segments[i]
		if segment.URI == "" || segment.Duration < 1e-6 || segment.Duration > float64(s.TargetDuration) ||
			segment.InternalDisc < 0 || segment.InternalDisc > 1 || segment.StartOffset >= s.CycleDuration ||
			math.Abs(segment.StartOffset-nextStart) > 1e-6 ||
			(i > 0 && segment.StartOffset-s.starts[i-1] < 1e-6) {
			return fmt.Errorf("invalid snapshot segment %d", i)
		}
		s.starts[i] = segment.StartOffset
		s.internalTotal += int64(segment.InternalDisc)
		nextStart = segment.StartOffset + segment.Duration
	}
	if math.Abs(nextStart-s.CycleDuration) > 1e-6 {
		return fmt.Errorf("cycle duration does not match its segments")
	}
	return nil
}

func (s *Snapshot) n() int64 { return int64(len(s.Segments)) }

func (s *Snapshot) disc(g int64) bool {
	if g == 0 {
		return false
	}
	idx := g % s.n()
	if idx == 0 {
		return s.WrapDisc != 0
	}
	return s.Segments[idx].InternalDisc != 0
}

func (s *Snapshot) discBefore(g int64) int64 {
	if g <= 0 {
		return 0
	}
	n := s.n()
	full := g / n
	rem := g % n
	total := full * s.internalTotal
	for i := int64(1); i < rem; i++ {
		total += int64(s.Segments[i].InternalDisc)
	}
	total += ((g - 1) / n) * int64(s.WrapDisc)
	return total
}

func (s *Snapshot) currentIndex(nowMicros int64) (int64, error) {
	posMicros := nowMicros - s.epochMicros
	if posMicros < 0 {
		return 0, ErrNotStarted
	}
	position := float64(posMicros) / 1e6
	cycle := math.Floor(position / s.CycleDuration)
	inCycle := position - cycle*s.CycleDuration
	// bisect_right(starts, inCycle) - 1
	idx := int64(sort.Search(len(s.starts), func(i int) bool {
		return s.starts[i] > inCycle
	})) - 1
	return int64(cycle)*s.n() + idx, nil
}

// pdt formats a segment's PROGRAM-DATE-TIME exactly as the Python renderer:
// epoch + (cycle*cycleDuration + startOffset) seconds, truncated to ms, "Z".
func (s *Snapshot) pdt(g int64) string {
	n := s.n()
	cycle := g / n
	idx := g % n
	off := float64(cycle)*s.CycleDuration + s.starts[idx]
	us := s.epochMicros + int64(math.Round(off*1e6))
	t := time.UnixMicro(us).UTC()
	ms := (us % 1_000_000) / 1000
	return t.Format("2006-01-02T15:04:05") + fmt.Sprintf(".%03dZ", ms)
}

func (s *Snapshot) Render(nowMicros int64, size int) (string, error) {
	current, err := s.currentIndex(nowMicros)
	if err != nil {
		return "", err
	}
	first := current - int64(size) + 1
	if first < 0 {
		first = 0
	}

	var b strings.Builder
	writeHeader(&b, s.TargetDuration, first, s.discBefore(first))

	for g := first; g <= current; g++ {
		seg := s.Segments[g%s.n()]
		writeSegment(&b, seg, s.disc(g), s.pdt(g))
	}
	return b.String(), nil
}

func writeHeader(b *strings.Builder, target int, first, joins int64) {
	fmt.Fprintf(b, "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:%d\n", target)
	fmt.Fprintf(b, "#EXT-X-MEDIA-SEQUENCE:%d\n#EXT-X-DISCONTINUITY-SEQUENCE:%d\n", first, joins)
}

func writeSegment(b *strings.Builder, segment Segment, join bool, stamp string) {
	if join {
		b.WriteString("#EXT-X-DISCONTINUITY\n")
	}
	if segment.CueOut != nil {
		fmt.Fprintf(b, "#EXT-X-CUE-OUT:%.3f\n", *segment.CueOut)
	}
	if segment.CueIn {
		b.WriteString("#EXT-X-CUE-IN\n")
	}
	fmt.Fprintf(b, "#EXT-X-PROGRAM-DATE-TIME:%s\n", stamp)
	fmt.Fprintf(b, "#EXTINF:%.3f,%s\n%s\n", segment.Duration, segment.AssetTitle, segment.URI)
}
