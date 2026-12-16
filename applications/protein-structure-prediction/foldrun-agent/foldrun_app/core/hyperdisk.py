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

"""Zonal Hyperdisk ML lifecycle, active-disk discovery, blue/green hydration, and pruning.

Manages versioned Zonal Hyperdisk ML reference database disks (``psp-ref-db-<ts>``)
outside Terraform because Compute Engine's ``READ_WRITE_SINGLE`` -> ``READ_ONLY_MANY``
transition is irreversible. Active volumes are discovered dynamically by GCE labels
(``psp-role=ref-db``, ``psp-state=active``) with optional explicit pinning via
``HYPERDISK_ML_DISK_NAME``.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shlex
import time
from datetime import UTC, datetime
from typing import Any

from batch_runner.batch_launcher import (
    DEFAULT_HYPERDISK_DEVICE_NAME,
    DEFAULT_HYPERDISK_MOUNT_PATH,
    validate_device_name,
    validate_mount_path,
)
from batch_runner.gcs_cache import _validate_bucket_name
from foldrun_app.core.hardware import is_hyperdisk_ml_supported_machine

logger = logging.getLogger(__name__)

HYPERDISK_DISK_TYPE: str = "hyperdisk-ml"
HYPERDISK_DEVICE_NAME: str = DEFAULT_HYPERDISK_DEVICE_NAME
HYPERDISK_HYDRATE_DEVICE_NAME: str = "ref-db-hydrate"
HYPERDISK_MOUNT_POINT: str = DEFAULT_HYPERDISK_MOUNT_PATH
HYPERDISK_ROLE_LABEL_KEY: str = "psp-role"
HYPERDISK_ROLE_LABEL_VAL: str = "ref-db"
HYPERDISK_STATE_LABEL_KEY: str = "psp-state"

DEFAULT_HYPERDISK_SIZE_GB: int = 2000
DEFAULT_HYPERDISK_THROUGHPUT_MBPS: int = 1200
DEFAULT_HYDRATE_MACHINE_TYPE: str = "c4-standard-16"

MIN_HYPERDISK_SIZE_GB: int = 4
MAX_HYPERDISK_SIZE_GB: int = 65536
MIN_HYPERDISK_THROUGHPUT_MBPS: int = 400
MAX_HYPERDISK_THROUGHPUT_MBPS: int = 2097152

_DISK_NAME_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")

__all__ = [
    "DEFAULT_HYDRATE_MACHINE_TYPE",
    "DEFAULT_HYPERDISK_SIZE_GB",
    "DEFAULT_HYPERDISK_THROUGHPUT_MBPS",
    "HYPERDISK_DEVICE_NAME",
    "HYPERDISK_DISK_TYPE",
    "HYPERDISK_HYDRATE_DEVICE_NAME",
    "HYPERDISK_MOUNT_POINT",
    "HYPERDISK_ROLE_LABEL_KEY",
    "HYPERDISK_ROLE_LABEL_VAL",
    "HYPERDISK_STATE_LABEL_KEY",
    "MAX_HYPERDISK_SIZE_GB",
    "MAX_HYPERDISK_THROUGHPUT_MBPS",
    "MIN_HYPERDISK_SIZE_GB",
    "MIN_HYPERDISK_THROUGHPUT_MBPS",
    "build_hydration_script",
    "build_world_readable_chmod_snippet",
    "compute_auto_hyperdisk_size_gb",
    "hydrate_hyperdisk",
    "list_hyperdisk_ref_disks",
    "parse_hyperdisk_size_gb",
    "prune_retired_hyperdisks",
    "resolve_active_hyperdisk",
    "resolve_hyperdisk_db_prefixes",
    "validate_hyperdisk_device_name",
    "validate_hyperdisk_disk_name",
    "validate_hyperdisk_sizing",
    "validate_hyperdisk_throughput",
    "wait_for_disk_detach",
]


def validate_hyperdisk_disk_name(disk_name: str) -> str:
    """Strictly validate an unqualified RFC-1035 GCE disk name."""
    if not isinstance(disk_name, str) or not _DISK_NAME_RE.fullmatch(disk_name):
        raise ValueError(
            f"Invalid Hyperdisk ML disk name {disk_name!r}: expected an unqualified RFC-1035 "
            "name matching ^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$."
        )
    return disk_name


def validate_hyperdisk_device_name(device_name: str) -> str:
    """Strictly validate a GCE attached disk device name (``^[a-z][a-z0-9-]{0,62}$``)."""
    return validate_device_name(device_name, "Hyperdisk ML device name")


def validate_hyperdisk_throughput(size_gb: int, throughput_mbps: int) -> tuple[int, int]:
    """Validate Hyperdisk ML capacity (GiB) and provisioned throughput (MiB/s)."""
    if isinstance(size_gb, bool) or not isinstance(size_gb, int):
        raise ValueError(f"Hyperdisk ML size_gb must be an integer, got {size_gb!r}")
    if not (MIN_HYPERDISK_SIZE_GB <= size_gb <= MAX_HYPERDISK_SIZE_GB):
        raise ValueError(
            f"Hyperdisk ML size_gb={size_gb} out of range "
            f"[{MIN_HYPERDISK_SIZE_GB}, {MAX_HYPERDISK_SIZE_GB}]."
        )
    if isinstance(throughput_mbps, bool) or not isinstance(throughput_mbps, int):
        raise ValueError(
            f"Hyperdisk ML throughput_mbps must be an integer, got {throughput_mbps!r}"
        )
    min_tp = max(MIN_HYPERDISK_THROUGHPUT_MBPS, math.ceil(0.12 * size_gb))
    max_tp = min(MAX_HYPERDISK_THROUGHPUT_MBPS, 1600 * size_gb)
    if not (min_tp <= throughput_mbps <= max_tp):
        raise ValueError(
            f"Hyperdisk ML throughput_mbps={throughput_mbps} is out of valid range "
            f"[{min_tp}, {max_tp}] MiB/s for size_gb={size_gb} GiB."
        )
    return size_gb, throughput_mbps


def parse_hyperdisk_size_gb(
    raw: int | str | None,
    *,
    default: int | str = DEFAULT_HYPERDISK_SIZE_GB,
    label: str = "size_gb",
) -> int | str:
    """Parse Hyperdisk ML capacity into ``'auto'`` or a validated integer GiB."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(
            f"Invalid {label}={raw!r}: expected 'auto' or an integer between "
            f"{MIN_HYPERDISK_SIZE_GB} and {MAX_HYPERDISK_SIZE_GB}."
        )
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return default
        if cleaned.lower() == "auto":
            return "auto"
        try:
            val = int(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid {label}={raw!r}: expected 'auto' or an integer between "
                f"{MIN_HYPERDISK_SIZE_GB} and {MAX_HYPERDISK_SIZE_GB}."
            ) from exc
    else:
        raise ValueError(
            f"Invalid {label}={raw!r}: expected 'auto' or an integer between "
            f"{MIN_HYPERDISK_SIZE_GB} and {MAX_HYPERDISK_SIZE_GB}."
        )

    if not (MIN_HYPERDISK_SIZE_GB <= val <= MAX_HYPERDISK_SIZE_GB):
        raise ValueError(
            f"Invalid {label}={val}: must be between "
            f"{MIN_HYPERDISK_SIZE_GB} and {MAX_HYPERDISK_SIZE_GB} inclusive."
        )
    return val


