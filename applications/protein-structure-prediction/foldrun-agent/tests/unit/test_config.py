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

"""Tests for CoreConfig and AF2 Config classes."""

import os

import pytest
from dotenv import dotenv_values

from foldrun_app.models.af2.config import Config

# Load expected values from the same .env.test used by fixtures
_TEST_ENV_PATH = os.path.join(os.path.dirname(__file__), "..", ".env.test")
_EXPECTED = dotenv_values(_TEST_ENV_PATH)


class TestConfig:
    """Tests for Config initialization and properties."""

    def test_config_loads_from_env(self, mock_env_vars):
        """Valid env vars create Config successfully."""
        config = Config()
        assert config.project_id == _EXPECTED["GCP_PROJECT_ID"]
        assert config.region == _EXPECTED["GCP_REGION"]
        assert config.bucket_name == _EXPECTED["GCS_BUCKET_NAME"]
        assert config.vpc_network == _EXPECTED["VPC_NETWORK"]

    def test_config_missing_required_vars(self, monkeypatch):
        """Missing required vars raises ValueError."""
        for var in [
            "GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "GCP_REGION",
            "GOOGLE_CLOUD_LOCATION",
            "GCS_BUCKET_NAME",
            "ALPHAFOLD_COMPONENTS_IMAGE",
        ]:
            monkeypatch.delenv(var, raising=False)

        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        with pytest.raises(ValueError, match="Missing required environment variables"):
            Config()

    def test_config_default_values(self, mock_env_vars, monkeypatch):
        """Config uses correct Hyperdisk ML and VPC defaults for optional vars."""
        for var in (
            "GCP_ZONE",
            "VPC_NETWORK",
            "NETWORK_ID",
            "HYPERDISK_ML_DISK_NAME",
            "HYPERDISK_ML_SIZE_GB",
            "HYPERDISK_ML_THROUGHPUT_MBPS",
            "HYPERDISK_MOUNT_POINT",
            "HYPERDISK_READ_AHEAD_KB",
            "ALLOW_DISKLESS_CORE_MODE",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        config = Config()
        assert config.zone == "us-central1-a"
        assert (
            config.vpc_network
            == f"projects/{_EXPECTED['GCP_PROJECT_ID']}/global/networks/foldrun-network"
        )
        assert config.hyperdisk_ml_disk_name == ""
        assert config.hyperdisk_ml_size_gb == 2000
        assert config.hyperdisk_ml_throughput_mbps == 1200
        assert config.hyperdisk_mount_point == "/mnt/disks/ref-db"
        assert config.hyperdisk_read_ahead_kb == 4096
        assert config.allow_diskless_core_mode is False

    def test_config_removes_filestore_and_nfs_properties(self, mock_env_vars):
        """Phase 2 hard cut removes all legacy Filestore/NFS/storage_backend properties."""
        config = Config()
        for removed_attr in (
            "storage_backend",
            "filestore_id",
            "filestore_location",
            "filestore_ip",
            "filestore_network",
            "nfs_share",
            "nfs_mount_point",
            "nfs_mount_options",
            "nfs_read_ahead_kb",
        ):
            assert not hasattr(config, removed_attr), (
                f"Stale attribute still present: {removed_attr}"
            )

    def test_config_supported_gpus_default(self, mock_env_vars, monkeypatch):
        """Default supported GPUs list."""
        monkeypatch.delenv("AF2_SUPPORTED_GPUS", raising=False)
        config = Config()
        assert config.supported_gpus == ["L4", "A100", "A100_80GB", "RTX_PRO_6000"]

    def test_config_supported_gpus_custom(self, mock_env_vars, monkeypatch):
        """Custom AF2_SUPPORTED_GPUS env var."""
        monkeypatch.setenv("AF2_SUPPORTED_GPUS", "L4,A100")
        config = Config()
        assert config.supported_gpus == ["L4", "A100"]

    def test_config_set_supported_gpus(self, mock_env_vars):
        """set_supported_gpus() updates the GPU list."""
        config = Config()
        config.set_supported_gpus(["A100"])
        assert config.supported_gpus == ["A100"]

    def test_config_to_dict(self, mock_env_vars):
        """to_dict() returns expected Phase 2 keys without filestore_id."""
        config = Config()
        d = config.to_dict()
        expected_keys = {
            "project_id",
            "region",
            "zone",
            "bucket_name",
            "vpc_network",
            "hyperdisk_ml_disk_name",
            "base_image",
            "viewer_url",
            "supported_gpus",
        }
        assert set(d.keys()) == expected_keys
        assert d["project_id"] == _EXPECTED["GCP_PROJECT_ID"]
        assert d["bucket_name"] == _EXPECTED["GCS_BUCKET_NAME"]
        assert d["vpc_network"] == _EXPECTED["VPC_NETWORK"]

    def test_pipelines_sa_email_explicit(self, mock_env_vars, monkeypatch):
        """Explicit PIPELINES_SA_EMAIL env var is used as-is."""
        monkeypatch.setenv("PIPELINES_SA_EMAIL", "custom-sa@my-project.iam.gserviceaccount.com")
        config = Config()
        assert config.pipelines_sa_email == "custom-sa@my-project.iam.gserviceaccount.com"

    def test_pipelines_sa_email_fallback(self, mock_env_vars, monkeypatch):
        """pipelines_sa_email falls back to pipelines-sa@{project_id}.iam.gserviceaccount.com."""
        monkeypatch.delenv("PIPELINES_SA_EMAIL", raising=False)
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        config = Config()
        expected = f"pipelines-sa@{_EXPECTED['GCP_PROJECT_ID']}.iam.gserviceaccount.com"
        assert config.pipelines_sa_email == expected

    def test_hyperdisk_and_batch_defaults(self, mock_env_vars, monkeypatch):
        """Hyperdisk ML and batch optional env vars resolve cleanly to Phase 2 defaults."""
        for var in (
            "HYPERDISK_ML_DISK_NAME",
            "HYPERDISK_ML_SIZE_GB",
            "HYPERDISK_ML_THROUGHPUT_MBPS",
            "HYPERDISK_MOUNT_POINT",
            "HYPERDISK_READ_AHEAD_KB",
            "ALLOW_DISKLESS_CORE_MODE",
            "BATCH_LAUNCHER_IMAGE",
            "BATCH_CONTAINER_IMAGE",
            "SUBNET_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        config = Config()
        assert config.hyperdisk_ml_disk_name == ""
        assert config.hyperdisk_ml_size_gb == 2000
        assert config.hyperdisk_ml_throughput_mbps == 1200
        assert config.hyperdisk_mount_point == "/mnt/disks/ref-db"
        assert config.hyperdisk_read_ahead_kb == 4096
        assert config.allow_diskless_core_mode is False
        assert config.batch_launcher_image == ""
        assert config.batch_container_image == ""
        assert config.subnet_id == ""

    def test_explicit_hyperdisk_and_batch_overrides(self, mock_env_vars, monkeypatch):
        """Explicit Hyperdisk ML, VPC, launcher/container image, and subnet overrides are honored."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        monkeypatch.setenv("VPC_NETWORK", "projects/host-proj/global/networks/shared-vpc")
        monkeypatch.setenv("HYPERDISK_ML_DISK_NAME", "psp-ref-db-20261214-180000")
        monkeypatch.setenv("HYPERDISK_ML_SIZE_GB", "2500")
        monkeypatch.setenv("HYPERDISK_ML_THROUGHPUT_MBPS", "2400")
        monkeypatch.setenv("HYPERDISK_MOUNT_POINT", "/mnt/custom/ref-db")
        monkeypatch.setenv("HYPERDISK_READ_AHEAD_KB", "8192")
        monkeypatch.setenv("ALLOW_DISKLESS_CORE_MODE", "true")
        monkeypatch.setenv("BATCH_LAUNCHER_IMAGE", "us-central1-docker.pkg.dev/p/r/launcher:v1")
        monkeypatch.setenv(
            "BATCH_CONTAINER_IMAGE", "projects/custom-proj/global/images/family/custom-batch"
        )
        monkeypatch.setenv("SUBNET_ID", "shared-subnet")

        cfg = Config()
        assert cfg.vpc_network == "projects/host-proj/global/networks/shared-vpc"
        assert cfg.hyperdisk_ml_disk_name == "psp-ref-db-20261214-180000"
        assert cfg.hyperdisk_ml_size_gb == 2500
        assert cfg.hyperdisk_ml_throughput_mbps == 2400
        assert cfg.hyperdisk_mount_point == "/mnt/custom/ref-db"
        assert cfg.hyperdisk_read_ahead_kb == 8192
        assert cfg.allow_diskless_core_mode is True
        assert cfg.batch_launcher_image == "us-central1-docker.pkg.dev/p/r/launcher:v1"
        assert cfg.batch_container_image == "projects/custom-proj/global/images/family/custom-batch"
        assert cfg.subnet_id == "shared-subnet"

    def test_vpc_network_falls_back_to_network_id(self, mock_env_vars, monkeypatch):
        """vpc_network falls back to NETWORK_ID when VPC_NETWORK is unset."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.delenv("VPC_NETWORK", raising=False)
        monkeypatch.setenv("NETWORK_ID", "projects/host-proj/global/networks/host-vpc")
        cfg = Config()
        assert cfg.vpc_network == "projects/host-proj/global/networks/host-vpc"

    def test_hyperdisk_size_auto_mode(self, mock_env_vars, monkeypatch):
        """HYPERDISK_ML_SIZE_GB='AUTO' normalizes to 'auto' and allows valid throughput."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.setenv("HYPERDISK_ML_SIZE_GB", "AUTO")
        monkeypatch.setenv("HYPERDISK_ML_THROUGHPUT_MBPS", "1600")
        cfg = Config()
        assert cfg.hyperdisk_ml_size_gb == "auto"
        assert cfg.hyperdisk_ml_throughput_mbps == 1600

    @pytest.mark.parametrize(
        ("env_key", "bad_val"),
        [
            ("HYPERDISK_ML_DISK_NAME", "UPPERCASE-DISK"),
            ("HYPERDISK_ML_DISK_NAME", "zones/us-central1-a/disks/ref-db"),
            ("HYPERDISK_ML_DISK_NAME", "bad;rm -rf /"),
            ("HYPERDISK_ML_SIZE_GB", "3"),
            ("HYPERDISK_ML_SIZE_GB", "70000"),
            ("HYPERDISK_ML_SIZE_GB", "not-a-size"),
            ("HYPERDISK_ML_THROUGHPUT_MBPS", "399"),
            ("HYPERDISK_ML_THROUGHPUT_MBPS", "3000000"),
            ("HYPERDISK_ML_THROUGHPUT_MBPS", "not-an-int"),
            ("HYPERDISK_MOUNT_POINT", "/"),
            ("HYPERDISK_MOUNT_POINT", "/mnt/../etc"),
            ("HYPERDISK_MOUNT_POINT", "/mnt/ref:ro"),
            ("HYPERDISK_READ_AHEAD_KB", "64"),
            ("HYPERDISK_READ_AHEAD_KB", "131072"),
            ("HYPERDISK_READ_AHEAD_KB", "not-an-int"),
            ("ALLOW_DISKLESS_CORE_MODE", "maybe"),
        ],
    )
    def test_invalid_hyperdisk_values_raise_value_error(
        self, mock_env_vars, monkeypatch, env_key, bad_val
    ):
        """CoreConfig._validate() eagerly rejects invalid Hyperdisk ML env settings."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.setenv(env_key, bad_val)

        with pytest.raises(ValueError):
            Config()

    def test_throughput_floor_validated_against_large_size_gb(self, mock_env_vars, monkeypatch):
        """For size_gb >= 3342, throughput below ceil(0.12 * size_gb) fails fast."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.setenv("HYPERDISK_ML_SIZE_GB", "4000")
        monkeypatch.setenv("HYPERDISK_ML_THROUGHPUT_MBPS", "450")  # floor is 480
        with pytest.raises(ValueError):
            Config()

    def test_core_config_to_dict_keys(self, mock_env_vars):
        """CoreConfig.to_dict() exposes exact Phase 2 key set."""
        from foldrun_app.core.config import CoreConfig

        core_cfg = CoreConfig()
        assert set(core_cfg.to_dict().keys()) == {
            "project_id",
            "region",
            "zone",
            "bucket_name",
            "vpc_network",
            "hyperdisk_ml_disk_name",
            "supported_gpus",
        }

    def test_whitespace_env_vars_fall_back_to_defaults(self, mock_env_vars, monkeypatch):
        """Whitespace-only Hyperdisk/SA env vars fall back to defaults instead of raising."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        for var in (
            "HYPERDISK_ML_DISK_NAME",
            "HYPERDISK_ML_SIZE_GB",
            "HYPERDISK_ML_THROUGHPUT_MBPS",
            "HYPERDISK_MOUNT_POINT",
            "HYPERDISK_READ_AHEAD_KB",
            "ALLOW_DISKLESS_CORE_MODE",
            "BATCH_MSA_SA_EMAIL",
        ):
            monkeypatch.setenv(var, "   ")

        cfg = Config()
        assert cfg.hyperdisk_ml_disk_name == ""
        assert cfg.hyperdisk_ml_size_gb == 2000
        assert cfg.hyperdisk_ml_throughput_mbps == 1200
        assert cfg.hyperdisk_mount_point == "/mnt/disks/ref-db"
        assert cfg.hyperdisk_read_ahead_kb == 4096
        assert cfg.allow_diskless_core_mode is False
        assert (
            cfg.batch_msa_sa_email
            == f"batch-msa-sa@{_EXPECTED['GCP_PROJECT_ID']}.iam.gserviceaccount.com"
        )

    def test_numeric_google_cloud_project_resolves_sa_domain_from_sibling_env(
        self, mock_env_vars, monkeypatch
    ):
        """Agent Runtime sets GOOGLE_CLOUD_PROJECT to numeric project number; SA fallback must not use digits."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
        monkeypatch.delenv("BATCH_MSA_SA_EMAIL", raising=False)
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "123456789012")
        monkeypatch.setenv(
            "PIPELINES_SA_EMAIL", "pipelines-sa@my-string-proj.iam.gserviceaccount.com"
        )

        cfg = Config()
        assert cfg.batch_msa_sa_email == "batch-msa-sa@my-string-proj.iam.gserviceaccount.com"

    def test_numeric_google_cloud_project_resolves_sa_domain_via_compute_lookup(
        self, mock_env_vars, monkeypatch
    ):
        """When only numeric GOOGLE_CLOUD_PROJECT is set, SA fallback resolves via _resolve_gcp_project_id."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
        monkeypatch.delenv("PIPELINES_SA_EMAIL", raising=False)
        monkeypatch.delenv("AGENT_SA_EMAIL", raising=False)
        monkeypatch.delenv("BATCH_MSA_SA_EMAIL", raising=False)
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "123456789012")
        monkeypatch.setattr(
            "foldrun_app.core.batch_templates._resolve_gcp_project_id",
            lambda num: "resolved-proj" if num == "123456789012" else None,
        )

        cfg = Config()
        assert cfg.batch_msa_sa_email == "batch-msa-sa@resolved-proj.iam.gserviceaccount.com"
        assert cfg.pipelines_sa_email == "pipelines-sa@resolved-proj.iam.gserviceaccount.com"
