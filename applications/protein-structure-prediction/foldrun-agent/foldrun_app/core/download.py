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

"""Generic database downloader driven by databases.yaml.

Reads the YAML manifest, builds download scripts (generic or custom),
and submits Cloud Batch jobs via core.batch that stage data
onto ephemeral scratch disks and sync directly to GCS (gs://{databases_bucket}/).

Supports two data sources:
1. Internet download (default) — fetches from upstream URLs, stages on an
   ephemeral scratch disk, and syncs directly to GCS.
2. GCS restore (--source-bucket) — copies directly from an existing GCS backup
   (cross-project GCS-to-GCS rsync, ~15 min vs 2-4 hours from internet) or skips
   when source_bucket == gcs_bucket so Hyperdisk ML hydration can run immediately.
"""

import logging
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

import yaml
from google.cloud import storage

from batch_runner.batch_launcher import (
    TERMINAL_FAILURE_STATES,
    extract_job_state_name,
    format_batch_job_failure,
    get_transient_poll_errors,
    tail_batch_task_logs,
)
from batch_runner.gcs_cache import _validate_bucket_name
from foldrun_app.core import batch as batch_utils
from foldrun_app.core.hyperdisk import build_world_readable_chmod_snippet

logger = logging.getLogger(__name__)

DATABASES_YAML = Path(__file__).parent.parent.parent / "databases.yaml"
BUNDLED_DATABASES_YAML = Path(__file__).parent.parent / "databases.yaml"

_DB_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DEFAULT_STAGE_MOUNT = "/mnt/db-stage"
DEFAULT_SCRATCH_DISK_GB = 150


class _MMseqs2DatabaseSpec(TypedDict):
    fasta_file: str
    mmseqs_name: str
    index_splits: int


# Databases that support MMseqs2 GPU indexing (FASTA format only).
MMSEQS2_INDEXABLE_DATABASES: dict[str, _MMseqs2DatabaseSpec] = {
    "uniref90": {
        "fasta_file": "uniref90.fasta",
        "mmseqs_name": "uniref90_mmseqs",
        "index_splits": 1,
    },
    "mgnify": {
        "fasta_file": "mgy_clusters_2022_05.fa",
        "mmseqs_name": "mgnify_mmseqs",
        "index_splits": 1,
    },
    "small_bfd": {
        "fasta_file": "bfd-first_non_consensus_sequences.fasta",
        "mmseqs_name": "small_bfd_mmseqs",
        "index_splits": 1,
    },
}

MMSEQS2_MACHINE_TYPE = "c4-highmem-32-lssd"
MMSEQS2_LOCAL_SSD_COUNT = 2


def _get_models(db_config: dict[str, Any]) -> list[str]:
    """Get the list of models for a database entry.

    Supports both 'models: [af2, of3]' (list) and legacy 'model: af2' (string).
    """
    models = db_config.get("models")
    if models:
        return models if isinstance(models, list) else [models]
    model = db_config.get("model")
    if model:
        return [model] if isinstance(model, str) else model
    return []


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    """Load and return the databases.yaml manifest.

    Checks parent repo/container root first (DATABASES_YAML) and falls back to
    bundled package location (BUNDLED_DATABASES_YAML). Returns empty dict if
    neither exists (e.g., in Agent Runtime where download tools aren't used).
    """
    if path is None:
        path = DATABASES_YAML if DATABASES_YAML.exists() else BUNDLED_DATABASES_YAML
    if not path.exists():
        logger.warning(f"databases.yaml not found at {path}, download tools will be unavailable")
        return {"databases": {}, "modes": {}}
    with open(path) as f:
        return yaml.safe_load(f)


def get_databases_for_models(
    manifest: dict[str, Any],
    models: list[str],
    mode: str | None = None,
) -> list[str]:
    """Return database names to download for the given models and mode.

    If mode is specified, uses the modes section of the manifest.
    Otherwise returns all databases tagged with the given models.
    """
    modes_config = manifest.get("modes", {})
    databases_config = manifest.get("databases", {})
    result = []

    for model in models:
        if mode and model in modes_config and mode in modes_config[model]:
            result.extend(modes_config[model][mode])
        elif mode and model in modes_config:
            # Mode doesn't exist for this model — fall back to all databases
            available = list(modes_config[model].keys())
            logger.warning(
                f"Mode '{mode}' not available for model '{model}' "
                f"(available: {', '.join(available)}). Downloading all databases."
            )
            result.extend(name for name, db in databases_config.items() if model in _get_models(db))
        else:
            # No mode specified — include all databases for this model
            result.extend(name for name, db in databases_config.items() if model in _get_models(db))

    # Deduplicate while preserving order (shared DBs may appear for multiple models)
    seen = set()
    deduped = []
    for name in result:
        if name not in seen:
            seen.add(name)
            deduped.append(name)
    return deduped


