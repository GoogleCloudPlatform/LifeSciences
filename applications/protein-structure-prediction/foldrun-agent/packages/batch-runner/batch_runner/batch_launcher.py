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

"""Shared Cloud Batch container job submission, polling, cancellation, and Hyperdisk ML tuning.

Single source of truth imported by both peering-free KFP launcher components
(``batch_msa_launcher`` and ``batch_data_pipeline``) inside the
``batch-launcher`` image and re-exported by ``foldrun_app.core.batch``.

All ``google.cloud.batch_v1alpha``, ``google.cloud.logging``, and ``google.auth``
imports are lazy so non-launcher ML worker containers never require those packages.
Maintains Python 3.11-3.14 runtime compatibility.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from batch_runner.gcs_cache import parse_gcs_uri
from batch_runner.progress import ProgressStreamReader, format_progress_event

logger = logging.getLogger(__name__)

# Ranked Gen 3/4 InstanceFlexibilityPolicy selections for Cloud Batch jobs.
# Keeping all candidate machine types in Gen 3 (C3, C3D) and Gen 4 (C4, C4D, N4, N4D)
# ensures every selection shares a single hyperdisk-balanced boot disk InstanceTemplate
# with zero extra template disks.
BATCH_INSTANCE_SELECTIONS: dict[str, tuple[tuple[str, ...], ...]] = {
    "c4-standard-4-lssd": (
        # C4D and C3D -lssd shapes start at 8 vCPUs (no c4d/c3d-standard-4-lssd in GCE).
        ("c4-standard-4-lssd",),
        ("c3-standard-4-lssd",),
    ),
    "c4-highmem-32-lssd": (
        ("c4-highmem-32-lssd", "c4d-highmem-32-lssd"),
        ("c3d-highmem-30-lssd",),
    ),
    "n4-standard-4": (
        ("n4-standard-4", "n4d-standard-4"),
        ("c4-standard-4", "c4d-standard-4", "c3-standard-4", "c3d-standard-4"),
    ),
    "n4-standard-2": (
        ("n4-standard-2", "n4d-standard-2"),
        ("c4-standard-2", "c4d-standard-2"),
        ("c3-standard-4", "c3d-standard-4"),
    ),
    "n4-standard-8": (
        ("n4-standard-8", "n4d-standard-8"),
        ("c4-standard-8", "c4d-standard-8"),
        ("c3-standard-8", "c3d-standard-8"),
    ),
    "n4-standard-16": (
        ("n4-standard-16", "n4d-standard-16"),
        ("c4-standard-16", "c4d-standard-16"),
        # C3 shapes skip 16 vCPUs (4, 8, 22, 44, ...; no c3-standard-16 in GCE).
        ("c3d-standard-16",),
    ),
    "c4-standard-16": (
        ("c4-standard-16", "c4d-standard-16"),
        ("n4-standard-16", "n4d-standard-16"),
        # C3 shapes skip 16 vCPUs (4, 8, 22, 44, ...; no c3-standard-16 in GCE).
        ("c3d-standard-16",),
    ),
}

DEFAULT_HYPERDISK_DEVICE_NAME: str = "ref-db"
DEFAULT_HYPERDISK_MOUNT_PATH: str = "/mnt/disks/ref-db"
DEFAULT_HYPERDISK_READ_AHEAD_KB: int = 4096
MIN_HYPERDISK_READ_AHEAD_KB: int = 128
MAX_HYPERDISK_READ_AHEAD_KB: int = 65536
READONLY_HYPERDISK_MOUNT_OPTIONS: tuple[str, ...] = (
    "ro",
    "noload",
    "nosuid",
    "nodev",
    "noexec",
)
CONTAINER_HARDENING_OPTIONS: str = (
    "--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true"
)
PINNED_FALLBACK_PYTHON_IMAGE: str = (
    "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
)

_MOUNT_PATH_RE = re.compile(r"^/[a-zA-Z0-9_./-]+$")
_DEVICE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_LOCATION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_JOB_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_BATCH_JOB_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_PIPELINE_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
_NUMERIC_ID_RE = re.compile(r"^[0-9]+$")
_CONTAINER_IMAGE_URI_RE = re.compile(
    r"^(?:[a-z0-9-]+-docker\.pkg\.dev|(?:[a-z]+\.)?gcr\.io)/"
    r"[a-z0-9][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+(?::[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})?$"
)
_INSTANCE_TEMPLATE_URL_RE = re.compile(
    r"^(?:https://www\.googleapis\.com/compute/v1/)?"
    r"projects/([a-z0-9][a-z0-9-]{0,62})/global/instanceTemplates/([a-z][a-z0-9-]{0,62})$"
)
_SA_EMAIL_RE = re.compile(
    r"^[a-z][a-z0-9-]{5,29}@([a-z0-9][a-z0-9-]{0,62})\.iam\.gserviceaccount\.com$"
)
_CANONICAL_PROJECT_ID_CACHE: dict[str, str] = {}


def _resolve_canonical_project_id(project_number: str) -> str | None:
    """Resolve a numeric GCP project number to its canonical string project ID (cached, fail-closed)."""
    if not project_number or not project_number.isdigit():
        return None
    if project_number in _CANONICAL_PROJECT_ID_CACHE:
        return _CANONICAL_PROJECT_ID_CACHE[project_number]
    try:
        from google.cloud import compute_v1

        proj = compute_v1.ProjectsClient().get(project=project_number)
        name = getattr(proj, "name", None)
        if isinstance(name, str) and name.strip() and not name.strip().isdigit():
            resolved = name.strip()
            _CANONICAL_PROJECT_ID_CACHE[project_number] = resolved
            return resolved
    except Exception:
        pass
    try:
        from google.cloud import resourcemanager_v3

        proj = resourcemanager_v3.ProjectsClient().get_project(name=f"projects/{project_number}")
        proj_id = getattr(proj, "project_id", None)
        if isinstance(proj_id, str) and proj_id.strip() and not proj_id.strip().isdigit():
            resolved = proj_id.strip()
            _CANONICAL_PROJECT_ID_CACHE[project_number] = resolved
            return resolved
    except Exception:
        pass
    return None


TERMINAL_FAILURE_STATES: frozenset[str] = frozenset(
    {
        "FAILED",
        "DELETION_IN_PROGRESS",
        "CANCELLATION_IN_PROGRESS",
        "CANCELLED",
    }
)
_TERMINAL_FAILURE_STATES = TERMINAL_FAILURE_STATES
_QUEUE_STATES: frozenset[str] = frozenset({"QUEUED", "SCHEDULED", "STATE_UNSPECIFIED", ""})

__all__ = [
    "BATCH_INSTANCE_SELECTIONS",
    "CONTAINER_HARDENING_OPTIONS",
    "DEFAULT_HYPERDISK_DEVICE_NAME",
    "DEFAULT_HYPERDISK_MOUNT_PATH",
    "DEFAULT_HYPERDISK_READ_AHEAD_KB",
    "MAX_HYPERDISK_READ_AHEAD_KB",
    "MIN_HYPERDISK_READ_AHEAD_KB",
    "PINNED_FALLBACK_PYTHON_IMAGE",
    "READONLY_HYPERDISK_MOUNT_OPTIONS",
    "TERMINAL_FAILURE_STATES",
    "build_batch_console_url",
    "build_batch_job_metadata",
    "build_batch_logs_explorer_url",
    "build_hyperdisk_tune_script",
    "build_instance_flexibility_policy",
    "build_parent_cancel_checker",
    "cancel_batch_job",
    "extract_allocated_machine_type",
    "extract_job_state_name",
    "extract_pipeline_job_id",
    "format_batch_job_failure",
    "get_transient_poll_errors",
    "poll_batch_job",
    "promote_kfp_executor_to_pid1",
    "resolve_launcher_image",
    "run_container_batch_job",
    "sanitize_gcp_labels",
    "submit_container_batch_job",
    "tail_batch_task_logs",
    "validate_device_name",
    "validate_gcp_identifiers",
    "validate_mount_path",
]


def validate_gcp_identifiers(project_id: str, region: str, zone: str) -> None:
    """Strictly validate GCP project_id, region, and zone identifiers."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id.strip()):
        raise ValueError(f"Invalid GCP project_id: {project_id!r}")
    if not isinstance(region, str) or not _LOCATION_ID_RE.fullmatch(region.strip()):
        raise ValueError(f"Invalid GCP region: {region!r}")
    if not isinstance(zone, str) or not _LOCATION_ID_RE.fullmatch(zone.strip()):
        raise ValueError(f"Invalid GCP zone: {zone!r}")


