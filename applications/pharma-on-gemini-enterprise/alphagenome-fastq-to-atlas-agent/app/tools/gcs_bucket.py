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

"""Google Cloud Storage (GCS) bucket tools for importing AlphaGenome output data.

Bucket access control is enforced primarily by GCP IAM on the agent's dedicated
Agent Identity (provisioned by Terraform with bucket-scoped least privilege).
This module provides safe URI/path validation, bounded downloads (50 MiB cap),
and streaming gzip decompression (50 MiB cap) before scoring variants with
AlphaGenome Variant Impact (AVI) and AlphaGenome Atlas deep-links.
"""

import asyncio
import logging
import os
import pathlib
import re
import urllib.parse
import zlib
from typing import Any

from app.tools.alphagenome_scoring import parse_and_score_alphagenome_output

logger = logging.getLogger(__name__)

_GCS_URI_RE = re.compile(r"^gs://([^/]+)(?:/(.*))?$", re.IGNORECASE | re.ASCII)
_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._\-]{1,61}[a-z0-9]$", re.ASCII)

MAX_GCS_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB compressed/raw download ceiling
MAX_DECOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MiB streaming decompression ceiling

_SUPPORTED_ALPHAGENOME_SUFFIXES = (
    ".json",
    ".jsonl",
    ".tsv",
    ".csv",
    ".vcf",
    ".vcf.gz",
    ".tsv.gz",
    ".csv.gz",
    ".json.gz",
    ".txt",
)


def _normalize_bucket_token(raw_bucket: str) -> str:
    """Normalize a bucket identifier by stripping any `gs://` scheme and slashes."""
    cleaned = raw_bucket.strip()
    if cleaned.lower().startswith("gs://"):
        cleaned = cleaned[5:]
    return cleaned.strip("/").lower()


def _is_agent_logs_bucket(bucket_name: str) -> bool:
    """Return True only when `bucket_name` matches the configured `LOGS_BUCKET_NAME`."""
    b_low = _normalize_bucket_token(bucket_name)
    logs_bucket = _normalize_bucket_token(os.getenv("LOGS_BUCKET_NAME", ""))
    return bool(logs_bucket and b_low == logs_bucket)


def _validate_gcs_object_path(object_path: str) -> tuple[bool, str]:
    """Reject path traversal segments, URL-encoded dot-segments, query/fragments, or control chars."""
    if not object_path:
        return True, ""
    unquoted_once = urllib.parse.unquote(object_path)
    unquoted_twice = urllib.parse.unquote(unquoted_once)
    for candidate in (object_path, unquoted_once, unquoted_twice):
        if any(ch in candidate for ch in ("\x00", "\\", "?", "#")):
            return (
                False,
                "GCS object path contains invalid control, query, or separator characters.",
            )
        parts = pathlib.PurePosixPath(candidate).parts
        if ".." in parts:
            return False, "GCS object path must not contain '..' traversal segments."
    return True, ""


def _finalize_parsed_gcs_target(bucket: str, obj: str) -> dict[str, Any]:
    """Validate parsed bucket syntax and object path safety."""
    b_clean = bucket.strip().lower()
    if not b_clean or ".." in b_clean or not _BUCKET_NAME_RE.fullmatch(b_clean):
        return {
            "valid": False,
            "status": "error",
            "error": f"Invalid Google Cloud Storage bucket name '{bucket}'.",
        }
    if _is_agent_logs_bucket(b_clean):
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Bucket 'gs://{b_clean}' is configured as the agent telemetry logs "
                "bucket (`LOGS_BUCKET_NAME`) and cannot be used for genomics data import."
            ),
        }
    obj_clean = obj.lstrip("/")
    ok_obj, obj_err = _validate_gcs_object_path(obj_clean)
    if not ok_obj:
        return {
            "valid": False,
            "status": "error",
            "error": obj_err,
        }
    return {
        "valid": True,
        "bucket": b_clean,
        "object_path": obj_clean,
        "gcs_uri": f"gs://{b_clean}/{obj_clean}" if obj_clean else f"gs://{b_clean}",
    }


