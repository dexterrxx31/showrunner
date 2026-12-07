"""EPG endpoints: XMLTV for PVRs/apps, JSON for the demo UI. Per channel."""

from __future__ import annotations

from fastapi import APIRouter, Query, Response

from app.core.epg import build_epg_json, build_xmltv
from app.routers import channel

router = APIRouter()


@router.get("/channel/{channel_id}/epg.xml")
def channel_epg_xml(channel_id: str, hours: float = Query(6, gt=0, le=168)) -> Response:
    now = channel.utcnow()
    xml = build_xmltv(channel.get_timeline(channel_id, now), now, hours, channel_id=channel_id)
    return Response(content=xml, media_type="application/xml")


@router.get("/channel/{channel_id}/epg.json")
def channel_epg_json(channel_id: str, hours: float = Query(6, gt=0, le=168)) -> list[dict]:
    now = channel.utcnow()
    return build_epg_json(channel.get_timeline(channel_id, now), now, hours)


# Legacy single-channel aliases (demo).
@router.get("/epg.xml")
def epg_xml(hours: float = Query(6, gt=0, le=168)) -> Response:
    return channel_epg_xml("demo", hours)


@router.get("/epg.json")
def epg_json(hours: float = Query(6, gt=0, le=168)) -> list[dict]:
    return channel_epg_json("demo", hours)