def build_batch_console_url(project_id: str, region: str, job_id: str) -> str:
    """Return a validated Cloud Console deep link for a Cloud Batch job."""
    clean_proj = project_id.strip() if isinstance(project_id, str) else ""
    clean_reg = region.strip() if isinstance(region, str) else ""
    clean_job = job_id.strip() if isinstance(job_id, str) else ""
    if not _PROJECT_ID_RE.fullmatch(clean_proj):
        raise ValueError(f"Invalid GCP project_id: {project_id!r}")
    if not _LOCATION_ID_RE.fullmatch(clean_reg):
        raise ValueError(f"Invalid GCP region: {region!r}")
    if not _JOB_UID_RE.fullmatch(clean_job):
        raise ValueError(f"Invalid Cloud Batch job_id: {job_id!r}")
    return (
        f"https://console.cloud.google.com/batch/jobsDetail/regions/"
        f"{quote(clean_reg, safe='')}/jobs/{quote(clean_job, safe='')}?"
        f"project={quote(clean_proj, safe='')}"
    )


def build_batch_logs_explorer_url(project_id: str, job_uid: str) -> str:
    """Return a URL-encoded Cloud Logging Explorer deep link for Cloud Batch task logs."""
    clean_proj = project_id.strip() if isinstance(project_id, str) else ""
    clean_uid = job_uid.strip() if isinstance(job_uid, str) else ""
    if not _PROJECT_ID_RE.fullmatch(clean_proj):
        raise ValueError(f"Invalid GCP project_id: {project_id!r}")
    if not _JOB_UID_RE.fullmatch(clean_uid):
        raise ValueError(f"Invalid Cloud Batch job_uid: {job_uid!r}")
    query = f'logName="projects/{clean_proj}/logs/batch_task_logs"\nlabels.job_uid="{clean_uid}"'
    return (
        "https://console.cloud.google.com/logs/query;"
        f"query={quote(query, safe='')}?project={quote(clean_proj, safe='')}"
    )


def validate_mount_path(path: str, label: str = "mount path") -> str:
    """Strictly validate an absolute Unix mount path (rejects ':', '//', '.', '..', '/', control chars)."""
    if (
        not isinstance(path, str)
        or not _MOUNT_PATH_RE.fullmatch(path)
        or "//" in path
        or any(seg in (".", "..") for seg in path.split("/"))
        or os.path.normpath(path) == "/"
    ):
        raise ValueError(f"Invalid {label}: {path!r}")
    return path


def validate_device_name(device_name: str, label: str = "device name") -> str:
    """Strictly validate a GCE attached disk device name (``^[a-z][a-z0-9-]{0,62}$``)."""
    if not isinstance(device_name, str) or not _DEVICE_NAME_RE.fullmatch(device_name):
        raise ValueError(f"Invalid {label}: {device_name!r}")
    return device_name


