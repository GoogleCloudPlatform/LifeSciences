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

"""Shielded VM GCE InstanceTemplate creation and fail-closed invariant verification."""

import hashlib
import logging
import re
import uuid
from typing import Any

from foldrun_app.core.hardware import resolve_boot_disk_type
from foldrun_app.core.hyperdisk import (
    MAX_HYPERDISK_SIZE_GB,
    MIN_HYPERDISK_SIZE_GB,
    validate_hyperdisk_device_name,
    validate_hyperdisk_disk_name,
)

logger = logging.getLogger(__name__)

DEFAULT_BATCH_CONTAINER_IMAGE: str = "projects/debian-cloud/global/images/family/debian-12"
_DEFAULT_LEGACY_SOURCE_IMAGE: str = "projects/debian-cloud/global/images/family/debian-12"
_BUNDLED_GPU_PREFIXES: tuple[str, ...] = ("g2-", "a2-", "a3-", "g4-")

_NET_URL_RE = re.compile(
    r"^(?:https://www\.googleapis\.com/compute/v1/)?projects/([^/]+)/global/networks/([^/]+)$"
)
_SUBNET_URL_RE = re.compile(
    r"^(?:https://www\.googleapis\.com/compute/v1/)?projects/([^/]+)/regions/([^/]+)/subnetworks/([^/]+)$"
)
_SOURCE_IMAGE_RE = re.compile(
    r"^(?:https://www\.googleapis\.com/compute/v1/)?"
    r"projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/global/images/(?:family/)?[a-z0-9][a-z0-9-]{0,62}$"
)
_PROJECT_NUMBER_CACHE: dict[str, str] = {}


def _is_lssd_machine_type(machine_type: str) -> bool:
    """Return True if ``machine_type`` bundles Titanium Local SSDs natively (``*-lssd``)."""
    return (machine_type or "").strip().lower().endswith("-lssd")


def _truncate_template_name(prefix: str, suffix: str, max_len: int = 63) -> str:
    """Combine ``prefix`` and ``suffix`` ensuring total length <= ``max_len`` (RFC-1035)."""
    candidate = f"{prefix}{suffix}"
    if len(candidate) <= max_len:
        return candidate
    budget = max(1, max_len - len(suffix))
    trimmed = prefix[:budget].rstrip("-")
    return f"{trimmed}{suffix}"


def _resolve_gcp_project_id(
    project_number: str,
    *,
    region: str | None = None,
    subnetwork: str | None = None,
) -> str | None:
    """Resolve a numeric GCP project number to its canonical project ID (cached, fail-closed).

    Note: ``compute_v1.Project.id`` is Compute Engine's internal 64-bit resource ID,
    NOT the GCP project number. ``ProjectsClient.get(project=project_number).name``
    returns the canonical GCP project ID using only ``roles/compute.viewer``.
    Falls back to ``SubnetworksClient.get`` (works in locked-down Shared VPC host
    projects where only ``roles/compute.networkUser`` is granted on the target
    subnet) and ``resourcemanager_v3.ProjectsClient.get_project``.
    """
    if not project_number or not project_number.isdigit():
        return None
    if project_number in _PROJECT_NUMBER_CACHE:
        return _PROJECT_NUMBER_CACHE[project_number]

    try:
        from google.cloud import compute_v1

        client = compute_v1.ProjectsClient()
        proj = client.get(project=project_number)
        name = getattr(proj, "name", None)
        if isinstance(name, str) and name.strip() and not name.strip().isdigit():
            resolved = name.strip()
            _PROJECT_NUMBER_CACHE[project_number] = resolved
            return resolved
    except Exception:
        pass

    if region and subnetwork:
        try:
            from google.cloud import compute_v1

            sub_client = compute_v1.SubnetworksClient()
            sub = sub_client.get(project=project_number, region=region, subnetwork=subnetwork)
            self_link = getattr(sub, "self_link", None)
            if isinstance(self_link, str):
                m = _SUBNET_URL_RE.fullmatch(self_link.strip())
                if m and m.group(2) == region and m.group(3) == subnetwork:
                    host_id = m.group(1).strip()
                    if host_id and not host_id.isdigit():
                        _PROJECT_NUMBER_CACHE[project_number] = host_id
                        return host_id
        except Exception:
            pass

    try:
        from google.cloud import resourcemanager_v3

        rm_client = resourcemanager_v3.ProjectsClient()
        proj = rm_client.get_project(name=f"projects/{project_number}")
        proj_id = getattr(proj, "project_id", None)
        if isinstance(proj_id, str) and proj_id.strip() and not proj_id.strip().isdigit():
            resolved = proj_id.strip()
            _PROJECT_NUMBER_CACHE[project_number] = resolved
            return resolved
    except Exception:
        pass

    return None