def validate_hyperdisk_sizing(
    size_gb: int | str,
    throughput_mbps: int,
    *,
    throughput_label: str = "throughput_mbps",
) -> tuple[int | str, int]:
    """Validate ``(size_gb, throughput_mbps)`` supporting both integer and ``'auto'`` sizes."""
    if isinstance(size_gb, int) and not isinstance(size_gb, bool):
        return validate_hyperdisk_throughput(size_gb, throughput_mbps)
    if (
        isinstance(throughput_mbps, bool)
        or not isinstance(throughput_mbps, int)
        or not (MIN_HYPERDISK_THROUGHPUT_MBPS <= throughput_mbps <= MAX_HYPERDISK_THROUGHPUT_MBPS)
    ):
        raise ValueError(
            f"Invalid {throughput_label}={throughput_mbps!r}: expected an integer between "
            f"{MIN_HYPERDISK_THROUGHPUT_MBPS} and {MAX_HYPERDISK_THROUGHPUT_MBPS} inclusive."
        )
    return size_gb, throughput_mbps


def build_world_readable_chmod_snippet(target_expr: str) -> str:
    """Return bash lines normalizing directory/file permissions for unprivileged UID 10001 reads."""
    return (
        f"chmod a+rX {target_expr}\n"
        f"find {target_expr} -mindepth 1 \\( -name 'lost+found' -prune \\) "
        f"-o \\( -type d ! -perm -o=rx -exec chmod a+rx {{}} + \\) "
        f"-o \\( -type f ! -perm -o=r -exec chmod a+r {{}} + \\)"
    )


def _validate_gcs_bucket(gcs_bucket: str) -> str:
    """Strictly validate a GCS bucket name for shell-safe URI construction."""
    return _validate_bucket_name(gcs_bucket)


def _validate_rel_path(rel_path: str, label: str = "relative path") -> str:
    """Strictly validate a manifest/GCS relative subdirectory path (no traversal, no shell chars)."""
    if (
        not isinstance(rel_path, str)
        or not _REL_PATH_RE.fullmatch(rel_path)
        or any(seg in (".", "..") for seg in rel_path.split("/"))
    ):
        raise ValueError(f"Invalid {label}: {rel_path!r}")
    return rel_path


