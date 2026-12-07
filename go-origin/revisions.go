package main

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

type revisionCycle struct {
	Snapshot              Snapshot `json:"snapshot"`
	Revision              int64    `json:"revision"`
	MediaSequence         int64    `json:"media_sequence"`
	DiscontinuitySequence int64    `json:"discontinuity_sequence"`
	StartsWithJoin        bool     `json:"starts_with_discontinuity"`
	starts                []int64
	joins                 []int64
	duration              int64
}

type revisionDocument struct {
	Version        int64           `json:"version"`
	WindowSize     int             `json:"window_size"`
	TargetDuration int             `json:"target_duration"`
	Cycles         []revisionCycle `json:"cycles"`
}

func parseRevisions(data []byte) (*revisionDocument, error) {
	var document revisionDocument
	if err := json.Unmarshal(data, &document); err != nil {
		return nil, err
	}
	if document.Version <= 0 || document.WindowSize <= 0 || document.WindowSize > 1000 ||
		document.TargetDuration <= 0 || len(document.Cycles) < 1 || len(document.Cycles) > 3 {
		return nil, fmt.Errorf("invalid revision document")
	}
	for i := range document.Cycles {
		cycle := &document.Cycles[i]
		if err := cycle.Snapshot.prepare(); err != nil {
			return nil, err
		}
		if cycle.Revision <= 0 || cycle.Revision > document.Version || cycle.MediaSequence < 0 ||
			cycle.DiscontinuitySequence < 0 || cycle.Snapshot.TargetDuration > document.TargetDuration {
			return nil, fmt.Errorf("invalid cycle in revision %d", document.Version)
		}
		cycle.duration = int64(math.Round(cycle.Snapshot.CycleDuration * 1e6))
		cycle.starts = make([]int64, len(cycle.Snapshot.Segments))
		cycle.joins = make([]int64, len(cycle.starts)+1)
		for j, segment := range cycle.Snapshot.Segments {
			cycle.starts[j] = int64(math.Round(segment.StartOffset * 1e6))
			cycle.joins[j+1] = cycle.joins[j] + int64(segment.InternalDisc)
		}
		if i > 0 {
			previous := &document.Cycles[i-1]
			distance := cycle.MediaSequence - previous.MediaSequence
			if distance <= 0 || cycle.Revision <= previous.Revision || !cycle.StartsWithJoin ||
				cycle.Snapshot.epochMicros != previous.startsAt(distance) ||
				cycle.DiscontinuitySequence != previous.joinsBefore(distance) {
				return nil, fmt.Errorf("non-contiguous cycle in revision %d", document.Version)
			}
		}
	}
	if document.Cycles[len(document.Cycles)-1].Revision != document.Version {
		return nil, fmt.Errorf("latest cycle does not match document version")
	}
	return &document, nil
}

func (c *revisionCycle) startsAt(index int64) int64 {
	n := int64(len(c.starts))
	return c.Snapshot.epochMicros + (index/n)*c.duration + c.starts[index%n]
}

func (c *revisionCycle) joinsBefore(index int64) int64 {
	if index == 0 {
		return c.DiscontinuitySequence
	}
	n := int64(len(c.starts))
	count := c.DiscontinuitySequence + (index/n)*c.joins[n] + c.joins[index%n]
	if c.StartsWithJoin {
		count++
	}
	return count + ((index-1)/n)*int64(c.Snapshot.WrapDisc)
}

func (d *revisionDocument) cycleForSequence(sequence int64) *revisionCycle {
	index := sort.Search(len(d.Cycles), func(i int) bool { return d.Cycles[i].MediaSequence > sequence }) - 1
	return &d.Cycles[index]
}

func (d *revisionDocument) render(now int64) (body string, revision int64, cutover int64, err error) {
	active := sort.Search(len(d.Cycles), func(i int) bool { return d.Cycles[i].Snapshot.epochMicros > now }) - 1
	if active < 0 {
		return "", 0, 0, ErrNotStarted
	}
	cycle := &d.Cycles[active]
	elapsed := now - cycle.Snapshot.epochMicros
	within := elapsed % cycle.duration
	index := sort.Search(len(cycle.starts), func(i int) bool { return cycle.starts[i] > within }) - 1
	last := cycle.MediaSequence + (elapsed/cycle.duration)*int64(len(cycle.starts)) + int64(index)
	first := max(d.Cycles[0].MediaSequence, last-int64(d.WindowSize)+1)
	firstCycle := d.cycleForSequence(first)

	var b strings.Builder
	writeHeader(&b, d.TargetDuration, first, firstCycle.joinsBefore(first-firstCycle.MediaSequence))
	for sequence := first; sequence <= last; sequence++ {
		segmentCycle := d.cycleForSequence(sequence)
		local := sequence - segmentCycle.MediaSequence
		segment := segmentCycle.Snapshot.Segments[local%segmentCycle.Snapshot.n()]
		join := segmentCycle.Snapshot.disc(local) || (local == 0 && segmentCycle.StartsWithJoin)
		stamp := time.UnixMicro(segmentCycle.startsAt(local)).UTC().Format("2006-01-02T15:04:05.000Z")
		writeSegment(&b, segment, join, stamp)
	}
	if active+1 < len(d.Cycles) {
		cutover = d.Cycles[active+1].Snapshot.epochMicros
	}
	return b.String(), cycle.Revision, cutover, nil
}