def _host_projects_match(
    actual_proj: str,
    expected_proj: str,
    *,
    region: str | None = None,
    subnetwork: str | None = None,
) -> bool:
    """Return True if actual and expected GCE host project identifiers refer to the same project."""
    if not actual_proj or not expected_proj:
        return False
    if actual_proj == expected_proj:
        return True
    if actual_proj.isdigit() and not expected_proj.isdigit():
        return (
            _resolve_gcp_project_id(actual_proj, region=region, subnetwork=subnetwork)
            == expected_proj
        )
    if expected_proj.isdigit() and not actual_proj.isdigit():
        return (
            _resolve_gcp_project_id(expected_proj, region=region, subnetwork=subnetwork)
            == actual_proj
        )
    return False


def _template_nic_matches(existing: Any, network: str, subnet: str) -> bool:
    """Return True if an existing InstanceTemplate has exactly one NIC matching network/subnet/host project with no external IP."""
    props = getattr(existing, "properties", None)
    if props is None:
        return False
    nics = getattr(props, "network_interfaces", None)
    try:
        nic_list = list(nics) if nics is not None else []
    except TypeError:
        return False
    if len(nic_list) != 1:
        return False
    nic = nic_list[0]
    access_configs = getattr(nic, "access_configs", None)
    if access_configs is not None:
        try:
            if len(list(access_configs)) > 0:
                return False
        except TypeError:
            return False
    ipv6_access_configs = getattr(nic, "ipv6_access_configs", None)
    if ipv6_access_configs is not None:
        try:
            if len(list(ipv6_access_configs)) > 0:
                return False
        except TypeError:
            return False
    if bool(getattr(props, "can_ip_forward", False)):
        return False
    tags = getattr(props, "tags", None)
    if tags is not None:
        tag_items = getattr(tags, "items", None)
        if tag_items is not None:
            try:
                if len(list(tag_items)) > 0:
                    return False
            except TypeError:
                return False
    existing_net = getattr(nic, "network", None)
    existing_sub = getattr(nic, "subnetwork", None)
    if not isinstance(existing_net, str) or not isinstance(existing_sub, str):
        return False

    exp_net_m = _NET_URL_RE.fullmatch(network.strip())
    act_net_m = _NET_URL_RE.fullmatch(existing_net.strip())
    exp_sub_m = _SUBNET_URL_RE.fullmatch(subnet.strip())
    act_sub_m = _SUBNET_URL_RE.fullmatch(existing_sub.strip())
    if not (exp_net_m and act_net_m and exp_sub_m and act_sub_m):
        return False

    exp_net_proj, exp_net_name = exp_net_m.groups()
    act_net_proj, act_net_name = act_net_m.groups()
    exp_sub_proj, exp_sub_reg, exp_sub_name = exp_sub_m.groups()
    act_sub_proj, act_sub_reg, act_sub_name = act_sub_m.groups()

    if act_net_name != exp_net_name or act_sub_reg != exp_sub_reg or act_sub_name != exp_sub_name:
        return False
    if not _host_projects_match(
        act_net_proj, exp_net_proj, region=exp_sub_reg, subnetwork=exp_sub_name
    ):
        return False
    if not _host_projects_match(
        act_sub_proj, exp_sub_proj, region=exp_sub_reg, subnetwork=exp_sub_name
    ):
        return False
    return True


_MOCK_BOOKKEEPING_ATTRS: frozenset[str] = frozenset(
    {"method_calls", "call_args", "call_args_list", "mock_calls"}
)
_EMPTY_FIELD_VALUES: tuple[Any, ...] = (None, "", 0, False, [], {}, ())
_STAGE_DISK_ALLOWED_INIT_FIELDS: frozenset[str] = frozenset({"disk_type", "disk_size_gb"})
_KNOWN_INIT_PARAM_FIELDS: tuple[str, ...] = (
    "architecture",
    "description",
    "disk_name",
    "disk_size_gb",
    "disk_type",
    "enable_confidential_compute",
    "guest_os_features",
    "labels",
    "licenses",
    "on_update_action",
    "provisioned_iops",
    "provisioned_throughput",
    "replica_zones",
    "resource_manager_tags",
    "resource_policies",
    "source_image",
    "source_image_encryption_key",
    "source_snapshot",
    "source_snapshot_encryption_key",
    "storage_pool",
)