def _validate_gcs_bucket(bucket: str | None, label: str = "gcs_bucket") -> str:
    """Validate a GCS bucket name against RFC/GCS naming rules."""
    cleaned = bucket.strip() if isinstance(bucket, str) else ""
    if not cleaned:
        raise ValueError(f"{label} is required and must be a non-empty GCS bucket name.")
    try:
        return _validate_bucket_name(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {label} {bucket!r}. Must be 3-63 characters using lowercase letters, "
            "digits, dots, hyphens, or underscores without '..'."
        ) from exc


def _validate_batch_submission_inputs(
    vpc_network: str,
    gcs_bucket: str,
    source_bucket: str | None = None,
) -> tuple[str, str, str | None]:
    """Validate and normalize ``(vpc_network, gcs_bucket, source_bucket)`` for Batch jobs."""
    if not isinstance(vpc_network, str) or not vpc_network.strip():
        raise ValueError("vpc_network is required and must be a non-empty VPC network path.")
    clean_vpc = vpc_network.strip()
    clean_gcs = _validate_gcs_bucket(gcs_bucket, label="gcs_bucket")
    clean_src = (
        _validate_gcs_bucket(source_bucket, label="source_bucket") if source_bucket else None
    )
    return clean_vpc, clean_gcs, clean_src


def _validate_db_path(db_path: Any, db_name: str = "") -> str:
    """Validate a relative database path from databases.yaml against traversal/injection."""
    if (
        not isinstance(db_path, str)
        or not db_path
        or db_path.startswith("/")
        or any(seg in (".", "..") for seg in db_path.split("/"))
        or not _DB_PATH_RE.fullmatch(db_path)
    ):
        dest_preview = f"{DEFAULT_STAGE_MOUNT}/{db_path}"
        ctx = f" for '{db_name}'" if db_name else ""
        raise ValueError(
            f"Invalid dest_path '{dest_preview}'{ctx}. Must be a relative db_path containing only "
            "alphanumeric characters, underscores, hyphens, dots, and slashes without traversal."
        )
    return db_path


def requires_hyperdisk_hydration(
    db_names: list[str],
    manifest: dict[str, Any] | None = None,
) -> bool:
    """Return True if any known database in ``db_names`` should be hydrated to Hyperdisk ML.

    Databases with ``hydrate_to_hyperdisk: false`` (GCS-only GPU model weights and CCD
    caches) do not require rebuilding or hydrating Zonal Hyperdisk ML.
    """
    if manifest is None:
        manifest = load_manifest()
    databases_config = manifest.get("databases", {})
    for db_name in db_names:
        db_cfg = databases_config.get(db_name)
        if db_cfg is not None and bool(db_cfg.get("hydrate_to_hyperdisk", True)):
            return True
    return False


def check_gcs_exists(gcs_bucket: str, db_path: str, expected_file: str | None = None) -> bool:
    """Check if a database already exists in GCS.

    Returns True if the GCS prefix (or specific expected_file under db_path)
    has at least one object (indicating a previous successful download + sync).
    """
    try:
        client = storage.Client()
        bucket = client.bucket(gcs_bucket)
        prefix = db_path.rstrip("/") + "/"
        if expected_file:
            prefix = prefix + expected_file.lstrip("/")
        blobs = list(bucket.list_blobs(prefix=prefix, max_results=1))
        return len(blobs) > 0
    except Exception as e:
        logger.warning(f"Could not check GCS for {db_path}: {e}")
        return False


def check_existing(
    db_names: list[str],
    gcs_bucket: str,
    manifest: dict[str, Any] | None = None,
) -> dict[str, bool]:
    """Check which databases already exist in GCS.

    Returns dict of {db_name: exists_bool}.
    """
    if manifest is None:
        manifest = load_manifest()

    databases_config = manifest.get("databases", {})
    result = {}
    for db_name in db_names:
        if db_name not in databases_config:
            result[db_name] = False
            continue
        db_cfg = databases_config[db_name]
        db_path = db_cfg["db_path"]
        expected_file = db_cfg.get("expected_file")
        result[db_name] = (
            check_gcs_exists(gcs_bucket, db_path, expected_file)
            if expected_file
            else check_gcs_exists(gcs_bucket, db_path)
        )
    return result