def resolve_hyperdisk_db_prefixes(
    manifest: dict[str, Any],
    db_names: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Return deduplicated ordered ``(db_name, db_path)`` pairs eligible for Hyperdisk ML hydration.

    Entries with ``hydrate_to_hyperdisk: false`` (e.g. GCS-only GPU weights and CCD caches)
    are excluded. Entries omitting ``hydrate_to_hyperdisk`` default to ``True``.
    """
    if not isinstance(manifest, dict):
        raise ValueError(f"Invalid database manifest: expected dict, got {type(manifest).__name__}")
    databases = manifest.get("databases")
    if not isinstance(databases, dict):
        return []

    target_names = list(db_names) if db_names is not None else list(databases.keys())
    resolved: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    seen_names: set[str] = set()

    for db_name in target_names:
        if db_name in seen_names:
            continue
        if db_name not in databases:
            raise ValueError(f"Unknown database {db_name!r} in manifest.")
        db_cfg = databases[db_name]
        if not isinstance(db_cfg, dict):
            continue
        if not bool(db_cfg.get("hydrate_to_hyperdisk", True)):
            continue
        raw_path = db_cfg.get("db_path")
        db_path = _validate_rel_path(raw_path, f"db_path for database {db_name!r}")
        if db_path in seen_paths:
            continue
        seen_names.add(db_name)
        seen_paths.add(db_path)
        resolved.append((db_name, db_path))

    return resolved


def compute_auto_hyperdisk_size_gb(
    gcs_bucket: str,
    rel_paths: list[str],
    *,
    headroom_ratio: float = 0.20,
    min_size_gb: int = 500,
    step_gb: int = 100,
    storage_client: Any | None = None,
) -> int:
    """Compute Hyperdisk ML size in GiB from total GCS bytes across ``rel_paths``."""
    _validate_gcs_bucket(gcs_bucket)
    if not rel_paths:
        raise ValueError("rel_paths must be non-empty when computing auto Hyperdisk ML size.")
    if (
        isinstance(headroom_ratio, bool)
        or not isinstance(headroom_ratio, (int, float))
        or not math.isfinite(headroom_ratio)
        or headroom_ratio < 0
    ):
        raise ValueError(f"headroom_ratio must be a finite number >= 0, got {headroom_ratio!r}")
    if (
        isinstance(min_size_gb, bool)
        or not isinstance(min_size_gb, int)
        or min_size_gb < MIN_HYPERDISK_SIZE_GB
    ):
        raise ValueError(
            f"min_size_gb must be an int >= {MIN_HYPERDISK_SIZE_GB}, got {min_size_gb!r}"
        )
    if isinstance(step_gb, bool) or not isinstance(step_gb, int) or step_gb < 1:
        raise ValueError(f"step_gb must be an int >= 1, got {step_gb!r}")

    normalized_prefixes: list[str] = []
    seen: set[str] = set()
    for raw in rel_paths:
        if not isinstance(raw, str):
            raise ValueError(f"Invalid relative path: {raw!r}")
        trimmed = raw.rstrip("/")
        _validate_rel_path(trimmed, "rel_path")
        prefix = f"{trimmed}/"
        if prefix not in seen:
            seen.add(prefix)
            normalized_prefixes.append(prefix)

    if storage_client is None:
        from google.cloud import storage

        client = storage.Client()
    else:
        client = storage_client

    bucket = client.bucket(gcs_bucket)
    total_bytes = 0
    for prefix in normalized_prefixes:
        for blob in bucket.list_blobs(prefix=prefix, fields="items(name,size),nextPageToken"):
            total_bytes += int(getattr(blob, "size", 0) or 0)

    raw_gib = total_bytes / (1024**3)
    target_gib = max(float(min_size_gb), raw_gib * (1.0 + float(headroom_ratio)))
    rounded_gib = math.ceil(target_gib / step_gb) * step_gb
    return min(MAX_HYPERDISK_SIZE_GB, max(MIN_HYPERDISK_SIZE_GB, int(rounded_gib)))


def _disk_to_info(disk: Any, zone: str) -> dict[str, Any]:
    """Normalize a Compute Engine ``Disk`` object into a plain metadata dictionary."""
    raw_type = str(getattr(disk, "type_", "") or "")
    disk_type = raw_type.rsplit("/", 1)[-1] if raw_type else ""
    labels = dict(getattr(disk, "labels", None) or {})
    users = list(getattr(disk, "users", None) or [])
    return {
        "name": str(getattr(disk, "name", "") or ""),
        "zone": zone,
        "status": str(getattr(disk, "status", "") or ""),
        "disk_type": disk_type,
        "access_mode": str(getattr(disk, "access_mode", "") or ""),
        "size_gb": int(getattr(disk, "size_gb", 0) or 0),
        "provisioned_throughput": int(getattr(disk, "provisioned_throughput", 0) or 0),
        "labels": labels,
        "state": labels.get(HYPERDISK_STATE_LABEL_KEY, ""),
        "users": users,
        "creation_timestamp": str(getattr(disk, "creation_timestamp", "") or ""),
        "self_link": str(getattr(disk, "self_link", "") or ""),
    }


def list_hyperdisk_ref_disks(
    project_id: str,
    zone: str,
    *,
    disks_client: Any | None = None,
) -> list[dict[str, Any]]:
    """List all Protein Structure Prediction reference-DB Hyperdisk ML disks in ``zone``, newest first."""
    from google.cloud import compute_v1

    client = disks_client if disks_client is not None else compute_v1.DisksClient()
    req = compute_v1.ListDisksRequest(
        project=project_id,
        zone=zone,
        filter=f'labels.{HYPERDISK_ROLE_LABEL_KEY}="{HYPERDISK_ROLE_LABEL_VAL}"',
    )
    disks = [_disk_to_info(d, zone) for d in client.list(request=req)]
    disks.sort(key=lambda d: (d["creation_timestamp"], d["name"]), reverse=True)
    return disks


def resolve_active_hyperdisk(
    project_id: str,
    zone: str,
    *,
    explicit_disk_name: str = "",
    allow_missing: bool = False,
    disks_client: Any | None = None,
) -> dict[str, Any] | None:
    """Resolve the active ``READ_ONLY_MANY`` Zonal Hyperdisk ML disk in ``zone``.

    When ``explicit_disk_name`` is provided, fails closed if the disk is missing,
    not ``READY``, not ``hyperdisk-ml``, or not ``READ_ONLY_MANY`` (never falls back
    to diskless mode even when ``allow_missing=True``).
    """
    from google.api_core import exceptions as gexc
    from google.cloud import compute_v1

    client = disks_client if disks_client is not None else compute_v1.DisksClient()

    if explicit_disk_name:
        clean_name = validate_hyperdisk_disk_name(explicit_disk_name)
        try:
            disk = client.get(project=project_id, zone=zone, disk=clean_name)
        except gexc.NotFound as exc:
            raise RuntimeError(
                f"Explicitly pinned Hyperdisk ML disk {clean_name!r} was not found in "
                f"{project_id}/{zone}."
            ) from exc
        info = _disk_to_info(disk, zone)
        problems: list[str] = []
        if info["status"] != "READY":
            problems.append(f"status={info['status']!r} (expected 'READY')")
        if info["disk_type"] != HYPERDISK_DISK_TYPE:
            problems.append(f"disk_type={info['disk_type']!r} (expected {HYPERDISK_DISK_TYPE!r})")
        if info["access_mode"] != "READ_ONLY_MANY":
            problems.append(f"access_mode={info['access_mode']!r} (expected 'READ_ONLY_MANY')")
        if problems:
            raise RuntimeError(
                f"Explicitly pinned Hyperdisk ML disk {clean_name!r} in {project_id}/{zone} "
                f"failed validation: {'; '.join(problems)}."
            )
        return info

    req = compute_v1.ListDisksRequest(
        project=project_id,
        zone=zone,
        filter=(
            f'labels.{HYPERDISK_ROLE_LABEL_KEY}="{HYPERDISK_ROLE_LABEL_VAL}" '
            f'AND labels.{HYPERDISK_STATE_LABEL_KEY}="active"'
        ),
    )
    candidates = [
        info
        for d in client.list(request=req)
        for info in (_disk_to_info(d, zone),)
        if info["status"] == "READY"
        and info["disk_type"] == HYPERDISK_DISK_TYPE
        and info["access_mode"] == "READ_ONLY_MANY"
        and info["state"] in ("", "active")
        and info["labels"].get(HYPERDISK_ROLE_LABEL_KEY, HYPERDISK_ROLE_LABEL_VAL)
        == HYPERDISK_ROLE_LABEL_VAL
    ]
    candidates.sort(key=lambda d: (d["creation_timestamp"], d["name"]), reverse=True)
    if candidates:
        return candidates[0]

    if allow_missing:
        logger.info(
            "No active Hyperdisk ML reference disk found in %s/%s; proceeding in diskless core mode.",
            project_id,
            zone,
        )
        return None

    region_hint = zone.rsplit("-", 1)[0] if "-" in zone else "<REGION>"
    proj_hint = project_id or "<PROJECT_ID>"
    raise RuntimeError(
        f"No active READ_ONLY_MANY Hyperdisk ML reference database disk found in "
        f"{project_id}/{zone}. Run './deploy-all.sh {proj_hint} {region_hint} --steps hydrate' "
        "(or 'python scripts/setup_data.py --hydrate') to hydrate a disk from GCS, or set "
        "ALLOW_DISKLESS_CORE_MODE=true for weights-only core mode."
    )


def build_hydration_script(
    gcs_bucket: str,
    rel_paths: list[str],
    *,
    device_name: str = HYPERDISK_HYDRATE_DEVICE_NAME,
    mount_point: str = "/mnt/hydrate",
) -> str:
    """Build a hardened bash script to format, populate, normalize, and verify a Hyperdisk ML disk."""
    _validate_gcs_bucket(gcs_bucket)
    if not rel_paths:
        raise ValueError("rel_paths must be non-empty for Hyperdisk ML hydration.")
    validate_hyperdisk_device_name(device_name)
    validate_mount_path(mount_point, "Hyperdisk hydration mount point")

    validated_paths: list[str] = []
    seen: set[str] = set()
    for rel in rel_paths:
        clean_rel = _validate_rel_path(rel, "hydration rel_path")
        if clean_rel not in seen:
            seen.add(clean_rel)
            validated_paths.append(clean_rel)

    manifest_json = json.dumps(
        {
            "source_bucket": gcs_bucket,
            "hydrated_prefixes": validated_paths,
            "hydrated_at_utc": "__HYDRATED_AT_UTC__",
            "disk_device_name": device_name,
        },
        indent=2,
    ).replace('"__HYDRATED_AT_UTC__"', '"${HYDRATED_AT}"')

    lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        f"DEVICE_NAME={shlex.quote(device_name)}",
        f"MOUNT_POINT={shlex.quote(mount_point)}",
        'DEV="/dev/disk/by-id/google-${DEVICE_NAME}"',
        "",
        'if ! python3 -c "import crcmod" >/dev/null 2>&1; then',
        "  apt-get update -qq && apt-get install -y -qq python3-crcmod 2>/dev/null || true",
        "fi",
        "",
        "for _ in $(seq 1 60); do",
        '  if [ -b "$DEV" ]; then',
        "    break",
        "  fi",
        "  sleep 1",
        "done",
        'if [ ! -b "$DEV" ]; then',
        '  echo "ERROR: Hyperdisk ML block device ${DEV} not found after 60s" >&2',
        "  exit 1",
        "fi",
        "",
        'mkfs.ext4 -m 0 -F -E lazy_itable_init=0,lazy_journal_init=0 "$DEV"',
        "",
        "cleanup() {",
        '  if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then',
        "    sync || true",
        '    umount "$MOUNT_POINT" || true',
        "  fi",
        "}",
        "trap cleanup EXIT",
        "",
        'mkdir -p "$MOUNT_POINT"',
        'mount -o rw,noatime "$DEV" "$MOUNT_POINT"',
        "",
    ]

    for rel in validated_paths:
        q_src = shlex.quote(f"gs://{gcs_bucket}/{rel}/")
        q_dst = shlex.quote(f"{mount_point}/{rel}")
        q_dst_slash = shlex.quote(f"{mount_point}/{rel}/")
        lines.append(f"mkdir -p {q_dst}")
        lines.append(f"gcloud storage rsync --recursive {q_src} {q_dst_slash}")

    lines.extend(
        [
            "",
            *build_world_readable_chmod_snippet('"$MOUNT_POINT"').splitlines(),
            "",
            'HYDRATED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"',
            'cat > "$MOUNT_POINT/.psp-hyperdisk-manifest.json" <<EOF',
            manifest_json,
            "EOF",
            'chmod 0644 "$MOUNT_POINT/.psp-hyperdisk-manifest.json"',
            "",
            "trap - EXIT",
            "sync",
            'umount "$MOUNT_POINT"',
            "E2FSCK_RC=0",
            'e2fsck -fy "$DEV" || E2FSCK_RC=$?',
            'if [ "$E2FSCK_RC" -ne 0 ] && [ "$E2FSCK_RC" -ne 1 ]; then',
            '  echo "ERROR: e2fsck failed with exit code ${E2FSCK_RC}" >&2',
            '  exit "$E2FSCK_RC"',
            "fi",
            'if [ "$E2FSCK_RC" -eq 1 ]; then',
            '  e2fsck -fn "$DEV"',
            "fi",
            'echo "Hyperdisk ML hydration and ext4 verification completed successfully."',
        ]
    )
    return "\n".join(lines) + "\n"


def wait_for_disk_detach(
    disks_client: Any,
    project_id: str,
    zone: str,
    disk_name: str,
    *,
    timeout_seconds: float = 120.0,
    poll_interval: float = 3.0,
) -> Any:
    """Poll GCE until ``disk.users`` is empty, or raise ``TimeoutError``."""
    deadline = time.monotonic() + float(timeout_seconds)
    interval = max(0.01, float(poll_interval))
    while True:
        disk = disks_client.get(project=project_id, zone=zone, disk=disk_name)
        users = list(getattr(disk, "users", None) or [])
        if not users:
            return disk
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out waiting for Hyperdisk ML disk {disk_name!r} in {project_id}/{zone} "
                f"to detach (still attached to: {users})."
            )
        time.sleep(min(interval, remaining))


def _extract_instance_template_name(template_url: str) -> str:
    """Extract the bare template name from a global GCE InstanceTemplate resource URL."""
    cleaned = (template_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if "/global/instanceTemplates/" in cleaned:
        return cleaned.rsplit("/global/instanceTemplates/", 1)[-1]
    if "/" not in cleaned:
        return cleaned
    return ""


def _delete_instance_template_best_effort(
    project_id: str,
    template_url: str,
    *,
    templates_client: Any | None = None,
) -> bool:
    """Best-effort delete a global GCE InstanceTemplate (never raises)."""
    template_name = _extract_instance_template_name(template_url)
    if not template_name:
        return False
    try:
        from google.api_core import exceptions as gexc
        from google.cloud import compute_v1

        t_client = (
            templates_client
            if templates_client is not None
            else compute_v1.InstanceTemplatesClient()
        )
        t_client.delete(project=project_id, instance_template=template_name).result()
        logger.info("Deleted obsolete GCE InstanceTemplate %s.", template_name)
        return True
    except gexc.NotFound:
        logger.debug("GCE InstanceTemplate %s was already deleted.", template_name)
        return False
    except Exception as exc:
        logger.warning(
            "Best-effort cleanup could not delete GCE InstanceTemplate %s: %s",
            template_name,
            exc,
        )
        return False


def _prune_instance_templates_for_disks(
    project_id: str,
    deleted_disk_names: list[str],
    *,
    templates_client: Any | None = None,
) -> list[str]:
    """Best-effort delete global GCE InstanceTemplates referencing any of ``deleted_disk_names``."""
    target_names = {n.strip() for n in deleted_disk_names if isinstance(n, str) and n.strip()}
    if not target_names:
        return []
    deleted_templates: list[str] = []
    try:
        from google.cloud import compute_v1

        t_client = (
            templates_client
            if templates_client is not None
            else compute_v1.InstanceTemplatesClient()
        )
        for tmpl in t_client.list(project=project_id):
            tmpl_name = str(getattr(tmpl, "name", "") or "")
            if not tmpl_name:
                continue
            props = getattr(tmpl, "properties", None)
            disks = list(getattr(props, "disks", None) or []) if props is not None else []
            references_deleted = False
            for attached in disks:
                if getattr(attached, "boot", False):
                    continue
                src = str(getattr(attached, "source", "") or "").strip()
                if not src:
                    continue
                bare_disk = src.rsplit("/", 1)[-1]
                if bare_disk in target_names:
                    references_deleted = True
                    break
            if not references_deleted:
                continue
            if _delete_instance_template_best_effort(
                project_id, tmpl_name, templates_client=t_client
            ):
                deleted_templates.append(tmpl_name)
    except Exception as exc:
        logger.warning(
            "Best-effort InstanceTemplate pruning skipped in %s: %s",
            project_id,
            exc,
        )
    return deleted_templates


def _empty_prune_result() -> dict[str, list[str]]:
    """Return an empty prune-result dictionary with canonical keys."""
    return {
        "deleted": [],
        "deleted_templates": [],
        "skipped_in_use": [],
        "would_delete": [],
        "errors": [],
    }


def _set_hyperdisk_state_label(
    disks_client: Any,
    project_id: str,
    zone: str,
    disk_name: str,
    state: str,
    *,
    disk_obj: Any | None = None,
    retry_on_conflict: bool = False,
) -> None:
    """Set ``psp-role=ref-db`` and ``psp-state=<state>`` on a zonal disk with optional 412 retry."""
    from google.api_core import exceptions as gexc
    from google.cloud import compute_v1

    def _apply(target_disk: Any) -> None:
        labels = dict(getattr(target_disk, "labels", None) or {})
        labels[HYPERDISK_ROLE_LABEL_KEY] = HYPERDISK_ROLE_LABEL_VAL
        labels[HYPERDISK_STATE_LABEL_KEY] = state
        disks_client.set_labels(
            project=project_id,
            zone=zone,
            resource=disk_name,
            zone_set_labels_request_resource=compute_v1.ZoneSetLabelsRequest(
                labels=labels,
                label_fingerprint=target_disk.label_fingerprint,
            ),
        ).result()

    current = (
        disk_obj
        if disk_obj is not None and getattr(disk_obj, "label_fingerprint", None)
        else disks_client.get(project=project_id, zone=zone, disk=disk_name)
    )
    try:
        _apply(current)
    except gexc.PreconditionFailed:
        if not retry_on_conflict:
            raise
        fresh = disks_client.get(project=project_id, zone=zone, disk=disk_name)
        _apply(fresh)


def _discover_present_prefixes(
    bucket: Any,
    candidate_pairs: list[tuple[str, str]],
    source_bucket: str,
) -> list[str]:
    """Return manifest ``db_path`` prefixes that have at least one object in ``bucket``."""
    present_prefixes: list[str] = []
    for _db_name, rel_path in candidate_pairs:
        prefix = f"{rel_path.strip('/')}/"
        if any(True for _ in bucket.list_blobs(prefix=prefix, max_results=1)):
            present_prefixes.append(rel_path)

    if not present_prefixes:
        raise RuntimeError(
            f"No manifest reference database prefixes were found in gs://{source_bucket}/. "
            "Run '--steps data' first to populate the databases bucket before hydrating."
        )
    return present_prefixes


def _seal_hyperdisk_readonly(
    disks_client: Any,
    project_id: str,
    zone: str,
    disk_name: str,
) -> Any:
    """Irreversibly seal ``disk_name`` to ``READ_ONLY_MANY`` and verify post-seal readiness."""
    from google.cloud import compute_v1

    logger.info("Sealing Hyperdisk ML disk %s to READ_ONLY_MANY...", disk_name)
    disks_client.update(
        request=compute_v1.UpdateDiskRequest(
            project=project_id,
            zone=zone,
            disk=disk_name,
            disk_resource=compute_v1.Disk(name=disk_name, access_mode="READ_ONLY_MANY"),
            paths="accessMode",
        )
    ).result()

    sealed_disk = disks_client.get(project=project_id, zone=zone, disk=disk_name)
    sealed_mode = str(getattr(sealed_disk, "access_mode", "") or "")
    sealed_status = str(getattr(sealed_disk, "status", "") or "")
    if sealed_mode != "READ_ONLY_MANY" or sealed_status != "READY":
        raise RuntimeError(
            f"Hyperdisk ML disk {disk_name!r} failed post-seal verification: "
            f"access_mode={sealed_mode!r}, status={sealed_status!r}."
        )
    return sealed_disk


def _cleanup_failed_hydration(
    disks_client: Any,
    project_id: str,
    zone: str,
    disk_name: str,
    *,
    promotion_attempted: bool,
    keep_failed_disk: bool,
    hydration_template_url: str,
    templates_client: Any | None,
) -> None:
    """Safely clean up a failed hydration disk and one-shot InstanceTemplate without disrupting active disks."""
    from google.api_core import exceptions as gexc

    current_disk = None
    disk_already_gone = False
    try:
        current_disk = wait_for_disk_detach(disks_client, project_id, zone, disk_name)
    except gexc.NotFound:
        disk_already_gone = True
    except Exception as detach_exc:
        logger.warning(
            "Could not confirm detach of failed Hyperdisk ML disk %s: %s",
            disk_name,
            detach_exc,
        )
        try:
            current_disk = disks_client.get(project=project_id, zone=zone, disk=disk_name)
        except gexc.NotFound:
            disk_already_gone = True
        except Exception as get_exc:
            logger.warning(
                "Could not inspect failed Hyperdisk ML disk %s before cleanup: %s",
                disk_name,
                get_exc,
            )

    if not disk_already_gone:
        current_labels = (
            dict(getattr(current_disk, "labels", None) or {}) if current_disk is not None else {}
        )
        if current_labels.get(HYPERDISK_STATE_LABEL_KEY) == "active":
            logger.warning(
                "Hyperdisk ML disk %s is already labeled psp-state=active server-side; "
                "skipping failure cleanup to avoid disrupting live promotion.",
                disk_name,
            )
        elif promotion_attempted and current_disk is None:
            logger.warning(
                "Could not verify server-side promotion state for Hyperdisk ML disk %s; "
                "skipping destructive cleanup to avoid deleting a potentially active disk.",
                disk_name,
            )
        elif keep_failed_disk:
            try:
                _set_hyperdisk_state_label(
                    disks_client,
                    project_id,
                    zone,
                    disk_name,
                    "failed",
                    disk_obj=current_disk,
                )
            except Exception as label_exc:
                logger.warning("Failed to mark disk %s as failed: %s", disk_name, label_exc)
        else:
            try:
                disks_client.delete(project=project_id, zone=zone, disk=disk_name).result()
                logger.info("Auto-deleted failed hydrating Hyperdisk ML disk %s.", disk_name)
            except Exception as del_exc:
                logger.warning(
                    "Failed to auto-delete failed Hyperdisk ML disk %s: %s",
                    disk_name,
                    del_exc,
                )
    if hydration_template_url:
        _delete_instance_template_best_effort(
            project_id,
            hydration_template_url,
            templates_client=templates_client,
        )


def _demote_prior_active_hyperdisks(
    disks_client: Any,
    project_id: str,
    zone: str,
    active_disk_name: str,
) -> list[str]:
    """Demote all previously ``psp-state=active`` disks in ``zone`` to ``retired``."""
    from google.api_core import exceptions as gexc
    from google.cloud import compute_v1

    retired_disks: list[str] = []
    active_req = compute_v1.ListDisksRequest(
        project=project_id,
        zone=zone,
        filter=(
            f'labels.{HYPERDISK_ROLE_LABEL_KEY}="{HYPERDISK_ROLE_LABEL_VAL}" '
            f'AND labels.{HYPERDISK_STATE_LABEL_KEY}="active"'
        ),
    )
    for prior_disk in disks_client.list(request=active_req):
        prior_name = str(getattr(prior_disk, "name", "") or "")
        if not prior_name or prior_name == active_disk_name:
            continue
        prior_labels = dict(getattr(prior_disk, "labels", None) or {})
        prior_state = prior_labels.get(HYPERDISK_STATE_LABEL_KEY, "")
        if prior_state and prior_state != "active":
            continue
        try:
            _set_hyperdisk_state_label(
                disks_client,
                project_id,
                zone,
                prior_name,
                "retired",
                disk_obj=prior_disk,
                retry_on_conflict=True,
            )
            retired_disks.append(prior_name)
            logger.info("Demoted previous Hyperdisk ML disk %s to psp-state=retired.", prior_name)
        except gexc.NotFound:
            logger.info(
                "Previous Hyperdisk ML disk %s in %s was already deleted; skipping demotion.",
                prior_name,
                zone,
            )
        except Exception as demote_exc:
            logger.warning(
                "Failed to demote previous Hyperdisk ML disk %s to retired: %s",
                prior_name,
                demote_exc,
            )
    return retired_disks


def prune_retired_hyperdisks(
    project_id: str,
    zone: str,
    *,
    include_failed: bool = True,
    dry_run: bool = False,
    disks_client: Any | None = None,
    templates_client: Any | None = None,
) -> dict[str, Any]:
    """Delete unattached ``retired`` (and optionally ``failed``) Hyperdisk ML disks in ``zone``."""
    from google.api_core import exceptions as gexc
    from google.cloud import compute_v1

    client = disks_client if disks_client is not None else compute_v1.DisksClient()
    target_states = {"retired", "failed"} if include_failed else {"retired"}
    disks = list_hyperdisk_ref_disks(project_id, zone, disks_client=client)

    result = _empty_prune_result()

    for disk in disks:
        if disk["state"] not in target_states:
            continue
        name = disk["name"]
        if disk["users"]:
            logger.warning(
                "Skipping %s Hyperdisk ML disk %s (still attached to %d VM(s)). "
                "Re-run 'python scripts/setup_data.py --prune-old-disks' once active jobs finish.",
                disk["state"],
                name,
                len(disk["users"]),
            )
            result["skipped_in_use"].append(name)
            continue
        if dry_run:
            result["would_delete"].append(name)
            continue
        try:
            client.delete(project=project_id, zone=zone, disk=name).result()
            logger.info("Deleted %s Hyperdisk ML disk %s in %s.", disk["state"], name, zone)
            result["deleted"].append(name)
        except gexc.NotFound:
            logger.info("Hyperdisk ML disk %s in %s was already deleted.", name, zone)
        except (gexc.FailedPrecondition, gexc.BadRequest) as exc:
            logger.warning(
                "Skipping Hyperdisk ML disk %s (in use during delete): %s. "
                "Re-run 'python scripts/setup_data.py --prune-old-disks' once active jobs finish.",
                name,
                exc,
            )
            result["skipped_in_use"].append(name)
        except Exception as exc:
            if "resourceinusebyanotherresource" in str(exc).lower():
                logger.warning(
                    "Skipping Hyperdisk ML disk %s (in use during delete): %s. "
                    "Re-run 'python scripts/setup_data.py --prune-old-disks' once active jobs finish.",
                    name,
                    exc,
                )
                result["skipped_in_use"].append(name)
            else:
                logger.warning("Failed to delete Hyperdisk ML disk %s: %s", name, exc)
                result["errors"].append(f"{name}: {exc}")

    if not dry_run and result["deleted"]:
        result["deleted_templates"] = _prune_instance_templates_for_disks(
            project_id,
            result["deleted"],
            templates_client=templates_client,
        )

    return result


def hydrate_hyperdisk(
    project_id: str,
    region: str,
    zone: str,
    vpc_network: str,
    source_bucket: str,
    *,
    manifest: dict[str, Any] | None = None,
    db_names: list[str] | None = None,
    size_gb: int | str = DEFAULT_HYPERDISK_SIZE_GB,
    throughput_mbps: int = DEFAULT_HYPERDISK_THROUGHPUT_MBPS,
    machine_type: str = DEFAULT_HYDRATE_MACHINE_TYPE,
    subnet_name: str | None = None,
    keep_old_disks: bool = False,
    keep_failed_disk: bool = False,
    dry_run: bool = False,
    timeout_seconds: float = 14400.0,
    disks_client: Any | None = None,
    storage_client: Any | None = None,
    batch_client: Any | None = None,
    templates_client: Any | None = None,
) -> dict[str, Any]:
    """Hydrate a new Zonal Hyperdisk ML disk from GCS, seal it ``READ_ONLY_MANY``, and promote it."""
    from google.cloud import compute_v1, storage

    from foldrun_app.core import batch as batch_utils

    _validate_gcs_bucket(source_bucket)
    if not is_hyperdisk_ml_supported_machine(machine_type):
        raise ValueError(
            f"Hydration machine_type {machine_type!r} does not support Hyperdisk ML. "
            "Use a Gen 3/4 shape such as 'c4-standard-16'."
        )

    if manifest is None:
        from foldrun_app.core.download import load_manifest

        manifest = load_manifest()

    candidate_pairs = resolve_hyperdisk_db_prefixes(manifest, db_names=db_names)
    if not candidate_pairs:
        raise RuntimeError(
            "No Hyperdisk-ML-eligible reference databases found in manifest for hydration."
        )

    gcs_client = (
        storage_client if storage_client is not None else storage.Client(project=project_id)
    )
    present_prefixes = _discover_present_prefixes(
        gcs_client.bucket(source_bucket), candidate_pairs, source_bucket
    )

    parsed_size = parse_hyperdisk_size_gb(size_gb, label="size_gb")
    resolved_size_gb = (
        compute_auto_hyperdisk_size_gb(source_bucket, present_prefixes, storage_client=gcs_client)
        if parsed_size == "auto"
        else int(parsed_size)
    )
    resolved_size_gb, resolved_throughput_mbps = validate_hyperdisk_throughput(
        resolved_size_gb, throughput_mbps
    )

    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    disk_name = f"psp-ref-db-{timestamp}"

    if dry_run:
        return {
            "status": "dry_run",
            "disk_name": disk_name,
            "zone": zone,
            "size_gb": resolved_size_gb,
            "throughput_mbps": resolved_throughput_mbps,
            "prefixes": present_prefixes,
            "source_bucket": source_bucket,
            "machine_type": machine_type,
        }

    d_client = disks_client if disks_client is not None else compute_v1.DisksClient()
    disk_resource = compute_v1.Disk(
        name=disk_name,
        type_=f"zones/{zone}/diskTypes/{HYPERDISK_DISK_TYPE}",
        size_gb=resolved_size_gb,
        provisioned_throughput=resolved_throughput_mbps,
        access_mode="READ_WRITE_SINGLE",
        labels={
            HYPERDISK_ROLE_LABEL_KEY: HYPERDISK_ROLE_LABEL_VAL,
            HYPERDISK_STATE_LABEL_KEY: "hydrating",
        },
    )
    logger.info(
        "Creating Zonal Hyperdisk ML disk %s (%d GiB, %d MiB/s) in %s/%s...",
        disk_name,
        resolved_size_gb,
        resolved_throughput_mbps,
        project_id,
        zone,
    )
    d_client.insert(project=project_id, zone=zone, disk_resource=disk_resource).result()

    script = build_hydration_script(
        source_bucket,
        present_prefixes,
        device_name=HYPERDISK_HYDRATE_DEVICE_NAME,
    )
    job_id = f"psp-hydrate-{timestamp}"

    promotion_attempted = False
    hydration_template_url = ""
    try:
        submitted = batch_utils.submit_batch_job(
            project_id=project_id,
            region=region,
            zone=zone,
            job_id=job_id,
            script=script,
            machine_type=machine_type,
            vpc_network=vpc_network,
            labels={"task": "hyperdisk-hydrate", "disk": disk_name},
            subnet_name=subnet_name,
            local_ssd_count=0,
            scratch_disk_size_gb=0,
            attached_disk_source=disk_name,
            attached_disk_device_name=HYPERDISK_HYDRATE_DEVICE_NAME,
            attached_disk_mode="READ_WRITE",
            max_run_duration_seconds=int(timeout_seconds),
            client=batch_client,
        )
        hydration_template_url = str(submitted.get("instance_template_url") or "")
        batch_utils.poll_batch_job(
            submitted["job_name"],
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            client=batch_client,
            console_url=submitted.get("console_url", ""),
            logs_url=submitted.get("logs_url", ""),
        )
        wait_for_disk_detach(d_client, project_id, zone, disk_name)
        _delete_instance_template_best_effort(
            project_id,
            hydration_template_url,
            templates_client=templates_client,
        )
        hydration_template_url = ""

        sealed_disk = _seal_hyperdisk_readonly(d_client, project_id, zone, disk_name)

        # Blue/green cutover: promote new disk FIRST so concurrent inference never sees 0 active disks.
        promotion_attempted = True
        _set_hyperdisk_state_label(
            d_client,
            project_id,
            zone,
            disk_name,
            "active",
            disk_obj=sealed_disk,
        )
        logger.info("Promoted Hyperdisk ML disk %s to psp-state=active.", disk_name)
    except Exception:
        _cleanup_failed_hydration(
            d_client,
            project_id,
            zone,
            disk_name,
            promotion_attempted=promotion_attempted,
            keep_failed_disk=keep_failed_disk,
            hydration_template_url=hydration_template_url,
            templates_client=templates_client,
        )
        raise

    retired_disks = _demote_prior_active_hyperdisks(d_client, project_id, zone, disk_name)
    prune_result = (
        _empty_prune_result()
        if keep_old_disks
        else prune_retired_hyperdisks(
            project_id,
            zone,
            include_failed=False,
            disks_client=d_client,
            templates_client=templates_client,
        )
    )

    return {
        "status": "active",
        "disk_name": disk_name,
        "zone": zone,
        "size_gb": resolved_size_gb,
        "throughput_mbps": resolved_throughput_mbps,
        "access_mode": "READ_ONLY_MANY",
        "prefixes": present_prefixes,
        "source_bucket": source_bucket,
        "machine_type": machine_type,
        "job_name": submitted["job_name"],
        "console_url": submitted.get("console_url", ""),
        "retired_disks": retired_disks,
        "pruned": prune_result,
    }