def resolve_default_batch_sa(
    project_id: str,
    *,
    sa_prefix: str = "batch-compute-sa",
    explicit_email: str | None = None,
) -> str:
    """Resolve an explicit Batch service account or derive ``<sa_prefix>@<canonical-project>.iam.gserviceaccount.com``."""
    cleaned = (explicit_email or "").strip()
    if cleaned:
        return cleaned
    sa_project_id = (
        (_resolve_gcp_project_id(project_id) or project_id) if project_id.isdigit() else project_id
    )
    return f"{sa_prefix}@{sa_project_id}.iam.gserviceaccount.com"


def _is_proto_plus_message(obj: Any) -> bool:
    """Return True if ``obj`` is a real proto-plus message (not a unittest.mock fake)."""
    if type(obj).__module__.startswith("unittest.mock"):
        return False
    pb = getattr(obj, "_pb", None)
    return pb is not None and callable(getattr(pb, "ListFields", None))


def _collect_nonempty_keys(mapping: dict[str, Any], *, skip_mock_attrs: bool = False) -> set[str]:
    """Return public keys from ``mapping`` whose values are not empty defaults."""
    return {
        k
        for k, v in mapping.items()
        if not k.startswith("_")
        and (not skip_mock_attrs or k not in _MOCK_BOOKKEEPING_ATTRS)
        and v not in _EMPTY_FIELD_VALUES
    }


def _populated_initialize_params_fields(init_p: Any) -> set[str]:
    """Return the set of populated field names on an ``AttachedDiskInitializeParams`` object."""
    if init_p is None:
        return set()
    if _is_proto_plus_message(init_p):
        return {fd.name for fd, _ in init_p._pb.ListFields()}
    if type(init_p).__module__.startswith("unittest.mock"):
        return _collect_nonempty_keys(vars(init_p), skip_mock_attrs=True) | _collect_nonempty_keys(
            getattr(init_p, "_mock_children", None) or {}, skip_mock_attrs=True
        )
    try:
        obj_vars = vars(init_p)
    except TypeError:
        obj_vars = {}
    if obj_vars:
        return _collect_nonempty_keys(obj_vars)
    return {
        k for k in _KNOWN_INIT_PARAM_FIELDS if getattr(init_p, k, None) not in _EMPTY_FIELD_VALUES
    }


def _has_populated_initialize_params(disk: Any) -> bool:
    """Return True if a GCE AttachedDisk carries any populated ``initialize_params`` fields.

    Real proto-plus ``AttachedDisk`` objects expose an empty ``AttachedDiskInitializeParams()``
    message where ``bool(init_p)`` is ``False`` rather than ``None``. Checking ``bool(init_p)``
    on proto-plus messages inspects all protobuf fields (catching tampered ``source_snapshot``,
    ``disk_name``, ``provisioned_throughput``, ``labels``, ``resource_policies``, etc.), while
    non-proto test fakes are checked across all populated attributes.
    """
    init_p = getattr(disk, "initialize_params", None)
    if init_p is None:
        return False
    if _is_proto_plus_message(init_p):
        return bool(init_p)
    return bool(_populated_initialize_params_fields(init_p))


def _norm_enum_name(val: Any) -> str:
    """Normalize a GCE enum or string field to its bare uppercase name."""
    return str(val or "").rsplit(".", 1)[-1].upper()


def _matches_disk_type(raw_disk_type: Any, expected_disk_type: str) -> bool:
    """Return True if ``raw_disk_type`` (bare or full URL) matches ``expected_disk_type``."""
    return (
        isinstance(raw_disk_type, str)
        and bool(raw_disk_type.strip())
        and raw_disk_type.strip().rsplit("/", 1)[-1].lower() == expected_disk_type.lower()
    )


def _matches_exact_int(val: Any, expected: int) -> bool:
    """Return True if ``val`` is an exact ``int`` (not ``bool``) equal to ``expected``."""
    return isinstance(val, int) and not isinstance(val, bool) and val == expected


def _boot_disk_matches(
    boot_disk: Any,
    expected_boot_disk_type: str,
    expected_disk_size_gb: int,
    expected_source_image: str,
) -> bool:
    """Verify boot disk flags, disk type, size, and source image URI."""
    if getattr(boot_disk, "source", None) not in (None, ""):
        return False
    if (
        getattr(boot_disk, "boot", None) is not True
        or getattr(boot_disk, "auto_delete", None) is not True
    ):
        return False
    init_params = getattr(boot_disk, "initialize_params", None)
    if init_params is None:
        return False
    if not _matches_disk_type(getattr(init_params, "disk_type", None), expected_boot_disk_type):
        return False
    if not _matches_exact_int(getattr(init_params, "disk_size_gb", None), expected_disk_size_gb):
        return False
    source_image = getattr(init_params, "source_image", None)
    if not isinstance(source_image, str) or not source_image.strip():
        return False
    prefix = "https://www.googleapis.com/compute/v1/"
    return source_image.strip().removeprefix(prefix) == expected_source_image.strip().removeprefix(
        prefix
    )