def build_script(db_name: str, db_config: dict[str, Any], dest_path: str) -> str:
    """Build the bash script for a database download.

    If the entry has a 'script' field, use it directly (with {dest} substitution).
    Otherwise, generate a generic download + extract script from source/extract.
    """
    if "script" in db_config:
        return db_config["script"].replace("{dest}", dest_path)

    source = db_config.get("source")
    if not isinstance(source, str) or not source:
        raise ValueError(f"Database '{db_name}' has neither 'script' nor 'source'")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in source):
        raise ValueError(f"Invalid source URL for '{db_name}': control characters are not allowed.")

    extract = db_config.get("extract", "none")

    lines = [
        f"aria2c --continue=true --max-connection-per-server=16 --split=16 {shlex.quote(source)} --dir={dest_path}"
    ]

    source_path = source.split("?", 1)[0].split("#", 1)[0]
    source_lower = source_path.lower()
    is_gzipped_tar = source_lower.endswith((".tar.gz", ".tgz"))
    archive_name = source_path.rsplit("/", 1)[-1]
    has_safe_archive_name = bool(
        archive_name
        and archive_name not in (".", "..")
        and re.fullmatch(r"^[A-Za-z0-9._-]+$", archive_name)
    )
    if has_safe_archive_name and source_lower.endswith((".tar", ".tar.gz", ".tgz")):
        tar_target = f"{dest_path}/{archive_name}"
    elif source_lower.endswith(".tgz"):
        tar_target = f"{dest_path}/*.tgz"
    else:
        tar_target = f"{dest_path}/*.tar*"

    if extract == "gunzip":
        gz_target = (
            f"{dest_path}/{archive_name}"
            if (has_safe_archive_name and source_lower.endswith(".gz"))
            else f"{dest_path}/*.gz"
        )
        lines.append(
            f"(command -v unpigz >/dev/null 2>&1 && unpigz -f {gz_target} || gunzip -f {gz_target})"
        )
    elif extract == "tar":
        if is_gzipped_tar:
            lines.append(
                f"(command -v pigz >/dev/null 2>&1 && tar --use-compress-program=pigz -xf {tar_target} --no-same-owner --no-same-permissions -C {dest_path} || tar xf {tar_target} --no-same-owner --no-same-permissions -C {dest_path})"
            )
        else:
            lines.append(
                f"tar xf {tar_target} --no-same-owner --no-same-permissions -C {dest_path}"
            )
        lines.append(f"rm -f {tar_target} {dest_path}/*.tar.gz {dest_path}/*.tgz {dest_path}/*.tar")
    elif extract == "tar_strip":
        if is_gzipped_tar:
            lines.append(
                f"(command -v pigz >/dev/null 2>&1 && tar --use-compress-program=pigz -xf {tar_target} --no-same-owner --no-same-permissions --strip-components=1 -C {dest_path} || tar xf {tar_target} --no-same-owner --no-same-permissions --strip-components=1 -C {dest_path})"
            )
        else:
            lines.append(
                f"tar xf {tar_target} --no-same-owner --no-same-permissions --strip-components=1 -C {dest_path}"
            )
        lines.append(f"rm -f {tar_target} {dest_path}/*.tar.gz {dest_path}/*.tgz {dest_path}/*.tar")
    elif extract != "none":
        raise ValueError(f"Unknown extract method '{extract}' for '{db_name}'")

    return "\n".join(lines)


def _clean_label(value: str) -> str:
    """Clean a string for use as a GCP label value."""
    cleaned = re.sub(r"[^a-z0-9_-]", "-", value.lower())
    return cleaned[:63]


