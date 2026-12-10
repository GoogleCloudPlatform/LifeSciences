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

"""Model-agnostic configuration management."""

import logging
import os
from collections.abc import Callable
from typing import ClassVar

from dotenv import load_dotenv

logger = logging.getLogger(__name__)


class CoreConfig:
    """Model-agnostic configuration class for FoldRun tools."""

    _gpu_detection_cache: ClassVar[dict[tuple[Callable, str, str, bool], list[str]]] = {}
    _cpu_detection_cache: ClassVar[dict[tuple[str, str], dict[str, dict[str, float]]]] = {}

    @classmethod
    def clear_gpu_detection_cache(cls) -> None:
        """Clear the session-level GPU and CPU quota detection caches."""
        from foldrun_app.core.hardware import clear_region_quota_cache

        cls._gpu_detection_cache.clear()
        cls._cpu_detection_cache.clear()
        clear_region_quota_cache()

    def __init__(self, env_path: str | None = None):
        """
        Initialize configuration from environment variables.

        Args:
            env_path: Path to .env file (optional)
        """
        if env_path:
            load_dotenv(env_path)
        else:
            load_dotenv()

        self._validate()

    def _validate(self):
        """Validate required shared environment variables and execution backends.

        GCP_PROJECT_ID and GCP_REGION can be provided by Agent Runtime as
        GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION respectively.
        """
        storage_backend = self.storage_backend

        required_checks = {
            "GCP_PROJECT_ID": ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT"),
            "GCP_REGION": ("GCP_REGION", "GOOGLE_CLOUD_LOCATION"),
            "GCS_BUCKET_NAME": ("GCS_BUCKET_NAME",),
        }
        if storage_backend == "nfs":
            required_checks["FILESTORE_ID"] = ("FILESTORE_ID",)

        missing = []
        for name, alternatives in required_checks.items():
            if not any(os.getenv(var) for var in alternatives):
                missing.append(name)

        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        from foldrun_app.core.batch import (
            ensure_readonly_nfs_mount_options,
            parse_nfs_mount_options,
        )

        _ = self.nfs_read_ahead_kb
        raw_nfs_opts = os.getenv("NFS_MOUNT_OPTIONS")
        if raw_nfs_opts is not None:
            parse_nfs_mount_options(raw_nfs_opts)
        parse_nfs_mount_options(self.nfs_mount_options)
        ensure_readonly_nfs_mount_options(self.nfs_mount_options)

        logger.info("Configuration validation successful")

    @property
    def project_id(self) -> str:
        return os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""

    @property
    def region(self) -> str:
        reg = (
            os.getenv("GCP_REGION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "us-central1"
        ).strip()
        if reg.lower() == "global":
            return (os.getenv("GCP_REGION") or "us-central1").strip()
        return reg

    @property
    def zone(self) -> str:
        return (os.getenv("GCP_ZONE") or "").strip() or f"{self.region}-a"

    @property
    def bucket_name(self) -> str:
        return (os.getenv("GCS_BUCKET_NAME") or "").strip()

    @property
    def databases_bucket_name(self) -> str:
        """GCS bucket for genetic database backups (separate from pipeline bucket)."""
        return (os.getenv("GCS_DATABASES_BUCKET") or "").strip() or self.bucket_name

    def _resolve_sa_project_id(self) -> str:
        """Return a non-numeric GCP project ID suitable for IAM service account emails.

        Agent Runtime injects the numeric project number into ``GOOGLE_CLOUD_PROJECT``.
        GCP IAM service account emails always use the string project ID
        (``<sa>@<project-id>.iam.gserviceaccount.com``), never the numeric project number.
        """
        pid = self.project_id.strip()
        if not pid or not pid.isdigit():
            return pid

        # Fast path (zero RPCs): derive string project ID from sibling SA env vars.
        suffix = ".iam.gserviceaccount.com"
        for env_var in ("PIPELINES_SA_EMAIL", "AGENT_SA_EMAIL", "BATCH_MSA_SA_EMAIL"):
            candidate = (os.getenv(env_var) or "").strip()
            if "@" in candidate and candidate.endswith(suffix):
                domain_proj = candidate.split("@", 1)[1].removesuffix(suffix).strip()
                if domain_proj and not domain_proj.isdigit():
                    return domain_proj

        from foldrun_app.core.batch_templates import _resolve_gcp_project_id

        resolved = _resolve_gcp_project_id(pid)
        if resolved:
            return resolved
        raise ValueError(
            f"Cannot construct service account email from numeric GCP project number {pid!r}. "
            "Set GCP_PROJECT_ID or BATCH_MSA_SA_EMAIL / PIPELINES_SA_EMAIL explicitly."
        )

    @property
    def pipelines_sa_email(self) -> str:
        val = (os.getenv("PIPELINES_SA_EMAIL") or "").strip()
        return val or f"pipelines-sa@{self._resolve_sa_project_id()}.iam.gserviceaccount.com"

    @property
    def batch_msa_sa_email(self) -> str:
        """Dedicated least-privilege service account for Cloud Batch MSA/AF2 workers."""
        val = (os.getenv("BATCH_MSA_SA_EMAIL") or "").strip()
        return val or f"batch-msa-sa@{self._resolve_sa_project_id()}.iam.gserviceaccount.com"

    @property
    def filestore_id(self) -> str:
        return os.getenv("FILESTORE_ID") or ""

    @property
    def filestore_location(self) -> str:
        """Optional explicit Filestore location (region for REGIONAL/ENTERPRISE, zone for BASIC/ZONAL)."""
        return os.getenv("FILESTORE_LOCATION", "")

    @property
    def filestore_ip(self) -> str | None:
        return os.getenv("FILESTORE_IP")

    @property
    def filestore_network(self) -> str | None:
        return os.getenv("FILESTORE_NETWORK")

    @property
    def network_project_number(self) -> str | None:
        return os.getenv("NETWORK_PROJECT_NUMBER")

    @property
    def nfs_share(self) -> str:
        return os.getenv("NFS_SHARE", "/datasets")

    @property
    def nfs_mount_point(self) -> str:
        return os.getenv("NFS_MOUNT_POINT", "/mnt/nfs/foldrun")

    @property
    def viewer_url(self) -> str:
        """Cloud Run viewer service URL."""
        return os.getenv("FOLDRUN_VIEWER_URL", "")

    @property
    def dws_max_wait_hours(self) -> int:
        """Max hours DWS FLEX_START will wait per task for GPU provisioning."""
        return int(os.getenv("DWS_MAX_WAIT_HOURS", "168"))  # 7 days default

    @property
    def storage_backend(self) -> str:
        """Reference database storage backend ('nfs' in Phase 1)."""
        val = ((os.getenv("STORAGE_BACKEND") or "").strip() or "nfs").lower()
        allowed = {"nfs"}
        if val not in allowed:
            raise ValueError(f"Invalid STORAGE_BACKEND={val!r}. Allowed values: {sorted(allowed)}.")
        return val

    @property
    def nfs_mount_options(self) -> str:
        """Comma-separated NFSv3 mount options for Cloud Batch Filestore mounts."""
        default_opts = "vers=3,nconnect=7,rsize=1048576,wsize=524288,hard,timeo=600,retrans=3"
        return (os.getenv("NFS_MOUNT_OPTIONS") or "").strip() or default_opts

    @property
    def nfs_read_ahead_kb(self) -> int:
        """Linux BDI read_ahead_kb for tuned NFS mounts (bounded 128..65536)."""
        raw = os.getenv("NFS_READ_AHEAD_KB")
        if raw is None or not raw.strip():
            return 15360
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(
                f"Invalid NFS_READ_AHEAD_KB={raw!r}: expected an integer between 128 and 65536."
            ) from exc
        if not (128 <= val <= 65536):
            raise ValueError(
                f"Invalid NFS_READ_AHEAD_KB={val}: must be between 128 and 65536 inclusive."
            )
        return val

    @property
    def batch_launcher_image(self) -> str:
        """Artifact Registry image URI for lightweight KFP launcher/config components."""
        return (os.getenv("BATCH_LAUNCHER_IMAGE") or "").strip()

    @property
    def batch_container_image(self) -> str:
        """Optional GCE OS image family/URI override for Cloud Batch container worker VMs."""
        return (os.getenv("BATCH_CONTAINER_IMAGE") or "").strip()

    @property
    def subnet_id(self) -> str:
        """Optional explicit VPC subnet name or full resource path for Cloud Batch VMs."""
        return (os.getenv("SUBNET_ID") or "").strip()

    def detect_supported_gpus_cached(self, include_h100: bool = False) -> list[str]:
        """Detect supported GPUs once per (project_id, region, include_h100) per session."""
        from foldrun_app.core.hardware import detect_supported_gpus

        key = (detect_supported_gpus, self.project_id or "", self.region or "", bool(include_h100))
        if key in self._gpu_detection_cache:
            cached = list(self._gpu_detection_cache[key])
            logger.info(
                f"Using cached startup GPU quota detection for {self.project_id}/{self.region}: {cached}"
            )
            return cached

        detected = (
            detect_supported_gpus(self.project_id, self.region, include_h100=True)
            if include_h100
            else detect_supported_gpus(self.project_id, self.region)
        )
        self._gpu_detection_cache[key] = list(detected)
        return list(detected)

    @property
    def supported_gpus(self) -> list:
        """List of supported GPU types."""
        if hasattr(self, "_supported_gpus"):
            return self._supported_gpus

        # Default to all supported types if not explicitly configured
        default_gpus = "L4,A100,A100_80GB,RTX_PRO_6000"
        supported = os.getenv("AF2_SUPPORTED_GPUS", default_gpus)
        self._supported_gpus = [g.strip() for g in supported.split(",") if g.strip()]
        return self._supported_gpus

    def set_supported_gpus(self, gpus: list):
        """Update supported GPUs list (e.g. after auto-detection)."""
        logger.info(f"Updating supported GPUs to: {gpus}")
        self._supported_gpus = gpus

    @property
    def cpu_quotas(self) -> dict[str, dict[str, float]] | None:
        """Optional regional CPU quota map populated during startup auto-detection."""
        return getattr(self, "_cpu_quotas", None)

    def set_cpu_quotas(self, quotas: dict[str, dict[str, float]] | None) -> None:
        """Set regional CPU quota map for generation-compensated MSA fallback."""
        self._cpu_quotas = dict(quotas) if quotas is not None else None

    def detect_cpu_quotas_cached(self) -> dict[str, dict[str, float]]:
        """Detect regional CPU quotas once per (project_id, region) per session."""
        from foldrun_app.core.hardware import check_cpu_quota

        key = (self.project_id or "", self.region or "")
        if key in self._cpu_detection_cache:
            return dict(self._cpu_detection_cache[key])

        quotas = check_cpu_quota(self.project_id, self.region, use_cached=True)
        self._cpu_detection_cache[key] = dict(quotas)
        return dict(quotas)

    def resolve_msa_machine(self, default_machine: str = "n4-standard-8") -> str:
        """Resolve the CPU MSA machine type using the generation-compensated fallback ladder."""
        from foldrun_app.core.hardware import MSA_CPU_FALLBACK_LADDER, resolve_cpu_machine_type

        return resolve_cpu_machine_type(
            preferred=default_machine,
            candidates=MSA_CPU_FALLBACK_LADDER,
            cpu_quotas=self.cpu_quotas,
        )

    def to_dict(self) -> dict:
        """Convert configuration to dictionary."""
        return {
            "project_id": self.project_id,
            "region": self.region,
            "zone": self.zone,
            "bucket_name": self.bucket_name,
            "filestore_id": self.filestore_id,
            "supported_gpus": self.supported_gpus,
        }
