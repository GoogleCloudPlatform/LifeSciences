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

"""Unit tests for FoldRun cost estimation across Boltz-2, OF3, and AF2 GPU tiers."""

from typing import Any
from unittest.mock import patch

import pytest

from foldrun_app.core.hardware import (
    AF3_HARDWARE_TIER_LADDER,
    MSA_CPU_FALLBACK_LADDER,
    is_hyperdisk_ml_supported_machine,
)
from foldrun_app.core.kfp_tools import KFPModelTool
from foldrun_app.models.af2.base import AF2Tool
from foldrun_app.models.boltz2.base import BOLTZ2Tool
from foldrun_app.models.of3.base import OF3Tool
from foldrun_app.skills.cost_estimation.pricing import (
    DEFAULT_PRICES,
    DURATION_ANCHORS,
    _auto_select_gpu,
    _hourly_rate,
    _interpolate_durations,
    _machine_for_gpu,
    _match_sku,
    _normalize_gpu_type,
    _relax_gpu,
    _resolve_machine_spec,
    estimate_single_job,
)
from foldrun_app.skills.cost_estimation.tools import estimate_job_cost


@pytest.fixture(autouse=True)
def mock_default_prices():
    """Avoid network calls to Cloud Billing Catalog API in unit tests."""
    with patch(
        "foldrun_app.skills.cost_estimation.pricing.get_prices",
        return_value=DEFAULT_PRICES.copy(),
    ):
        yield


class TestBoltz2L4CostEstimation:
    """Verify Boltz-2 explicit L4 duration anchors and pricing."""

    def test_boltz2_has_explicit_l4_duration_anchors(self):
        """DURATION_ANCHORS['boltz2'] defines L4 after A100 tiers."""
        boltz2_anchors = DURATION_ANCHORS["boltz2"]
        assert "L4" in boltz2_anchors
        assert next(iter(boltz2_anchors)) == "A100"

    @pytest.mark.parametrize("seq_len", [100, 300, 600, 1000, 1500, 2000])
    def test_boltz2_l4_predict_duration_exceeds_a100(self, seq_len):
        """Boltz-2 L4 (--no_kernels --write_full_pde) takes longer than A100 across all lengths."""
        l4_est = estimate_job_cost(
            job_type="boltz2",
            gpu_type="L4",
            sequence_length=seq_len,
            num_predictions_per_model=2,
            num_diffusion_samples=5,
        )
        a100_est = estimate_job_cost(
            job_type="boltz2",
            gpu_type="A100",
            sequence_length=seq_len,
            num_predictions_per_model=2,
            num_diffusion_samples=5,
        )

        l4_predict = next(p for p in l4_est["on_demand"]["phases"] if p["phase"] == "Predict")
        a100_predict = next(p for p in a100_est["on_demand"]["phases"] if p["phase"] == "Predict")

        assert l4_est["gpu_type"] == "L4"
        assert l4_est["num_diffusion_samples"] == 5
        assert l4_predict["machine_type"] == "g2-standard-12"
        assert l4_predict["gpu"] == "L4 x 1"
        assert l4_predict["duration_minutes"] > a100_predict["duration_minutes"]
        assert l4_predict["hourly_rate"] < a100_predict["hourly_rate"]

    def test_boltz2_gpu_type_normalization_in_cost_estimation(self):
        """Lowercase and hyphenated GPU strings normalize cleanly in estimate_single_job."""
        l4_lower = estimate_single_job("boltz2", gpu_type="l4", sequence_length=300)
        assert l4_lower["gpu_type"] == "L4"

        a100_80 = estimate_single_job("boltz2", gpu_type="a100-80gb", sequence_length=2500)
        assert a100_80["gpu_type"] == "A100_80GB"
        predict_phase = next(p for p in a100_80["on_demand"]["phases"] if p["phase"] == "Predict")
        assert predict_phase["machine_type"] == "a2-ultragpu-1g"

    def test_unknown_gpu_fallback_prefers_a100_not_l4(self):
        """Unrecognized GPU keys in _interpolate_durations fall back to A100 anchors."""
        assert _interpolate_durations("boltz2", "UNKNOWN_GPU", 300) == _interpolate_durations(
            "boltz2", "A100", 300
        )


