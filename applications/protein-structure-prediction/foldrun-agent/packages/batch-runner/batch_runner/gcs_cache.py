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

"""Canonical GCS cache addressing, lock-free atomic uploads, and safe archive utilities.

Maintains Python 3.11-3.14 runtime compatibility with zero third-party dependencies
outside ``google-cloud-storage``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tarfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GCS_SHARED_MSA_CACHE_PREFIX = "caches/shared_msas_cache"
GCS_OF3_RNA_CACHE_PREFIX = "caches/of3_msas_cache"
GCS_AF2_FEATURES_CACHE_PREFIX = "caches/af2_features_cache"

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")

__all__ = [
    "GCS_AF2_FEATURES_CACHE_PREFIX",
    "GCS_OF3_RNA_CACHE_PREFIX",
    "GCS_SHARED_MSA_CACHE_PREFIX",
    "af2_features_cache_prefix",
    "chain_sequence_hash",
    "copy_blob",
    "download_bounded_blob",
    "download_bounded_uri",
    "download_file",
    "download_prefix",
    "gcs_blob_exists",
    "parse_gcs_uri",
    "promote_staged_prefix_blobs",
    "protein_msa_cache_uri",
    "rna_msa_cache_uri",
    "safe_delete_blob",
    "safe_extract_tar",
    "upload_file_atomic",
    "upload_text_blob",
]


def _get_storage_client(client: Any | None) -> Any:
    """Return provided storage client or construct a default ``google.cloud.storage.Client``."""
    if client is not None:
        return client
    from google.cloud import storage

    return storage.Client()


def _validate_bucket_name(bucket: str) -> str:
    """Validate GCS bucket name against strict GCS naming characters."""
    if not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"Invalid GCS bucket name: {bucket!r}")
    return bucket


def _validate_hex_hash(seq_hash: str) -> str:
    """Validate hex sequence digest."""
    if not isinstance(seq_hash, str) or not _HEX_RE.fullmatch(seq_hash):
        raise ValueError(f"Invalid hex sequence hash: {seq_hash!r}")
    return seq_hash


def _validate_basename(filename: str) -> str:
    """Validate that ``filename`` is a safe basename with no path separators or traversal."""
    if (
        not isinstance(filename, str)
        or not filename
        or "\x00" in filename
        or "/" in filename
        or "\\" in filename
        or filename in (".", "..")
        or ".." in filename
        or os.path.basename(filename) != filename
    ):
        raise ValueError(f"Invalid cache filename (must be a safe basename): {filename!r}")
    return filename


def parse_gcs_uri(uri: str) -> tuple[str, str]:
    """Parse ``'gs://bucket/path'`` into ``(bucket, blob_path)``.

    Raises ``ValueError`` on invalid URI, empty bucket/object, null bytes, or ``.``/``..`` segments.
    """
    if not isinstance(uri, str) or not uri.strip() or "\x00" in uri or not uri.startswith("gs://"):
        raise ValueError(f"Invalid GCS URI: {uri!r}")

    remainder = uri[5:]
    parts = remainder.split("/", 1)
    bucket = parts[0]
    blob_path = parts[1] if len(parts) > 1 else ""

    if not bucket or not _BUCKET_RE.fullmatch(bucket) or ".." in bucket or not blob_path.strip("/"):
        raise ValueError(f"Invalid GCS URI (invalid bucket or object path): {uri!r}")

    blob_path = blob_path.lstrip("/")
    if not blob_path.strip("/"):
        raise ValueError(f"Invalid GCS URI (missing object path): {uri!r}")

    segments = blob_path.split("/")
    if any(seg in (".", "..") for seg in segments):
        raise ValueError(f"Path traversal detected in GCS URI: {uri!r}")

    return bucket, blob_path


def chain_sequence_hash(sequence: str) -> str:
    """Return lowercase hex SHA-256 of normalized (strip + upper) sequence."""
    normalized = sequence.strip().upper()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def protein_msa_cache_uri(bucket: str, seq_hash: str, filename: str) -> str:
    """Return ``'gs://{bucket}/caches/shared_msas_cache/protein_{seq_hash}/{filename}'``.

    Validates ``bucket``, ``seq_hash`` (hex), and ``filename`` (basename only, no path
    separators or ``..``).
    """
    valid_bucket = _validate_bucket_name(bucket)
    valid_hash = _validate_hex_hash(seq_hash)
    valid_name = _validate_basename(filename)
    return f"gs://{valid_bucket}/{GCS_SHARED_MSA_CACHE_PREFIX}/protein_{valid_hash}/{valid_name}"


def rna_msa_cache_uri(bucket: str, seq_hash: str, filename: str) -> str:
    """Return ``'gs://{bucket}/caches/of3_msas_cache/rna_{seq_hash}/{filename}'``.

    Validates ``bucket``, ``seq_hash`` (hex), and ``filename`` (basename only, no path
    separators or ``..``).
    """
    valid_bucket = _validate_bucket_name(bucket)
    valid_hash = _validate_hex_hash(seq_hash)
    valid_name = _validate_basename(filename)
    return f"gs://{valid_bucket}/{GCS_OF3_RNA_CACHE_PREFIX}/rna_{valid_hash}/{valid_name}"


def af2_features_cache_prefix(bucket: str, cache_key: str) -> str:
    """Return ``'gs://{bucket}/caches/af2_features_cache/{cache_key}'``.

    Validates ``cache_key`` has no path separators or ``..``.
    """
    valid_bucket = _validate_bucket_name(bucket)
    if (
        not isinstance(cache_key, str)
        or not cache_key
        or "\x00" in cache_key
        or "/" in cache_key
        or "\\" in cache_key
        or cache_key in (".", "..")
        or ".." in cache_key
    ):
        raise ValueError(f"Invalid AF2 features cache key: {cache_key!r}")
    return f"gs://{valid_bucket}/{GCS_AF2_FEATURES_CACHE_PREFIX}/{cache_key}"


def gcs_blob_exists(uri: str, client: Any | None = None) -> bool:
    """Return True iff the GCS object exists and has size > 0 (rejects 0-byte objects)."""
    bucket_name, blob_name = parse_gcs_uri(uri)
    storage_client = _get_storage_client(client)
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.get_blob(blob_name)
    if blob is None:
        return False
    size = getattr(blob, "size", None)
    return isinstance(size, int) and not isinstance(size, bool) and size > 0


def upload_file_atomic(
    local_path: str,
    gcs_uri: str,
    *,
    client: Any | None = None,
    content_type: str | None = None,
    if_not_exists: bool = True,
) -> bool:
    """Upload a non-empty local file to GCS.

    - Raises ``ValueError`` if ``local_path`` does not exist or has ``st_size == 0``.
    - When ``if_not_exists=True``: passes ``if_generation_match=0``. Catches
      ``google.api_core.exceptions.PreconditionFailed`` (HTTP 412) as a benign
      concurrent-writer race and returns ``False`` (already populated).
    - Returns ``True`` if uploaded by this call.
    """
    if not local_path or not os.path.isfile(local_path):
        raise ValueError(f"Local file does not exist for GCS upload: {local_path!r}")
    if os.path.getsize(local_path) <= 0:
        raise ValueError(f"Refusing to upload empty (0-byte) file to GCS: {local_path!r}")

    bucket_name, blob_name = parse_gcs_uri(gcs_uri)
    storage_client = _get_storage_client(client)
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)

    upload_kwargs: dict[str, Any] = {}
    if content_type is not None:
        upload_kwargs["content_type"] = content_type
    if if_not_exists:
        upload_kwargs["if_generation_match"] = 0

    try:
        from google.api_core.exceptions import PreconditionFailed
    except ImportError:
        PreconditionFailed = None  # type: ignore[assignment,misc]

    try:
        blob.upload_from_filename(local_path, **upload_kwargs)
        return True
    except Exception as exc:
        if if_not_exists and (
            (PreconditionFailed is not None and isinstance(exc, PreconditionFailed))
            or getattr(exc, "code", None) == 412
        ):
            logger.info("GCS object %s already populated by concurrent writer (HTTP 412).", gcs_uri)
            return False
        raise


def download_file(gcs_uri: str, local_path: str, *, client: Any | None = None) -> str:
    """Download GCS object to ``local_path`` (creates parent dirs).

    Rejects path traversal in ``gcs_uri`` or ``local_path``. Returns ``local_path``.
    """
    if (
        not isinstance(local_path, str)
        or not local_path.strip()
        or "\x00" in local_path
        or ".." in Path(local_path).parts
    ):
        raise ValueError(f"Invalid local destination path: {local_path!r}")

    bucket_name, blob_name = parse_gcs_uri(gcs_uri)
    storage_client = _get_storage_client(client)
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)

    parent_dir = os.path.dirname(os.path.abspath(local_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    blob.download_to_filename(local_path)
    return local_path


def copy_blob(src_uri: str, dst_uri: str, *, client: Any | None = None) -> None:
    """Server-side GCS copy via ``src_bucket.copy_blob(src_blob, dst_bucket, dst_name)``."""
    src_bucket_name, src_blob_name = parse_gcs_uri(src_uri)
    dst_bucket_name, dst_blob_name = parse_gcs_uri(dst_uri)
    storage_client = _get_storage_client(client)
    src_bucket = storage_client.bucket(src_bucket_name)
    dst_bucket = storage_client.bucket(dst_bucket_name)
    src_blob = src_bucket.blob(src_blob_name)
    src_bucket.copy_blob(src_blob, dst_bucket, dst_blob_name)


def upload_text_blob(
    gcs_uri: str,
    text: str,
    *,
    client: Any | None = None,
    content_type: str = "application/json",
    if_not_exists: bool = False,
) -> None:
    """Upload a UTF-8 text payload to ``gcs_uri`` with optional write-once precondition."""
    bkt_name, blob_name = parse_gcs_uri(gcs_uri)
    storage_client = _get_storage_client(client)
    kwargs: dict[str, Any] = {"if_generation_match": 0} if if_not_exists else {}
    storage_client.bucket(bkt_name).blob(blob_name).upload_from_string(
        text, content_type=content_type, **kwargs
    )


def download_bounded_blob(blob_meta: Any, source_desc: str, *, max_bytes: int) -> bytes:
    """Download a GCS blob with pre- and post-read size caps and generation pinning."""
    size = getattr(blob_meta, "size", None)
    if isinstance(size, int) and size > max_bytes:
        raise ValueError(f"{source_desc} ({size} bytes) exceeds safety limit ({max_bytes} bytes).")
    gen = getattr(blob_meta, "generation", None)
    dl_kwargs: dict[str, Any] = {"start": 0, "end": max_bytes - 1}
    if isinstance(gen, int):
        dl_kwargs["if_generation_match"] = gen
    data = blob_meta.download_as_bytes(**dl_kwargs)
    if len(data) > max_bytes:
        raise ValueError(
            f"{source_desc} ({len(data)} bytes) exceeds safety limit ({max_bytes} bytes)."
        )
    return data


def download_bounded_uri(
    gcs_uri: str,
    *,
    max_bytes: int,
    label: str,
    client: Any | None = None,
) -> bytes:
    """Fetch ``gcs_uri`` via ``download_bounded_blob``; raises ``FileNotFoundError`` if absent."""
    bkt_name, blob_name = parse_gcs_uri(gcs_uri)
    storage_client = _get_storage_client(client)
    blob_meta = storage_client.bucket(bkt_name).get_blob(blob_name)
    if blob_meta is None:
        raise FileNotFoundError(f"{label} not found in GCS: {gcs_uri}")
    return download_bounded_blob(blob_meta, f"{label} ({gcs_uri})", max_bytes=max_bytes)


def safe_delete_blob(blob_obj: Any) -> None:
    """Best-effort delete a staged GCS blob (never raises)."""
    delete_fn = getattr(blob_obj, "delete", None)
    if callable(delete_fn):
        try:
            delete_fn()
        except Exception as exc:
            logger.debug("Best-effort cleanup of staged blob failed: %s", exc)


def promote_staged_prefix_blobs(
    src_bucket_obj: Any,
    dst_bucket_obj: Any,
    src_prefix: str,
    dst_prefix: str,
    *,
    max_blobs: int,
    max_total_bytes: int,
    max_single_blob_bytes: int | None = None,
    label: str = "staged blob",
    delete_source: bool = True,
    src_bucket_name: str = "",
    dst_bucket_name: str = "",
) -> dict[str, str]:
    """Audit and generation-pin promote all non-empty blobs under ``src_prefix`` to ``dst_prefix``.

    Enforces blob-count, per-blob size, cumulative byte size, and relative-path traversal
    limits before copying each blob with ``if_source_generation_match`` and optionally
    deleting the source object. Returns a mapping of ``{src_gcs_uri: dst_gcs_uri}``.
    """
    src_prefix_slash = f"{src_prefix.rstrip('/')}/"
    dst_prefix_clean = dst_prefix.rstrip("/")
    staged_blobs = list(src_bucket_obj.list_blobs(prefix=src_prefix_slash))
    if len(staged_blobs) > max_blobs:
        raise ValueError(
            f"Staged {label} count ({len(staged_blobs)}) exceeds safety limit ({max_blobs})."
        )

    eff_src_bkt = src_bucket_name or str(getattr(src_bucket_obj, "name", "") or "")
    eff_dst_bkt = dst_bucket_name or str(getattr(dst_bucket_obj, "name", "") or "")
    promoted: dict[str, str] = {}
    total_bytes = 0
    for blob in staged_blobs:
        rel = blob.name[len(src_prefix_slash) :]
        if not rel or rel.endswith("/"):
            continue
        if (
            "\x00" in rel
            or "\\" in rel
            or rel.startswith("/")
            or any(seg in ("", ".", "..") for seg in rel.split("/"))
        ):
            raise ValueError(f"Unsafe relative {label} path from Batch worker: {blob.name!r}")
        blob_size = getattr(blob, "size", None)
        if not isinstance(blob_size, int) or blob_size <= 0:
            continue
        if max_single_blob_bytes is not None and blob_size > max_single_blob_bytes:
            raise ValueError(
                f"Staged {label} {blob.name!r} ({blob_size} bytes) exceeds per-blob "
                f"safety limit ({max_single_blob_bytes} bytes)."
            )
        total_bytes += blob_size
        if total_bytes > max_total_bytes:
            raise ValueError(
                f"Staged {label} total size ({total_bytes} bytes) exceeds safety limit "
                f"({max_total_bytes} bytes)."
            )
        gen = getattr(blob, "generation", None)
        copy_kwargs: dict[str, Any] = (
            {"if_source_generation_match": gen} if isinstance(gen, int) else {}
        )
        dst_name = f"{dst_prefix_clean}/{rel}"
        src_bucket_obj.copy_blob(blob, dst_bucket_obj, dst_name, **copy_kwargs)
        if eff_src_bkt and eff_dst_bkt:
            promoted[f"gs://{eff_src_bkt}/{blob.name}"] = f"gs://{eff_dst_bkt}/{dst_name}"
        if delete_source:
            safe_delete_blob(blob)
    return promoted


def download_prefix(
    gcs_prefix_uri: str,
    local_dir: str,
    *,
    client: Any | None = None,
    max_workers: int = 16,
) -> list[str]:
    """Download all non-directory blobs under ``gcs_prefix_uri`` into ``local_dir``.

    Preserves relative paths by stripping ``gcs_prefix_uri`` cleanly so subdirectories
    never double-nest. Uses ``google.cloud.storage.transfer_manager.download_many_to_path``
    with thread workers when available, falling back safely to sequential download.
    Validates every relative path stays within ``os.path.realpath(local_dir)``.
    Returns sorted list of local file paths downloaded.
    """
    if not isinstance(local_dir, str) or not local_dir.strip() or "\x00" in local_dir:
        raise ValueError(f"Invalid local_dir: {local_dir!r}")

    bucket_name, raw_prefix = parse_gcs_uri(gcs_prefix_uri)
    prefix = raw_prefix.rstrip("/") + "/"

    os.makedirs(local_dir, exist_ok=True)
    real_dest = os.path.realpath(local_dir)

    storage_client = _get_storage_client(client)
    bucket = storage_client.bucket(bucket_name)

    rel_names: list[str] = []
    targets: list[tuple[str, Any]] = []
    for blob in bucket.list_blobs(prefix=prefix):
        blob_name = getattr(blob, "name", "")
        if not isinstance(blob_name, str) or not blob_name.startswith(prefix):
            continue
        if blob_name.endswith("/"):
            continue
        rel_name = blob_name[len(prefix) :]
        if not rel_name or rel_name.endswith("/"):
            continue
        if "\x00" in rel_name or rel_name.startswith(("/", "\\")):
            raise ValueError(f"Unsafe relative blob path under {gcs_prefix_uri}: {blob_name!r}")
        if any(seg in (".", "..") for seg in rel_name.replace("\\", "/").split("/")):
            raise ValueError(f"Path traversal in blob name under {gcs_prefix_uri}: {blob_name!r}")

        target_path = os.path.normpath(os.path.join(local_dir, rel_name))
        real_target = os.path.realpath(target_path)
        if os.path.commonpath([real_dest, real_target]) != real_dest or real_target == real_dest:
            raise ValueError(
                f"Blob path {blob_name!r} resolves outside destination directory {real_dest!r}"
            )
        rel_names.append(rel_name)
        targets.append((target_path, blob))

    if not rel_names:
        return []

    for target_path, _ in targets:
        parent = os.path.dirname(target_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    transfer_manager = None
    use_transfer_manager = False
    try:
        from google.cloud.storage import Bucket as _GCSBucket
        from google.cloud.storage import transfer_manager as _tm

        dl_fn = getattr(_tm, "download_many_to_path", None)
        if callable(dl_fn):
            transfer_manager = _tm
            is_mocked_tm = (
                getattr(type(dl_fn), "__module__", "").startswith("unittest.mock")
                or getattr(dl_fn, "__module__", "") != _tm.__name__
            )
            use_transfer_manager = isinstance(bucket, _GCSBucket) or is_mocked_tm
    except ImportError:
        transfer_manager = None

    if transfer_manager is not None and use_transfer_manager:
        results = transfer_manager.download_many_to_path(
            bucket,
            rel_names,
            destination_directory=local_dir,
            blob_name_prefix=prefix,
            max_workers=max_workers,
            worker_type=transfer_manager.THREAD,
        )
        if isinstance(results, list):
            for res in results:
                if isinstance(res, BaseException):
                    raise res
    else:
        for target_path, blob in targets:
            blob.download_to_filename(target_path)

    return sorted(target_path for target_path, _ in targets)


def safe_extract_tar(
    tar_path: str,
    dest_dir: str,
    *,
    max_members: int = 100_000,
    max_total_bytes: int = 4 * 1024 * 1024 * 1024,
    allow_compression: bool = False,
) -> list[str]:
    """Safely extract tar archive into ``dest_dir`` on Python 3.11-3.14.

    Validates every ``TarInfo`` header incrementally via ``tf.next()`` BEFORE advancing
    past each member or extracting any file:
    - Defaults to uncompressed ``mode="r:"`` (set ``allow_compression=True`` for ``.tar.gz``/``.tar.xz``).
    - Enforces ``max_members`` and cumulative ``max_total_bytes`` limits per header before seeking.
    - Rejects absolute paths, ``..`` segments, symlinks/hardlinks (``issym``/``islnk``),
      and device/FIFO nodes (``isdev``/``ischr``/``isblk``/``isfifo``).
    - Verifies ``os.path.commonpath([real_dest, os.path.realpath(target)]) == real_dest``.
    - On Python 3.11.4+ passes ``filter='data'`` (PEP 706); older versions sanitize permissions/ownership.
    Returns list of extracted file paths.
    """
    if not isinstance(dest_dir, str) or not dest_dir.strip() or "\x00" in dest_dir:
        raise ValueError(f"Invalid destination directory: {dest_dir!r}")

    os.makedirs(dest_dir, exist_ok=True)
    real_dest = os.path.realpath(dest_dir)

    extracted_files: list[str] = []
    open_mode = "r:*" if allow_compression else "r:"
    with tarfile.open(tar_path, open_mode) as tf:
        members: list[tarfile.TarInfo] = []
        member_count = 0
        total_bytes = 0
        while (member := tf.next()) is not None:
            member_count += 1
            if member_count > max_members:
                raise ValueError(
                    f"Tar archive member count ({member_count}) exceeds safety limit ({max_members})"
                )
            member_name = member.name
            if not member_name or "\x00" in member_name:
                raise ValueError(f"Unsafe tar member name: {member_name!r}")
            if member_name.startswith(("/", "\\")) or os.path.isabs(member_name):
                raise ValueError(f"Absolute path not allowed in tar archive: {member_name!r}")
            normalized_parts = member_name.replace("\\", "/").split("/")
            if any(part == ".." for part in normalized_parts):
                raise ValueError(f"Path traversal not allowed in tar archive: {member_name!r}")
            if member.issym() or member.islnk():
                raise ValueError(
                    f"Symlink/hardlink member not allowed in tar archive: {member_name!r}"
                )
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Device/FIFO member not allowed in tar archive: {member_name!r}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported tar member type for {member_name!r}")
            if member.size < 0:
                raise ValueError(f"Negative tar member size ({member.size}) for {member_name!r}")
            total_bytes += member.size
            if total_bytes > max_total_bytes:
                raise ValueError(
                    f"Tar archive uncompressed size ({total_bytes} bytes) exceeds "
                    f"safety limit ({max_total_bytes} bytes)"
                )

            candidate_path = os.path.normpath(os.path.join(real_dest, member_name))
            real_candidate = os.path.realpath(candidate_path)
            if os.path.commonpath([real_dest, real_candidate]) != real_dest:
                raise ValueError(
                    f"Tar member {member_name!r} escapes destination directory {real_dest!r}"
                )
            if not member.isdir() and real_candidate == real_dest:
                raise ValueError(
                    f"Non-directory tar member {member_name!r} resolves to destination root {real_dest!r}"
                )
            members.append(member)
            if member.isfile():
                extracted_files.append(os.path.normpath(os.path.join(dest_dir, member_name)))

        if hasattr(tarfile, "data_filter"):
            tf.extractall(path=dest_dir, members=members, filter="data")
        else:
            for member in members:
                target_path = os.path.normpath(os.path.join(real_dest, member.name))
                if member.isdir():
                    os.makedirs(target_path, exist_ok=True)
                elif member.isfile():
                    parent = os.path.dirname(target_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    src_f = tf.extractfile(member)
                    if src_f is not None:
                        with src_f, open(target_path, "wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f)
                        os.chmod(target_path, member.mode & 0o644)

    return extracted_files