def submit_download(
    db_name: str,
    db_config: dict[str, Any],
    project_id: str,
    region: str,
    zone: str,
    vpc_network: str,
    gcs_bucket: str,
    source_bucket: str | None = None,
    subnet_name: str | None = None,
) -> dict[str, Any]:
    """Submit a Cloud Batch job to stage a single database directly to GCS.

    Data source priority:
    1. ``source_bucket == gcs_bucket`` — skips job (data already in target GCS
       bucket, ready for Hyperdisk ML hydration).
    2. ``source_bucket != gcs_bucket`` — runs direct GCS-to-GCS rsync with zero
       ephemeral staging disk (``scratch_disk_size_gb=0``).
    3. Internet download (default) — downloads/extracts onto an ephemeral
       auto-deleted staging disk at ``/mnt/db-stage/{db_path}``, normalizes
       permissions, and syncs directly to ``gs://{gcs_bucket}/{db_path}/``.

    Returns dict with status, job_id, gcs_destination, console_url, etc.
    """
    clean_vpc_network, clean_gcs_bucket, clean_source_bucket = _validate_batch_submission_inputs(
        vpc_network, gcs_bucket, source_bucket
    )

    models = _get_models(db_config)
    model = models[0] if models else "unknown"
    display_name = db_config.get("display_name", db_name)
    db_path = _validate_db_path(db_config.get("db_path"), db_name=db_name)
    target_gcs_path = f"gs://{clean_gcs_bucket}/{db_path}/"

    if clean_source_bucket and clean_source_bucket == clean_gcs_bucket:
        return {
            "status": "skipped",
            "database_name": db_name,
            "display_name": display_name,
            "message": (
                f"Already in target GCS bucket ({target_gcs_path}); "
                "ready for Hyperdisk ML hydration."
            ),
        }

    if clean_source_bucket:
        source_gcs_path = f"gs://{clean_source_bucket}/{db_path}/"
        resolved_machine = "n4-standard-2"
        resolved_local_ssd_count = 0
        scratch_disk_size_gb = 0
        full_script = (
            "set -euo pipefail\n"
            f"echo {shlex.quote(f'=== {display_name} -> GCS: {target_gcs_path} (source: gcs:{clean_source_bucket}) ===')}\n"
            f"gcloud storage rsync --recursive {shlex.quote(source_gcs_path)} {shlex.quote(target_gcs_path)} 2>&1\n"
            "echo '=== Done ==='\n"
        )
    else:
        dest_path = f"{DEFAULT_STAGE_MOUNT}/{db_path}"
        resolved_machine = db_config.get("machine_type", "n4-standard-2")
        resolved_local_ssd_count = int(db_config.get("local_ssd_count", 0))
        scratch_disk_size_gb = int(db_config.get("scratch_disk_gb", DEFAULT_SCRATCH_DISK_GB))
        download_script = build_script(db_name, db_config, dest_path)

        safe_dest_path = shlex.quote(dest_path)
        safe_dest_path_slash = shlex.quote(f"{dest_path}/")
        safe_scratch_dir = shlex.quote(f"{dest_path}/scratch")
        safe_gcs_path = shlex.quote(target_gcs_path)
        full_script = (
            "set -e\n"
            "apt-get update -qq && apt-get install -y -qq aria2 pigz python3-crcmod 2>/dev/null || true\n"
            f"echo {shlex.quote(f'=== {display_name} -> GCS: {target_gcs_path} (stage: {dest_path}, source: internet) ===')}\n"
            f"mkdir -p {safe_dest_path}\n"
            f"{download_script}\n"
            f"rm -rf {safe_scratch_dir}\n"
            f"{build_world_readable_chmod_snippet(safe_dest_path)}\n"
            "echo '=== Download complete ==='\n"
            f"ls -lh {safe_dest_path_slash} | head -20\n"
            f"echo {shlex.quote(f'=== Syncing to GCS: {target_gcs_path} ===')}\n"
            'if [ -n "${GCS_SYNC_SOURCE:-}" ]; then\n'
            '  SYNC_SOURCE="$GCS_SYNC_SOURCE"\n'
            "else\n"
            f"  SYNC_SOURCE={safe_dest_path_slash}\n"
            "fi\n"
            f'gcloud storage rsync --recursive "$SYNC_SOURCE" {safe_gcs_path} 2>&1\n'
            "echo '=== Done ==='\n"
        )

    # Job ID: <model>-dl-<db_name>-<timestamp> (Cloud Batch requires ^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    clean_model = _clean_label(model).replace("_", "-")
    clean_name = _clean_label(db_name).replace("_", "-")
    job_id = f"{clean_model}-dl-{clean_name}-{timestamp}"[:62].rstrip("-")

    labels = {
        "task": "database-download",
        "model": _clean_label(model),
        "database": _clean_label(db_name),
        "submitted-by": "foldrun",
    }

    try:
        result = batch_utils.submit_batch_job(
            project_id=project_id,
            region=region,
            zone=zone,
            job_id=job_id,
            script=full_script,
            machine_type=resolved_machine,
            vpc_network=clean_vpc_network,
            labels=labels,
            subnet_name=subnet_name,
            local_ssd_count=resolved_local_ssd_count,
            scratch_disk_size_gb=scratch_disk_size_gb,
        )
        return {
            "status": "submitted",
            "database_name": db_name,
            "display_name": display_name,
            "model": model,
            "gcs_destination": target_gcs_path,
            "machine_type": resolved_machine,
            **result,
        }
    except Exception as e:
        logger.error(f"Failed to submit batch job for {db_name}: {e}", exc_info=True)
        return {
            "status": "error",
            "database_name": db_name,
            "message": str(e),
        }


