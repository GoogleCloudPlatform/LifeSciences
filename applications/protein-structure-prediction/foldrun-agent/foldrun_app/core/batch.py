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

"""Shared Cloud Batch job submission, VPC/subnet resolution, and template helpers.

Provides Cloud Batch script job submission (for database downloads, MMseqs2 index
conversion, and Zonal Hyperdisk ML hydration) and re-exports the canonical container
job helpers from ``batch_runner.batch_launcher`` as well as Shielded VM template
management from ``foldrun_app.core.batch_templates``.
"""

import logging
import os
from typing import Any

from google.cloud import batch_v1alpha as batch_v1

from batch_runner.batch_launcher import (
    BATCH_INSTANCE_SELECTIONS,
    CONTAINER_HARDENING_OPTIONS,
    DEFAULT_HYPERDISK_DEVICE_NAME,
    DEFAULT_HYPERDISK_MOUNT_PATH,
    DEFAULT_HYPERDISK_READ_AHEAD_KB,
    READONLY_HYPERDISK_MOUNT_OPTIONS,
    build_batch_console_url,
    build_batch_logs_explorer_url,
    build_hyperdisk_tune_script,
    build_instance_flexibility_policy,
    cancel_batch_job,
    poll_batch_job,
    submit_container_batch_job,
    validate_device_name,
)
from batch_runner.batch_launcher import (
    extract_job_state_name as _extract_job_state_name,
)
from batch_runner.batch_launcher import (
    sanitize_gcp_labels as _sanitize_gcp_labels,
)
from batch_runner.batch_launcher import (
    tail_batch_task_logs as _tail_batch_task_logs,
)
from batch_runner.batch_launcher import (
    validate_mount_path as _validate_mount_path,
)
from foldrun_app.core.batch_templates import (
    _DEFAULT_LEGACY_SOURCE_IMAGE,
    _PROJECT_NUMBER_CACHE,
    DEFAULT_BATCH_CONTAINER_IMAGE,
    _host_projects_match,
    _instance_template_matches,
    _is_lssd_machine_type,
    _resolve_gcp_project_id,
    _template_boot_disk_matches,
    _template_machine_and_accelerator_matches,
    _template_metadata_matches,
    _template_nic_matches,
    _template_scheduling_matches,
    _template_service_account_matches,
    _truncate_template_name,
    get_or_create_instance_template,
    resolve_default_batch_sa,
)
from foldrun_app.core.hardware import resolve_boot_disk_type

logger = logging.getLogger(__name__)

__all__ = [
    "BATCH_INSTANCE_SELECTIONS",
    "CONTAINER_HARDENING_OPTIONS",
    "DEFAULT_BATCH_CONTAINER_IMAGE",
    "DEFAULT_HYPERDISK_DEVICE_NAME",
    "DEFAULT_HYPERDISK_MOUNT_PATH",
    "DEFAULT_HYPERDISK_READ_AHEAD_KB",
    "READONLY_HYPERDISK_MOUNT_OPTIONS",
    "_DEFAULT_LEGACY_SOURCE_IMAGE",
    "_PROJECT_NUMBER_CACHE",
    "_extract_job_state_name",
    "_host_projects_match",
    "_instance_template_matches",
    "_is_lssd_machine_type",
    "_resolve_gcp_project_id",
    "_sanitize_gcp_labels",
    "_tail_batch_task_logs",
    "_template_boot_disk_matches",
    "_template_machine_and_accelerator_matches",
    "_template_metadata_matches",
    "_template_nic_matches",
    "_template_scheduling_matches",
    "_template_service_account_matches",
    "_truncate_template_name",
    "_validate_mount_path",
    "build_batch_console_url",
    "build_batch_logs_explorer_url",
    "build_hyperdisk_tune_script",
    "build_instance_flexibility_policy",
    "cancel_batch_job",
    "get_or_create_instance_template",
    "get_project_number",
    "poll_batch_job",
    "resolve_batch_network_and_subnet",
    "resolve_default_batch_sa",
    "resolve_subnet",
    "submit_batch_job",
    "submit_container_batch_job",
    "validate_device_name",
]