class TestOF3L4UpgradeInCostEstimation:
    """Verify OF3 cost estimation mirrors OF3Tool._get_hardware_config L4 upgrade."""

    def test_of3_l4_upgrades_to_a100_for_standard_inputs(self):
        est = estimate_job_cost(job_type="of3", gpu_type="l4", sequence_length=500)
        assert est["gpu_type"] == "A100"
        predict_phase = next(p for p in est["on_demand"]["phases"] if p["phase"] == "Predict")
        assert predict_phase["machine_type"] == "a2-highgpu-1g"
        assert predict_phase["gpu"] == "A100 x 1"

    def test_of3_l4_upgrades_to_a100_80gb_for_large_inputs(self):
        est = estimate_job_cost(job_type="of3", gpu_type="L4", sequence_length=2500)
        assert est["gpu_type"] == "A100_80GB"
        predict_phase = next(p for p in est["on_demand"]["phases"] if p["phase"] == "Predict")
        assert predict_phase["machine_type"] == "a2-ultragpu-1g"
        assert predict_phase["gpu"] == "A100_80GB x 1"

    def test_machine_for_gpu_tiers(self):
        assert _machine_for_gpu("L4") == "g2-standard-12"
        assert _machine_for_gpu("A100") == "a2-highgpu-1g"
        assert _machine_for_gpu("A100_80GB") == "a2-ultragpu-1g"
        assert _machine_for_gpu("RTX_PRO_6000") == "g4-standard-48"
        assert _machine_for_gpu("H100") == "a3-highgpu-1g"

    def test_gen4_msa_and_rtx_pro_6000_cost_estimation(self):
        """Cost estimation uses right-sized n4-standard-8 for MSA and supports RTX_PRO_6000 (g4-standard-48)."""
        est = estimate_job_cost(job_type="of3", gpu_type="rtx-pro-6000", sequence_length=500)
        assert est["gpu_type"] == "RTX_PRO_6000"
        msa_phase = next(
            p for p in est["on_demand"]["phases"] if p["phase"] == "MSA / Data Pipeline"
        )
        predict_phase = next(p for p in est["on_demand"]["phases"] if p["phase"] == "Predict")
        assert msa_phase["machine_type"] == "n4-standard-8"
        assert msa_phase["hourly_rate"] == pytest.approx(0.3629, rel=1e-2)
        assert predict_phase["machine_type"] == "g4-standard-48"
        assert predict_phase["gpu"] == "RTX_PRO_6000 x 1"
        assert predict_phase["hourly_rate"] == pytest.approx(4.50, rel=1e-2)