def _local_ssd_disk_matches(extra_disk: Any) -> bool:
    """Verify an ephemeral NVMe Local SSD scratch disk entry."""
    if getattr(extra_disk, "source", None) not in (None, ""):
        return False
    if (
        bool(getattr(extra_disk, "boot", False))
        or getattr(extra_disk, "auto_delete", None) is not True
    ):
        return False
    if (
        _norm_enum_name(getattr(extra_disk, "type_", "")) != "SCRATCH"
        or _norm_enum_name(getattr(extra_disk, "interface", "")) != "NVME"
    ):
        return False
    extra_init = getattr(extra_disk, "initialize_params", None)
    return _matches_disk_type(getattr(extra_init, "disk_type", None), "local-ssd")


def _stage_disk_matches(
    stage_disk: Any,
    expected_boot_disk_type: str,
    expected_scratch_disk_size_gb: int,
) -> bool:
    """Verify an ephemeral persistent ``db-stage`` download staging disk entry."""
    if getattr(stage_disk, "source", None) not in (None, ""):
        return False
    if (
        bool(getattr(stage_disk, "boot", False))
        or getattr(stage_disk, "auto_delete", None) is not True
    ):
        return False
    if (
        _norm_enum_name(getattr(stage_disk, "type_", "")) != "PERSISTENT"
        or _norm_enum_name(getattr(stage_disk, "mode", "")) != "READ_WRITE"
        or getattr(stage_disk, "device_name", None) != "db-stage"
    ):
        return False
    stage_init = getattr(stage_disk, "initialize_params", None)
    if stage_init is None:
        return False
    return (
        _matches_disk_type(getattr(stage_init, "disk_type", None), expected_boot_disk_type)
        and _matches_exact_int(
            getattr(stage_init, "disk_size_gb", None), expected_scratch_disk_size_gb
        )
        and _populated_initialize_params_fields(stage_init) <= _STAGE_DISK_ALLOWED_INIT_FIELDS
    )


def _attached_disk_matches(
    ref_disk: Any,
    expected_source: str,
    expected_device_name: str,
    expected_mode: str,
) -> bool:
    """Verify an attached persistent disk (e.g., Zonal Hyperdisk ML) with zero initialize_params."""
    if (
        bool(getattr(ref_disk, "boot", False))
        or getattr(ref_disk, "auto_delete", None) is not False
    ):
        return False
    if (
        _norm_enum_name(getattr(ref_disk, "type_", "")) != "PERSISTENT"
        or _norm_enum_name(getattr(ref_disk, "mode", "")) != expected_mode.upper()
        or getattr(ref_disk, "device_name", None) != expected_device_name
    ):
        return False
    actual_source = getattr(ref_disk, "source", None)
    if not isinstance(actual_source, str) or actual_source.strip() != expected_source:
        return False
    return not _has_populated_initialize_params(ref_disk)


def _template_boot_disk_matches(
    existing: Any,
    expected_boot_disk_type: str,
    *,
    expected_disk_size_gb: int = 50,
    expected_source_image: str = _DEFAULT_LEGACY_SOURCE_IMAGE,
    expected_ssd_count: int = 0,
    expected_scratch_disk_size_gb: int = 0,
    expected_attached_disk_source: str | None = None,
    expected_attached_disk_device_name: str = "ref-db",
    expected_attached_disk_mode: str = "READ_ONLY",
) -> bool:
    """Return True if an existing InstanceTemplate's disks match all expected categories (fail-closed)."""
    props = getattr(existing, "properties", None)
    if props is None:
        return False
    disks = getattr(props, "disks", None)
    try:
        disk_list = list(disks) if disks is not None else []
    except TypeError:
        return False

    has_scratch = expected_scratch_disk_size_gb > 0
    has_attached = bool(expected_attached_disk_source)
    expected_count = 1 + expected_ssd_count + (1 if has_scratch else 0) + (1 if has_attached else 0)
    if len(disk_list) != expected_count:
        return False

    if not _boot_disk_matches(
        disk_list[0], expected_boot_disk_type, expected_disk_size_gb, expected_source_image
    ):
        return False

    idx = 1
    for _ in range(expected_ssd_count):
        if not _local_ssd_disk_matches(disk_list[idx]):
            return False
        idx += 1

    if has_scratch:
        if not _stage_disk_matches(
            disk_list[idx], expected_boot_disk_type, expected_scratch_disk_size_gb
        ):
            return False
        idx += 1

    if has_attached and expected_attached_disk_source is not None:
        if not _attached_disk_matches(
            disk_list[idx],
            expected_attached_disk_source,
            expected_attached_disk_device_name,
            expected_attached_disk_mode,
        ):
            return False

    return True


