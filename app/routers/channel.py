"""Channel endpoints: the live manifest and now-playing info.

The manifest is a pure function of wall clock + catalog, so a 1-second
in-process cache (per channel) collapses any number of concurrent viewers into
at most one window computation per second. Routes are parametric over
`channel_id`, so `demo` is simply one channel among many.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app import config
from app.core.catalog import (
    CatalogNotFound,
    load_catalog,
)
from app.core.manifest import render_media_playlist
from app.core.playout import Playout
from app.core.timeline import ChannelNotStarted, LoopingTimeline, utcnow
from app.db import session_scope
from app.playout import catalog_timeline, playout_document

router = APIRouter()

# Per-channel caches. A schedule/catalog edit resets the affected channel.
_timelines: dict[str, tuple[float, LoopingTimeline | Playout]] = {}
_manifest_cache: dict[str, tuple[float, str, dict[str, str], float]] = {}


def reset_timeline(channel_id: str | None = None) -> None:
    """Drop cached timeline(s) so a schedule/catalog edit shows. None = all."""
    if channel_id is None:
        _timelines.clear()
        _manifest_cache.clear()
    else:
        _timelines.pop(channel_id, None)
        _manifest_cache.pop(channel_id, None)


def _build_timeline(channel_id: str):
    # JSON demo catalog (Phases 0-1): a single "demo" channel that loops.
    if config.CATALOG_SOURCE != "db":
        return LoopingTimeline(load_catalog(config.CATALOG_PATH), epoch=config.CHANNEL_EPOCH)

    with session_scope() as session:
        return catalog_timeline(session, channel_id)


def get_timeline(channel_id: str = "demo", now=None):
    cached = _timelines.get(channel_id)
    monotonic = time.monotonic()
    if cached is None or cached[0] <= monotonic:
        try:
            if config.CATALOG_SOURCE == "db":
                previous = cached[1] if cached and isinstance(cached[1], Playout) else None
                with session_scope() as session:
                    document = playout_document(session, channel_id, now or utcnow(),
                                                previous=previous.document if previous else None)
                timeline = previous if previous and document is previous.document else Playout(document)
                expiry = monotonic + config.PLAYOUT_REFRESH_SECONDS
            else:
                timeline = _build_timeline(channel_id)
                expiry = float("inf")
        except CatalogNotFound as e:
            raise HTTPException(status_code=503, detail=str(e))
        cached = (expiry, timeline)
        _timelines[channel_id] = cached
    return cached[1]


@router.get("/channel/{channel_id}/snapshot.json", include_in_schema=False)
def channel_snapshot(channel_id: str, request: Request) -> Response:
    timeline = get_timeline(channel_id)
    if not isinstance(timeline, Playout):
        raise HTTPException(status_code=404, detail="channel has no revisioned snapshot")
    etag = f'"{timeline.document["version"]}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(timeline.document, headers=headers)


@router.get("/channel/{channel_id}/playlist.m3u8")
def playlist(channel_id: str) -> Response:
    now_mono = time.monotonic()
    cached = _manifest_cache.get(channel_id)
    if cached and cached[0] > now_mono:
        _, body, headers, cacheable_until = cached
    else:
        now = utcnow()
        timeline = get_timeline(channel_id, now)
        try:
            window = timeline.window(now, size=config.WINDOW_SIZE)
        except ChannelNotStarted as e:
            raise HTTPException(status_code=404, detail=str(e))
        body = render_media_playlist(window)
        ttl = config.MANIFEST_CACHE_TTL
        headers = {"Cache-Control": "max-age=1"}
        cacheable_until = float("inf")
        if isinstance(timeline, Playout):
            active = timeline.active_index(now)
            headers["X-Showrunner-Revision"] = str(timeline.cycles[active].data["revision"])
            ttl = min(ttl, config.PLAYOUT_REFRESH_SECONDS)
            if active + 1 < len(timeline.cycles):
                until_cutover = (timeline.epochs[active + 1] - now).total_seconds()
                ttl = min(ttl, until_cutover)
                cacheable_until = now_mono + until_cutover - 1
        _manifest_cache[channel_id] = (now_mono + ttl, body, headers, cacheable_until)
    if cacheable_until <= now_mono:
        headers = {**headers, "Cache-Control": "max-age=0"}
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers=headers,
    )


@router.get("/channel/{channel_id}/now")
def now_playing(channel_id: str) -> dict:
    now = utcnow()
    timeline = get_timeline(channel_id, now)
    try:
        info = timeline.now_playing(now)
    except ChannelNotStarted as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "on_air": {
            "asset_id": info.asset_id,
            "title": info.asset_title,
            "position_s": round(info.asset_position, 1),
            "duration_s": round(info.asset_duration, 1),
        },
        "up_next": {"asset_id": info.up_next_id, "title": info.up_next_title},
    }