def resolve_batch_network_and_subnet(
    project_id: str,
    region: str,
    vpc_network: str,
    subnet_name: str | None = None,
) -> tuple[str, str]:
    """Resolve canonical Cloud Batch ``(network, subnetwork)`` resource paths."""
    if not subnet_name:
        subnet_name = os.getenv("SUBNET_ID") or resolve_subnet(project_id, region, vpc_network)

    _compute_v1_prefix = "https://www.googleapis.com/compute/v1/"
    norm_network = vpc_network.strip().removeprefix(_compute_v1_prefix)
    norm_subnet = subnet_name.strip().removeprefix(_compute_v1_prefix)

    host_project = _extract_network_project(norm_network, project_id)
    if "global/networks/" in norm_network:
        batch_network = norm_network
    else:
        net_name = norm_network.split("/")[-1] if "/" in norm_network else norm_network
        batch_network = f"projects/{host_project}/global/networks/{net_name}"

    if norm_subnet.startswith("projects/") or "/subnetworks/" in norm_subnet:
        batch_subnet = norm_subnet
    else:
        batch_subnet = f"projects/{host_project}/regions/{region}/subnetworks/{norm_subnet}"

    return batch_network, batch_subnet


def get_project_number(project_id: str) -> str:
    """Get the GCP project number from the project ID."""
    from google.cloud import resourcemanager_v3

    client = resourcemanager_v3.ProjectsClient()
    project = client.get_project(name=f"projects/{project_id}")
    return project.name.split("/")[-1]


def _extract_network_project(network: str, default_project: str) -> str:
    """Extract the host project from a 'projects/<host>/global/networks/<vpc>' string."""
    if network and network.startswith("projects/") and "/global/networks/" in network:
        host = network.split("/", 2)[1]
        if host:
            return host
    return default_project


def resolve_subnet(project_id: str, region: str, network: str) -> str:
    """Find the subnet name for a VPC network in a given region."""
    from google.cloud import compute_v1

    host_project = _extract_network_project(network, project_id)
    vpc_name = network.split("/")[-1] if "/" in network else network
    subnets_client = compute_v1.SubnetworksClient()
    request = compute_v1.ListSubnetworksRequest(
        project=host_project,
        region=region,
    )
    matching = [
        s
        for s in subnets_client.list(request=request)
        if s.network.endswith(f"/networks/{vpc_name}")
    ]
    if not matching:
        raise RuntimeError(
            f"No subnets found for VPC '{vpc_name}' in {region}. "
            "Batch VMs require a subnet in the target VPC."
        )
    return matching[0].name


def _build_lssd_mount_preamble(local_ssd_count: int) -> str:
    """Build an idempotent bash preamble that formats and mounts bundled ``-lssd`` NVMe disks.

    Only creates ``/mnt/scratch*`` when the underlying Titanium NVMe block device
    (``/dev/disk/by-id/google-local-nvme-ssd-N``) is present on the provisioned VM.
    If ``instance_flexibility_policy`` falls back to a non-``-lssd`` shape,
    ``/mnt/scratch`` is left uncreated so downstream download scripts fall back to
    the ephemeral staging disk under ``/mnt/db-stage``.
    """
    if local_ssd_count <= 0:
        return ""
    lines = ["# Mount bundled Titanium Local SSDs (-lssd) if present and not already mounted"]
    for i in range(local_ssd_count):
        suffix = str(i) if i > 0 else ""
        mount_dir = f"/mnt/scratch{suffix}"
        lines.extend(
            [
                f"if ! mountpoint -q {mount_dir} 2>/dev/null; then",
                f"  _SSD_DEV=/dev/disk/by-id/google-local-nvme-ssd-{i}",
                '  if [ -b "$_SSD_DEV" ]; then',
                f"    mkdir -p {mount_dir}",
                '    mkfs.ext4 -F -q "$_SSD_DEV" >/dev/null 2>&1 || true',
                f'    mount "$_SSD_DEV" {mount_dir} 2>/dev/null || true',
                "  fi",
                "fi",
            ]
        )
    return "\n".join(lines) + "\n"


