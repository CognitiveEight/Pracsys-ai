"""The bucket for draft and template Word files, on Google or AWS (SIM-319).

``STORAGE_PROVIDER`` picks the cloud: ``google`` (GCS_DOCX_BUCKET_NAME) or
``aws`` (AWS_AUDIO_BUCKET, the one S3 bucket this service has). ``AI_STACK``
sets it. Unset means Google. Only this module chooses between the two.

A stored address is ``gs://bucket/key`` or ``s3://bucket/key``. One that
belongs to the cloud not in use is never opened: the caller rebuilds the file.

Blocking; call through ``asyncio.to_thread``.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any, List, Optional

from loguru import logger

from app.core.config import settings
from app.storage import gcs

# No dots: the backend recognises https://<bucket>.s3.<region>.amazonaws.com/
# only, and a dotted name does not fit that certificate.
_S3_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")


def provider() -> str:
    return settings.storage_provider or "google"


def _bucket_of(cloud: str) -> Optional[str]:
    name = settings.aws_audio_bucket if cloud == "aws" else settings.gcs_docx_bucket_name
    return (name or "").strip() or None


def bucket() -> Optional[str]:
    """The bucket in use, or None when Word files cannot be stored."""
    return _bucket_of(provider())


def bucket_setting() -> str:
    """The setting that names it, for log and error messages."""
    return "AWS_AUDIO_BUCKET" if provider() == "aws" else "GCS_DOCX_BUCKET_NAME"


def problems() -> List[str]:
    """Why the chosen storage cannot work; checked at startup."""
    found = []
    if "aws" in [provider(), *clouds_to_clear()] and not (settings.aws_region or "").strip():
        found.append("Word files on S3 need AWS_REGION")
    if provider() != "aws":
        return found
    name = bucket()
    if not name:
        found.append("STORAGE_PROVIDER=aws needs AWS_AUDIO_BUCKET")
    elif not _S3_BUCKET_NAME.match(name):
        found.append("AWS_AUDIO_BUCKET must be lower-case letters, digits or hyphens (no dots)")
    return found


def _s3() -> Any:
    from app.llm.providers.aws import sync_client

    return sync_client("s3", read_timeout=120.0)


def _required_bucket() -> str:
    name = bucket()
    if not name:
        raise RuntimeError(f"{bucket_setting()} is not configured")
    return name


def upload(key: str, data: bytes, content_type: str) -> str:
    """Store a private object; return its ``gs://`` or ``s3://`` address."""
    name = _required_bucket()
    if provider() == "aws":
        _s3().put_object(Bucket=name, Key=key, Body=data, ContentType=content_type)
        return f"s3://{name}/{key}"
    gcs.upload_bytes(name, key, data, content_type)
    return f"gs://{name}/{key}"


def is_readable(uri: Optional[str]) -> bool:
    """Whether a stored address belongs to the cloud in use."""
    return bool(uri) and uri.startswith("s3://" if provider() == "aws" else "gs://")


def download(uri: str) -> bytes:
    if not is_readable(uri):
        raise ValueError("stored file belongs to the other storage provider")
    if provider() == "aws":
        name, _, key = uri[len("s3://"):].partition("/")
        return _s3().get_object(Bucket=name, Key=key)["Body"].read()
    return gcs.download_bytes(*gcs.parse_gs_uri(uri))


def signed_link(key: str, expires_at: _dt.datetime) -> str:
    """A read-only link that stops working at ``expires_at``."""
    name = _required_bucket()
    if provider() == "aws":
        seconds = int((expires_at - _dt.datetime.now(_dt.timezone.utc)).total_seconds())
        return _s3().generate_presigned_url(
            "get_object", Params={"Bucket": name, "Key": key}, ExpiresIn=max(1, seconds)
        )
    return gcs.generate_signed_url(name, key, expires_at=expires_at)


def clouds_to_clear() -> List[str]:
    """Where an erased case may have files.

    Once ``STORAGE_PROVIDER`` is set, that includes the other cloud while its
    bucket is still configured, so nothing is left behind from before a switch.
    """
    clouds = ["google", "aws"] if settings.storage_provider else ["google"]
    return [cloud for cloud in clouds if _bucket_of(cloud)]


def delete_prefix(prefix: str) -> int:
    """Delete everything under ``prefix``; return the count.

    Every cloud is tried before an error is raised, so one that is down never
    keeps files alive on the other.
    """
    deleted, failure = 0, None
    for cloud in clouds_to_clear():
        try:
            deleted += _delete_prefix_in(cloud, prefix)
        except Exception as exc:
            logger.error("Word files: delete failed on {}: {}", cloud, type(exc).__name__)
            failure = failure or exc
    if failure is not None:
        raise failure
    return deleted


def _delete_prefix_in(cloud: str, prefix: str) -> int:
    name = _bucket_of(cloud)
    if cloud == "google":
        keys = gcs.list_blob_names(name, prefix)
        for key in keys:
            gcs.delete_blob_strict(name, key)
        return len(keys)
    s3 = _s3()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=name, Prefix=prefix)
    keys = [item["Key"] for page in pages for item in page.get("Contents") or []]
    for key in keys:
        s3.delete_object(Bucket=name, Key=key)
    return len(keys)