def _template_metadata_matches(existing: Any) -> bool:
    """Return True only if an existing InstanceTemplate attaches no instance metadata items."""
    props = getattr(existing, "properties", None)
    if props is None:
        return False
    metadata = getattr(props, "metadata", None)
    if metadata is None:
        return True
    items = getattr(metadata, "items", None)
    if items is None:
        return True
    try:
        return len(list(items)) == 0
    except TypeError:
        return False


def _template_machine_and_accelerator_matches(
    existing: Any,
    *,
    expected_machine_type: str,
    accelerator_type: str | None = None,
    accelerator_count: int = 0,
) -> bool:
    """Verify machine_type and guest_accelerators match the requested template spec."""
    props = getattr(existing, "properties", None)
    if props is None:
        return False
    actual_mt = getattr(props, "machine_type", None)
    if (
        not isinstance(actual_mt, str)
        or not actual_mt.strip()
        or actual_mt.strip().rsplit("/", 1)[-1].lower() != expected_machine_type.strip().lower()
    ):
        return False

    raw_accels = getattr(props, "guest_accelerators", None)
    try:
        accel_list = list(raw_accels) if raw_accels is not None else []
    except TypeError:
        return False

    expects_guest_accel = bool(
        accelerator_count > 0
        and accelerator_type
        and not expected_machine_type.strip().lower().startswith(_BUNDLED_GPU_PREFIXES)
    )
    if not expects_guest_accel:
        return len(accel_list) == 0
    if len(accel_list) != 1:
        return False
    acc = accel_list[0]
    acc_type = getattr(acc, "accelerator_type", None)
    acc_cnt = getattr(acc, "accelerator_count", None)
    return (
        isinstance(acc_type, str)
        and acc_type.strip().rsplit("/", 1)[-1].lower() == accelerator_type.strip().lower()
        and isinstance(acc_cnt, int)
        and not isinstance(acc_cnt, bool)
        and acc_cnt == accelerator_count
    )


def _template_scheduling_matches(
    existing: Any,
    *,
    accelerator_count: int = 0,
    enable_flex_start: bool = False,
    expected_max_run_duration_seconds: int = 14400,
) -> bool:
    """Return True if an existing InstanceTemplate's Shielded VM and GPU scheduling match (fail-closed)."""
    if (
        not isinstance(accelerator_count, int)
        or isinstance(accelerator_count, bool)
        or accelerator_count < 0
    ):
        return False
    props = getattr(existing, "properties", None)
    if props is None:
        return False

    expected_secure_boot = accelerator_count == 0
    shielded = getattr(props, "shielded_instance_config", None)
    if shielded is None:
        return False
    if getattr(shielded, "enable_secure_boot", None) is not expected_secure_boot:
        return False
    if getattr(shielded, "enable_vtpm", None) is not True:
        return False
    if getattr(shielded, "enable_integrity_monitoring", None) is not True:
        return False

    sched = getattr(props, "scheduling", None)
    if accelerator_count > 0:
        if sched is None:
            return False
        actual_maint = getattr(sched, "on_host_maintenance", None)
        if not isinstance(actual_maint, str) or actual_maint.strip().upper() != "TERMINATE":
            return False

        actual_pm = getattr(sched, "provisioning_model", None)
        if enable_flex_start:
            if not isinstance(actual_pm, str) or actual_pm.strip().upper() != "FLEX_START":
                return False
            actual_term = getattr(sched, "instance_termination_action", None)
            if not isinstance(actual_term, str) or actual_term.strip().upper() != "DELETE":
                return False
            max_dur = getattr(sched, "max_run_duration", None)
            actual_secs = getattr(max_dur, "seconds", None)
            if (
                not isinstance(actual_secs, int)
                or isinstance(actual_secs, bool)
                or actual_secs != expected_max_run_duration_seconds
            ):
                return False
            res_aff = getattr(props, "reservation_affinity", None)
            actual_res = getattr(res_aff, "consume_reservation_type", None)
            if not isinstance(actual_res, str) or actual_res.strip().upper() != "NO_RESERVATION":
                return False
        else:
            if actual_pm is not None:
                if not isinstance(actual_pm, str):
                    return False
                if actual_pm.strip() and actual_pm.strip().upper() != "STANDARD":
                    return False
    elif sched is not None:
        actual_pm = getattr(sched, "provisioning_model", None)
        if actual_pm is not None:
            if not isinstance(actual_pm, str):
                return False
            if actual_pm.strip() and actual_pm.strip().upper() != "STANDARD":
                return False

    return True