def _build_stage_disk_mount_preamble() -> str:
    """Build an idempotent bash preamble mounting ephemeral ``db-stage`` disk at ``/mnt/db-stage``."""
    return (
        "# Format (if needed) and mount ephemeral staging disk at /mnt/db-stage\n"
        "if ! mountpoint -q /mnt/db-stage 2>/dev/null; then\n"
        "  _STAGE_DEV=/dev/disk/by-id/google-db-stage\n"
        "  for _ in $(seq 1 30); do\n"
        '    [ -b "$_STAGE_DEV" ] && break\n'
        "    sleep 1\n"
        "  done\n"
        '  if [ ! -b "$_STAGE_DEV" ]; then\n'
        '    echo "ERROR: Ephemeral staging disk ${_STAGE_DEV} not found after 30s" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "  mkdir -p /mnt/db-stage || {\n"
        '    echo "ERROR: Failed to create staging mount directory /mnt/db-stage" >&2\n'
        "    exit 1\n"
        "  }\n"
        '  if ! blkid "$_STAGE_DEV" >/dev/null 2>&1; then\n'
        '    mkfs.ext4 -m 0 -F -q "$_STAGE_DEV" || {\n'
        '      echo "ERROR: Failed to format ephemeral staging disk ${_STAGE_DEV}" >&2\n'
        "      exit 1\n"
        "    }\n"
        "  fi\n"
        '  mount -o rw,noatime "$_STAGE_DEV" /mnt/db-stage || {\n'
        '    echo "ERROR: Failed to mount ephemeral staging disk ${_STAGE_DEV} at /mnt/db-stage" >&2\n'
        "    exit 1\n"
        "  }\n"
        "fi\n"
    )


