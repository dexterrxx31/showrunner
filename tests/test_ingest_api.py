"""The ingest HTTP flow: upload → job completes → channel airs the asset.

FastAPI background tasks run synchronously under TestClient, so the eager
path completes before the POST returns; no broker needed.
"""

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

import app.routers.channel as channel
from app import config
from app.main import app

requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not installed"
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATABASE_URL", f"sqlite:///{tmp_path/'t.db'}")
    monkeypatch.setattr(config, "SEGMENT_DIR", str(tmp_path / "segments"))
    monkeypatch.setattr(config, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(config, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(config, "CATALOG_SOURCE", "db")
    monkeypatch.setattr(config, "CELERY_BROKER_URL", "")  # eager
    import app.db as db_module

    db_module.reset_engine()
    channel.reset_timeline()
    with TestClient(app) as c:  # triggers startup → init_db()
        yield c
    db_module.reset_engine()
    channel.reset_timeline()


def _clip(path, seconds=10):
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", str(seconds),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(path),
        ],
        check=True, capture_output=True,
    )


def test_channel_503_before_any_ingest(client):
    assert client.get("/channel/demo/now").status_code == 503


def test_ingest_status_404_for_unknown_job(client):
    assert client.get("/ingest/nope").status_code == 404


@requires_ffmpeg
def test_upload_then_channel_airs_it(client, tmp_path):
    src = tmp_path / "source.mp4"
    _clip(src, seconds=10)

    with src.open("rb") as f:
        r = client.post(
            "/ingest",
            data={"title": "Late Night Movie"},
            files={"file": ("source.mp4", f, "video/mp4")},
        )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    asset_id = r.json()["asset_id"]
    assert asset_id.startswith("late-night-movie-")

    # Eager background task already ran → job is done with segments.
    status = client.get(f"/ingest/{job_id}").json()
    assert status["status"] == "done"
    assert status["segment_count"] >= 2

    # The channel now serves a manifest built from the ingested asset.
    m = client.get("/channel/demo/playlist.m3u8")
    assert m.status_code == 200
    assert m.text.startswith("#EXTM3U")
    now = client.get("/channel/demo/now").json()
    assert now["on_air"]["asset_id"] == asset_id


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("movie.mp4", "movie.mp4"),
        ("../../etc/passwd", "passwd"),
        ("/etc/passwd", "passwd"),
        ("..\\..\\evil.mp4", "evil.mp4"),
        ("..", "source"),
        (".", "source"),
        ("", "source"),
        (None, "source"),
    ],
)
def test_safe_filename_drops_path_components(raw, expected):
    from app.routers.ingest import _safe_filename

    assert _safe_filename(raw) == expected


def test_upload_filename_cannot_escape_upload_dir(client, tmp_path):
    r = client.post(
        "/ingest",
        data={"title": "Escape"},
        files={"file": ("../../escaped.bin", b"not a video", "application/octet-stream")},
    )
    assert r.status_code == 202
    assert not (tmp_path / "escaped.bin").exists()
    assert not (tmp_path.parent / "escaped.bin").exists()


def test_upload_over_size_limit_is_rejected(client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 10)
    r = client.post(
        "/ingest",
        data={"title": "Too Big"},
        files={"file": ("big.bin", b"x" * 11, "application/octet-stream")},
    )
    assert r.status_code == 413
    leftovers = [p for p in (tmp_path / "uploads").rglob("*") if p.is_file()]
    assert leftovers == []


def test_catalog_refresh_stages_new_assets_from_another_writer(client, monkeypatch):
    from datetime import datetime, timedelta

    from app.db import session_scope
    from app.models import AssetRow, SegmentRow

    monkeypatch.setattr(config, "PLAYOUT_REFRESH_SECONDS", 0)
    now = config.CHANNEL_EPOCH + timedelta(hours=1)
    monkeypatch.setattr(channel, "utcnow", lambda: now)
    url = "/channel/demo/snapshot.json"

    def add_asset(asset_id):
        with session_scope() as session:
            session.add(AssetRow(id=asset_id, title=asset_id, segments=[
                SegmentRow(idx=0, uri=f"/segments/{asset_id}/00000.ts", duration=4.0),
            ]))

    add_asset("first")
    assert client.get(url).json()["version"] == 1
    add_asset("second")
    staged = client.get(url).json()
    assert staged["version"] == 2
    assert len(staged["cycles"]) == 2
    assert client.get("/channel/demo/now").json()["on_air"]["asset_id"] == "first"
    now = datetime.fromisoformat(staged["cycles"][-1]["snapshot"]["epoch"]) + timedelta(seconds=4)
    assert client.get("/channel/demo/now").json()["on_air"]["asset_id"] == "second"


def test_reconciler_recovers_broker_failure_and_expired_lease(client, tmp_path, monkeypatch):
    from app.core.timeline import Asset, Segment
    from app.db import session_scope
    from app.ingest import jobs, tasks
    from app.models import AssetRow, IngestJobRow, IngestWorkRow

    monkeypatch.setattr(config, "CELERY_BROKER_URL", "memory://")
    monkeypatch.setattr(config, "INGEST_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(config, "STORAGE_BACKEND", "local")
    now = 1000.0
    monkeypatch.setattr(jobs, "time", type("Clock", (), {"time": staticmethod(lambda: now),
                                                        "monotonic": staticmethod(lambda: now)}))
    deliveries = []

    def broker_down(**_kwargs):
        raise OSError("broker unavailable")

    monkeypatch.setattr(tasks.ingest_task, "apply_async", broker_down)
    response = client.post("/ingest", data={"title": "Recover"}, files={"file": ("clip.mp4", b"clip")})
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    asset_id = response.json()["asset_id"]
    assert client.get(f"/ingest/{job_id}").json()["status"] == "pending"

    monkeypatch.setattr(tasks.ingest_task, "apply_async", lambda *, args, retry: deliveries.append(args[0]))
    now += 31
    jobs.reconcile_jobs()
    assert deliveries == [job_id]
    first_claim = jobs._claim(job_id, None)
    assert first_claim is not None
    jobs.run_ingest_job(job_id)
    assert client.get(f"/ingest/{job_id}").json()["status"] == "running"
    assert jobs._claim(job_id, None) is None
    previous_token = first_claim.token
    prefix = tmp_path / "segments" / asset_id / previous_token
    prefix.mkdir(parents=True)
    (prefix / "partial.ts").write_bytes(b"partial result")

    def prepare(path, asset, title, store, work, *, prefix, deadline):
        assert path.read_bytes() == b"clip"
        assert not jobs._finish(job_id, previous_token, error="stale worker")
        location = store.put(prefix, "00000.ts", b"complete result")
        return Asset(asset, title, (Segment(location, 4.0),))

    monkeypatch.setattr(jobs, "prepare_asset", prepare)
    now += 41
    jobs.reconcile_jobs()
    assert deliveries == [job_id, job_id]
    jobs.run_ingest_job(job_id)
    jobs.run_ingest_job(job_id)
    with session_scope() as session:
        assert session.get(IngestJobRow, job_id).status == "done"
        assert session.get(IngestWorkRow, job_id).attempts == 2
        assert session.query(AssetRow).count() == 1
        uri = session.get(AssetRow, asset_id).segments[0].uri
    assert not prefix.exists()
    assert not list((tmp_path / "uploads").rglob("*.mp4"))
    assert (tmp_path / "segments" / uri.removeprefix("/segments/")).read_bytes() == b"complete result"
