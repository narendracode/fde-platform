"""S3-compatible object storage client (design doc §54) — MinIO in this POC,
real S3 in production. The user's own note: "In actual scenario the images
would be stored in S3 bucket but for the time being I want it to be stored
in minio in Docker compose" — boto3 speaks the S3 API natively, so MinIO and
real S3 are interchangeable here via `minio_endpoint_url` alone; nothing
else in this module or its callers needs to change to point at real S3
later.

Stores unit floor plan / society layout plan documents. Postgres never
stores document bytes — only the object key (path) and enough metadata to
re-fetch it; this module is the only place that talks to MinIO/S3 directly.
"""

from __future__ import annotations

import functools
import mimetypes
import os

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from fde_agent.config.settings import settings


@functools.lru_cache(maxsize=1)
def _client():
    """One boto3 S3 client per process — cheap to reuse, safe (boto3
    clients are thread-safe for typical usage)."""
    return boto3.client(
        "s3",
        endpoint_url=settings.minio_endpoint_url,
        aws_access_key_id=settings.minio_access_key,
        aws_secret_access_key=settings.minio_secret_key,
        config=BotoConfig(signature_version="s3v4"),
        region_name="us-east-1",  # MinIO ignores this; boto3 requires *some* value
    )


def ensure_bucket() -> None:
    """Idempotent — creates the configured bucket if it doesn't exist yet.
    Safe to call on every startup/upload; a no-op once the bucket exists."""
    client = _client()
    try:
        client.head_bucket(Bucket=settings.minio_bucket)
    except ClientError:
        client.create_bucket(Bucket=settings.minio_bucket)


def upload_file(local_path: str, object_key: str) -> str:
    """Uploads `local_path` to `object_key` in the configured bucket.
    Returns the object key (callers persist this in Postgres, not a full
    URL — a full URL would bake in the endpoint, making an S3 migration a
    data migration too; the key alone is endpoint-agnostic)."""
    ensure_bucket()
    content_type = mimetypes.guess_type(local_path)[0] or "application/octet-stream"
    _client().upload_file(
        local_path,
        settings.minio_bucket,
        object_key,
        ExtraArgs={"ContentType": content_type},
    )
    return object_key


def download_to_temp(object_key: str, dest_path: str) -> str:
    """Downloads `object_key` to a local path (e.g. a temp file) — used
    when a caller (the vision-extraction module) needs real bytes on disk
    to hand to an LLM's image input, not just a reference."""
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    _client().download_file(settings.minio_bucket, object_key, dest_path)
    return dest_path


def presigned_url(object_key: str, expires_in: int = 3600) -> str:
    """A time-limited, directly-fetchable URL for `object_key` — used by
    the UI to display/link to a document without proxying bytes through
    the API."""
    return _client().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.minio_bucket, "Key": object_key},
        ExpiresIn=expires_in,
    )


def object_exists(object_key: str) -> bool:
    try:
        _client().head_object(Bucket=settings.minio_bucket, Key=object_key)
        return True
    except ClientError:
        return False
