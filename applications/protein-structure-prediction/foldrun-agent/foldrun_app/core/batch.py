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

"""Shared Cloud Batch job submission, Filestore/network resolution, and template helpers.

Provides NFS-mounted Batch job submission for database downloads and re-exports the
canonical container job helpers from ``batch_runner.batch_launcher`` as well as
Shielded VM template management from ``foldrun_app.core.batch_templates``.
"""

import logging
import os
from typing import Any

from google.cloud import batch_v1alpha as batch_v1

from batch_runner.batch_launcher import (
    BATCH_INSTANCE_SELECTIONS,
    CONTAINER_HARDENING_OPTIONS,
    DEFAULT_NFS_MOUNT_OPTIONS,
    DEFAULT_NFS_READ_AHEAD_KB,
    READONLY_NFS_HARDENING_OPTIONS,
    build_batch_console_url,
    build_batch_logs_explorer_url,
    build_instance_flexibility_policy,
    build_nfs_tune_script,
    cancel_batch_job,
    ensure_readonly_nfs_mount_options,
    parse_nfs_mount_options,
    poll_batch_job,
    submit_container_batch_job,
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
)
from foldrun_app.core.hardware import resolve_boot_disk_type

logger = logging.getLogger(__name__)

__all__ = [
    "BATCH_INSTANCE_SELECTIONS",
    "CONTAINER_HARDENING_OPTIONS",
    "DEFAULT_BATCH_CONTAINER_IMAGE",
    "DEFAULT_NFS_MOUNT_OPTIONS",
    "DEFAULT_NFS_READ_AHEAD_KB",
    "READONLY_NFS_HARDENING_OPTIONS",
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
    "build_instance_flexibility_policy",
    "build_nfs_tune_script",
    "cancel_batch_job",
    "ensure_readonly_nfs_mount_options",
    "filestore_location_candidates",
    "get_filestore_info",
    "get_filestore_instance",
    "get_or_create_instance_template",
    "get_project_number",
    "parse_nfs_mount_options",
    "poll_batch_job",
    "resolve_batch_network_and_subnet",
    "resolve_subnet",
    "submit_batch_job",
    "submit_container_batch_job",
]


def resolve_batch_network_and_subnet(
    project_id: str,
    region: str,
    filestore_network: str,
    subnet_name: str | None = None,
) -> tuple[str, str]:
    """Resolve canonical Cloud Batch ``(network, subnetwork)`` resource paths."""
    if not subnet_name:
        subnet_name = os.getenv("SUBNET_ID") or resolve_subnet(
            project_id, region, filestore_network
        )

    _compute_v1_prefix = "https://www.googleapis.com/compute/v1/"
    norm_network = filestore_network.strip().removeprefix(_compute_v1_prefix)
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


def filestore_location_candidates(
    location: str | None = None,
    region: str | None = None,
    zone: str | None = None,
) -> list[str]:
    """Ordered, de-duplicated Filestore locations to try.

    REGIONAL/ENTERPRISE instances live in a region and BASIC/ZONAL instances in
    a zone. An explicit FILESTORE_LOCATION wins. Otherwise the region is tried
    before the zone so both regional and zonal instances resolve automatically.
    """
    candidates: list[str] = []
    for loc in (location, region, zone):
        if loc and loc not in candidates:
            candidates.append(loc)
    return candidates


def get_filestore_instance(client, project_id: str, filestore_id: str, locations: list[str]):
    """Fetch a Filestore instance, trying each candidate location in order.

    Raises the last NotFound error if the instance is not found in any location.
    """
    from google.api_core import exceptions as gexc

    if not locations:
        raise ValueError("No Filestore location candidates provided")

    last_error: Exception | None = None
    for loc in locations:
        name = f"projects/{project_id}/locations/{loc}/instances/{filestore_id}"
        try:
            instance = client.get_instance(name=name)
            logger.info(f"Found Filestore instance {filestore_id} in {loc}")
            return instance
        except gexc.NotFound as e:
            logger.debug(f"Filestore {filestore_id} not found in {loc}")
            last_error = e
    assert last_error is not None
    raise last_error