class TestPricingSubmissionNonDriftContract:
    """Guarantee pricing GPU selection and machine specs stay identical to submission tools."""

    @pytest.mark.parametrize(
        "seq_len",
        [50, 999, 1000, 1500, 1501, 2000, 2001, 2200, 2201, 3000],
    )
    def test_auto_select_gpu_matches_submission_tools(self, seq_len):
        assert _auto_select_gpu("af2_monomer", seq_len) == AF2Tool._recommend_gpu(
            seq_len, is_multimer=False
        )
        assert _auto_select_gpu("af2_multimer", seq_len) == AF2Tool._recommend_gpu(
            seq_len, is_multimer=True
        )
        assert _auto_select_gpu("of3", seq_len) == OF3Tool._recommend_gpu(seq_len)
        assert _auto_select_gpu("boltz2", seq_len) == BOLTZ2Tool._recommend_gpu(seq_len)

        expected_af3_top = AF3_HARDWARE_TIER_LADDER[0]["tier"]
        if expected_af3_top.startswith("H100"):
            expected_af3_top = "H100"
        assert _auto_select_gpu("af3", seq_len) == expected_af3_top

    @pytest.mark.parametrize("gpu_tier", ["L4", "A100", "A100_80GB", "H100", "UNKNOWN"])
    def test_relax_gpu_matches_kfp_model_tool_map(self, gpu_tier):
        assert _relax_gpu(gpu_tier) == KFPModelTool.RELAX_GPU_MAP.get(gpu_tier, "A100")

    def test_machine_for_gpu_matches_canonical_specs(self):
        for gpu_tier, (machine_type, _, _) in KFPModelTool.GPU_SPECS.items():
            assert _machine_for_gpu(gpu_tier) == machine_type
        assert _machine_for_gpu("H100") == AF3_HARDWARE_TIER_LADDER[0]["machine_type"]

    @pytest.mark.parametrize(
        "raw_gpu",
        [None, "", "auto", "AUTO", "l4", "a100-80gb", " A100 "],
    )
    def test_normalize_gpu_type_matches_kfp_model_tool(self, raw_gpu):
        assert _normalize_gpu_type(raw_gpu) == KFPModelTool._normalize_gpu_type(raw_gpu)

    def test_all_fallback_ladder_machines_are_priceable(self):
        """Every machine type in MSA_CPU_FALLBACK_LADDER and AF3_HARDWARE_TIER_LADDER resolves, prices > 0, and supports Hyperdisk ML."""
        assert MSA_CPU_FALLBACK_LADDER == (
            "n4-standard-8",
            "n4d-standard-8",
            "c4-standard-8",
            "c4d-standard-8",
            "c3-standard-8",
            "c3d-standard-8",
        )
        for mt in MSA_CPU_FALLBACK_LADDER:
            assert is_hyperdisk_ml_supported_machine(mt), f"{mt} does not support Hyperdisk ML"
            assert _resolve_machine_spec(mt) is not None, f"Unresolved MSA machine spec: {mt}"
            assert _hourly_rate(mt, None, 0, False, DEFAULT_PRICES) > 0
            assert _hourly_rate(mt, None, 0, True, DEFAULT_PRICES) > 0

        for af3_entry in AF3_HARDWARE_TIER_LADDER:
            mt = af3_entry["machine_type"]
            gpu = af3_entry["accelerator_type"]
            count = af3_entry["accelerator_count"]
            assert _resolve_machine_spec(mt) is not None, f"Unresolved AF3 machine spec: {mt}"
            assert _hourly_rate(mt, gpu, count, False, DEFAULT_PRICES) > 0
            assert _hourly_rate(mt, gpu, count, True, DEFAULT_PRICES) > 0

        for multi_mt in ("a2-highgpu-2g", "a2-highgpu-4g", "a2-ultragpu-2g", "a3-highgpu-2g"):
            assert _resolve_machine_spec(multi_mt) is not None, (
                f"Unresolved multi-GPU spec: {multi_mt}"
            )

        af2_rtx_est = estimate_single_job(
            "af2_monomer", gpu_type="RTX_PRO_6000", sequence_length=300
        )
        assert af2_rtx_est["gpu_type"] == "A100"

    @pytest.mark.parametrize(
        ("desc", "expected_key"),
        [
            ("n4 instance core running in iowa", "n4_core"),
            ("spot preemptible n4d amd instance ram running in iowa", "n4d_ram_gib_spot"),
            ("c4 instance core running in iowa", "c4_core"),
            ("c4d amd instance ram running in iowa", "c4d_ram_gib"),
            ("c3d amd instance core running in iowa", "c3d_core"),
            ("compute optimized core running in iowa", "c2_core"),
            ("nvidia rtx pro 6000 gpu running in iowa", "nvidia_rtx_pro_6000"),
            ("commitment v1: n4 instance core", None),
        ],
    )
    def test_match_sku_supports_gen4_and_amd_series(self, desc, expected_key):
        assert _match_sku(desc) == expected_key


class TestHyperdiskCloudBatchMsaAnchors:
    """Verify cold MSA duration anchors reflect Zonal Hyperdisk ML Cloud Batch n4-standard-8."""

    @pytest.mark.parametrize("job_type", ["of3", "boltz2", "esmfold2"])
    def test_of3_boltz2_esmfold2_cold_msa_anchors(self, job_type):
        # 100 aa -> 12 min, 300 aa -> 13 min, 600 aa -> 15 min, 1000 aa -> 18 min
        assert _interpolate_durations(job_type, "A100", 100)[0] == 12
        assert _interpolate_durations(job_type, "A100", 300)[0] == 13
        assert _interpolate_durations(job_type, "A100", 600)[0] == 15
        assert _interpolate_durations(job_type, "A100", 1000)[0] == 18

    def test_esmfold2_fast_has_zero_msa_duration(self):
        for seq_len in (100, 300, 1000):
            assert _interpolate_durations("esmfold2_fast", "L4", seq_len)[0] == 0

    def test_af2_monomer_and_multimer_cloud_batch_msa_anchors(self):
        assert _interpolate_durations("af2_monomer", "A100", 50)[0] == 12
        assert _interpolate_durations("af2_monomer", "A100", 100)[0] == 13
        assert _interpolate_durations("af2_monomer", "A100", 300)[0] == 16
        assert _interpolate_durations("af2_monomer", "A100", 1000)[0] == 24

        assert _interpolate_durations("af2_multimer", "A100", 300)[0] == 16
        assert _interpolate_durations("af2_multimer", "A100", 1000)[0] == 21
        assert _interpolate_durations("af2_multimer", "A100", 2000)[0] == 26
        assert _interpolate_durations("af2_multimer", "A100", 3000)[0] == 32


