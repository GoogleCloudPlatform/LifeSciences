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

"""Tests for AF2 hardware configuration and GPU tier auto-selection."""

import os
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def mock_env():
    env = {
        "GCP_PROJECT_ID": "test-project",
        "GCP_REGION": "us-central1",
        "GCS_BUCKET_NAME": "test-bucket",
        "VPC_NETWORK": "projects/test-project/global/networks/foldrun-network",
        "ALPHAFOLD_COMPONENTS_IMAGE": "test-af2-image:latest",
    }
    with patch.dict(os.environ, env, clear=False):
        with patch("google.cloud.aiplatform.init"), patch("google.cloud.storage.Client"):
            yield


class TestAF2GPURecommendation:
    """Test GPU auto-selection tiers for monomers and multimers.

    After the L4 removal (fix #47), A100 is the minimum auto-selected GPU.
    L4 can still be requested explicitly but is never auto-selected.
    """

    # --- Monomer thresholds ---

    def test_monomer_small_gets_a100(self):
        """Monomers <=1500 residues get A100 40GB."""
        from foldrun_app.models.af2.base import AF2Tool

        assert AF2Tool._recommend_gpu(100, is_multimer=False) == "A100"
        assert AF2Tool._recommend_gpu(500, is_multimer=False) == "A100"
        assert AF2Tool._recommend_gpu(1500, is_multimer=False) == "A100"

    def test_monomer_large_gets_a100_80gb(self):
        """Monomers >1500 residues get A100 80GB."""
        from foldrun_app.models.af2.base import AF2Tool

        assert AF2Tool._recommend_gpu(1501, is_multimer=False) == "A100_80GB"
        assert AF2Tool._recommend_gpu(3000, is_multimer=False) == "A100_80GB"

    def test_monomer_never_gets_l4_auto(self):
        """L4 is never auto-selected for any monomer size."""
        from foldrun_app.models.af2.base import AF2Tool

        for length in [10, 100, 500, 1000, 1500]:
            assert AF2Tool._recommend_gpu(length, is_multimer=False) != "L4"

    # --- Multimer thresholds ---

    def test_multimer_small_gets_a100(self):
        """Multimers <1000 total residues get A100 40GB."""
        from foldrun_app.models.af2.base import AF2Tool

        assert AF2Tool._recommend_gpu(999, is_multimer=True) == "A100"
        assert AF2Tool._recommend_gpu(500, is_multimer=True) == "A100"

    def test_multimer_large_gets_a100_80gb(self):
        """Multimers >=1000 total residues get A100 80GB."""
        from foldrun_app.models.af2.base import AF2Tool

        assert AF2Tool._recommend_gpu(1000, is_multimer=True) == "A100_80GB"
        assert AF2Tool._recommend_gpu(2000, is_multimer=True) == "A100_80GB"

    def test_multimer_never_gets_l4_auto(self):
        """L4 is never auto-selected for any multimer size."""
        from foldrun_app.models.af2.base import AF2Tool

        for length in [100, 500, 999]:
            assert AF2Tool._recommend_gpu(length, is_multimer=True) != "L4"