def build_hyperdisk_tune_script(
    mount_path: str,
    *,
    device_name: str = DEFAULT_HYPERDISK_DEVICE_NAME,
    read_ahead_kb: int = DEFAULT_HYPERDISK_READ_AHEAD_KB,
    diskless_core_mode: bool = False,
) -> str:
    """Build host Runnable[0] bash script to verify/mount Hyperdisk ML and tune ``read_ahead_kb``."""
    validate_mount_path(mount_path, "Hyperdisk mount path for tuning script")
    if isinstance(read_ahead_kb, bool) or not isinstance(read_ahead_kb, int):
        raise ValueError(f"Invalid read_ahead_kb (expected int): {read_ahead_kb!r}")
    if not (MIN_HYPERDISK_READ_AHEAD_KB <= read_ahead_kb <= MAX_HYPERDISK_READ_AHEAD_KB):
        raise ValueError(
            f"read_ahead_kb must be between {MIN_HYPERDISK_READ_AHEAD_KB} and "
            f"{MAX_HYPERDISK_READ_AHEAD_KB}, got {read_ahead_kb}"
        )

    if diskless_core_mode:
        return (
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            f"MOUNT_POINT='{mount_path}'\n"
            'mkdir -p "$MOUNT_POINT"\n'
            'chmod 0555 "$MOUNT_POINT"\n'
            'echo "[batch-hyperdisk-tune] mode=diskless-core-mode mount=${MOUNT_POINT}"\n'
        )

    validate_device_name(device_name, "Hyperdisk device name for tuning script")
    return (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f"MOUNT_POINT='{mount_path}'\n"
        f"DEVICE_NAME='{device_name}'\n"
        f"READ_AHEAD_KB={read_ahead_kb}\n"
        'if ! mountpoint -q "$MOUNT_POINT" 2>/dev/null; then\n'
        '  DEV="/dev/disk/by-id/google-${DEVICE_NAME}"\n'
        "  for _ in $(seq 1 30); do\n"
        '    if [ -b "$DEV" ]; then\n'
        "      break\n"
        "    fi\n"
        "    sleep 1\n"
        "  done\n"
        '  if [ ! -b "$DEV" ]; then\n'
        '    echo "[batch-hyperdisk-tune] ERROR: block device ${DEV} not found after 30s" >&2\n'
        "    exit 1\n"
        "  fi\n"
        '  mkdir -p "$MOUNT_POINT"\n'
        '  mount -t ext4 -o ro,noload,nosuid,nodev,noexec "/dev/disk/by-id/google-${DEVICE_NAME}" "$MOUNT_POINT"\n'
        "fi\n"
        'DEV_ID="$(mountpoint -d "$MOUNT_POINT" 2>/dev/null || true)"\n'
        'if [ -n "$DEV_ID" ] && [ -w "/sys/class/bdi/${DEV_ID}/read_ahead_kb" ]; then\n'
        '  echo "$READ_AHEAD_KB" > "/sys/class/bdi/${DEV_ID}/read_ahead_kb" || true\n'
        "fi\n"
        'SRC_DEV="$(findmnt -n -o SOURCE "$MOUNT_POINT" 2>/dev/null || true)"\n'
        'BLK_NAME=""\n'
        'if [ -n "$SRC_DEV" ]; then\n'
        '  BLK_NAME="$(lsblk -no PKNAME "$SRC_DEV" 2>/dev/null | head -n1 | tr -d \'[:space:]\' || true)"\n'
        '  if [ -z "$BLK_NAME" ]; then\n'
        '    BLK_NAME="$(lsblk -no KNAME "$SRC_DEV" 2>/dev/null | head -n1 | tr -d \'[:space:]\' || true)"\n'
        "  fi\n"
        "fi\n"
        'if [ -n "$BLK_NAME" ] && [ -w "/sys/block/${BLK_NAME}/queue/read_ahead_kb" ]; then\n'
        '  echo "$READ_AHEAD_KB" > "/sys/block/${BLK_NAME}/queue/read_ahead_kb" || true\n'
        "fi\n"
        'ACTUAL_RA="unknown"\n'
        'if [ -n "$DEV_ID" ] && [ -r "/sys/class/bdi/${DEV_ID}/read_ahead_kb" ]; then\n'
        '  ACTUAL_RA="$(cat "/sys/class/bdi/${DEV_ID}/read_ahead_kb" 2>/dev/null || echo unknown)"\n'
        'elif [ -n "$BLK_NAME" ] && [ -r "/sys/block/${BLK_NAME}/queue/read_ahead_kb" ]; then\n'
        '  ACTUAL_RA="$(cat "/sys/block/${BLK_NAME}/queue/read_ahead_kb" 2>/dev/null || echo unknown)"\n'
        "fi\n"
        'MOUNT_INFO="$(findmnt -n -o SOURCE,TARGET,FSTYPE,OPTIONS "$MOUNT_POINT" 2>/dev/null || true)"\n'
        'echo "[batch-hyperdisk-tune] mount=${MOUNT_INFO} dev=${DEV_ID:-unknown} read_ahead_kb=${ACTUAL_RA}"\n'
    )


def build_instance_flexibility_policy(machine_type: str) -> Any:
    """Build a ranked Gen 3/4 Cloud Batch ``InstanceFlexibilityPolicy`` for ``machine_type``."""
    from google.cloud import batch_v1alpha as batch_v1

    req = (machine_type or "n4-standard-2").strip().lower()
    ranks = BATCH_INSTANCE_SELECTIONS.get(req, ((req,),))
    policy = batch_v1.AllocationPolicy.InstanceFlexibilityPolicy()
    for idx, candidates in enumerate(ranks, start=1):
        selection = batch_v1.AllocationPolicy.InstanceSelection()
        selection.machine_types = list(candidates)
        selection.rank = idx
        policy.instance_selections[f"rank-{idx}"] = selection
    return policy


def sanitize_gcp_labels(labels: dict[str, str]) -> dict[str, str]:
    """Sanitize label keys and values to conform to GCP label rules."""
    sanitized: dict[str, str] = {}
    for raw_k, raw_v in labels.items():
        k = re.sub(r"[^a-z0-9_-]", "-", str(raw_k).strip().lower()).strip("-_")[:63]
        if not k or not k[0].isalpha():
            continue
        v = re.sub(r"[^a-z0-9_-]", "-", str(raw_v).strip().lower()).strip("-_")[:63]
        sanitized[k] = v
    return sanitized


def extract_pipeline_job_id(artifact_uri: str) -> str:
    """Extract parent Gemini Platform PipelineJob ID from a KFP artifact GCS URI."""
    if not isinstance(artifact_uri, str) or not artifact_uri.startswith("gs://"):
        return ""
    remainder = artifact_uri[5:].split("/", 1)
    if len(remainder) != 2:
        return ""
    parts = [p for p in remainder[1].split("/") if p]
    if (
        len(parts) >= 4
        and parts[-4].isdigit()
        and _PIPELINE_JOB_ID_RE.fullmatch(parts[-3]) is not None
    ):
        return parts[-3]
    return ""


def resolve_launcher_image(
    launcher_image: str = "",
    *,
    install_kfp_package: bool | None = None,
    allow_unpinned_fallback: bool = False,
    context_label: str = "Cloud Batch",
) -> tuple[str, bool, list[str] | None]:
    """Resolve air-gapped ``batch-launcher`` image and KFP component install settings."""
    raw_img = (launcher_image or "").strip()
    if raw_img == "python:3.13-slim":
        raise ValueError(
            "Unpinned 'python:3.13-slim' image is not permitted; use a pre-baked Artifact "
            "Registry batch-launcher image URI (or PINNED_FALLBACK_PYTHON_IMAGE with "
            "allow_unpinned_fallback=True for offline unit tests only)."
        )
    if not raw_img:
        if not allow_unpinned_fallback:
            raise ValueError(
                "BATCH_LAUNCHER_IMAGE must be set to a pre-baked Artifact Registry "
                f"batch-launcher image URI for {context_label} pipelines "
                "(pass allow_unpinned_fallback=True only for local unit tests)."
            )
        img = PINNED_FALLBACK_PYTHON_IMAGE
        is_fallback = True
    elif raw_img == PINNED_FALLBACK_PYTHON_IMAGE:
        if not allow_unpinned_fallback:
            raise ValueError(
                "Fallback base image PINNED_FALLBACK_PYTHON_IMAGE is not permitted when "
                f"allow_unpinned_fallback=False for {context_label} pipelines; configure a "
                "pre-baked Artifact Registry batch-launcher image URI."
            )
        img = raw_img
        is_fallback = True
    else:
        img = raw_img
        is_fallback = False
    install_kfp = is_fallback if install_kfp_package is None else bool(install_kfp_package)
    fallback_packages = (
        [
            "google-cloud-batch>=0.22.5",
            "google-cloud-logging>=3.12.0,<4.0.0",
            "google-cloud-storage>=3.0.0",
        ]
        if is_fallback
        else None
    )
    return img, install_kfp, fallback_packages


