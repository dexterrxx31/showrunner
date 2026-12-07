"""Persist and stage revisions under a per-channel database lock."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app import config
from app.core.catalog import channel_epoch, load_catalog_from_db, load_schedule_from_db
from app.core.playout import Cycle, compile_cycle
from app.core.schedule import ScheduledTimeline
from app.core.timeline import LoopingTimeline
from app.models import AssetRow, ChannelPlayoutRow, ChannelSettingsRow


class RevisionPending(Exception):
    pass


def lock_playout(session, channel_id: str) -> ChannelPlayoutRow:
    if session.bind.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert

    session.execute(insert(ChannelPlayoutRow).values(channel_id=channel_id).on_conflict_do_nothing())
    return session.scalar(select(ChannelPlayoutRow).where(
        ChannelPlayoutRow.channel_id == channel_id
    ).with_for_update().execution_options(populate_existing=True))


def catalog_timeline(session, channel_id: str):
    assets = load_catalog_from_db(session)
    schedule = load_schedule_from_db(session, {asset.id: asset for asset in assets}, channel_id)
    epoch = channel_epoch(session, channel_id)
    if schedule is not None:
        return ScheduledTimeline(schedule, epoch)
    return LoopingTimeline(assets, epoch)


def asset_count(session) -> int:
    return session.scalar(select(func.count()).select_from(AssetRow))


def publish_revision(row, timeline, now, *, catalog_size: int | None = None) -> None:
    cycles = list(row.document["cycles"]) if row.document else []
    target_duration = timeline.target_duration
    version = (row.document["version"] if row.document else 0) + 1
    if cycles:
        previous = Cycle(cycles[-1])
        if previous.epoch > now:
            if len(cycles) > 1:
                raise RevisionPending("a playout change is already staged")
            cycles.clear()
        else:
            earliest = now + timedelta(seconds=config.PLAYOUT_ACTIVATION_LEAD)
            index = max(previous.index(earliest) + 1, config.WINDOW_SIZE)
            cycles = [*cycles[-2:], compile_cycle(timeline, previous=previous, cutover_index=index)]
            target_duration = max(target_duration, row.document["target_duration"])
    if not cycles:
        cycles.append(compile_cycle(timeline))
    cycles[-1]["revision"] = version
    row.document = {
        "version": version,
        "window_size": config.WINDOW_SIZE,
        "target_duration": target_duration,
        "cycles": cycles,
    }
    row.catalog_size = catalog_size


def playout_document(session, channel_id: str, now: datetime, previous: dict | None = None) -> dict:
    marker = session.execute(select(
        ChannelPlayoutRow.document["version"].as_integer(), ChannelPlayoutRow.catalog_size,
    ).where(ChannelPlayoutRow.channel_id == channel_id)).one_or_none()
    if marker is None and channel_id != "demo" and session.get(ChannelSettingsRow, channel_id) is None:
        timeline = catalog_timeline(session, channel_id)
        row = ChannelPlayoutRow(channel_id=channel_id)
        publish_revision(row, timeline, now)
        return row.document
    if marker is not None:
        version, recorded_size = marker
        if version is not None and (recorded_size is None or recorded_size == asset_count(session)):
            if previous is not None and previous["version"] == version:
                return previous
            return session.get(ChannelPlayoutRow, channel_id).document
    row = lock_playout(session, channel_id)
    catalog_size = asset_count(session) if row.catalog_size is not None or not row.document else None
    if not row.document or row.catalog_size != catalog_size:
        timeline = catalog_timeline(session, channel_id)
        try:
            publish_revision(
                row, timeline, now,
                catalog_size=catalog_size if isinstance(timeline, LoopingTimeline) else None,
            )
        except RevisionPending:
            pass
    return row.document
