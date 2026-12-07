"""Segment storage backends.

The store persists segment bytes somewhere the delivery layer (nginx/CDN in
prod, the app's static mount in dev) can find them. The catalog always records
a relative `/segments/{asset}/{file}` URI so manifests stay portable across
backends; the store just decides where the bytes physically live.
"""

from __future__ import annotations

from pathlib import Path
from shutil import rmtree
from typing import Protocol

from app import config


class SegmentStore(Protocol):
    def put(self, asset_id: str, filename: str, data: bytes) -> str:
        """Persist one segment and return its relative playlist URI."""
        ...

    def delete_attempt(self, prefix: str) -> None:
        ...


def _uri(asset_id: str, filename: str) -> str:
    return f"/segments/{asset_id}/{filename}"


class LocalSegmentStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put(self, asset_id: str, filename: str, data: bytes) -> str:
        dest = self.root / asset_id
        dest.mkdir(parents=True, exist_ok=True)
        (dest / filename).write_bytes(data)
        return _uri(asset_id, filename)

    def delete_attempt(self, prefix: str) -> None:
        path = self.root / prefix
        if path.is_dir():
            rmtree(path)


def _s3_client(endpoint: str | None, key: str, secret: str, region: str):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3", endpoint_url=endpoint, aws_access_key_id=key or None,
        aws_secret_access_key=secret or None, region_name=region,
        config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 3}),
    )


class S3SegmentStore:
    def __init__(self, bucket: str, endpoint: str | None, key: str, secret: str, region: str):
        self.bucket = bucket
        self.client = _s3_client(endpoint, key, secret, region)

    def put(self, asset_id: str, filename: str, data: bytes) -> str:
        self.client.put_object(
            Bucket=self.bucket,
            Key=f"segments/{asset_id}/{filename}",
            Body=data,
            ContentType="video/mp2t",
        )
        return _uri(asset_id, filename)

    def delete_attempt(self, prefix: str) -> None:
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=f"segments/{prefix}/",
        )
        for page in pages:
            objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if objects:
                result = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": objects})
                if result.get("Errors"):
                    raise OSError("could not remove all staged segments")


def _source_client():
    return _s3_client(config.S3_ENDPOINT, config.S3_ACCESS_KEY, config.S3_SECRET_KEY, config.S3_REGION)


def persist_source(job_id: str, path: Path) -> str:
    if config.STORAGE_BACKEND != "s3":
        return str(path.resolve())
    key = f"sources/{job_id}"
    _source_client().upload_file(str(path), config.S3_BUCKET, key)
    return f"s3://{key}"


def materialize_source(source: str, directory: Path) -> Path:
    if not source.startswith("s3://"):
        return Path(source)
    path = directory / "source"
    _source_client().download_file(config.S3_BUCKET, source.removeprefix("s3://"), str(path))
    return path


def delete_source(source: str) -> None:
    if source.startswith("s3://"):
        _source_client().delete_object(Bucket=config.S3_BUCKET, Key=source.removeprefix("s3://"))
    else:
        path = Path(source)
        path.unlink(missing_ok=True)
        if path.parent.parent == Path(config.UPLOAD_DIR).resolve():
            path.parent.rmdir()


def get_store() -> SegmentStore:
    if config.STORAGE_BACKEND == "s3":
        return S3SegmentStore(
            bucket=config.S3_BUCKET,
            endpoint=config.S3_ENDPOINT,
            key=config.S3_ACCESS_KEY,
            secret=config.S3_SECRET_KEY,
            region=config.S3_REGION,
        )
    return LocalSegmentStore(config.SEGMENT_DIR)