def submit_batch_job(
    project_id: str,
    region: str,
    zone: str,
    job_id: str,
    script: str,
    machine_type: str,
    vpc_network: str,
    labels: dict[str, str] | None = None,
    subnet_name: str | None = None,
    local_ssd_count: int = 0,
    scratch_disk_size_gb: int = 0,
    attached_disk_source: str | None = None,
    attached_disk_device_name: str = DEFAULT_HYPERDISK_DEVICE_NAME,
    attached_disk_mode: str = "READ_ONLY",
    max_run_duration_seconds: int = 86400,
    max_retry_count: int = 1,
    client: Any | None = None,
) -> dict[str, Any]:
    """Submit a Cloud Batch script job with optional ephemeral scratch or Hyperdisk ML attachment.

    Used for database downloads (staging on ephemeral ``hyperdisk-balanced``), MMseqs2
    index conversions (Titanium NVMe RAID-0), and Zonal Hyperdisk ML hydration.

    Returns dict with ``job_id``, ``job_name``, ``job_uid``, ``console_url``, ``logs_url``,
    and ``machine_type``.
    """
    batch_client = client if client is not None else batch_v1.BatchServiceClient()

    primary_machine = (machine_type or "n4-standard-2").strip().lower()
    uses_hyperdisk = (
        resolve_boot_disk_type(primary_machine, legacy_default="pd-balanced")
        == "hyperdisk-balanced"
    )
    template_ssd_count = (
        0 if (_is_lssd_machine_type(primary_machine) or uses_hyperdisk) else local_ssd_count
    )
    lssd_mount_count = (
        local_ssd_count
        if local_ssd_count > 0
        else (1 if _is_lssd_machine_type(primary_machine) else 0)
    )
    lssd_preamble = (
        _build_lssd_mount_preamble(lssd_mount_count)
        if lssd_mount_count > 0 and template_ssd_count == 0
        else ""
    )
    stage_preamble = _build_stage_disk_mount_preamble() if scratch_disk_size_gb > 0 else ""

    script_body = script
    if script_body.startswith("#!/bin/bash\n"):
        script_body = script_body[len("#!/bin/bash\n") :]

    runnable = batch_v1.Runnable()
    runnable.script = batch_v1.Runnable.Script()
    runnable.script.text = f"#!/bin/bash\n{stage_preamble}{lssd_preamble}{script_body}"

    task_spec = batch_v1.TaskSpec()
    task_spec.runnables = [runnable]
    task_spec.max_retry_count = max_retry_count
    task_spec.max_run_duration = f"{max_run_duration_seconds}s"

    volumes: list[Any] = []
    for i in range(template_ssd_count):
        ssd_volume = batch_v1.Volume()
        ssd_volume.device_name = f"local-ssd-{i}"
        mount_suffix = str(i) if i > 0 else ""
        ssd_volume.mount_path = f"/mnt/scratch{mount_suffix}"
        volumes.append(ssd_volume)
    task_spec.volumes = volumes

    task_group = batch_v1.TaskGroup()
    task_group.task_spec = task_spec
    task_group.task_count = 1
    task_group.parallelism = 1

    batch_network, batch_subnet = resolve_batch_network_and_subnet(
        project_id=project_id,
        region=region,
        vpc_network=vpc_network,
        subnet_name=subnet_name,
    )

    instance_template_url = get_or_create_instance_template(
        project_id=project_id,
        machine_type=primary_machine,
        network=batch_network,
        subnet=batch_subnet,
        local_ssd_count=template_ssd_count,
        scratch_disk_size_gb=scratch_disk_size_gb,
        attached_disk_source=attached_disk_source,
        attached_disk_device_name=attached_disk_device_name,
        attached_disk_mode=attached_disk_mode,
    )

    instances = batch_v1.AllocationPolicy.InstancePolicyOrTemplate()
    instances.instance_template = instance_template_url

    allocation_policy = batch_v1.AllocationPolicy()
    allocation_policy.instances = [instances]
    allocation_policy.instance_flexibility_policy = build_instance_flexibility_policy(
        primary_machine
    )
    allocation_policy.location = batch_v1.AllocationPolicy.LocationPolicy()
    allocation_policy.location.allowed_locations = [f"zones/{zone}"]

    # Match the service account from the instance template to avoid mismatch error
    sa = batch_v1.ServiceAccount()
    sa.email = resolve_default_batch_sa(project_id)
    allocation_policy.service_account = sa

    logs_policy = batch_v1.LogsPolicy()
    logs_policy.destination = batch_v1.LogsPolicy.Destination.CLOUD_LOGGING

    job = batch_v1.Job()
    job.task_groups = [task_group]
    job.allocation_policy = allocation_policy
    job.logs_policy = logs_policy
    if labels:
        job.labels = _sanitize_gcp_labels(labels)

    request = batch_v1.CreateJobRequest(
        parent=f"projects/{project_id}/locations/{region}",
        job_id=job_id,
        job=job,
    )
    created_job = batch_client.create_job(request=request)

    console_url = build_batch_console_url(project_id, region, job_id)
    raw_uid = getattr(created_job, "uid", None)
    job_uid = raw_uid.strip() if isinstance(raw_uid, str) else ""
    logs_url = ""
    if job_uid:
        try:
            logs_url = build_batch_logs_explorer_url(project_id, job_uid)
        except ValueError:
            logs_url = ""

    return {
        "job_id": job_id,
        "job_name": created_job.name,
        "job_uid": job_uid,
        "console_url": console_url,
        "logs_url": logs_url,
        "machine_type": primary_machine,
        "instance_template_url": instance_template_url,
    }