def get_filestore_info(
    project_id: str,
    zone: str,
    filestore_id: str,
    filestore_ip: str | None = None,
    filestore_network: str | None = None,
    region: str | None = None,
    filestore_location: str | None = None,
    network_project_number: str | None = None,
):
    """Get Filestore IP and network, from env vars or Filestore API.

    The instance is looked up in ``filestore_location`` if set, otherwise in
    ``region`` (opt-in REGIONAL/ENTERPRISE tiers) and then ``zone`` (default
    BASIC_SSD and ZONAL/BASIC_HDD tiers).

    Returns:
        Tuple of (filestore_ip, filestore_network) where network is fully
        qualified as projects/{number}/global/networks/{name}.
    """
    if filestore_ip and filestore_network:
        return filestore_ip, filestore_network

    from google.cloud import filestore_v1

    client = filestore_v1.CloudFilestoreManagerClient()
    instance = get_filestore_instance(
        client,
        project_id,
        filestore_id,
        filestore_location_candidates(filestore_location, region, zone),
    )
    ip = instance.networks[0].ip_addresses[0]
    network = instance.networks[0].network

    parts = network.split("/")
    if len(parts) >= 5:
        network_project = parts[1]
        network_name = parts[4]
        if network_project.isdigit():
            network = f"projects/{network_project}/global/networks/{network_name}"
        elif network_project_number:
            network = f"projects/{network_project_number}/global/networks/{network_name}"
        else:
            try:
                net_project_number = get_project_number(network_project)
                network = f"projects/{net_project_number}/global/networks/{network_name}"
            except Exception as e:
                logger.warning(
                    f"Failed to get project number for {network_project}: {e}. Using project ID."
                )
                network = f"projects/{network_project}/global/networks/{network_name}"
    else:
        network_name = parts[-1]
        if network_project_number:
            proj_num = network_project_number
        else:
            try:
                proj_num = get_project_number(project_id)
            except Exception as e:
                logger.warning(
                    f"Failed to get project number for {project_id}: {e}. Using project ID."
                )
                proj_num = project_id
        network = f"projects/{proj_num}/global/networks/{network_name}"

    logger.info(f"Retrieved Filestore info: IP={ip}, Network={network}")
    return ip, network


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
            "Batch VMs need a subnet on the same VPC as Filestore."
        )
    return matching[0].name


def _build_lssd_mount_preamble(local_ssd_count: int) -> str:
    """Build an idempotent bash preamble that formats and mounts bundled ``-lssd`` NVMe disks.

    Only creates ``/mnt/scratch*`` when the underlying Titanium NVMe block device
    (``/dev/disk/by-id/google-local-nvme-ssd-N``) is present on the provisioned VM.
    If ``instance_flexibility_policy`` falls back to a non-``-lssd`` shape (such as
    ``n4-standard-4``), ``/mnt/scratch`` is left uncreated so the download script's
    ``if [ ! -d /mnt/scratch ]`` fallback symlinks ``/mnt/scratch`` to ``{dest}/scratch``
    on Filestore NFS.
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


def submit_batch_job(
    project_id: str,
    region: str,
    zone: str,
    job_id: str,
    script: str,
    machine_type: str,
    filestore_ip: str,
    filestore_network: str,
    nfs_share: str,
    nfs_mount: str,
    labels: dict[str, str] | None = None,
    subnet_name: str | None = None,
    local_ssd_count: int = 0,
    nfs_mount_options: str | list[str] | None = None,
) -> dict[str, Any]:
    """Submit a Cloud Batch job with NFS volume mount and Gen 3/4 InstanceFlexibilityPolicy.

    Returns dict with job_id, job_name, console_url, machine_type.
    """
    client = batch_v1.BatchServiceClient()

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

    runnable = batch_v1.Runnable()
    runnable.script = batch_v1.Runnable.Script()
    runnable.script.text = f"#!/bin/bash\n{lssd_preamble}{script}"

    task_spec = batch_v1.TaskSpec()
    task_spec.runnables = [runnable]
    task_spec.max_retry_count = 1
    task_spec.max_run_duration = "86400s"

    nfs_volume = batch_v1.Volume()
    nfs_volume.nfs = batch_v1.NFS()
    nfs_volume.nfs.server = filestore_ip
    nfs_volume.nfs.remote_path = nfs_share
    nfs_volume.mount_path = nfs_mount
    nfs_volume.mount_options = parse_nfs_mount_options(nfs_mount_options)

    volumes = [nfs_volume]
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
        filestore_network=filestore_network,
        subnet_name=subnet_name,
    )

    instance_template_url = get_or_create_instance_template(
        project_id=project_id,
        machine_type=primary_machine,
        network=batch_network,
        subnet=batch_subnet,
        local_ssd_count=template_ssd_count,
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
    sa_project_id = (
        (_resolve_gcp_project_id(project_id) or project_id) if project_id.isdigit() else project_id
    )
    sa = batch_v1.ServiceAccount()
    sa.email = f"batch-compute-sa@{sa_project_id}.iam.gserviceaccount.com"
    allocation_policy.service_account = sa

    logs_policy = batch_v1.LogsPolicy()
    logs_policy.destination = batch_v1.LogsPolicy.Destination.CLOUD_LOGGING

    job = batch_v1.Job()
    job.task_groups = [task_group]
    job.allocation_policy = allocation_policy
    job.logs_policy = logs_policy
    if labels:
        job.labels = labels

    request = batch_v1.CreateJobRequest(
        parent=f"projects/{project_id}/locations/{region}",
        job_id=job_id,
        job=job,
    )
    created_job = client.create_job(request=request)

    console_url = (
        f"https://console.cloud.google.com/batch/jobsDetail/regions/"
        f"{region}/jobs/{job_id}?project={project_id}"
    )

    return {
        "job_id": job_id,
        "job_name": created_job.name,
        "console_url": console_url,
        "machine_type": primary_machine,
    }