def _template_service_account_matches(existing: Any, expected_service_account: str) -> bool:
    """Return True if an existing InstanceTemplate is bound exclusively to ``expected_service_account``."""
    props = getattr(existing, "properties", None)
    if props is None:
        return False
    sas = getattr(props, "service_accounts", None)
    try:
        sa_list = list(sas) if sas is not None else []
    except TypeError:
        return False
    if len(sa_list) != 1:
        return False
    actual_email = getattr(sa_list[0], "email", None)
    if not (isinstance(actual_email, str) and actual_email.strip() == expected_service_account):
        return False
    scopes = getattr(sa_list[0], "scopes", None)
    try:
        scope_list = list(scopes) if scopes is not None else []
    except TypeError:
        return False
    return scope_list == ["https://www.googleapis.com/auth/cloud-platform"]


def _instance_template_matches(
    existing: Any,
    *,
    network: str,
    subnet: str,
    expected_machine_type: str,
    expected_boot_disk_type: str,
    expected_disk_size_gb: int,
    expected_source_image: str,
    expected_ssd_count: int = 0,
    expected_scratch_disk_size_gb: int = 0,
    expected_attached_disk_source: str | None = None,
    expected_attached_disk_device_name: str = "ref-db",
    expected_attached_disk_mode: str = "READ_ONLY",
    accelerator_type: str | None = None,
    accelerator_count: int,
    enable_flex_start: bool,
    expected_service_account: str,
    expected_max_run_duration_seconds: int = 14400,
) -> bool:
    """Verify all security and topology invariants on a candidate GCE InstanceTemplate."""
    return (
        _template_nic_matches(existing, network, subnet)
        and _template_metadata_matches(existing)
        and _template_boot_disk_matches(
            existing,
            expected_boot_disk_type,
            expected_disk_size_gb=expected_disk_size_gb,
            expected_source_image=expected_source_image,
            expected_ssd_count=expected_ssd_count,
            expected_scratch_disk_size_gb=expected_scratch_disk_size_gb,
            expected_attached_disk_source=expected_attached_disk_source,
            expected_attached_disk_device_name=expected_attached_disk_device_name,
            expected_attached_disk_mode=expected_attached_disk_mode,
        )
        and _template_machine_and_accelerator_matches(
            existing,
            expected_machine_type=expected_machine_type,
            accelerator_type=accelerator_type,
            accelerator_count=accelerator_count,
        )
        and _template_scheduling_matches(
            existing,
            accelerator_count=accelerator_count,
            enable_flex_start=enable_flex_start,
            expected_max_run_duration_seconds=expected_max_run_duration_seconds,
        )
        and _template_service_account_matches(existing, expected_service_account)
    )


