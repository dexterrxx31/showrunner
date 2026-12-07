"""Provision the Compose demo bucket once MinIO accepts signed requests."""

import time
from pathlib import Path

from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

from app.storage import get_store


def main() -> None:
    store = get_store()
    for attempt in range(30):
        try:
            buckets = store.client.list_buckets()["Buckets"]
            break
        except (ConnectionClosedError, EndpointConnectionError, ReadTimeoutError):
            if attempt == 29:
                raise
            time.sleep(2)
    if not any(bucket["Name"] == store.bucket for bucket in buckets):
        store.client.create_bucket(Bucket=store.bucket)
    store.client.put_bucket_policy(Bucket=store.bucket, Policy=Path("/policy.json").read_text())


if __name__ == "__main__":
    main()
