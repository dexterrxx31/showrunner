"""Claim, retry, and publish an ingest job with a database-backed lease."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from uuid import uuid4

from sqlalchemy import select, update

from app import config
from app.db import session_scope
from app.ingest.pipeline import NormalizeError, _upsert_asset, prepare_asset
from app.models import AssetRow, IngestJobRow, IngestWorkRow
from app.storage import delete_source, get_store, materialize_source

logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 3
_DISPATCH_INTERVAL = 30


@dataclass(frozen=True)
class IngestClaim:
    asset_id: str
    title: str
    source: str
    token: str
    previous_token: str | None
    attempts: int
    expired: bool


def _claim(job_id: str, legacy_source: str | None):
    now = time.time()
    token = uuid4().hex
    with session_scope() as session:
        job = session.get(IngestJobRow, job_id)
        if job is None or job.status not in ("pending", "running"):
            return None
        work = session.get(IngestWorkRow, job_id)
        if work is None:
            if not legacy_source:
                return None
            if session.bind.dialect.name == "sqlite":
                from sqlalchemy.dialects.sqlite import insert
            else:
                from sqlalchemy.dialects.postgresql import insert
            session.execute(insert(IngestWorkRow).values(job_id=job_id, source=legacy_source).on_conflict_do_nothing())
            work = session.get(IngestWorkRow, job_id)
        previous_token = work.token
        attempts = work.attempts
        expired = attempts >= _MAX_ATTEMPTS
        lease_until = now + config.INGEST_TIMEOUT_SECONDS + 30
        claim = session.execute(
            update(IngestWorkRow).where(
                IngestWorkRow.job_id == job_id,
                IngestWorkRow.attempts == attempts,
                IngestWorkRow.token == previous_token,
                IngestWorkRow.lease_until <= now,
                IngestWorkRow.job_id.in_(_unfinished_jobs()),
            ).values(
                token=token, attempts=attempts + 1, lease_until=lease_until,
                dispatch_after=lease_until,
            )
        )
        if claim.rowcount != 1:
            return None
        job.status = "error" if expired else "running"
        job.error = "worker lease expired after the final attempt" if expired else None
        return IngestClaim(job.asset_id, job.title, work.source, token, previous_token, attempts + 1, expired)


def _finish(job_id, token, asset=None, *, error=None, retry=False) -> bool:
    with session_scope() as session:
        owned = session.execute(
            update(IngestWorkRow).where(
                IngestWorkRow.job_id == job_id, IngestWorkRow.token == token,
                IngestWorkRow.lease_until > time.time(),
            ).values(token=None, lease_until=0, dispatch_after=time.time() + 5)
        )
        if owned.rowcount != 1:
            return False
        job = session.get(IngestJobRow, job_id)
        if asset is not None:
            position = session.query(AssetRow).count()
            _upsert_asset(session, asset.id, asset.title, list(asset.segments), position)
            job.status = "done"
            job.segment_count = len(asset.segments)
            job.error = None
        else:
            job.status = "pending" if retry else "error"
            job.error = error[:2000]
        return True


def run_ingest_job(job_id: str, input_path: str | None = None, *_legacy_metadata) -> None:
    claim = _claim(job_id, input_path)
    if claim is None:
        return
    work_root = Path(config.WORK_DIR) / job_id
    directory = work_root / claim.token
    store = None
    published = False
    finished = claim.expired
    publication_uncertain = False
    prefix = f"{claim.asset_id}/{claim.token}"
    try:
        store = get_store()
        if claim.previous_token is not None:
            _cleanup(store.delete_attempt, f"{claim.asset_id}/{claim.previous_token}")
            rmtree(work_root / claim.previous_token, ignore_errors=True)
        if claim.expired:
            return
        directory.mkdir(parents=True)
        deadline = time.monotonic() + config.INGEST_TIMEOUT_SECONDS
        path = materialize_source(claim.source, directory)
        asset = prepare_asset(path, claim.asset_id, claim.title, store, directory / "segments",
                              prefix=prefix, deadline=deadline)
        publication_uncertain = True
        finished = published = _finish(job_id, claim.token, asset)
        publication_uncertain = False
    except Exception as exc:
        logger.exception("ingest job %s attempt %d failed", job_id, claim.attempts)
        retry = bool(config.CELERY_BROKER_URL) and claim.attempts < _MAX_ATTEMPTS and not isinstance(exc, NormalizeError)
        finished = _finish(job_id, claim.token, error=str(exc), retry=retry) and not retry
    finally:
        rmtree(directory, ignore_errors=True)
        if not published and not publication_uncertain and store is not None:
            _cleanup(store.delete_attempt, prefix)
        if finished:
            _cleanup(delete_source, claim.source)
    if published and not config.CELERY_BROKER_URL:
        from app.routers.channel import reset_timeline

        reset_timeline()


def _cleanup(operation, path: str) -> None:
    try:
        operation(path)
    except Exception:
        logger.warning("ingest cleanup failed", exc_info=True)


def _unfinished_jobs():
    return select(IngestJobRow.id).where(IngestJobRow.status.in_(("pending", "running")))


def dispatch_job(job_id: str) -> None:
    now = time.time()
    with session_scope() as session:
        reservation = session.execute(
            update(IngestWorkRow).where(
                IngestWorkRow.job_id == job_id,
                IngestWorkRow.dispatch_after <= now,
                IngestWorkRow.lease_until <= now,
                IngestWorkRow.job_id.in_(_unfinished_jobs()),
            ).values(dispatch_after=now + _DISPATCH_INTERVAL)
        )
        if reservation.rowcount != 1:
            return
    try:
        from app.ingest.tasks import ingest_task

        ingest_task.apply_async(args=(job_id,), retry=False)
    except Exception:
        logger.exception("failed to dispatch ingest job %s", job_id)


def reconcile_jobs() -> None:
    now = time.time()
    with session_scope() as session:
        jobs = session.scalars(
            select(IngestWorkRow.job_id).join(IngestJobRow).where(
                IngestJobRow.status.in_(("pending", "running")),
                IngestWorkRow.dispatch_after <= now,
                IngestWorkRow.lease_until <= now,
            ).order_by(IngestWorkRow.dispatch_after, IngestWorkRow.job_id).limit(50)
        ).all()
    for job_id in jobs:
        dispatch_job(job_id)