def promote_kfp_executor_to_pid1(component: Any) -> Any:
    """Promote ``python3`` to PID 1 in KFP's shell wrapper so SIGTERM reaches Python directly."""
    container_spec = getattr(
        getattr(component.component_spec, "implementation", None),
        "container",
        None,
    )
    if container_spec is not None and isinstance(getattr(container_spec, "command", None), list):
        container_spec.command = [
            part.replace(
                "\n_KFP_RUNTIME=true python3 -m kfp.dsl.executor_main",
                "\nexport _KFP_RUNTIME=true\nexec python3 -m kfp.dsl.executor_main",
            ).replace('&& "$0" "$@"', '&& exec "$0" "$@"')
            if isinstance(part, str)
            else part
            for part in container_spec.command
        ]
    return component


def submit_container_batch_job(
    *,
    project_id: str,
    region: str,
    zone: str,
    job_id: str,
    image_uri: str,
    mode: str,
    request_gcs_uri: str,
    machine_type: str,
    instance_template_url: str,
    hyperdisk_device_name: str = DEFAULT_HYPERDISK_DEVICE_NAME,
    hyperdisk_mount_path: str = DEFAULT_HYPERDISK_MOUNT_PATH,
    hyperdisk_read_ahead_kb: int = DEFAULT_HYPERDISK_READ_AHEAD_KB,
    diskless_core_mode: bool = False,
    container_db_mount: str = "/mnt/ref-db",
    is_gpu: bool = False,
    enable_flex_start: bool = False,
    max_run_duration_seconds: int = 14400,
    max_retry_count: int = 1,
    labels: dict[str, str] | None = None,
    service_account_email: str | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Submit a 2-runnable containerized Cloud Batch job with tuned read-only Hyperdisk ML mount."""
    from google.cloud import batch_v1alpha as batch_v1

    validate_gcp_identifiers(project_id, region, zone)
    clean_job_id = job_id.strip() if isinstance(job_id, str) else ""
    if not _BATCH_JOB_ID_RE.fullmatch(clean_job_id):
        raise ValueError(f"Invalid Cloud Batch job_id: {job_id!r}")
    job_id = clean_job_id

    clean_image = image_uri.strip() if isinstance(image_uri, str) else ""
    if (
        not clean_image
        or len(clean_image) > 512
        or any(ch.isspace() or ord(ch) < 32 for ch in clean_image)
        or ".." in clean_image
        or not _CONTAINER_IMAGE_URI_RE.fullmatch(clean_image)
    ):
        raise ValueError(
            f"Invalid Cloud Batch worker image_uri {image_uri!r}; expected an Artifact "
            "Registry (*-docker.pkg.dev) or GCR image URI."
        )
    image_uri = clean_image

    clean_project = project_id.strip()
    canonical_project = (
        _resolve_canonical_project_id(clean_project) if clean_project.isdigit() else clean_project
    )
    allowed_template_projects = {clean_project}
    if canonical_project:
        allowed_template_projects.add(canonical_project)

    clean_tmpl = instance_template_url.strip() if isinstance(instance_template_url, str) else ""
    tmpl_m = _INSTANCE_TEMPLATE_URL_RE.fullmatch(clean_tmpl)
    if not tmpl_m or tmpl_m.group(1) not in allowed_template_projects:
        raise ValueError(
            f"Invalid or cross-project instance_template_url {instance_template_url!r}; "
            f"must belong to project {project_id!r}."
        )
    instance_template_url = clean_tmpl

    validate_mount_path(hyperdisk_mount_path, "hyperdisk_mount_path")
    validate_mount_path(container_db_mount, "container_db_mount")
    if not diskless_core_mode:
        validate_device_name(hyperdisk_device_name, "hyperdisk_device_name")
    if mode not in ("msa", "af2"):
        raise ValueError(f"Invalid Cloud Batch runner mode {mode!r}; expected 'msa' or 'af2'.")
    parse_gcs_uri(request_gcs_uri)
    if (
        isinstance(max_run_duration_seconds, bool)
        or not isinstance(max_run_duration_seconds, int)
        or max_run_duration_seconds <= 0
    ):
        raise ValueError(
            f"max_run_duration_seconds must be a positive integer, got {max_run_duration_seconds!r}"
        )
    if (
        isinstance(max_retry_count, bool)
        or not isinstance(max_retry_count, int)
        or not (0 <= max_retry_count <= 10)
    ):
        raise ValueError(
            f"max_retry_count must be an integer between 0 and 10, got {max_retry_count!r}"
        )
    tune_script = build_hyperdisk_tune_script(
        hyperdisk_mount_path,
        device_name=hyperdisk_device_name,
        read_ahead_kb=hyperdisk_read_ahead_kb,
        diskless_core_mode=diskless_core_mode,
    )
    if not canonical_project or canonical_project.isdigit():
        raise ValueError(
            f"Cannot validate or derive service_account_email for numeric project {project_id!r}: "
            "failed to resolve canonical GCP project ID."
        )
    resolved_sa = (
        service_account_email or ""
    ).strip() or f"batch-msa-sa@{canonical_project}.iam.gserviceaccount.com"
    sa_m = _SA_EMAIL_RE.fullmatch(resolved_sa)
    if not sa_m or sa_m.group(1) != canonical_project:
        raise ValueError(
            f"Invalid or cross-project service_account_email {resolved_sa!r}; "
            f"must be a service account in project {canonical_project!r}."
        )

    batch_client = client if client is not None else batch_v1.BatchServiceClient()
    primary_machine = (machine_type or "n4-standard-8").strip().lower()

    r0 = batch_v1.Runnable(
        script=batch_v1.Runnable.Script(
            text=tune_script,
        )
    )
    r1 = batch_v1.Runnable(
        container=batch_v1.Runnable.Container(
            image_uri=image_uri,
            entrypoint="python3",
            commands=[
                "-m",
                "batch_runner.cli",
                "--mode",
                mode,
                "--request-gcs-uri",
                request_gcs_uri,
            ],
            volumes=[f"{hyperdisk_mount_path}:{container_db_mount}:ro"],
            options=CONTAINER_HARDENING_OPTIONS,
        ),
        environment=batch_v1.Environment(variables={"HOME": "/tmp"}),
    )

    task_volumes = (
        []
        if diskless_core_mode
        else [
            batch_v1.Volume(
                device_name=hyperdisk_device_name,
                mount_path=hyperdisk_mount_path,
                mount_options=list(READONLY_HYPERDISK_MOUNT_OPTIONS),
            )
        ]
    )

    task_spec = batch_v1.TaskSpec(
        runnables=[r0, r1],
        volumes=task_volumes,
        max_retry_count=max_retry_count,
        max_run_duration=f"{max_run_duration_seconds}s",
    )

    task_group = batch_v1.TaskGroup(
        task_spec=task_spec,
        task_count=1,
        parallelism=1,
    )

    instances = batch_v1.AllocationPolicy.InstancePolicyOrTemplate(
        instance_template=instance_template_url,
        install_gpu_drivers=bool(is_gpu),
    )
    allocation_policy = batch_v1.AllocationPolicy(
        instances=[instances],
        location=batch_v1.AllocationPolicy.LocationPolicy(allowed_locations=[f"zones/{zone}"]),
        service_account=batch_v1.ServiceAccount(email=resolved_sa),
    )
    if not is_gpu:
        allocation_policy.instance_flexibility_policy = build_instance_flexibility_policy(
            primary_machine
        )

    logs_policy = batch_v1.LogsPolicy(destination=batch_v1.LogsPolicy.Destination.CLOUD_LOGGING)

    merged_labels = {"submitted-by": "foldrun-agent", "task": f"batch-{mode}"}
    if enable_flex_start and is_gpu:
        merged_labels["scheduling"] = "flex-start"
    if labels:
        merged_labels.update(labels)

    job = batch_v1.Job(
        task_groups=[task_group],
        allocation_policy=allocation_policy,
        logs_policy=logs_policy,
        labels=sanitize_gcp_labels(merged_labels),
    )

    request = batch_v1.CreateJobRequest(
        parent=f"projects/{project_id}/locations/{region}",
        job_id=job_id,
        job=job,
    )
    created_job = batch_client.create_job(request=request)

    console_url = build_batch_console_url(project_id, region, job_id)
    raw_uid = getattr(created_job, "uid", None)
    job_uid = raw_uid.strip() if isinstance(raw_uid, str) else ""
    logs_url = (
        build_batch_logs_explorer_url(project_id, job_uid)
        if job_uid and _JOB_UID_RE.fullmatch(job_uid)
        else ""
    )
    return {
        "job_id": job_id,
        "job_name": created_job.name,
        "job_uid": job_uid,
        "console_url": console_url,
        "logs_url": logs_url,
        "machine_type": primary_machine,
    }


def cancel_batch_job(job_name: str, *, client: Any | None = None) -> bool:
    """Cancel a Cloud Batch job safely via ``CancelJobRequest``.

    Returns True if cancellation was requested, False if already terminal/NotFound/FailedPrecondition.
    """
    from google.api_core import exceptions as gexc
    from google.cloud import batch_v1alpha as batch_v1

    batch_client = client if client is not None else batch_v1.BatchServiceClient()
    try:
        batch_client.cancel_job(request=batch_v1.CancelJobRequest(name=job_name))
        logger.info("Requested cancellation of Cloud Batch job: %s", job_name)
        return True
    except (gexc.NotFound, gexc.FailedPrecondition) as exc:
        logger.info("Cloud Batch job %s already terminal or not found: %s", job_name, exc)
        return False


def extract_job_state_name(job: Any) -> str:
    """Extract normalized uppercase Cloud Batch job state name."""
    status = getattr(job, "status", None)
    state = getattr(status, "state", None)
    if state is None:
        return "STATE_UNSPECIFIED"
    name = getattr(state, "name", None)
    if isinstance(name, str) and name:
        return name
    if isinstance(state, int):
        try:
            from google.cloud import batch_v1alpha as batch_v1

            return batch_v1.JobStatus.State(state).name
        except (ValueError, ImportError):
            return str(state)
    return str(state).rsplit(".", 1)[-1]


def extract_allocated_machine_type(job: Any) -> str:
    """Extract the provisioned GCE machine type from ``job.status.task_groups`` when available."""
    status = getattr(job, "status", None)
    task_groups = getattr(status, "task_groups", None)
    if not task_groups:
        return ""
    values = task_groups.values() if hasattr(task_groups, "values") else ()
    for tg in values:
        instances = getattr(tg, "instances", None) or ()
        for inst in instances:
            mt = getattr(inst, "machine_type", None)
            if isinstance(mt, str) and mt.strip():
                return mt.strip().rsplit("/", 1)[-1]
    return ""


_extract_allocated_machine_type = extract_allocated_machine_type


def tail_batch_task_logs(project_id: str, job_uid: str, max_lines: int = 50) -> str:
    """Best-effort tail of the last ``max_lines`` Cloud Batch task log entries."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        logger.warning("Skipping Cloud Logging tail: invalid project_id=%r", project_id)
        return ""
    if not isinstance(job_uid, str) or not _JOB_UID_RE.fullmatch(job_uid):
        logger.warning("Skipping Cloud Logging tail: invalid job_uid=%r", job_uid)
        return ""
    try:
        from google.cloud import logging as cloud_logging

        log_client = cloud_logging.Client(project=project_id)
        log_filter = (
            f'logName="projects/{project_id}/logs/batch_task_logs" AND labels.job_uid="{job_uid}"'
        )
        entries = list(
            log_client.list_entries(
                filter_=log_filter,
                order_by=cloud_logging.DESCENDING,
                max_results=max_lines,
            )
        )
        entries.reverse()
        lines: list[str] = []
        for entry in entries:
            payload = getattr(entry, "payload", None)
            if payload is not None:
                lines.append(str(payload).rstrip())
        return "\n".join(lines)
    except Exception as exc:
        logger.warning("Could not tail Cloud Batch task logs for job_uid=%s: %s", job_uid, exc)
        return ""


def build_batch_job_metadata(
    project_id: str,
    region: str,
    batch_job_id: str,
    final_job: Any,
) -> dict[str, str]:
    """Build standard ``batch_job_*`` artifact metadata fields for a completed Cloud Batch job."""
    batch_job_uid = str(getattr(final_job, "uid", "") or "").strip()
    batch_console_url = build_batch_console_url(project_id, region, batch_job_id)
    try:
        batch_logs_url = (
            build_batch_logs_explorer_url(project_id, batch_job_uid) if batch_job_uid else ""
        )
    except ValueError:
        batch_logs_url = ""
    return {
        "batch_job_id": batch_job_id,
        "batch_job_uid": batch_job_uid,
        "batch_console_url": batch_console_url,
        "batch_logs_url": batch_logs_url,
    }


def get_transient_poll_errors() -> tuple[type[BaseException], ...]:
    """Return the tuple of transient GCP/network exceptions tolerated during Cloud Batch polling."""
    from google.api_core import exceptions as gexc

    return (
        gexc.ServiceUnavailable,
        gexc.DeadlineExceeded,
        gexc.InternalServerError,
        gexc.TooManyRequests,
        gexc.Aborted,
        ConnectionError,
        TimeoutError,
    )


def format_batch_job_failure(
    job: Any,
    *,
    job_name: str,
    state_name: str,
    project_id: str,
    max_log_lines: int = 50,
    console_url: str = "",
    logs_url: str = "",
    header_prefix: str = "Cloud Batch job",
    include_logs_url_fallback: bool = True,
    tail_fn: Callable[..., str] | None = None,
) -> str:
    """Format a diagnostic failure summary with console/logs URLs, status events, and tailed logs."""
    status = getattr(job, "status", None)
    raw_events = list(getattr(status, "status_events", None) or [])
    event_msgs = [str(getattr(ev, "description", ev)) for ev in raw_events[-10:]]
    raw_uid = getattr(job, "uid", None)
    job_uid = raw_uid.strip() if isinstance(raw_uid, str) else ""
    eff_logs_url = logs_url
    if not eff_logs_url and job_uid and _JOB_UID_RE.fullmatch(job_uid):
        eff_logs_url = build_batch_logs_explorer_url(project_id, job_uid)
    effective_tail = tail_fn if tail_fn is not None else tail_batch_task_logs
    tailed_logs = effective_tail(project_id, job_uid, max_lines=max_log_lines) if job_uid else ""
    details = [f"{header_prefix} {job_name} ended in state {state_name}."]
    if console_url:
        details.append(f"Batch Console: {console_url}")
    if eff_logs_url and include_logs_url_fallback:
        details.append(f"Batch Logs Explorer: {eff_logs_url}")
    if event_msgs:
        details.append("Status events:\n" + "\n".join(f"  - {m}" for m in event_msgs))
    if tailed_logs:
        details.append("Recent task logs:\n" + tailed_logs)
    elif eff_logs_url and include_logs_url_fallback:
        details.append(f"Recent task logs unavailable; inspect full worker logs at: {eff_logs_url}")
    return "\n".join(details)


def build_parent_cancel_checker(
    project_id: str,
    region: str,
    pipeline_job_id: str = "",
    custom_job_id: str = "",
    *,
    auth_session: Any | None = None,
) -> tuple[Callable[[], bool], Callable[[], None]]:
    """Build an SSRF-guarded Gemini Platform parent ``PipelineJob``/``CustomJob`` cancel poller.

    Returns ``(is_cancelled, close)`` callables. Fails open (returns ``False``) if ADC
    is unavailable or on transient HTTP errors so healthy jobs are never cancelled.
    """
    valid_proj = isinstance(project_id, str) and bool(_PROJECT_ID_RE.fullmatch(project_id))
    valid_reg = isinstance(region, str) and bool(_LOCATION_ID_RE.fullmatch(region))
    clean_pipeline_id = (
        pipeline_job_id.strip()
        if isinstance(pipeline_job_id, str)
        and _PIPELINE_JOB_ID_RE.fullmatch(pipeline_job_id.strip())
        else ""
    )
    clean_custom_id = (
        custom_job_id.strip()
        if isinstance(custom_job_id, str) and _NUMERIC_ID_RE.fullmatch(custom_job_id.strip())
        else ""
    )

    if not valid_proj or not valid_reg or (not clean_pipeline_id and not clean_custom_id):
        return (lambda: False), (lambda: None)

    session = auth_session
    owns_session = False
    if session is None:
        try:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            session = AuthorizedSession(creds)
            owns_session = True
        except Exception as exc:
            logger.debug("ADC unavailable for parent PipelineJob cancellation polling: %s", exc)
            return (lambda: False), (lambda: None)

    def _is_cancelled() -> bool:
        pipeline_definitive = False
        if clean_pipeline_id:
            try:
                url = (
                    f"https://{region}-aiplatform.googleapis.com/v1/"
                    f"projects/{project_id}/locations/{region}/pipelineJobs/{clean_pipeline_id}"
                )
                resp = session.get(url, timeout=10)
                if getattr(resp, "status_code", None) == 200:
                    state = (resp.json() or {}).get("state", "")
                    if state in ("PIPELINE_STATE_CANCELLING", "PIPELINE_STATE_CANCELLED"):
                        return True
                    if state:
                        pipeline_definitive = True
            except Exception as exc:
                logger.warning(
                    "Transient error checking parent PipelineJob %s state: %s",
                    clean_pipeline_id,
                    exc,
                )

        if not pipeline_definitive and clean_custom_id:
            try:
                url = (
                    f"https://{region}-aiplatform.googleapis.com/v1/"
                    f"projects/{project_id}/locations/{region}/customJobs/{clean_custom_id}"
                )
                resp = session.get(url, timeout=10)
                if getattr(resp, "status_code", None) == 200:
                    state = (resp.json() or {}).get("state", "")
                    if state in ("JOB_STATE_CANCELLING", "JOB_STATE_CANCELLED"):
                        return True
            except Exception as exc:
                logger.warning(
                    "Transient error checking parent CustomJob %s state: %s",
                    clean_custom_id,
                    exc,
                )
        return False

    def _close() -> None:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass

    return _is_cancelled, _close


def poll_batch_job(
    job_name: str,
    *,
    project_id: str,
    initial_interval: float = 15.0,
    max_interval: float = 30.0,
    timeout_seconds: float = 14400.0,
    queue_timeout_seconds: float | None = None,
    active_timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    parent_cancel_checker: Callable[[], bool] | None = None,
    client: Any | None = None,
    max_consecutive_poll_errors: int = 8,
    heartbeat_interval_seconds: float = 120.0,
    progress_gcs_uri: str | None = None,
    storage_client: Any | None = None,
    console_url: str = "",
    logs_url: str = "",
) -> Any:
    """Poll Cloud Batch job until SUCCEEDED or terminal failure/cancellation.

    Streams state transitions, deduplicated ``status_events``, selected machine type,
    periodic heartbeats, and incremental GCS worker milestones (``progress_gcs_uri``)
    with zero Cloud Logging read calls on the happy path. On terminal failure, tails
    the last 50 worker log lines and emits ``logger.error()`` before raising.

    When ``queue_timeout_seconds`` and/or ``active_timeout_seconds`` are supplied,
    queue/provisioning wait is tracked separately from active runtime so VM boot,
    image pulls, DWS queueing, and retries never cancel a healthy attempt early.
    """
    from google.cloud import batch_v1alpha as batch_v1

    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError(f"Invalid GCP project_id: {project_id!r}")
    batch_client = client if client is not None else batch_v1.BatchServiceClient()

    use_dual_budgets = queue_timeout_seconds is not None or active_timeout_seconds is not None
    eff_queue_timeout = float(
        queue_timeout_seconds if queue_timeout_seconds is not None else timeout_seconds
    )
    eff_active_timeout = float(
        active_timeout_seconds if active_timeout_seconds is not None else timeout_seconds
    )

    start_time = time.monotonic()
    last_poll_ts = start_time
    last_activity_ts = start_time
    queued_elapsed = 0.0
    active_elapsed = 0.0
    interval = max(0.01, float(initial_interval))
    cap_interval = max(interval, float(max_interval))
    heartbeat_interval = max(0.0, float(heartbeat_interval_seconds))

    transient_poll_errors = get_transient_poll_errors()
    consecutive_poll_errors = 0
    last_state_name = "QUEUED" if use_dual_budgets else "STATE_UNSPECIFIED"
    prev_logged_state: str | None = None
    seen_event_keys: set[tuple[str, str, str]] = set()
    logged_machine_type = ""
    progress_reader = (
        ProgressStreamReader(progress_gcs_uri, client=storage_client)
        if (progress_gcs_uri or "").strip()
        else None
    )
    job_terminal = False

    def _drain_progress() -> bool:
        if progress_reader is None:
            return False
        events = progress_reader.read_new_events()
        for ev in events:
            logger.info("%s", format_progress_event(ev))
        return bool(events)

    def _safe_cancel() -> None:
        try:
            cancel_batch_job(job_name, client=batch_client)
        except Exception as exc:
            logger.warning("Failed to cancel Cloud Batch job %s: %s", job_name, exc)

    def _advance_budget_and_wait(
        state_for_budget: str,
        *,
        cause: BaseException | None = None,
        now_ts: float | None = None,
    ) -> None:
        nonlocal last_poll_ts, queued_elapsed, active_elapsed, interval, job_terminal
        now_ts = time.monotonic() if now_ts is None else now_ts
        if use_dual_budgets:
            delta_s = max(0.0, now_ts - last_poll_ts)
            last_poll_ts = now_ts
            if state_for_budget in _QUEUE_STATES:
                queued_elapsed += delta_s
                if queued_elapsed >= eff_queue_timeout:
                    _safe_cancel()
                    job_terminal = True
                    err = TimeoutError(
                        f"Cloud Batch job {job_name} timed out waiting in state "
                        f"{state_for_budget} after {eff_queue_timeout:.0f}s."
                    )
                    if cause is not None:
                        raise err from cause
                    raise err
                remaining = eff_queue_timeout - queued_elapsed
            else:
                active_elapsed += delta_s
                if active_elapsed >= eff_active_timeout:
                    _safe_cancel()
                    job_terminal = True
                    err = TimeoutError(
                        f"Cloud Batch job {job_name} timed out after "
                        f"{eff_active_timeout:.0f}s active runtime."
                    )
                    if cause is not None:
                        raise err from cause
                    raise err
                remaining = eff_active_timeout - active_elapsed
        else:
            elapsed = now_ts - start_time
            if elapsed >= timeout_seconds:
                _safe_cancel()
                job_terminal = True
                err = TimeoutError(
                    f"Cloud Batch job {job_name} timed out after {timeout_seconds:.0f}s "
                    f"(last state: {state_for_budget})."
                )
                if cause is not None:
                    raise err from cause
                raise err
            remaining = timeout_seconds - elapsed

        wait_time = min(interval, max(0.0, remaining))
        if cancel_event is not None:
            if cancel_event.wait(timeout=wait_time):
                _safe_cancel()
                job_terminal = True
                cancel_err = RuntimeError(f"Cloud Batch job {job_name} cancelled")
                if cause is not None:
                    raise cancel_err from cause
                raise cancel_err
        else:
            time.sleep(wait_time)
        interval = min(cap_interval, interval * 1.5)

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _safe_cancel()
                job_terminal = True
                raise RuntimeError(f"Cloud Batch job {job_name} cancelled")

            if parent_cancel_checker is not None and parent_cancel_checker():
                logger.warning(
                    "Parent PipelineJob/CustomJob is cancelling/cancelled; cancelling Cloud Batch job %s",
                    job_name,
                )
                _safe_cancel()
                job_terminal = True
                raise RuntimeError(
                    "Cloud Batch job cancelled because parent PipelineJob was cancelled."
                )

            try:
                job = batch_client.get_job(request=batch_v1.GetJobRequest(name=job_name))
                consecutive_poll_errors = 0
            except transient_poll_errors as poll_exc:
                consecutive_poll_errors += 1
                logger.warning(
                    "Transient error polling Cloud Batch job %s (%d/%d): %s",
                    job_name,
                    consecutive_poll_errors,
                    max_consecutive_poll_errors,
                    poll_exc,
                )
                if consecutive_poll_errors >= max_consecutive_poll_errors:
                    raise
                _advance_budget_and_wait(last_state_name, cause=poll_exc)
                continue

            state_name = extract_job_state_name(job)
            last_state_name = state_name
            now_ts = time.monotonic()
            emitted_activity = False

            if state_name != prev_logged_state:
                logger.info(
                    "[batch-lifecycle] Cloud Batch job %s state: %s -> %s (elapsed=%.0fs)",
                    job_name,
                    prev_logged_state or "SUBMITTED",
                    state_name,
                    now_ts - start_time,
                )
                prev_logged_state = state_name
                emitted_activity = True

            allocated_machine = _extract_allocated_machine_type(job)
            if allocated_machine and allocated_machine != logged_machine_type:
                logger.info(
                    "[batch-lifecycle] Cloud Batch job %s selected machine_type=%s",
                    job_name,
                    allocated_machine,
                )
                logged_machine_type = allocated_machine
                emitted_activity = True

            status = getattr(job, "status", None)
            raw_events = list(getattr(status, "status_events", None) or [])
            for ev in raw_events:
                ev_time = str(getattr(ev, "event_time", "") or "")
                ev_type = str(getattr(ev, "type_", "") or "")
                ev_desc = str(getattr(ev, "description", ev) or "").strip()
                ev_key = (ev_time, ev_type, ev_desc)
                if ev_key in seen_event_keys:
                    continue
                seen_event_keys.add(ev_key)
                logger.info(
                    "[batch-lifecycle] Event [%s]: %s",
                    ev_type or "STATUS",
                    ev_desc,
                )
                emitted_activity = True

            if _drain_progress():
                emitted_activity = True

            if emitted_activity:
                last_activity_ts = now_ts

            if state_name == "SUCCEEDED":
                job_terminal = True
                logger.info(
                    "[batch-lifecycle] Cloud Batch job %s succeeded in %.1fs (machine_type=%s)",
                    job_name,
                    now_ts - start_time,
                    logged_machine_type or "unknown",
                )
                return job

            if state_name in TERMINAL_FAILURE_STATES:
                job_terminal = True
                failure_msg = format_batch_job_failure(
                    job,
                    job_name=job_name,
                    state_name=state_name,
                    project_id=project_id,
                    max_log_lines=50,
                    console_url=console_url,
                    logs_url=logs_url,
                    tail_fn=tail_batch_task_logs,
                )
                logger.error("%s", failure_msg)
                raise RuntimeError(failure_msg)

            if heartbeat_interval > 0 and (now_ts - last_activity_ts) >= heartbeat_interval:
                logger.info(
                    "[batch-lifecycle] Heartbeat: job=%s state=%s elapsed=%.0fs machine_type=%s",
                    job_name,
                    state_name,
                    now_ts - start_time,
                    logged_machine_type or "pending",
                )
                last_activity_ts = now_ts

            _advance_budget_and_wait(state_name, now_ts=now_ts)
    finally:
        if not job_terminal:
            _safe_cancel()


def run_container_batch_job(
    *,
    project_id: str,
    region: str,
    zone: str,
    job_id: str,
    image_uri: str,
    mode: str,
    request_gcs_uri: str,
    machine_type: str,
    instance_template_url: str,
    hyperdisk_device_name: str = DEFAULT_HYPERDISK_DEVICE_NAME,
    hyperdisk_mount_path: str = DEFAULT_HYPERDISK_MOUNT_PATH,
    hyperdisk_read_ahead_kb: int = DEFAULT_HYPERDISK_READ_AHEAD_KB,
    diskless_core_mode: bool = False,
    container_db_mount: str = "/mnt/ref-db",
    is_gpu: bool = False,
    enable_flex_start: bool = False,
    max_run_duration_seconds: int = 14400,
    max_retry_count: int = 1,
    queue_timeout_seconds: float = 3600.0,
    active_timeout_seconds: float | None = None,
    labels: dict[str, str] | None = None,
    service_account_email: str | None = None,
    parent_pipeline_job_id: str = "",
    parent_custom_job_id: str | None = None,
    initial_interval: float = 10.0,
    max_interval: float = 15.0,
    heartbeat_interval_seconds: float = 120.0,
    progress_gcs_uri: str | None = None,
    storage_client: Any | None = None,
    client: Any | None = None,
    auth_session: Any | None = None,
) -> tuple[str, Any]:
    """Submit, monitor with two-layer cancellation safety, and return ``(job_name, final_job)``."""
    from google.cloud import batch_v1alpha as batch_v1

    eff_active_timeout = (
        float(active_timeout_seconds)
        if active_timeout_seconds is not None
        else float((max_retry_count + 1) * max_run_duration_seconds + 1800)
    )
    resolved_custom_job_id = (
        parent_custom_job_id
        if parent_custom_job_id is not None
        else os.environ.get("CLOUD_ML_JOB_ID", "").strip()
    )

    merged_labels = dict(labels or {})
    if parent_pipeline_job_id:
        merged_labels.setdefault("pipeline-job-id", parent_pipeline_job_id)

    # Deadlock-free signal handling: handler ONLY sets cancel_event (never performs gRPC).
    cancel_event = threading.Event()
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    prev_sigint = None

    def _on_signal(_signum: int, _frame: Any) -> None:
        cancel_event.set()

    if is_main_thread:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    parent_cancel_checker, close_parent_session = build_parent_cancel_checker(
        project_id,
        region,
        pipeline_job_id=parent_pipeline_job_id,
        custom_job_id=resolved_custom_job_id,
        auth_session=auth_session,
    )
    batch_client = client if client is not None else batch_v1.BatchServiceClient()

    try:
        submitted = submit_container_batch_job(
            project_id=project_id,
            region=region,
            zone=zone,
            job_id=job_id,
            image_uri=image_uri,
            mode=mode,
            request_gcs_uri=request_gcs_uri,
            machine_type=machine_type,
            instance_template_url=instance_template_url,
            hyperdisk_device_name=hyperdisk_device_name,
            hyperdisk_mount_path=hyperdisk_mount_path,
            hyperdisk_read_ahead_kb=hyperdisk_read_ahead_kb,
            diskless_core_mode=diskless_core_mode,
            container_db_mount=container_db_mount,
            is_gpu=is_gpu,
            enable_flex_start=enable_flex_start,
            max_run_duration_seconds=max_run_duration_seconds,
            max_retry_count=max_retry_count,
            labels=merged_labels,
            service_account_email=service_account_email,
            client=batch_client,
        )
        job_name = submitted["job_name"]
        console_url = submitted.get("console_url") or ""
        logs_url = submitted.get("logs_url") or ""
        job_uid = submitted.get("job_uid") or ""
        logger.info(
            "Submitted Cloud Batch %s job: %s (uid=%s)\n"
            "  Batch Console: %s\n"
            "  Batch Logs Explorer: %s",
            mode,
            job_name,
            job_uid or "pending",
            console_url,
            logs_url or "unavailable",
        )

        final_job = poll_batch_job(
            job_name,
            project_id=project_id,
            initial_interval=initial_interval,
            max_interval=max_interval,
            queue_timeout_seconds=queue_timeout_seconds,
            active_timeout_seconds=eff_active_timeout,
            cancel_event=cancel_event,
            parent_cancel_checker=parent_cancel_checker,
            client=batch_client,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            progress_gcs_uri=progress_gcs_uri,
            storage_client=storage_client,
            console_url=console_url,
            logs_url=logs_url,
        )
        return job_name, final_job
    finally:
        close_parent_session()
        if is_main_thread:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
