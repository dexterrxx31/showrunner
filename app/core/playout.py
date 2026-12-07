"""A channel's retained, active, and staged playout cycles."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict
from datetime import datetime, timedelta
from itertools import accumulate

from app.core.snapshot import export_snapshot
from app.core.timeline import ChannelNotStarted, NowPlaying, PlayoutSegment, ProgrammeBlock, Window


class Cycle:
    def __init__(self, data: dict):
        self.data = data
        snapshot = data["snapshot"]
        self.epoch = datetime.fromisoformat(snapshot["epoch"])
        self.duration = snapshot["cycle_duration"]
        self.duration_us = round(self.duration * 1_000_000)
        self.target_duration = snapshot["target_duration"]
        self.segments = snapshot["segments"]
        self.starts = [segment["start_offset"] for segment in self.segments]
        self.starts_us = [round(start * 1_000_000) for start in self.starts]
        self.joins = list(accumulate((segment["internal_disc"] for segment in self.segments), initial=0))
        self.wrap = snapshot["wrap_disc"]
        self.first = data["media_sequence"]
        self.first_join = data["starts_with_discontinuity"]
        self.discontinuities = data["discontinuity_sequence"]
        self.blocks = [ProgrammeBlock(**block) for block in data["programme_blocks"]]
        self.block_starts = [block.start_offset for block in self.blocks]

    def index(self, now: datetime) -> int:
        elapsed = (now - self.epoch) // timedelta(microseconds=1)
        if elapsed < 0:
            raise ChannelNotStarted(f"channel starts at {self.epoch.isoformat()}")
        cycle, offset = divmod(elapsed, self.duration_us)
        return cycle * len(self.segments) + bisect_right(self.starts_us, offset) - 1

    def starts_at(self, index: int) -> datetime:
        cycle, offset = divmod(index, len(self.segments))
        return self.epoch + timedelta(microseconds=cycle * self.duration_us + self.starts_us[offset])

    def joins_before(self, index: int) -> int:
        if index == 0:
            return self.discontinuities
        full, tail = divmod(index, len(self.segments))
        wraps = (index - 1) // len(self.segments)
        return self.discontinuities + self.first_join + full * self.joins[-1] + self.joins[tail] + wraps * self.wrap

    def segment(self, index: int) -> PlayoutSegment:
        offset = index % len(self.segments)
        segment = self.segments[offset]
        if index == 0:
            discontinuity = self.first_join
        else:
            discontinuity = self.wrap if offset == 0 else segment["internal_disc"]
        return PlayoutSegment(
            uri=segment["uri"], duration=segment["duration"], asset_id=segment["asset_id"],
            asset_title=segment["asset_title"], discontinuity=bool(discontinuity),
            program_datetime=self.starts_at(index), cue_out=segment["cue_out"], cue_in=segment["cue_in"],
        )

    def programmes(self, start: datetime, end: datetime, cutover: datetime | None):
        cycle = max(0, int((start - self.epoch).total_seconds() // self.duration))
        base = self.epoch + timedelta(seconds=cycle * self.duration)
        while base < end:
            for block in self.blocks:
                begins = base + timedelta(seconds=block.start_offset)
                stops = begins + timedelta(seconds=block.duration)
                if cutover is not None:
                    stops = min(cutover, stops)
                if begins < min(stops, end) and start < stops:
                    yield begins, stops, block
            cycle += 1
            base = self.epoch + timedelta(seconds=cycle * self.duration)


def compile_cycle(timeline, *, previous: Cycle | None = None, cutover_index: int = 0) -> dict:
    snapshot = export_snapshot(timeline)
    if previous is not None:
        snapshot["epoch"] = previous.starts_at(cutover_index).isoformat()
    return {
        "snapshot": snapshot,
        "media_sequence": previous.first + cutover_index if previous else 0,
        "discontinuity_sequence": previous.joins_before(cutover_index) if previous else 0,
        "starts_with_discontinuity": previous is not None,
        "programme_blocks": [asdict(block) for block in timeline.programme_blocks()],
    }


class Playout:
    def __init__(self, document: dict):
        self.document = document
        self.cycles = [Cycle(cycle) for cycle in document["cycles"]]
        self.epochs = [cycle.epoch for cycle in self.cycles]
        self.first_sequences = [cycle.first for cycle in self.cycles]

    def active_index(self, now: datetime) -> int:
        index = bisect_right(self.epochs, now) - 1
        if index < 0:
            raise ChannelNotStarted(f"channel starts at {self.epochs[0].isoformat()}")
        return index

    def window(self, now: datetime, size: int = 5) -> Window:
        active = self.cycles[self.active_index(now)]
        current = active.first + active.index(now)
        first = max(self.cycles[0].first, current - size + 1)
        cycle = self.cycles[bisect_right(self.first_sequences, first) - 1]
        discontinuities = cycle.joins_before(first - cycle.first)
        segments = []
        for sequence in range(first, current + 1):
            cycle = self.cycles[bisect_right(self.first_sequences, sequence) - 1]
            segments.append(cycle.segment(sequence - cycle.first))
        return Window(tuple(segments), first, discontinuities, self.document["target_duration"])

    def now_playing(self, now: datetime) -> NowPlaying:
        active = self.active_index(now)
        cycle = self.cycles[active]
        elapsed = (now - cycle.epoch) // timedelta(microseconds=1)
        offset = (elapsed % cycle.duration_us) / 1_000_000
        index = bisect_right(cycle.block_starts, offset) - 1
        block = cycle.blocks[index]
        upcoming = cycle.blocks[(index + 1) % len(cycle.blocks)]
        duration = block.duration
        if active + 1 < len(self.cycles):
            next_cycle = self.cycles[active + 1]
            until_cutover = (next_cycle.epoch - now).total_seconds()
            position = offset - block.start_offset
            if until_cutover <= duration - position:
                duration = position + until_cutover
                upcoming = next_cycle.blocks[0]
        return NowPlaying(block.asset_id, block.title, offset - block.start_offset,
                          duration, upcoming.asset_id, upcoming.title)

    def programmes_in_window(self, now: datetime, hours: float):
        end = now + timedelta(hours=hours)
        for index, cycle in enumerate(self.cycles):
            cutover = self.epochs[index + 1] if index + 1 < len(self.cycles) else None
            until = min(end, cutover) if cutover is not None else end
            if now < until:
                yield from cycle.programmes(now, until, cutover)