def parse_gcs_uri(
    bucket_or_uri: str | None = None,
    blob_path: str | None = None,
) -> dict[str, Any]:
    """Parse and validate a `gs://bucket/object` URI or bucket + object pair.

    Falls back to the `ALPHAGENOME_GCS_BUCKET` environment variable when only a
    relative object path is supplied.
    """
    raw = (bucket_or_uri or "").strip()
    default_bucket = _normalize_bucket_token(os.getenv("ALPHAGENOME_GCS_BUCKET", ""))

    if not raw and default_bucket:
        prefix = (blob_path or "").lstrip("/")
        return _finalize_parsed_gcs_target(default_bucket, prefix)

    match = _GCS_URI_RE.match(raw)
    if match:
        bucket = match.group(1).strip()
        obj = (match.group(2) or "").strip()
        if blob_path:
            obj = f"{obj.rstrip('/')}/{blob_path.lstrip('/')}".lstrip("/")
        return _finalize_parsed_gcs_target(bucket, obj)

    if default_bucket and ("/" in raw or raw.endswith(_SUPPORTED_ALPHAGENOME_SUFFIXES)):
        return _finalize_parsed_gcs_target(default_bucket, raw.lstrip("/"))

    if raw and "/" not in raw:
        obj = (blob_path or "").lstrip("/")
        return _finalize_parsed_gcs_target(raw, obj)

    if raw and "/" in raw:
        bucket, obj = raw.split("/", 1)
        return _finalize_parsed_gcs_target(bucket, obj)

    return {
        "valid": False,
        "status": "error",
        "error": (
            "No Google Cloud Storage bucket or `gs://` URI was provided, and "
            "`ALPHAGENOME_GCS_BUCKET` is not set. Please provide a `gs://bucket-name/path` "
            "URI or configure `ALPHAGENOME_GCS_BUCKET`."
        ),
    }