class TestAF2HardwareConfig:
    """Test hardware config dictionary generation."""

    def test_auto_gpu_small_monomer(self):
        """auto GPU for small monomer resolves to A100."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("auto", seq_length=500, is_multimer=False)
        assert config["predict_accel"] == "NVIDIA_TESLA_A100"
        assert config["predict_machine"] == "a2-highgpu-1g"

    def test_auto_gpu_large_monomer(self):
        """auto GPU for large monomer resolves to A100 80GB."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("auto", seq_length=2000, is_multimer=False)
        assert config["predict_accel"] == "NVIDIA_A100_80GB"
        assert config["predict_machine"] == "a2-ultragpu-1g"

    def test_explicit_a100(self):
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100")
        assert config["predict_accel"] == "NVIDIA_TESLA_A100"
        assert config["predict_machine"] == "a2-highgpu-1g"

    def test_explicit_a100_80gb(self):
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100_80GB")
        assert config["predict_accel"] == "NVIDIA_A100_80GB"
        assert config["predict_machine"] == "a2-ultragpu-1g"

    def test_explicit_l4_still_works(self):
        """Users can still request L4 explicitly, even though it's not auto-selected."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("L4")
        assert config["predict_accel"] == "NVIDIA_L4"
        assert config["predict_machine"] == "g2-standard-12"

    def test_relax_uses_a100_when_predict_is_a100(self):
        """A100 predict tier uses A100 for relax (not L4 — slow to provision)."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100")
        assert config["relax_accel"] == "NVIDIA_TESLA_A100"
        assert config["relax_machine"] == "a2-highgpu-1g"

    def test_relax_matches_predict_gpu_for_inline_execution(self):
        """AMBER relaxation runs inline on the predict GPU (even for A100_80GB)."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100_80GB")
        assert config["relax_accel"] == "NVIDIA_A100_80GB"
        assert config["relax_machine"] == "a2-ultragpu-1g"
        assert config["relax_count"] == config["predict_count"]

    def test_multi_gpu_a100(self):
        """Multi-GPU A100 selects correct multi-GPU machine type."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100", num_gpus=4)
        assert config["predict_machine"] == "a2-highgpu-4g"
        assert config["predict_count"] == 4

    def test_multi_gpu_a100_80gb(self):
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100_80GB", num_gpus=2)
        assert config["predict_machine"] == "a2-ultragpu-2g"
        assert config["predict_count"] == 2

    def test_data_pipeline_always_cpu(self):
        """Data pipeline (MSA) uses right-sized Gen 4 CPU machine regardless of GPU tier."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        for gpu in ["L4", "A100", "A100_80GB"]:
            config = tool._get_hardware_config(gpu)
            assert config["data_pipeline"] == "n4-standard-8"

    def test_data_pipeline_hyperdisk_compatible_gen3_gen4_cpu_quota_fallback(self):
        """MSA CPU fallback steps strictly across Hyperdisk-ML-compatible Gen 3/4 families (never c2/n2d/n1)."""
        from foldrun_app.core.hardware import is_hyperdisk_ml_supported_machine
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})

        # 1. N4_CPUS=0, C3_CPUS=16 -> steps to Gen 3 c3-standard-8 (8 vCPUs)
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C3_CPUS": {"limit": 16, "usage": 0, "available": 16},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "c3-standard-8"

        # 2. N4/N4D/C4/C4D/C3=0, C3D_CPUS=16 -> steps to c3d-standard-8
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "N4D_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C4D_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C3_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C3D_CPUS": {"limit": 16, "usage": 0, "available": 16},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "c3d-standard-8"

        # 3. N4/N4D=0, C4_CPUS=16 -> steps to c4-standard-8; C4=0, C4D=16 -> c4d-standard-8
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "N4D_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C4_CPUS": {"limit": 16, "usage": 0, "available": 16},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "c4-standard-8"
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "N4D_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C4D_CPUS": {"limit": 16, "usage": 0, "available": 16},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "c4d-standard-8"

        # 4. Even when legacy C2_CPUS/N2D_CPUS are abundant and Gen 3/4 are 0, NEVER selects legacy Gen 1/2
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C3_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "C2_CPUS": {"limit": 64, "usage": 0, "available": 64},
                "N2D_CPUS": {"limit": 64, "usage": 0, "available": 64},
            }
        )
        chosen = tool._get_hardware_config("A100")["data_pipeline"]
        assert is_hyperdisk_ml_supported_machine(chosen)
        assert chosen == "c3d-standard-8"

        # 5. GCE Region.quotas-only snapshot -> keeps preferred n4-standard-8 when CPUS >= 8
        tool.config.set_cpu_quotas(
            {
                "CPUS": {"limit": 200, "usage": 0, "available": 200},
                "C3_CPUS": {"limit": 24, "usage": 0, "available": 24},
                "C2_CPUS": {"limit": 100, "usage": 0, "available": 100},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "n4-standard-8"

        # 6. N4_CPUS=0, N4D_CPUS=16 -> steps down from n4-standard-8 to n4d-standard-8
        tool.config.set_cpu_quotas(
            {
                "N4_CPUS": {"limit": 0, "usage": 0, "available": 0},
                "N4D_CPUS": {"limit": 16, "usage": 0, "available": 16},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "n4d-standard-8"

        # 7. Only global CPUS metric reported (no family-specific metrics) -> keeps preferred n4-standard-8
        tool.config.set_cpu_quotas(
            {
                "CPUS": {"limit": 64, "usage": 0, "available": 64},
            }
        )
        assert tool._get_hardware_config("A100")["data_pipeline"] == "n4-standard-8"

        # 8. Direct verification of is_hyperdisk_ml_supported_machine()
        for ok_mt in (
            "n4-standard-8",
            "n4d-standard-8",
            "c4-standard-16",
            "c3d-standard-8",
            "g2-standard-12",
        ):
            assert is_hyperdisk_ml_supported_machine(ok_mt) is True
        for bad_mt in ("c2-standard-16", "n2d-standard-16", "n1-standard-16", "e2-standard-8", ""):
            assert is_hyperdisk_ml_supported_machine(bad_mt) is False

    def test_mmseqs2_adds_gpu_dp_config(self):
        """MMseqs2 MSA method adds GPU data pipeline config."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100", msa_method="mmseqs2")
        assert config["msa_method"] == "mmseqs2"
        assert "dp_machine" in config
        assert "dp_accel" in config
        assert "dp_accel_count" in config

    def test_jackhmmer_no_gpu_dp_config(self):
        """Jackhmmer MSA method does not add GPU data pipeline config."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100", msa_method="jackhmmer")
        assert config["msa_method"] == "jackhmmer"
        assert "dp_machine" not in config

    def test_auto_msa_method_defaults_to_jackhmmer(self):
        """auto msa_method resolves to jackhmmer (not mmseqs2)."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        config = tool._get_hardware_config("A100", msa_method="auto")
        assert config["msa_method"] == "jackhmmer"

    def test_relax_gpu_override_deprecated_keeps_inline_predict_gpu(self, caplog):
        """Passing a differing relax_gpu_type logs a deprecation warning and stays inline on predict GPU."""
        import logging

        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        with caplog.at_level(logging.WARNING):
            config = tool._get_hardware_config("A100", relax_gpu_type="L4")
        assert config["relax_accel"] == "NVIDIA_TESLA_A100"
        assert config["relax_machine"] == "a2-highgpu-1g"
        assert "deprecated" in caplog.text.lower()

    def test_relax_gpu_auto_does_not_emit_deprecation_warning(self, caplog):
        """Passing relax_gpu_type='auto' should not trigger a spurious deprecation warning."""
        import logging

        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        with caplog.at_level(logging.WARNING):
            config = tool._get_hardware_config("A100", relax_gpu_type="auto")
        assert config["relax_accel"] == "NVIDIA_TESLA_A100"
        assert "deprecated" not in caplog.text.lower()

    def test_multimer_submit_rejects_non_positive_predictions_per_model(self):
        """Multimer submit returns an error for num_predictions_per_model <= 0."""
        from foldrun_app.models.af2.tools.submit_multimer import AF2SubmitMultimerTool

        tool = AF2SubmitMultimerTool({"name": "submit_af2_multimer_prediction", "description": "t"})
        for bad_val in (0, -2, False):
            res = tool.run(
                {"sequence": ">A\nACDEFG\n>B\nMNPQRS\n", "num_predictions_per_model": bad_val}
            )
            assert res["status"] == "error"
            assert "num_predictions_per_model" in res["message"]

    def test_unsupported_gpu_upgrades(self):
        """Requesting an unsupported GPU auto-upgrades along the path L4→A100→A100_80GB."""
        from foldrun_app.models.af2.base import AF2Tool
        from foldrun_app.models.af2.config import Config

        with patch.object(
            Config, "supported_gpus", new_callable=lambda: property(lambda self: ["A100"])
        ):
            tool = AF2Tool({"name": "test", "description": "test"})
            config = tool._get_hardware_config("L4")
            assert config["predict_accel"] == "NVIDIA_TESLA_A100"

    def test_rtx_pro_6000_rejected_for_af2_predict_and_relax(self):
        """AF2 stays on L4/A100/A100_80GB even when RTX_PRO_6000 is requested for predict or relax."""
        from foldrun_app.models.af2.base import AF2Tool

        tool = AF2Tool({"name": "test", "description": "test"})
        monomer_cfg = tool._get_hardware_config(
            "rtx-pro-6000",
            relax_gpu_type="RTX_PRO_6000",
            seq_length=500,
            is_multimer=False,
        )
        assert monomer_cfg["predict_accel"] == "NVIDIA_TESLA_A100"
        assert monomer_cfg["predict_machine"] == "a2-highgpu-1g"
        assert monomer_cfg["relax_accel"] == "NVIDIA_TESLA_A100"
        assert monomer_cfg["relax_machine"] == "a2-highgpu-1g"

        multimer_cfg = tool._get_hardware_config(
            "RTX_PRO_6000",
            seq_length=2000,
            is_multimer=True,
        )
        assert multimer_cfg["predict_accel"] == "NVIDIA_A100_80GB"
        assert multimer_cfg["predict_machine"] == "a2-ultragpu-1g"
