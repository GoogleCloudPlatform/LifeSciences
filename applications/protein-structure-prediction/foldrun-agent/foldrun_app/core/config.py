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
        """Validate required shared environment variables.

        GCP_PROJECT_ID and GCP_REGION can be provided by Agent Runtime as
        GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION respectively.
        """
        required_checks = {
            "GCP_PROJECT_ID": ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT"),
            "GCP_REGION": ("GCP_REGION", "GOOGLE_CLOUD_LOCATION"),
            "GCS_BUCKET_NAME": ("GCS_BUCKET_NAME",),
            "FILESTORE_ID": ("FILESTORE_ID",),
        }

        missing = []
        for name, alternatives in required_checks.items():
            if not any(os.getenv(var) for var in alternatives):
                missing.append(name)

        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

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
        return os.getenv("GCP_ZONE") or f"{self.region}-a"

    @property
    def bucket_name(self) -> str:
        return os.getenv("GCS_BUCKET_NAME") or ""

    @property
    def databases_bucket_name(self) -> str:
        """GCS bucket for genetic database backups (separate from pipeline bucket)."""
        return os.getenv("GCS_DATABASES_BUCKET") or self.bucket_name

    @property
    def pipelines_sa_email(self) -> str:
        return os.getenv(
            "PIPELINES_SA_EMAIL", f"pipelines-sa@{self.project_id}.iam.gserviceaccount.com"
        )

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
