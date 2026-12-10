# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared GCS staging and bucket-allowlist enforcement for GPU Predict components.

Single source of truth imported by ``predict_of3``, ``predict_boltz2``, and
``predict_esmfold2`` (``batch_runner`` is baked into all ML component images).
Builds directly on ``batch_runner.gcs_cache`` with zero ``google-cloud-batch``
or ``pyyaml`` dependencies.

Maintains Python 3.11-3.14 runtime compatibility.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterable
from typing import Any

from batch_runner.gcs_cache import (
    _get_storage_client,
    download_file,
    download_prefix,
    parse_gcs_uri,
    safe_extract_tar,
)

MAX_STAGE_TAR_BYTES: int = 4 * 1024 * 1024 * 1024  # 4 GiB, matching safe_extract_tar

logger = logging.getLogger(__name__)

__all__ = [
    "derive_authorized_buckets",
    "stage_gcs_alignment",
    "stage_gcs_file",
    "stage_gcs_prefix",
    "stage_gcs_tar",
    "validate_allowed_gcs_uri",
]


def derive_authorized_buckets(
    artifacts: Iterable[Any],
    authorized_weights_bucket: str = "",
) -> tuple[set[str], set[str]]:
    """Derive ``(authorized_pipeline_buckets, authorized_weights_buckets)`` from KFP artifacts."""
    pipeline_buckets: set[str] = set()
    for art in artifacts:
        uri = getattr(art, "uri", None)
        if isinstance(uri, str) and uri.startswith("gs://"):
            if any(ch.isspace() for ch in uri):
                raise ValueError(f"Invalid GCS URI (whitespace not allowed): {uri!r}")
            bucket_name, _ = parse_gcs_uri(uri)
            pipeline_buckets.add(bucket_name)

    if isinstance(authorized_weights_bucket, str) and authorized_weights_bucket.strip():
        weights_buckets: set[str] = {authorized_weights_bucket.strip()}
    else:
        weights_buckets = set(pipeline_buckets)

    return pipeline_buckets, weights_buckets


def validate_allowed_gcs_uri(
    uri: str,
    allowed_buckets: set[str],
    *,
    label: str = "GCS URI",
    bucket_kind: str = "authorized",
) -> tuple[str, str]:
    """Validate GCS URI syntax (rejecting whitespace/traversal) and bucket allowlist membership."""
    if not isinstance(uri, str) or any(ch.isspace() for ch in uri):
        raise ValueError(f"Invalid GCS URI: {uri!r}")
    bucket_name, blob_path = parse_gcs_uri(uri)
    if not allowed_buckets or bucket_name not in allowed_buckets:
        raise ValueError(
            f"Unauthorized GCS bucket {bucket_name!r} in {label} {uri!r}; "
            f"{bucket_kind} buckets: {sorted(allowed_buckets)}"
        )
    return bucket_name, blob_path


def stage_gcs_file(
    uri: str,
    dest_path: str,
    *,
    allowed_buckets: set[str],
    label: str = "GCS URI",
    bucket_kind: str = "authorized",
    client: Any | None = None,
) -> str:
    """Validate ``uri`` against ``allowed_buckets`` and download to ``dest_path``."""
    validate_allowed_gcs_uri(uri, allowed_buckets, label=label, bucket_kind=bucket_kind)
    return download_file(uri, dest_path, client=client)


def stage_gcs_alignment(
    uri: str,
    staging_dir: str,
    subdir: str,
    *,
    allowed_buckets: set[str],
    downloaded_cache: dict[str, str],
    default_basename: str = "",
    label: str = "alignment URI",
    client: Any | None = None,
) -> str:
    """Validate, deduplicate, and stage an authorized ``gs://`` MSA/template file locally."""
    if not isinstance(uri, str) or not uri.startswith("gs://"):
        raise ValueError(
            f"Local alignment path {uri!r} is not permitted; supply an authorized gs:// URI."
        )
    if uri in downloaded_cache:
        return downloaded_cache[uri]

    _bucket, blob_path = validate_allowed_gcs_uri(
        uri,
        allowed_buckets,
        label=label,
        bucket_kind="authorized pipeline",
    )
    basename = os.path.basename(blob_path.rstrip("/")) or default_basename
    if (
        not basename
        or "\x00" in basename
        or "/" in basename
        or "\\" in basename
        or basename in (".", "..")
    ):
        raise ValueError(f"Unsafe alignment filename in GCS URI: {uri!r}")

    sha256_prefix = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:16]
    local_path = os.path.join(staging_dir, subdir, sha256_prefix, basename)
    download_file(uri, local_path, client=client)
    downloaded_cache[uri] = local_path
    logger.info("Staged GCS alignment %s -> %s", uri, local_path)
    return local_path


def stage_gcs_prefix(
    prefix_uri: str,
    dest_dir: str,
    *,
    allowed_buckets: set[str],
    label: str = "GCS prefix",
    bucket_kind: str = "authorized weights",
    max_workers: int = 16,
    client: Any | None = None,
) -> list[str]:
    """Validate ``prefix_uri`` against ``allowed_buckets`` and download all blobs in parallel."""
    normalized = prefix_uri.rstrip("/") if isinstance(prefix_uri, str) else prefix_uri
    validate_allowed_gcs_uri(normalized, allowed_buckets, label=label, bucket_kind=bucket_kind)
    return download_prefix(normalized, dest_dir, client=client, max_workers=max_workers)


def stage_gcs_tar(
    tar_uri: str,
    dest_dir: str,
    *,
    allowed_buckets: set[str],
    label: str = "tar archive URI",
    bucket_kind: str = "authorized pipeline",
    tar_filename: str = "archive.tar",
    staging_dir: str | None = None,
    max_tar_bytes: int = MAX_STAGE_TAR_BYTES,
    client: Any | None = None,
) -> list[str]:
    """Validate ``tar_uri`` and size cap, download, safely extract, and delete the tarball."""
    bucket_name, blob_name = validate_allowed_gcs_uri(
        tar_uri, allowed_buckets, label=label, bucket_kind=bucket_kind
    )
    storage_client = _get_storage_client(client)
    blob_meta = storage_client.bucket(bucket_name).get_blob(blob_name)
    if blob_meta is None:
        raise FileNotFoundError(f"{label} not found in GCS: {tar_uri}")
    blob_size = getattr(blob_meta, "size", None)
    if not isinstance(blob_size, int) or blob_size <= 0:
        raise ValueError(f"{label} is empty in GCS: {tar_uri}")
    if blob_size > max_tar_bytes:
        raise ValueError(
            f"{label} size ({blob_size} bytes) at {tar_uri} exceeds safety limit "
            f"({max_tar_bytes} bytes)"
        )
    local_tar = os.path.join(staging_dir or dest_dir, tar_filename)
    os.makedirs(dest_dir, exist_ok=True)
    try:
        download_file(tar_uri, local_tar, client=storage_client)
        return safe_extract_tar(local_tar, dest_dir, max_total_bytes=max_tar_bytes)
    finally:
        if os.path.exists(local_tar):
            os.remove(local_tar)
