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

"""Tests for AF2 Config class."""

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

    def test_config_missing_required_vars(self, monkeypatch):
        """Missing required vars raises ValueError."""
        # Clear all required vars
        for var in [
            "GCP_PROJECT_ID",
            "GCP_REGION",
            "GCS_BUCKET_NAME",
            "FILESTORE_ID",
            "ALPHAFOLD_COMPONENTS_IMAGE",
        ]:
            monkeypatch.delenv(var, raising=False)

        # Prevent load_dotenv() from restoring vars from a .env file
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        with pytest.raises(ValueError, match="Missing required environment variables"):
            Config()

    def test_config_default_values(self, mock_env_vars, monkeypatch):
        """Config uses correct defaults for optional vars."""
        monkeypatch.delenv("GCP_ZONE", raising=False)
        monkeypatch.delenv("NFS_SHARE", raising=False)
        monkeypatch.delenv("NFS_MOUNT_POINT", raising=False)

        config = Config()
        assert config.zone == "us-central1-a"
        assert config.nfs_share == "/datasets"
        assert config.nfs_mount_point == "/mnt/nfs/foldrun"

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
        """to_dict() returns expected keys."""
        config = Config()
        d = config.to_dict()
        expected_keys = {
            "project_id",
            "region",
            "zone",
            "bucket_name",
            "filestore_id",
            "base_image",
            "viewer_url",
            "supported_gpus",
        }
        assert set(d.keys()) == expected_keys
        assert d["project_id"] == _EXPECTED["GCP_PROJECT_ID"]
        assert d["bucket_name"] == _EXPECTED["GCS_BUCKET_NAME"]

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

    def test_storage_and_nfs_tuning_defaults(self, mock_env_vars, monkeypatch):
        """Phase 1 storage_backend=nfs and tuned NFSv3 defaults work out of the box."""
        for var in (
            "STORAGE_BACKEND",
            "NFS_MOUNT_OPTIONS",
            "NFS_READ_AHEAD_KB",
            "BATCH_LAUNCHER_IMAGE",
            "BATCH_CONTAINER_IMAGE",
            "SUBNET_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        config = Config()
        assert config.storage_backend == "nfs"
        assert (
            config.nfs_mount_options
            == "vers=3,nconnect=7,rsize=1048576,wsize=524288,hard,timeo=600,retrans=3"
        )
        assert config.nfs_read_ahead_kb == 15360
        assert config.batch_launcher_image == ""
        assert config.batch_container_image == ""
        assert config.subnet_id == ""

    def test_explicit_nfs_tuning_and_batch_overrides(self, mock_env_vars, monkeypatch):
        """Explicit NFS tuning, launcher/container image, and subnet overrides are honored."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)

        monkeypatch.setenv("STORAGE_BACKEND", "nfs")
        monkeypatch.setenv("NFS_READ_AHEAD_KB", "4096")
        monkeypatch.setenv("NFS_MOUNT_OPTIONS", "vers=3,nconnect=4,hard")
        monkeypatch.setenv("BATCH_LAUNCHER_IMAGE", "us-central1-docker.pkg.dev/p/r/launcher:v1")
        monkeypatch.setenv(
            "BATCH_CONTAINER_IMAGE", "projects/custom-proj/global/images/family/custom-batch"
        )
        monkeypatch.setenv("SUBNET_ID", "shared-subnet")
        cfg = Config()
        assert cfg.storage_backend == "nfs"
        assert cfg.nfs_read_ahead_kb == 4096
        assert cfg.nfs_mount_options == "vers=3,nconnect=4,hard"
        assert cfg.batch_launcher_image == "us-central1-docker.pkg.dev/p/r/launcher:v1"
        assert cfg.batch_container_image == "projects/custom-proj/global/images/family/custom-batch"
        assert cfg.subnet_id == "shared-subnet"

    @pytest.mark.parametrize(
        ("env_key", "bad_val", "match"),
        [
            ("STORAGE_BACKEND", "hyperdisk_ml", "Invalid STORAGE_BACKEND"),
            ("NFS_READ_AHEAD_KB", "64", "between 128 and 65536"),
            ("NFS_READ_AHEAD_KB", "131072", "between 128 and 65536"),
            ("NFS_READ_AHEAD_KB", "not-an-int", "expected an integer"),
        ],
    )
    def test_invalid_storage_and_nfs_tuning_values_raise_value_error(
        self, mock_env_vars, monkeypatch, env_key, bad_val, match
    ):
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.setenv(env_key, bad_val)

        with pytest.raises(ValueError, match=match):
            Config()

    def test_core_config_to_dict_keys_unchanged(self, mock_env_vars):
        """CoreConfig.to_dict() keeps exact backward-compatible key set."""
        from foldrun_app.core.config import CoreConfig

        core_cfg = CoreConfig()
        assert set(core_cfg.to_dict().keys()) == {
            "project_id",
            "region",
            "zone",
            "bucket_name",
            "filestore_id",
            "supported_gpus",
        }

    def test_whitespace_env_vars_fall_back_to_defaults(self, mock_env_vars, monkeypatch):
        """Whitespace-only storage/NFS env vars fall back to defaults instead of raising ValueError."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        for var in (
            "STORAGE_BACKEND",
            "NFS_MOUNT_OPTIONS",
            "NFS_READ_AHEAD_KB",
            "BATCH_MSA_SA_EMAIL",
        ):
            monkeypatch.setenv(var, "   ")

        cfg = Config()
        assert cfg.storage_backend == "nfs"
        assert cfg.nfs_read_ahead_kb == 15360
        assert (
            cfg.batch_msa_sa_email
            == f"batch-msa-sa@{_EXPECTED['GCP_PROJECT_ID']}.iam.gserviceaccount.com"
        )

    @pytest.mark.parametrize(
        ("bad_opts", "match"),
        [
            ("vers=3;rm -rf /", "Invalid NFS mount option"),
            ("vers=3,nconnect=7\n", "Control characters"),
            ("vers=3,rw,hard", "not allowed for read-only"),
        ],
    )
    def test_invalid_nfs_mount_options_fails_fast_at_startup(
        self, mock_env_vars, monkeypatch, bad_opts, match
    ):
        """CoreConfig._validate() eagerly validates NFS_MOUNT_OPTIONS."""
        monkeypatch.setattr("foldrun_app.core.config.load_dotenv", lambda *a, **kw: None)
        monkeypatch.setenv("NFS_MOUNT_OPTIONS", bad_opts)
        with pytest.raises(ValueError, match=match):
            Config()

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
