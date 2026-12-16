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
        """Validate required shared environment variables and Hyperdisk ML settings.

        GCP_PROJECT_ID and GCP_REGION can be provided by Agent Runtime as
        GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION respectively.
        """
        required_checks = {
            "GCP_PROJECT_ID": ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT"),
            "GCP_REGION": ("GCP_REGION", "GOOGLE_CLOUD_LOCATION"),
            "GCS_BUCKET_NAME": ("GCS_BUCKET_NAME",),
        }

        missing = []
        for name, alternatives in required_checks.items():
            if not any(os.getenv(var) for var in alternatives):
                missing.append(name)

        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        _ = self.hyperdisk_ml_disk_name
        _ = self.hyperdisk_ml_size_gb
        _ = self.hyperdisk_ml_throughput_mbps
        _ = self.hyperdisk_mount_point
        _ = self.hyperdisk_read_ahead_kb
        _ = self.allow_diskless_core_mode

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
    def vpc_network(self) -> str:
        """VPC network resource path or name for Cloud Batch worker VMs."""
        raw = (os.getenv("VPC_NETWORK") or "").strip() or (os.getenv("NETWORK_ID") or "").strip()
        if raw:
            return raw
        return (
            f"projects/{self.project_id}/global/networks/foldrun-network" if self.project_id else ""
        )

    @property
    def network_project_number(self) -> str | None:
        return os.getenv("NETWORK_PROJECT_NUMBER")

    @property
    def hyperdisk_ml_disk_name(self) -> str:
        """Optional explicit Zonal Hyperdisk ML disk name pin (RFC-1035)."""
        raw = (os.getenv("HYPERDISK_ML_DISK_NAME") or "").strip()
        if not raw:
            return ""
        from foldrun_app.core.hyperdisk import validate_hyperdisk_disk_name

        return validate_hyperdisk_disk_name(raw)

    @property
    def hyperdisk_ml_size_gb(self) -> int | str:
        """Hyperdisk ML capacity in GiB (4..65536) or ``'auto'`` (default: 2000)."""
        from foldrun_app.core.hyperdisk import parse_hyperdisk_size_gb

        return parse_hyperdisk_size_gb(
            os.getenv("HYPERDISK_ML_SIZE_GB"),
            label="HYPERDISK_ML_SIZE_GB",
        )

    @property
    def hyperdisk_ml_throughput_mbps(self) -> int:
        """Hyperdisk ML provisioned throughput in MiB/s (default: 1200)."""
        from foldrun_app.core.hyperdisk import (
            DEFAULT_HYPERDISK_THROUGHPUT_MBPS,
            MAX_HYPERDISK_THROUGHPUT_MBPS,
            MIN_HYPERDISK_THROUGHPUT_MBPS,
            validate_hyperdisk_sizing,
        )

        raw = os.getenv("HYPERDISK_ML_THROUGHPUT_MBPS")
        if raw is None or not raw.strip():
            val = DEFAULT_HYPERDISK_THROUGHPUT_MBPS
        else:
            try:
                val = int(raw.strip())
            except ValueError as exc:
                raise ValueError(
                    f"Invalid HYPERDISK_ML_THROUGHPUT_MBPS={raw!r}: expected an integer "
                    f"between {MIN_HYPERDISK_THROUGHPUT_MBPS} and {MAX_HYPERDISK_THROUGHPUT_MBPS}."
                ) from exc

        _, validated_tp = validate_hyperdisk_sizing(
            self.hyperdisk_ml_size_gb,
            val,
            throughput_label="HYPERDISK_ML_THROUGHPUT_MBPS",
        )
        return validated_tp

    @property
    def hyperdisk_mount_point(self) -> str:
        """Host mount path for Zonal Hyperdisk ML on Cloud Batch VMs."""
        from batch_runner.batch_launcher import validate_mount_path
        from foldrun_app.core.hyperdisk import HYPERDISK_MOUNT_POINT

        val = (os.getenv("HYPERDISK_MOUNT_POINT") or "").strip() or HYPERDISK_MOUNT_POINT
        return validate_mount_path(val, "HYPERDISK_MOUNT_POINT")

    @property
    def hyperdisk_read_ahead_kb(self) -> int:
        """Linux BDI/block-queue read_ahead_kb for Hyperdisk ML mounts (bounded 128..65536)."""
        from batch_runner.batch_launcher import (
            DEFAULT_HYPERDISK_READ_AHEAD_KB,
            MAX_HYPERDISK_READ_AHEAD_KB,
            MIN_HYPERDISK_READ_AHEAD_KB,
        )

        raw = os.getenv("HYPERDISK_READ_AHEAD_KB")
        if raw is None or not raw.strip():
            return DEFAULT_HYPERDISK_READ_AHEAD_KB
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(
                f"Invalid HYPERDISK_READ_AHEAD_KB={raw!r}: expected an integer between "
                f"{MIN_HYPERDISK_READ_AHEAD_KB} and {MAX_HYPERDISK_READ_AHEAD_KB}."
            ) from exc
        if not (MIN_HYPERDISK_READ_AHEAD_KB <= val <= MAX_HYPERDISK_READ_AHEAD_KB):
            raise ValueError(
                f"Invalid HYPERDISK_READ_AHEAD_KB={val}: must be between "
                f"{MIN_HYPERDISK_READ_AHEAD_KB} and {MAX_HYPERDISK_READ_AHEAD_KB} inclusive."
            )
        return val

    @property
    def allow_diskless_core_mode(self) -> bool:
        """Allow MSA jobs to run without an active Hyperdisk ML volume (weights-only core mode)."""
        raw = os.getenv("ALLOW_DISKLESS_CORE_MODE")
        if raw is None or not raw.strip():
            return False
        norm = raw.strip().lower()
        if norm in ("1", "true", "yes"):
            return True
        if norm in ("0", "false", "no"):
            return False
        raise ValueError(
            f"Invalid ALLOW_DISKLESS_CORE_MODE={raw!r}: expected a boolean "
            "('true'/'false', '1'/'0', or 'yes'/'no')."
        )

    @property
    def viewer_url(self) -> str:
        """Cloud Run viewer service URL."""
        return os.getenv("FOLDRUN_VIEWER_URL", "")

    @property
    def dws_max_wait_hours(self) -> int:
        """Max hours DWS FLEX_START will wait per task for GPU provisioning."""
        return int(os.getenv("DWS_MAX_WAIT_HOURS", "168"))  # 7 days default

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
            "vpc_network": self.vpc_network,
            "hyperdisk_ml_disk_name": self.hyperdisk_ml_disk_name,
            "supported_gpus": self.supported_gpus,
        }