def submit_downloads(
    db_names: list[str],
    project_id: str,
    region: str,
    zone: str,
    vpc_network: str,
    gcs_bucket: str,
    source_bucket: str | None = None,
    manifest: dict[str, Any] | None = None,
    force: bool = False,
    subnet_name: str | None = None,
) -> dict[str, Any]:
    """Submit Cloud Batch jobs for multiple databases into GCS.

    Args:
        vpc_network: VPC network path for Cloud Batch worker VMs.
        gcs_bucket: Target GCS bucket storing canonical reference databases.
        source_bucket: Optional GCS bucket to copy from (any project). If set and
            different from ``gcs_bucket`` and the database exists there, copies via
            direct GCS-to-GCS rsync. If equal to ``gcs_bucket``, skips download so
            Hyperdisk ML hydration can proceed directly.
        manifest: Optional pre-loaded ``databases.yaml`` dict.
        force: Re-download / re-copy even if data already exists in ``gcs_bucket``.
        subnet_name: Optional VPC subnet name or full resource path.

    Returns summary with submitted/skipped/failed counts and per-job results.
    """
    clean_vpc_network, clean_gcs_bucket, clean_source_bucket = _validate_batch_submission_inputs(
        vpc_network, gcs_bucket, source_bucket
    )

    if manifest is None:
        manifest = load_manifest()

    databases_config = manifest.get("databases", {})

    # Check what already exists in this project's GCS bucket (skip if present)
    existing = {}
    if not force:
        existing = check_existing(db_names, clean_gcs_bucket, manifest)

    # Check what's available in the source bucket for restore
    source_available = {}
    if clean_source_bucket:
        source_available = (
            existing
            if (clean_source_bucket == clean_gcs_bucket and existing)
            else check_existing(db_names, clean_source_bucket, manifest)
        )

    results = []

    for db_name in db_names:
        if db_name not in databases_config:
            results.append(
                {
                    "status": "error",
                    "database_name": db_name,
                    "message": f"Unknown database '{db_name}'",
                }
            )
            continue

        if (
            not force
            and existing.get(db_name)
            and (not clean_source_bucket or clean_source_bucket != clean_gcs_bucket)
        ):
            db_path = databases_config[db_name]["db_path"]
            results.append(
                {
                    "status": "skipped",
                    "database_name": db_name,
                    "display_name": databases_config[db_name].get("display_name", db_name),
                    "message": (
                        f"Already exists in GCS (gs://{clean_gcs_bucket}/{db_path}/). "
                        "Use --force to re-download."
                    ),
                }
            )
            continue

        # Use source_bucket if the database is available there
        db_source_bucket = clean_source_bucket if source_available.get(db_name) else None

        result = submit_download(
            db_name=db_name,
            db_config=databases_config[db_name],
            project_id=project_id,
            region=region,
            zone=zone,
            vpc_network=clean_vpc_network,
            gcs_bucket=clean_gcs_bucket,
            source_bucket=db_source_bucket,
            subnet_name=subnet_name,
        )
        results.append(result)

    submitted = [r for r in results if r["status"] == "submitted"]
    skipped = [r for r in results if r["status"] == "skipped"]
    errors = [r for r in results if r["status"] == "error"]

    return {
        "status": "submitted" if submitted else ("skipped" if skipped else "error"),
        "total": len(db_names),
        "submitted_count": len(submitted),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "jobs": results,
    }