class TestActualCostsCloudBatchIntegration:
    """Verify get_actual_costs() includes Cloud Batch MSA & AF2 jobs correlated by pipeline-job-id."""

    def test_get_actual_costs_folds_cloud_batch_cpu_msa_and_gpu_mmseqs2_into_pipeline_runs(self):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from google.api_core import exceptions as gexc
        from google.cloud import aiplatform_v1
        from google.cloud import batch_v1alpha as batch_v1

        from foldrun_app.skills.cost_estimation.pricing import get_actual_costs

        t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)

        # Simulated Gemini Platform GPU Predict CustomJob (realistic labels: NO vertex-ai-pipelines-run-id)
        vertex_job = SimpleNamespace(
            state=aiplatform_v1.JobState.JOB_STATE_SUCCEEDED,
            display_name="OF3 Predict",
            labels={
                "submitted_by": "foldrun-agent",
                "vertex-ai-pipelines-run-billing-id": "99887766",
                "model_type": "openfold3",
                "job_type": "monomer",
                "seq_name": "ubq",
                "num_tokens": "100",
                "gpu_type": "a100",
            },
            job_spec=SimpleNamespace(
                base_output_directory=SimpleNamespace(
                    output_uri_prefix=(
                        "gs://test-bucket/pipeline_root/123456789012/"
                        "openfold3-inference-pipeline-20261210100000/predict-of3_-12345"
                    )
                ),
                worker_pool_specs=[
                    SimpleNamespace(
                        machine_spec=SimpleNamespace(
                            machine_type="a2-highgpu-1g",
                            accelerator_type=SimpleNamespace(name="NVIDIA_TESLA_A100"),
                            accelerator_count=1,
                        )
                    )
                ],
                scheduling=SimpleNamespace(strategy=SimpleNamespace(name="FLEX_START")),
            ),
            create_time=t0,
            end_time=t0 + timedelta(minutes=6),
        )

        # Authoritative Gemini Platform PipelineJob mapping short run ID -> billing ID
        vertex_pipeline_job = SimpleNamespace(
            name=(
                "projects/123456789012/locations/us-central1/pipelineJobs/"
                "openfold3-inference-pipeline-20261210100000"
            ),
            labels={
                "submitted_by": "foldrun-agent",
                "vertex-ai-pipelines-run-billing-id": "99887766",
                "model_type": "openfold3",
                "job_type": "monomer",
                "seq_name": "ubq",
                "num_tokens": "100",
                "gpu_type": "a100",
            },
        )

        # Matching Cloud Batch CPU MSA job correlated via pipeline-job-id label
        batch_msa_job = SimpleNamespace(
            name="projects/test-proj/locations/us-central1/jobs/psp-msa-of3-abc123",
            status=SimpleNamespace(
                state=batch_v1.JobStatus.State.SUCCEEDED,
                run_duration=SimpleNamespace(seconds=720, nanos=0),  # 12.0 min
            ),
            labels={
                "submitted-by": "foldrun-agent",
                "task": "batch-msa",
                "model": "of3",
                "pipeline-job-id": "openfold3-inference-pipeline-20261210100000",
            },
            allocation_policy=SimpleNamespace(
                instance_flexibility_policy=SimpleNamespace(
                    instance_selections={"rank-1": SimpleNamespace(machine_types=["n4-standard-8"])}
                ),
                instances=[
                    SimpleNamespace(install_gpu_drivers=False, policy=None, instance_template="")
                ],
            ),
            create_time=t0 - timedelta(minutes=12),
            update_time=t0,
        )

        # Standalone Cloud Batch AF2 mmseqs2 GPU FLEX_START job (no Gemini Platform job yet)
        batch_af2_gpu_job = SimpleNamespace(
            name="projects/test-proj/locations/us-central1/jobs/psp-af2-mmseqs2-def456",
            status=SimpleNamespace(
                state=batch_v1.JobStatus.State.SUCCEEDED,
                run_duration=SimpleNamespace(seconds=600, nanos=0),  # 10.0 min
            ),
            labels={
                "submitted-by": "foldrun-agent",
                "task": "batch-af2",
                "model": "af2",
                "msa-method": "mmseqs2",
                "scheduling": "flex-start",
                "pipeline-job-id": "alphafold2-run-20261210110000",
            },
            allocation_policy=SimpleNamespace(
                instance_flexibility_policy=None,
                instances=[
                    SimpleNamespace(
                        install_gpu_drivers=True,
                        policy=None,
                        instance_template="projects/test-proj/global/instanceTemplates/foldrun-batch-g2-standard-12-gpu-flex-1234",
                    )
                ],
            ),
            create_time=t0,
            update_time=t0 + timedelta(minutes=10),
        )

        mock_ai = MagicMock()
        mock_ai.list_custom_jobs.return_value = [vertex_job]
        mock_pipelines = MagicMock()
        mock_pipelines.list_pipeline_jobs.return_value = [vertex_pipeline_job]
        mock_batch = MagicMock()
        mock_batch.list_jobs.return_value = [batch_msa_job, batch_af2_gpu_job]

        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipelines),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch),
        ):
            res = get_actual_costs(project_id="test-proj", region="us-central1")

        # Verify Cloud Batch ListJobsRequest sets order_by, page_size, and server-side filter
        batch_req = mock_batch.list_jobs.call_args.kwargs["request"]
        assert batch_req.order_by == "create_time desc"
        assert batch_req.page_size == 50
        assert 'labels.submitted-by="foldrun-agent"' in batch_req.filter
        assert "status.state=SUCCEEDED" in batch_req.filter

        runs_by_id = {r["pipeline_id"]: r for r in res["pipeline_runs"]}
        assert "99887766" in runs_by_id
        assert "openfold3-inference-pipeline-20261210100000" not in runs_by_id
        of3_run = runs_by_id["99887766"]
        phases = [t["phase"] for t in of3_run["tasks"]]
        assert "OF3 Predict" in phases
        assert "Cloud Batch MSA (of3)" in phases
        assert of3_run["total_duration_minutes"] == pytest.approx(18.0, abs=0.1)
        msa_task = next(t for t in of3_run["tasks"] if t["phase"] == "Cloud Batch MSA (of3)")
        assert msa_task["machine_type"] == "n4-standard-8"
        assert msa_task["gpu"] == "None (CPU)"
        assert msa_task["actual_cost"] > 0

        # AF2 GPU mmseqs2 Cloud Batch job accounted with L4 GPU and FLEX_START pricing
        assert "alphafold2-run-20261210110000" in runs_by_id
        af2_task = runs_by_id["alphafold2-run-20261210110000"]["tasks"][0]
        assert af2_task["machine_type"] == "g2-standard-12"
        assert af2_task["gpu"] == "NVIDIA_L4 x1"
        assert af2_task["scheduling"] == "FLEX_START"
        assert af2_task["actual_duration_minutes"] == 10.0
        assert af2_task["actual_cost"] > 0

        # Filtered query by numeric billing ID still correlates and includes Cloud Batch MSA job
        mock_batch.list_jobs.return_value = [batch_msa_job, batch_af2_gpu_job]
        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipelines),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch),
        ):
            res_filtered = get_actual_costs(
                project_id="test-proj", region="us-central1", pipeline_job_id="99887766"
            )
        assert len(res_filtered["pipeline_runs"]) == 1
        assert res_filtered["pipeline_runs"][0]["pipeline_id"] == "99887766"
        assert {t["phase"] for t in res_filtered["pipeline_runs"][0]["tasks"]} == {
            "OF3 Predict",
            "Cloud Batch MSA (of3)",
        }

        # Fallback correlation via CustomJob base_output_directory when PipelineServiceClient fails,
        # plus fallback to order_by-only Batch query when server-side filter raises InvalidArgument.
        mock_pipelines.list_pipeline_jobs.side_effect = RuntimeError("PipelineService unavailable")
        mock_batch.list_jobs.side_effect = [
            gexc.InvalidArgument("unsupported filter"),
            [batch_msa_job],
        ]
        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipelines),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch),
        ):
            res_fallback = get_actual_costs(project_id="test-proj", region="us-central1")
        assert len(res_fallback["pipeline_runs"]) == 1
        assert res_fallback["pipeline_runs"][0]["pipeline_id"] == "99887766"
        assert {t["phase"] for t in res_fallback["pipeline_runs"][0]["tasks"]} == {
            "OF3 Predict",
            "Cloud Batch MSA (of3)",
        }

        # Graceful degradation when Cloud Batch API fails completely
        mock_batch.list_jobs.side_effect = RuntimeError("Batch API temporarily unavailable")
        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipelines),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch),
        ):
            res_degraded = get_actual_costs(project_id="test-proj", region="us-central1")
        assert "error" not in res_degraded
        assert len(res_degraded["pipeline_runs"]) == 1

        # Verify query_name label fallback when seq_name is absent (OF3/Boltz-2/ESMFold 2 jobs)
        qn_job = SimpleNamespace(
            state=aiplatform_v1.JobState.JOB_STATE_SUCCEEDED,
            display_name="Boltz2 Predict",
            labels={
                "submitted_by": "foldrun-agent",
                "vertex-ai-pipelines-run-billing-id": "77665544",
                "model_type": "boltz2",
                "job_type": "monomer",
                "query_name": "insulin_complex",
            },
            job_spec=vertex_job.job_spec,
            create_time=t0,
            end_time=t0 + timedelta(minutes=5),
        )
        mock_ai_qn = MagicMock()
        mock_ai_qn.list_custom_jobs.return_value = [qn_job]
        mock_pipe_qn = MagicMock()
        mock_pipe_qn.list_pipeline_jobs.return_value = []
        mock_batch_qn = MagicMock()
        mock_batch_qn.list_jobs.return_value = []
        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai_qn),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipe_qn),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch_qn),
        ):
            res_qn = get_actual_costs(project_id="test-proj", region="us-central1")
        assert res_qn["pipeline_runs"][0]["sequence_name"] == "insulin_complex"

    def test_get_actual_costs_bills_actual_allocated_batch_machine_type(self):
        """When Cloud Batch falls back to rank-2 (e.g. c4-standard-8), bill the allocated machine type."""
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from google.cloud import batch_v1alpha as batch_v1

        from foldrun_app.skills.cost_estimation.pricing import (
            DEFAULT_PRICES,
            _hourly_rate,
            get_actual_costs,
        )

        t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
        fallback_job = SimpleNamespace(
            name="projects/test-proj/locations/us-central1/jobs/psp-msa-of3-fallback",
            status=SimpleNamespace(
                state=batch_v1.JobStatus.State.SUCCEEDED,
                run_duration=SimpleNamespace(seconds=3600, nanos=0),  # 60.0 min = 1 hour
                task_groups={
                    "group0": SimpleNamespace(
                        instances=[SimpleNamespace(machine_type="c4-standard-8")]
                    )
                },
            ),
            labels={
                "submitted-by": "foldrun-agent",
                "task": "batch-msa",
                "model": "of3",
                "pipeline-job-id": "openfold3-fallback-run",
            },
            allocation_policy=SimpleNamespace(
                instance_flexibility_policy=SimpleNamespace(
                    instance_selections={
                        "rank-1": SimpleNamespace(
                            machine_types=["n4-standard-8", "n4d-standard-8"]
                        ),
                        "rank-2": SimpleNamespace(
                            machine_types=["c4-standard-8", "c4d-standard-8"]
                        ),
                    }
                ),
                instances=[
                    SimpleNamespace(install_gpu_drivers=False, policy=None, instance_template="")
                ],
            ),
            create_time=t0 - timedelta(hours=1),
            update_time=t0,
        )

        mock_ai = MagicMock()
        mock_ai.list_custom_jobs.return_value = []
        mock_pipelines = MagicMock()
        mock_pipelines.list_pipeline_jobs.return_value = []
        mock_batch = MagicMock()
        mock_batch.list_jobs.return_value = [fallback_job]

        with (
            patch("google.cloud.aiplatform_v1.JobServiceClient", return_value=mock_ai),
            patch("google.cloud.aiplatform_v1.PipelineServiceClient", return_value=mock_pipelines),
            patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=mock_batch),
            patch(
                "foldrun_app.skills.cost_estimation.pricing.get_prices",
                return_value=DEFAULT_PRICES.copy(),
            ),
        ):
            res = get_actual_costs(project_id="test-proj", region="us-central1")

        task = res["pipeline_runs"][0]["tasks"][0]
        assert task["machine_type"] == "c4-standard-8"
        expected_c4_rate = _hourly_rate("c4-standard-8", None, 0, False, DEFAULT_PRICES)
        expected_n4_rate = _hourly_rate("n4-standard-8", None, 0, False, DEFAULT_PRICES)
        assert expected_c4_rate != expected_n4_rate
        assert task["actual_cost"] == pytest.approx(round(expected_c4_rate, 2), abs=0.01)