def get_or_create_instance_template(
    project_id: str,
    machine_type: str,
    network: str,
    subnet: str,
    local_ssd_count: int = 0,
    *,
    boot_disk_size_gb: int = 50,
    source_image: str = _DEFAULT_LEGACY_SOURCE_IMAGE,
    accelerator_type: str | None = None,
    accelerator_count: int = 0,
    enable_flex_start: bool = False,
    max_run_duration_seconds: int = 14400,
    service_account_email: str | None = None,
    attached_disk_source: str | None = None,
    attached_disk_device_name: str = "ref-db",
    attached_disk_mode: str = "READ_ONLY",
    scratch_disk_size_gb: int = 0,
) -> str:
    """Create/reuse a Shielded VM instance template. Returns self_link."""
    from google.api_core import exceptions as gexc
    from google.cloud import compute_v1

    if (
        not isinstance(accelerator_count, int)
        or isinstance(accelerator_count, bool)
        or accelerator_count < 0
    ):
        raise ValueError(
            f"accelerator_count must be a non-negative integer, got {accelerator_count!r}"
        )
    if not isinstance(source_image, str) or not _SOURCE_IMAGE_RE.fullmatch(source_image.strip()):
        raise ValueError(f"Invalid GCE source_image URI: {source_image!r}")
    source_image = source_image.strip()

    if (
        isinstance(scratch_disk_size_gb, bool)
        or not isinstance(scratch_disk_size_gb, int)
        or (
            scratch_disk_size_gb != 0
            and not (MIN_HYPERDISK_SIZE_GB <= scratch_disk_size_gb <= MAX_HYPERDISK_SIZE_GB)
        )
    ):
        raise ValueError(
            f"scratch_disk_size_gb must be 0 or an integer between "
            f"{MIN_HYPERDISK_SIZE_GB} and {MAX_HYPERDISK_SIZE_GB}, got {scratch_disk_size_gb!r}"
        )

    if attached_disk_mode not in ("READ_ONLY", "READ_WRITE"):
        raise ValueError(
            f"Invalid attached_disk_mode {attached_disk_mode!r}; expected 'READ_ONLY' or 'READ_WRITE'."
        )

    norm_attached_source: str | None = None
    if attached_disk_source is not None and attached_disk_source != "":
        norm_attached_source = validate_hyperdisk_disk_name(attached_disk_source)
        validate_hyperdisk_device_name(attached_disk_device_name)
        if scratch_disk_size_gb > 0 and attached_disk_device_name == "db-stage":
            raise ValueError(
                "attached_disk_device_name cannot be 'db-stage' when scratch_disk_size_gb > 0 "
                "(would collide with the ephemeral download staging disk device_name)."
            )

    boot_disk_type = resolve_boot_disk_type(machine_type, legacy_default="pd-balanced")
    uses_hyperdisk = boot_disk_type == "hyperdisk-balanced"
    effective_ssd_count = (
        0 if (_is_lssd_machine_type(machine_type) or uses_hyperdisk) else local_ssd_count
    )
    default_sa = resolve_default_batch_sa(project_id)
    resolved_sa = (service_account_email or "").strip() or default_sa

    hash_parts = f"{network}:{subnet}:{boot_disk_type}"
    if boot_disk_size_gb != 50 or source_image != _DEFAULT_LEGACY_SOURCE_IMAGE:
        hash_parts += f":{boot_disk_size_gb}:{source_image}"
    if accelerator_count > 0:
        hash_parts += (
            f":{accelerator_type or ''}:{accelerator_count}:"
            f"{'flex' if enable_flex_start else 'std'}:"
            f"{max_run_duration_seconds if enable_flex_start else 0}"
        )
    if resolved_sa != default_sa:
        hash_parts += f":{resolved_sa}"
    if norm_attached_source:
        hash_parts += (
            f":disk={norm_attached_source}:{attached_disk_device_name}:{attached_disk_mode}"
        )
    if scratch_disk_size_gb > 0:
        hash_parts += f":scratch={scratch_disk_size_gb}"

    net_hash = hashlib.sha256(hash_parts.encode()).hexdigest()[:8]
    name_prefix = f"foldrun-batch-{machine_type.replace('_', '-')}"
    if effective_ssd_count > 0:
        name_prefix += f"-{effective_ssd_count}ssd"
    if accelerator_count > 0:
        name_prefix += "-gpu-flex" if enable_flex_start else "-gpu"
    safe_name = _truncate_template_name(name_prefix, f"-{net_hash}")

    client = compute_v1.InstanceTemplatesClient()

    match_kwargs: dict[str, Any] = {
        "network": network,
        "subnet": subnet,
        "expected_machine_type": machine_type,
        "expected_boot_disk_type": boot_disk_type,
        "expected_disk_size_gb": boot_disk_size_gb,
        "expected_source_image": source_image,
        "expected_ssd_count": effective_ssd_count,
        "expected_scratch_disk_size_gb": scratch_disk_size_gb,
        "expected_attached_disk_source": norm_attached_source,
        "expected_attached_disk_device_name": attached_disk_device_name,
        "expected_attached_disk_mode": attached_disk_mode,
        "accelerator_type": accelerator_type,
        "accelerator_count": accelerator_count,
        "enable_flex_start": enable_flex_start,
        "expected_service_account": resolved_sa,
        "expected_max_run_duration_seconds": max_run_duration_seconds,
    }

    try:
        existing = client.get(project=project_id, instance_template=safe_name)
        if _instance_template_matches(existing, **match_kwargs):
            logger.info(f"Reusing instance template: {safe_name}")
            return existing.self_link
        replacement_suffix = hashlib.sha256(f"{safe_name}:{hash_parts}".encode()).hexdigest()[:6]
        replacement_name = _truncate_template_name(safe_name, f"-{replacement_suffix}")
        try:
            existing_replacement = client.get(
                project=project_id, instance_template=replacement_name
            )
            if _instance_template_matches(existing_replacement, **match_kwargs):
                logger.info(f"Reusing isolated replacement instance template: {replacement_name}")
                return existing_replacement.self_link
            safe_name = _truncate_template_name(safe_name, f"-{uuid.uuid4().hex[:6]}")
        except gexc.NotFound:
            safe_name = replacement_name
        logger.warning(
            f"Existing instance template has mismatched network/subnet, boot disk, Shielded VM, "
            f"scheduling, or service account; creating isolated replacement template {safe_name}."
        )
    except gexc.NotFound:
        pass

    template = compute_v1.InstanceTemplate()
    template.name = safe_name
    props = compute_v1.InstanceProperties()
    props.machine_type = machine_type

    disk = compute_v1.AttachedDisk()
    disk.auto_delete = True
    disk.boot = True
    init = compute_v1.AttachedDiskInitializeParams()
    init.source_image = source_image
    init.disk_type = boot_disk_type
    init.disk_size_gb = boot_disk_size_gb
    disk.initialize_params = init
    props.disks = [disk]

    for i in range(effective_ssd_count):
        scratch_disk = compute_v1.AttachedDisk()
        scratch_disk.type_ = "SCRATCH"
        scratch_disk.interface = "NVME"
        scratch_disk.auto_delete = True
        scratch_disk.device_name = f"local-ssd-{i}"
        init_ssd = compute_v1.AttachedDiskInitializeParams()
        init_ssd.disk_type = "local-ssd"
        scratch_disk.initialize_params = init_ssd
        props.disks.append(scratch_disk)

    if scratch_disk_size_gb > 0:
        stage_disk = compute_v1.AttachedDisk()
        stage_disk.boot = False
        stage_disk.auto_delete = True
        stage_disk.type_ = "PERSISTENT"
        stage_disk.mode = "READ_WRITE"
        stage_disk.device_name = "db-stage"
        stage_init = compute_v1.AttachedDiskInitializeParams()
        stage_init.disk_type = boot_disk_type
        stage_init.disk_size_gb = scratch_disk_size_gb
        stage_disk.initialize_params = stage_init
        props.disks.append(stage_disk)

    if norm_attached_source:
        ref_disk = compute_v1.AttachedDisk()
        ref_disk.boot = False
        ref_disk.auto_delete = False
        ref_disk.type_ = "PERSISTENT"
        ref_disk.mode = attached_disk_mode
        ref_disk.source = norm_attached_source
        ref_disk.device_name = attached_disk_device_name
        props.disks.append(ref_disk)

    nic = compute_v1.NetworkInterface()
    nic.network = network
    nic.subnetwork = subnet
    props.network_interfaces = [nic]

    shielded = compute_v1.ShieldedInstanceConfig()
    # Disable UEFI Secure Boot on GPU templates so install_gpu_drivers=True can load
    # NVIDIA kernel modules on Debian without UEFI signature rejection; keep vTPM & integrity.
    shielded.enable_secure_boot = accelerator_count == 0
    shielded.enable_vtpm = True
    shielded.enable_integrity_monitoring = True
    props.shielded_instance_config = shielded

    if accelerator_count > 0:
        if accelerator_type and not machine_type.strip().lower().startswith(_BUNDLED_GPU_PREFIXES):
            accel = compute_v1.AcceleratorConfig()
            accel.accelerator_type = accelerator_type
            accel.accelerator_count = accelerator_count
            props.guest_accelerators = [accel]

        sched = compute_v1.Scheduling()
        sched.on_host_maintenance = "TERMINATE"
        if enable_flex_start:
            sched.provisioning_model = "FLEX_START"
            sched.instance_termination_action = "DELETE"
            sched.max_run_duration = compute_v1.Duration(seconds=max_run_duration_seconds)
            res_aff = compute_v1.ReservationAffinity()
            res_aff.consume_reservation_type = "NO_RESERVATION"
            props.reservation_affinity = res_aff
        props.scheduling = sched

    sa = compute_v1.ServiceAccount()
    sa.email = resolved_sa
    sa.scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    props.service_accounts = [sa]

    template.properties = props

    logger.info(f"Creating instance template: {safe_name}")
    had_conflict = False
    try:
        op = client.insert(project=project_id, instance_template_resource=template)
        op.result()
    except gexc.Conflict:
        had_conflict = True
        logger.info(
            f"Instance template {safe_name} was created concurrently (HTTP 409); verifying invariants."
        )
    created = client.get(project=project_id, instance_template=safe_name)
    if had_conflict and not _instance_template_matches(created, **match_kwargs):
        isolated_name = _truncate_template_name(safe_name, f"-{uuid.uuid4().hex[:6]}")
        logger.warning(
            f"Concurrent instance template {safe_name} failed security/topology validation; "
            f"creating isolated replacement template {isolated_name}."
        )
        replacement_template = compute_v1.InstanceTemplate()
        replacement_template.name = isolated_name
        replacement_template.properties = props
        op = client.insert(project=project_id, instance_template_resource=replacement_template)
        op.result()
        created = client.get(project=project_id, instance_template=isolated_name)
        if not _instance_template_matches(created, **match_kwargs):
            raise RuntimeError(
                f"Isolated replacement instance template {isolated_name} failed security invariant verification."
            )
    return created.self_link