def submit_mmseqs2_conversions(
    project_id: str,
    region: str,
    zone: str,
    vpc_network: str,
    gcs_bucket: str,
    databases: list[str] | None = None,
    machine_type: str | None = None,
    manifest: dict[str, Any] | None = None,
    subnet_name: str | None = None,
) -> dict[str, Any]:
    """Submit Cloud Batch jobs to build MMseqs2 GPU indexes on local NVMe RAID-0.

    Downloads the source FASTA directly from ``gs://{gcs_bucket}/{db_path}/`` onto
    ``/mnt/localssd/``, builds the padded MMseqs2 GPU index using a SHA-256-verified
    pinned MMseqs2 release, normalizes permissions, and uploads only the generated
    ``*_mmseqs*`` index files back to ``gs://{gcs_bucket}/{db_path}/`` (preserving the
    source FASTA in GCS).
    """
    clean_vpc_network, clean_gcs_bucket, _ = _validate_batch_submission_inputs(
        vpc_network, gcs_bucket
    )

    target_dbs = databases or list(MMSEQS2_INDEXABLE_DATABASES.keys())
    invalid = [db for db in target_dbs if db not in MMSEQS2_INDEXABLE_DATABASES]
    if invalid:
        return {
            "status": "error",
            "message": (
                f"Invalid database(s): {', '.join(invalid)}. "
                f"Supported: {', '.join(MMSEQS2_INDEXABLE_DATABASES.keys())}"
            ),
        }

    if manifest is None:
        manifest = load_manifest()
    databases_config = manifest.get("databases", {})

    results = []
    for db_name in target_dbs:
        db_info = MMSEQS2_INDEXABLE_DATABASES[db_name]
        subdir = _validate_db_path(
            databases_config.get(db_name, {}).get("db_path", db_name),
            db_name=db_name,
        )
        fasta_file = db_info["fasta_file"]
        mmseqs_name = db_info["mmseqs_name"]
        if (
            not isinstance(fasta_file, str)
            or not isinstance(mmseqs_name, str)
            or not _SAFE_FILENAME_RE.fullmatch(fasta_file)
            or not _SAFE_FILENAME_RE.fullmatch(mmseqs_name)
        ):
            raise ValueError(f"Unsafe MMseqs2 filename configuration for '{db_name}'")

        resolved_machine = machine_type or MMSEQS2_MACHINE_TYPE
        index_splits = int(db_info.get("index_splits", 1))
        gcs_dir_uri = f"gs://{clean_gcs_bucket}/{subdir}/"
        gcs_fasta_uri = f"gs://{clean_gcs_bucket}/{subdir}/{fasta_file}"
        local_fasta = f"/mnt/localssd/{fasta_file}"
        local_mmseqs = f"/mnt/localssd/{mmseqs_name}"
        local_mmseqs_tmp = f"{local_mmseqs}_tmp"
        local_mmseqs_tmp_h = f"{local_mmseqs}_tmp_h"

        safe_gcs_dir_uri = shlex.quote(gcs_dir_uri)
        safe_gcs_fasta_uri = shlex.quote(gcs_fasta_uri)
        safe_local_fasta = shlex.quote(local_fasta)
        safe_local_mmseqs = shlex.quote(local_mmseqs)
        safe_local_mmseqs_tmp = shlex.quote(local_mmseqs_tmp)
        safe_local_mmseqs_tmp_h = shlex.quote(local_mmseqs_tmp_h)

        script = "\n".join(
            [
                "set -euo pipefail",
                "echo '=== Setting up local SSD RAID-0 / scratch storage ==='",
                "apt-get update -qq",
                "apt-get install -y -qq mdadm python3-crcmod 2>/dev/null || true",
                "SSD_DEVS=(/dev/disk/by-id/google-local-nvme-ssd-*)",
                'if [ -b "${SSD_DEVS[0]:-}" ]; then',
                "  mkdir -p /mnt/localssd",
                '  for d in "${SSD_DEVS[@]}"; do umount -f "$d" 2>/dev/null || true; done',
                '  if [ "${#SSD_DEVS[@]}" -ge 2 ]; then',
                '    mdadm --create /dev/md0 --level=0 --raid-devices="${#SSD_DEVS[@]}" "${SSD_DEVS[@]}" --force --run',
                "    mkfs.ext4 -F /dev/md0 && mount /dev/md0 /mnt/localssd",
                "  else",
                '    mkfs.ext4 -F "${SSD_DEVS[0]}" && mount "${SSD_DEVS[0]}" /mnt/localssd',
                "  fi",
                "elif mountpoint -q /mnt/scratch 2>/dev/null; then",
                "  rm -rf /mnt/localssd && ln -sfnT /mnt/scratch /mnt/localssd",
                "elif [ -b /dev/nvme0n1 ] && [ -b /dev/nvme0n2 ]; then",
                "  mkdir -p /mnt/localssd",
                "  mdadm --create /dev/md0 --level=0 --raid-devices=2 /dev/nvme0n1 /dev/nvme0n2 --force --run",
                "  mkfs.ext4 -F /dev/md0 && mount /dev/md0 /mnt/localssd",
                "else",
                '  echo "ERROR: No local NVMe SSD found for MMseqs2 conversion" >&2',
                "  exit 1",
                "fi",
                'export TMPDIR=/mnt/localssd/tmp && mkdir -p "$TMPDIR"',
                "echo '=== Installing MMseqs2 ==='",
                "wget -q -O /mnt/localssd/mmseqs-linux-avx2.tar.gz https://github.com/soedinglab/MMseqs2/releases/download/18-8cc5c/mmseqs-linux-avx2.tar.gz",
                "echo 'bd9b0234da5949ad528d5b5f9ea4cda9c1e23dce14b46c0791d4d919a76e61ce  /mnt/localssd/mmseqs-linux-avx2.tar.gz' | sha256sum -c -",
                "tar xzf /mnt/localssd/mmseqs-linux-avx2.tar.gz -C /mnt/localssd",
                "rm -f /mnt/localssd/mmseqs-linux-avx2.tar.gz",
                "MMSEQS=/mnt/localssd/mmseqs/bin/mmseqs",
                f"echo {shlex.quote(f'=== Downloading {db_name} FASTA from {gcs_fasta_uri} ===')}",
                f"gcloud storage cp {safe_gcs_fasta_uri} {safe_local_fasta} 2>&1",
                f"if [ ! -s {safe_local_fasta} ]; then",
                f"  echo {shlex.quote(f'ERROR: FASTA not found or empty at {gcs_fasta_uri}')} >&2",
                "  exit 1",
                "fi",
                f"echo {shlex.quote(f'=== Converting {db_name} on local SSD ===')}",
                f"$MMSEQS createdb {safe_local_fasta} {safe_local_mmseqs_tmp}",
                f"echo {shlex.quote(f'{db_name}: makepaddedseqdb')}",
                f"$MMSEQS makepaddedseqdb {safe_local_mmseqs_tmp} {safe_local_mmseqs}",
                f"rm -f {safe_local_mmseqs_tmp} {safe_local_mmseqs_tmp}.* {safe_local_mmseqs_tmp_h} {safe_local_mmseqs_tmp_h}.*",
                f"echo {shlex.quote(f'{db_name}: createindex (--split {index_splits}, fully on local SSD)')}",
                f"$MMSEQS createindex {safe_local_mmseqs} /mnt/localssd/tmp --split {index_splits} --index-subset 2 --remove-tmp-files 1",
                f"rm -f {safe_local_fasta}",
                f"chmod a+rX {safe_local_mmseqs}*",
                f"echo {shlex.quote(f'=== Uploading {db_name} MMseqs2 index files to {gcs_dir_uri} ===')}",
                f"gcloud storage cp {safe_local_mmseqs}* {safe_gcs_dir_uri} 2>&1",
                f"echo {shlex.quote(f'=== {db_name} conversion complete ===')}",
            ]
        )

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        clean_name = _clean_label(db_name).replace("_", "-")
        job_id = f"af2-mmseqs2-{clean_name}-{timestamp}"[:62].rstrip("-")

        try:
            result = batch_utils.submit_batch_job(
                project_id=project_id,
                region=region,
                zone=zone,
                job_id=job_id,
                script=script,
                machine_type=resolved_machine,
                vpc_network=clean_vpc_network,
                labels={
                    "task": "mmseqs2-conversion",
                    "database": _clean_label(db_name),
                    "submitted-by": "foldrun",
                },
                subnet_name=subnet_name,
                local_ssd_count=MMSEQS2_LOCAL_SSD_COUNT,
            )
            result["status"] = "submitted"
            result["database_name"] = db_name
            result["gcs_destination"] = gcs_dir_uri
            results.append(result)
        except Exception as e:
            logger.error(f"Failed to submit MMseqs2 conversion for {db_name}: {e}", exc_info=True)
            results.append(
                {
                    "status": "error",
                    "database_name": db_name,
                    "message": f"Failed to submit: {e!s}",
                }
            )

    submitted = [r for r in results if r.get("status") == "submitted"]
    failed = [r for r in results if r.get("status") == "error"]

    return {
        "status": "submitted" if submitted else "error",
        "jobs": results,
        "summary": (
            f"Submitted {len(submitted)} parallel conversion job(s)"
            + (f", {len(failed)} failed to submit" if failed else "")
        ),
    }