def _safe_gunzip_bytes(
    raw_bytes: bytes,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    """Stream-decompress gzip/BGZF bytes with a strict O(1)-bounded output ceiling."""
    out_chunks: list[bytes] = []
    total_out = 0
    pending = memoryview(raw_bytes)
    chunk_step = 64 * 1024

    while pending:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        pos = 0
        while not decomp.eof:
            if pos < len(pending) and not decomp.unconsumed_tail:
                feed: bytes | memoryview = pending[pos : pos + chunk_step]
                pos += len(feed)
            elif decomp.unconsumed_tail:
                feed = decomp.unconsumed_tail
            else:
                tail_out = decomp.flush()
                if tail_out:
                    total_out += len(tail_out)
                    if total_out > max_decompressed_bytes:
                        raise ValueError(
                            f"Decompressed gzip payload exceeds maximum allowed size "
                            f"({max_decompressed_bytes} bytes)."
                        )
                    out_chunks.append(tail_out)
                if not decomp.eof:
                    raise ValueError("Truncated or corrupt gzip stream.")
                break

            remaining_budget = max_decompressed_bytes - total_out + 1
            produced = decomp.decompress(feed, max_length=remaining_budget)
            if produced:
                total_out += len(produced)
                if total_out > max_decompressed_bytes:
                    raise ValueError(
                        f"Decompressed gzip payload exceeds maximum allowed size "
                        f"({max_decompressed_bytes} bytes)."
                    )
                out_chunks.append(produced)
            if decomp.unconsumed_tail and total_out >= max_decompressed_bytes:
                raise ValueError(
                    f"Decompressed gzip payload exceeds maximum allowed size "
                    f"({max_decompressed_bytes} bytes)."
                )

        unused = decomp.unused_data
        if not unused:
            break
        pending = memoryview(unused)

    return b"".join(out_chunks)


def _list_gcs_blobs_sync(
    bucket_name: str,
    prefix: str = "",
    max_results: int = 50,
) -> list[dict[str, Any]]:
    """List blobs in a GCS bucket authorized via the Agent Identity IAM policy."""
    target = _finalize_parsed_gcs_target(bucket_name, prefix)
    if not target.get("valid"):
        raise ValueError(target.get("error", "Invalid GCS target."))

    clean_bucket = target["bucket"]
    clean_prefix = target["object_path"]
    capped_results = max(1, min(int(max_results or 50), 500))

    try:
        from google.cloud import storage  # type: ignore[import-untyped]

        client = storage.Client()
        blobs = client.list_blobs(
            bucket_or_name=clean_bucket,
            prefix=clean_prefix or None,
            max_results=capped_results,
        )
        items: list[dict[str, Any]] = []
        for b in blobs:
            if b.name.endswith("/"):
                continue
            items.append(
                {
                    "name": b.name,
                    "gcs_uri": f"gs://{clean_bucket}/{b.name}",
                    "size_bytes": b.size,
                    "content_type": b.content_type,
                    "updated": b.updated.isoformat() if b.updated else None,
                }
            )
        return items
    except ImportError:
        import gcsfs  # type: ignore[import-untyped]

        fs = gcsfs.GCSFileSystem()
        loc = f"{clean_bucket}/{clean_prefix}" if clean_prefix else clean_bucket
        details = fs.ls(loc, detail=True)
        items = []
        for d in details[:capped_results]:
            name = str(d.get("name", ""))
            rel_name = (
                name[len(clean_bucket) + 1 :]
                if name.startswith(f"{clean_bucket}/")
                else name
            )
            if not rel_name or rel_name.endswith("/"):
                continue
            items.append(
                {
                    "name": rel_name,
                    "gcs_uri": f"gs://{clean_bucket}/{rel_name}",
                    "size_bytes": d.get("size"),
                    "content_type": d.get("contentType"),
                    "updated": d.get("updated"),
                }
            )
        return items


def _download_gcs_blob_bytes_sync(
    bucket_name: str,
    object_path: str,
    max_bytes: int = MAX_GCS_DOWNLOAD_BYTES,
) -> bytes:
    """Download raw bytes from `gs://{bucket_name}/{object_path}` with pre-download size bounds."""
    target = _finalize_parsed_gcs_target(bucket_name, object_path)
    if not target.get("valid"):
        raise ValueError(target.get("error", "Invalid GCS target."))

    clean_bucket = target["bucket"]
    clean_obj = target["object_path"]

    from google.cloud import storage  # type: ignore[import-untyped]

    client = storage.Client()
    bucket = client.bucket(clean_bucket)
    blob = bucket.blob(clean_obj)
    blob.reload()
    if blob.size is not None and blob.size > max_bytes:
        raise ValueError(
            f"Object gs://{clean_bucket}/{clean_obj} ({blob.size} bytes) exceeds "
            f"maximum allowed import size ({max_bytes} bytes)."
        )
    if blob.size == 0:
        return b""
    raw = blob.download_as_bytes(start=0, end=max_bytes, raw_download=True)
    if len(raw) > max_bytes:
        raise ValueError(
            f"Object gs://{clean_bucket}/{clean_obj} exceeds maximum allowed "
            f"import size ({max_bytes} bytes)."
        )
    return raw


async def list_alphagenome_bucket_files(
    bucket_or_uri: str | None = None,
    prefix: str = "",
    max_results: int = 50,
) -> dict[str, Any]:
    """List AlphaGenome output files available in a Google Cloud Storage (`gs://`) bucket.

    Access is enforced by GCP IAM permissions granted to the agent's Agent Identity.

    Args:
        bucket_or_uri: A `gs://bucket-name` or `gs://bucket-name/prefix` URI, a
            bucket name, or None to use the default `ALPHAGENOME_GCS_BUCKET`
            environment variable.
        prefix: Optional object prefix/folder filter (e.g., 'alphagenome_outputs/').
        max_results: Maximum number of files to return (default 50).

    Returns:
        Dictionary with `bucket`, `prefix`, `file_count`, and `files` (each with
        `gcs_uri`, `name`, `size_bytes`, `updated`).
    """
    parsed = parse_gcs_uri(bucket_or_uri, blob_path=prefix)
    if not parsed.get("valid"):
        return parsed

    bucket_name = parsed["bucket"]
    effective_prefix = parsed["object_path"]

    try:
        files = await asyncio.to_thread(
            _list_gcs_blobs_sync,
            bucket_name,
            effective_prefix,
            max_results,
        )
        return {
            "source": "Google Cloud Storage (AlphaGenome Output Bucket)",
            "bucket": bucket_name,
            "prefix": effective_prefix,
            "file_count": len(files),
            "files": files,
        }
    except Exception as exc:
        logger.warning(
            "Failed to list GCS bucket gs://%s/%s: %s",
            bucket_name,
            effective_prefix,
            exc,
        )
        return {
            "source": "Google Cloud Storage (AlphaGenome Output Bucket)",
            "status": "error",
            "bucket": bucket_name,
            "prefix": effective_prefix,
            "file_count": 0,
            "files": [],
            "error": f"Failed to list gs://{bucket_name}/{effective_prefix}: {exc}",
        }


async def import_alphagenome_from_gcs(
    gcs_uri: str,
    phred_threshold: float = 0.0,
    max_variants: int = 100,
) -> dict[str, Any]:
    """Import an AlphaGenome output file from Google Cloud Storage (`gs://`) and score its variants.

    Downloads the specified object from an IAM-authorized Google Cloud Storage bucket
    (supporting `.json`, `.jsonl`, `.tsv`, `.csv`, `.vcf`, and gzip-compressed `.gz` /
    `.vcf.gz` files up to 50 MiB), parses the AlphaGenome modality predictions or AVI
    scores, ranks all variants by AVI Phred score, generates AlphaGenome Atlas deep-links,
    and returns the structured variant list.

    Args:
        gcs_uri: Full Google Cloud Storage URI (e.g.,
            'gs://my-bucket/alphagenome/sample_outputs.json' or
            'gs://my-bucket/calls/variants.vcf.gz') or object path within
            `ALPHAGENOME_GCS_BUCKET`.
        phred_threshold: Minimum AVI Phred score filter (default 0.0 returns all
            variants).
        max_variants: Maximum number of ranked variants to return (default 100).

    Returns:
        Dictionary containing GCS provenance (`gcs_uri`, `bucket`, `object_path`,
        `size_bytes`), `total_parsed`, `returned_count`, `batch_atlas_url`, and
        ranked `variants` with their AVI scores, modality attributions, and
        GRCh38 coordinates.
    """
    parsed = parse_gcs_uri(gcs_uri)
    if not parsed.get("valid"):
        return parsed

    bucket_name = parsed["bucket"]
    object_path = parsed["object_path"]
    canonical_uri = parsed["gcs_uri"]

    if not object_path:
        return {
            "valid": False,
            "status": "error",
            "gcs_uri": canonical_uri,
            "error": (
                f"URI '{canonical_uri}' specifies a bucket without an object path. "
                "Call `list_alphagenome_bucket_files` first to inspect available "
                "AlphaGenome output files in the bucket."
            ),
        }

    try:
        raw_bytes = await asyncio.to_thread(
            _download_gcs_blob_bytes_sync,
            bucket_name,
            object_path,
        )
    except Exception as exc:
        logger.warning("Failed to download %s from GCS: %s", canonical_uri, exc)
        return {
            "source": "Google Cloud Storage AlphaGenome Importer",
            "status": "error",
            "gcs_uri": canonical_uri,
            "bucket": bucket_name,
            "object_path": object_path,
            "error": f"Failed to download {canonical_uri}: {exc}",
        }

    if len(raw_bytes) > MAX_GCS_DOWNLOAD_BYTES:
        return {
            "source": "Google Cloud Storage AlphaGenome Importer",
            "status": "error",
            "gcs_uri": canonical_uri,
            "bucket": bucket_name,
            "object_path": object_path,
            "error": (
                f"Object {canonical_uri} ({len(raw_bytes)} bytes) exceeds maximum "
                f"allowed download size ({MAX_GCS_DOWNLOAD_BYTES} bytes)."
            ),
        }

    if object_path.lower().endswith(".gz") or raw_bytes[:2] == b"\x1f\x8b":
        try:
            raw_bytes = _safe_gunzip_bytes(
                raw_bytes,
                max_decompressed_bytes=MAX_DECOMPRESSED_BYTES,
            )
        except Exception as exc:
            return {
                "source": "Google Cloud Storage AlphaGenome Importer",
                "status": "error",
                "gcs_uri": canonical_uri,
                "bucket": bucket_name,
                "object_path": object_path,
                "error": f"Failed to decompress gzip file {canonical_uri}: {exc}",
            }

    decoded_text = raw_bytes.decode("utf-8", errors="replace")
    scored = await parse_and_score_alphagenome_output(
        alphagenome_data=decoded_text,
        phred_threshold=phred_threshold,
    )

    capped_max = max(1, min(int(max_variants or 100), 1000))
    variants = scored.get("variants", [])[:capped_max]
    return {
        "source": "Google Cloud Storage AlphaGenome Importer",
        "gcs_uri": canonical_uri,
        "bucket": bucket_name,
        "object_path": object_path,
        "size_bytes": len(raw_bytes),
        "total_parsed": scored.get("total_parsed", 0),
        "returned_count": len(variants),
        "phred_threshold_applied": phred_threshold,
        "batch_atlas_url": scored.get("batch_atlas_url"),
        "variants": variants,
    }
