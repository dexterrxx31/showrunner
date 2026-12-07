"""Celery workers and periodic dispatch for durable ingest jobs."""

from __future__ import annotations

from celery import Celery

from app import config
from app.ingest.jobs import reconcile_jobs, run_ingest_job

celery_app = Celery(
    "showrunner",
    broker=config.CELERY_BROKER_URL or "memory://",
    backend="cache+memory://",
)
celery_app.conf.beat_schedule = {
    "reconcile-ingest": {"task": "reconcile_ingest", "schedule": 5.0},
}


@celery_app.task(name="ingest_asset", acks_late=True, reject_on_worker_lost=True, ignore_result=True)
def ingest_task(job_id: str, input_path: str | None = None, *legacy_metadata) -> None:
    run_ingest_job(job_id, input_path, *legacy_metadata)


@celery_app.task(name="reconcile_ingest", ignore_result=True)
def reconcile_ingest() -> None:
    reconcile_jobs()