def wait_for_batch_jobs(
    job_names: list[str],
    *,
    project_id: str,
    timeout_seconds: float = 28800.0,
    poll_interval: float = 15.0,
    max_consecutive_poll_errors: int = 8,
    client: Any | None = None,
) -> dict[str, Any]:
    """Poll multiple Cloud Batch jobs round-robin until all reach a terminal state.

    Tolerates transient Google API/network errors up to ``max_consecutive_poll_errors``
    consecutive failures per job (parity with ``poll_batch_job()``). Raises
    ``RuntimeError`` summarizing all failed jobs and tailed task logs if any job
    terminates unsuccessfully, or ``TimeoutError`` if ``timeout_seconds`` is exceeded.

    Returns ``{"succeeded": [...], "failed": []}`` when all jobs succeed.
    """
    if not job_names:
        return {"succeeded": [], "failed": []}

    from google.cloud import batch_v1alpha as batch_v1

    batch_client = client if client is not None else batch_v1.BatchServiceClient()
    transient_poll_errors = get_transient_poll_errors()

    pending: list[str] = list(dict.fromkeys(job_names))
    succeeded: list[str] = []
    failed: list[str] = []
    failure_reports: list[str] = []
    last_states: dict[str, str] = {}
    consecutive_errors: dict[str, int] = dict.fromkeys(pending, 0)
    start_time = time.monotonic()

    while pending:
        still_pending: list[str] = []
        for job_name in pending:
            try:
                job = batch_client.get_job(request=batch_v1.GetJobRequest(name=job_name))
                consecutive_errors[job_name] = 0
            except transient_poll_errors as poll_exc:
                consecutive_errors[job_name] = consecutive_errors.get(job_name, 0) + 1
                logger.warning(
                    "Transient error polling Cloud Batch job %s (%d/%d): %s",
                    job_name,
                    consecutive_errors[job_name],
                    max_consecutive_poll_errors,
                    poll_exc,
                )
                if consecutive_errors[job_name] >= max_consecutive_poll_errors:
                    raise
                still_pending.append(job_name)
                continue

            state_name = extract_job_state_name(job)
            prev_state = last_states.get(job_name)
            if state_name != prev_state:
                logger.info(
                    "Cloud Batch job %s state: %s -> %s (elapsed=%.0fs)",
                    job_name,
                    prev_state or "SUBMITTED",
                    state_name,
                    time.monotonic() - start_time,
                )
                last_states[job_name] = state_name

            if state_name == "SUCCEEDED":
                succeeded.append(job_name)
            elif state_name in TERMINAL_FAILURE_STATES:
                failed.append(job_name)
                failure_reports.append(
                    format_batch_job_failure(
                        job,
                        job_name=job_name,
                        state_name=state_name,
                        project_id=project_id,
                        max_log_lines=30,
                        header_prefix="Job",
                        include_logs_url_fallback=False,
                        tail_fn=tail_batch_task_logs,
                    )
                )
            else:
                still_pending.append(job_name)

        pending = still_pending
        if not pending:
            break

        elapsed = time.monotonic() - start_time
        if elapsed >= timeout_seconds:
            pending_summary = ", ".join(
                f"{jn} ({last_states.get(jn, 'UNKNOWN')})" for jn in pending
            )
            raise TimeoutError(
                f"Timed out after {timeout_seconds:.0f}s waiting for {len(pending)} Cloud Batch "
                f"job(s): {pending_summary}"
            )

        sleep_s = min(max(0.0, float(poll_interval)), max(0.0, timeout_seconds - elapsed))
        if sleep_s > 0:
            time.sleep(sleep_s)

    if failed:
        summary = (
            f"{len(failed)} of {len(succeeded) + len(failed)} Cloud Batch job(s) failed:\n\n"
            + "\n\n".join(failure_reports)
        )
        logger.error("%s", summary)
        raise RuntimeError(summary)

    return {"succeeded": succeeded, "failed": []}