class TestHyperdiskMlPricing:
    """Verify Phase 2 Hyperdisk ML pricing, SKU matching, hourly->monthly normalization, and Filestore removal."""

    def test_default_prices_and_infrastructure_monthly_replace_filestore_with_hyperdisk_ml(self):
        from foldrun_app.skills.cost_estimation import pricing

        assert not hasattr(pricing, "FILESTORE_SERVICE")
        assert not hasattr(pricing, "estimate_filestore_monthly_cost")
        assert not any(k.startswith("filestore_") for k in pricing.DEFAULT_PRICES)
        assert pricing.DEFAULT_PRICES["hyperdisk_ml_gib_mo"] == pytest.approx(0.08, abs=1e-6)
        assert pricing.DEFAULT_PRICES["hyperdisk_ml_throughput_mib_mo"] == pytest.approx(
            0.12, abs=1e-6
        )
        assert "filestore_2_5tb_basic_ssd" not in pricing.INFRASTRUCTURE_MONTHLY
        assert "hyperdisk_ml_2tb" in pricing.INFRASTRUCTURE_MONTHLY
        assert pricing.INFRASTRUCTURE_MONTHLY["hyperdisk_ml_2tb"]["cost"] == pytest.approx(304.0)

    def test_estimate_hyperdisk_ml_monthly_cost_and_env_overrides(self, monkeypatch):
        from foldrun_app.skills.cost_estimation.pricing import (
            estimate_hyperdisk_ml_monthly_cost,
            estimate_monthly,
        )

        desc, cost = estimate_hyperdisk_ml_monthly_cost()
        assert desc == "Hyperdisk ML (2,000 GiB, 1,200 MiB/s)"
        assert cost == pytest.approx(304.0)

        desc_custom, cost_custom = estimate_hyperdisk_ml_monthly_cost(
            size_gb=3000, throughput_mbps=1600
        )
        assert desc_custom == "Hyperdisk ML (3,000 GiB, 1,600 MiB/s)"
        assert cost_custom == pytest.approx(432.0)

        # estimate_monthly honors integer env overrides and falls back to 2000 on "auto"
        monkeypatch.setenv("HYPERDISK_ML_SIZE_GB", "2500")
        monkeypatch.setenv("HYPERDISK_ML_THROUGHPUT_MBPS", "1500")
        monthly = estimate_monthly()
        hd_item = next(
            i for i in monthly["infrastructure"]["items"] if i["item"].startswith("Hyperdisk ML")
        )
        assert hd_item["item"] == "Hyperdisk ML (2,500 GiB, 1,500 MiB/s)"
        assert hd_item["monthly_cost"] == pytest.approx(380.0)

        monkeypatch.setenv("HYPERDISK_ML_SIZE_GB", "auto")
        monkeypatch.setenv("HYPERDISK_ML_THROUGHPUT_MBPS", "1200")
        monthly_auto = estimate_monthly()
        hd_auto = next(
            i
            for i in monthly_auto["infrastructure"]["items"]
            if i["item"].startswith("Hyperdisk ML")
        )
        assert hd_auto["item"] == "Hyperdisk ML (2,000 GiB, 1,200 MiB/s)"
        assert hd_auto["monthly_cost"] == pytest.approx(304.0)

    @pytest.mark.parametrize(
        ("desc", "expected_key"),
        [
            ("hyperdisk ml capacity in iowa", "hyperdisk_ml_gib_mo"),
            ("hyperdisk ml space running in us-central1", "hyperdisk_ml_gib_mo"),
            ("hyperdisk ml throughput in iowa", "hyperdisk_ml_throughput_mib_mo"),
            ("commitment v1: hyperdisk ml capacity in iowa", None),
            ("hyperdisk ml snapshot storage in iowa", None),
            ("hyperdisk ml backup storage in iowa", None),
            ("regional hyperdisk ml capacity in iowa", None),
            ("hyperdisk ml storage pool capacity in iowa", None),
            ("hyperdisk ml storage pool throughput in iowa", None),
        ],
    )
    def test_match_sku_hyperdisk_ml_capacity_space_throughput_and_exclusions(
        self, desc, expected_key
    ):
        assert _match_sku(desc) == expected_key

    def test_fetch_live_prices_converts_hourly_hyperdisk_ml_skus_to_monthly(self):
        """Cloud Billing API meters Hyperdisk ML per hour (GiBy.h / MiBy/s.h); multiply by 730.0 for monthly rate."""
        import sys
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from foldrun_app.skills.cost_estimation.pricing import fetch_live_prices

        def _make_sku(desc: str, units: int, nanos: int, usage_unit: Any, usage_unit_desc: Any):
            return SimpleNamespace(
                description=desc,
                service_regions=["us-central1"],
                pricing_info=[
                    SimpleNamespace(
                        pricing_expression=SimpleNamespace(
                            usage_unit=usage_unit,
                            usage_unit_description=usage_unit_desc,
                            tiered_rates=[
                                SimpleNamespace(
                                    unit_price=SimpleNamespace(units=units, nanos=nanos)
                                )
                            ],
                        )
                    )
                ],
            )

        # Baseline compute SKUs so fetch_live_prices() reaches its >=10 matched SKU threshold
        baseline_compute_skus = [
            _make_sku("N4 Instance Core running in Iowa", 0, 35_000_000, "h", "hour"),
            _make_sku("N4 Instance Ram running in Iowa", 0, 4_000_000, "GiBy.h", "gibibyte hour"),
            _make_sku("C4 Instance Core running in Iowa", 0, 40_000_000, "h", "hour"),
            _make_sku("C4 Instance Ram running in Iowa", 0, 4_500_000, "GiBy.h", "gibibyte hour"),
            _make_sku("C3 Instance Core running in Iowa", 0, 38_000_000, "h", "hour"),
            _make_sku("C3 Instance Ram running in Iowa", 0, 4_200_000, "GiBy.h", "gibibyte hour"),
            _make_sku("G2 Instance Core running in Iowa", 0, 30_000_000, "h", "hour"),
            _make_sku("NVIDIA L4 GPU running in Iowa", 0, 560_000_000, "h", "hour"),
        ]

        # $0.000109589/GiB-hr * 730 ~= $0.08/GiB-mo; $0.000164384/(MiB/s)-hr * 730 ~= $0.12/(MiB/s)-mo
        skus = [
            *baseline_compute_skus,
            _make_sku("Hyperdisk ML Capacity in Iowa", 0, 109_589, "GiBy.h", "gibibyte hour"),
            _make_sku("Hyperdisk ML Throughput in Iowa", 0, 164_384, "MiBy/s.h", "mebibyte/s hour"),
            # Storage pool SKU must be excluded and must NOT overwrite the real Hyperdisk ML rate
            _make_sku(
                "Hyperdisk ML Storage Pool Capacity in Iowa", 0, 999_000, "GiBy.h", "gibibyte hour"
            ),
        ]
        mock_catalog = MagicMock()
        mock_catalog.list_skus.return_value = skus
        fake_billing_v1 = SimpleNamespace(CloudCatalogClient=MagicMock(return_value=mock_catalog))

        with patch.dict(sys.modules, {"google.cloud.billing_v1": fake_billing_v1}):
            live = fetch_live_prices("us-central1")

        assert live is not None
        assert live["hyperdisk_ml_gib_mo"] == pytest.approx(0.08, rel=1e-3)
        assert live["hyperdisk_ml_throughput_mib_mo"] == pytest.approx(0.12, rel=1e-3)

        # Monthly-unit SKU (GiBy.mo) and MagicMock non-string usage_unit must NOT be multiplied by 730
        monthly_skus = [
            *baseline_compute_skus,
            _make_sku("Hyperdisk ML Space in Iowa", 0, 80_000_000, "GiBy.mo", "gibibyte month"),
            _make_sku(
                "Hyperdisk ML Throughput in Iowa",
                0,
                120_000_000,
                MagicMock(),
                MagicMock(),
            ),
        ]
        mock_catalog.list_skus.return_value = monthly_skus
        with patch.dict(sys.modules, {"google.cloud.billing_v1": fake_billing_v1}):
            live_monthly = fetch_live_prices("us-central1")
        assert live_monthly is not None
        assert live_monthly["hyperdisk_ml_gib_mo"] == pytest.approx(0.08, rel=1e-3)
        assert live_monthly["hyperdisk_ml_throughput_mib_mo"] == pytest.approx(0.12, rel=1e-3)
