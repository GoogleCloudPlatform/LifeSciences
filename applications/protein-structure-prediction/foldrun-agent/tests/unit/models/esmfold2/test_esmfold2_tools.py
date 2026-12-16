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

"""Unit tests for ESMFold2 tools, KFP pipeline compilation, and cost estimation."""

from unittest.mock import MagicMock, patch

import pytest
import yaml
from kfp import compiler

from foldrun_app.core.tools.cleanup_gcs_files import CleanupGCSFilesTool
from foldrun_app.core.tools.get_job_details import GetJobDetailsTool
from foldrun_app.core.tools.list_jobs import ListJobsTool
from foldrun_app.models.esmfold2.base import ESMFOLD2Tool
from foldrun_app.models.esmfold2.config import ESMFOLD2Config
from foldrun_app.models.esmfold2.tools.analyze_job import ESMFOLD2JobAnalysisTool
from foldrun_app.models.esmfold2.tools.get_analysis_results import ESMFOLD2GetAnalysisResultsTool
from foldrun_app.models.esmfold2.tools.submit_prediction import ESMFOLD2SubmitPredictionTool
from foldrun_app.models.esmfold2.utils.pipeline_utils import load_vertex_pipeline
from foldrun_app.skills.cost_estimation.tools import estimate_job_cost
from foldrun_app.skills.job_submission import submit_esmfold2_prediction

UBIQUITIN_FASTA = (
    ">ubiquitin\nMQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
)


def _assert_peering_free(
    spec: dict,
    raw_yaml: str,
    forbidden_network: str = "projects/123/global/networks/test-net",
) -> None:
    """Recursively verify zero non-empty network and zero nfs_mounts in compiled KFP YAML."""
    assert forbidden_network not in raw_yaml

    def _walk(node, path="root"):
        if isinstance(node, dict):
            for k, v in node.items():
                child_path = f"{path}.{k}"
                if k == "network":
                    if isinstance(v, str):
                        assert not v, f"Non-empty network string at {child_path}: {v!r}"
                    elif isinstance(v, dict):
                        assert not v.get("defaultValue"), (
                            f"Non-empty network defaultValue at {child_path}: {v!r}"
                        )
                        assert not v.get("constant"), (
                            f"Non-empty network constant at {child_path}: {v!r}"
                        )
                elif k in ("nfs_mounts", "nfsMounts"):
                    assert not v, f"Non-empty {k} at {child_path}: {v!r}"
                _walk(v, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(spec)


class TestEsmfold2HardwareAndPipelineCompilation:
    """Tests for GPU auto-recommendation and KFP pipeline compilation (use_msa=False vs True)."""

    def test_recommend_gpu_tiers(self):
        # Fast variant (default): <=2500 -> A100, >2500 -> A100_80GB
        assert ESMFOLD2Tool._recommend_gpu(76, "fast") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(1000, "fast") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(1001, "fast") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(2500, "fast") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(2501, "fast") == "A100_80GB"

        # Full variant: <=2000 -> A100, >2000 -> A100_80GB
        assert ESMFOLD2Tool._recommend_gpu(700, "full") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(701, "full") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(2000, "full") == "A100"
        assert ESMFOLD2Tool._recommend_gpu(2001, "full") == "A100_80GB"

    def test_compile_kfp_pipeline_zero_msa_vs_with_msa(self, mock_env_vars, tmp_path, monkeypatch):
        # 1. ESMFold2-Fast (use_msa=False): no MSA component in compiled YAML and peering-free
        fast_pipeline_fn = load_vertex_pipeline(enable_flex_start=True, use_msa=False)
        fast_yaml_path = tmp_path / "esmfold2_fast.yaml"
        compiler.Compiler().compile(
            pipeline_func=fast_pipeline_fn, package_path=str(fast_yaml_path)
        )
        fast_raw = fast_yaml_path.read_text(encoding="utf-8")
        fast_spec = yaml.safe_load(fast_raw)
        fast_execs = set(fast_spec["deploymentSpec"]["executors"].keys())
        assert any("configure-seeds" in k for k in fast_execs)
        assert any("predict-esmfold2" in k for k in fast_execs)
        assert not any("msa-pipeline" in k for k in fast_execs)
        assert not any("batch-msa-launcher" in k for k in fast_execs)
        _assert_peering_free(fast_spec, fast_raw)

        # 2. Full ESMFold2 default peering-free mode (use_msa=True): uses batch-msa-launcher
        full_pipeline_fn = load_vertex_pipeline(enable_flex_start=True, use_msa=True)
        full_yaml_path = tmp_path / "esmfold2_full.yaml"
        compiler.Compiler().compile(
            pipeline_func=full_pipeline_fn, package_path=str(full_yaml_path)
        )
        full_raw = full_yaml_path.read_text(encoding="utf-8")
        full_spec = yaml.safe_load(full_raw)
        full_execs = set(full_spec["deploymentSpec"]["executors"].keys())
        assert any("configure-seeds" in k for k in full_execs)
        assert any("batch-msa-launcher" in k for k in full_execs)
        assert any("predict-esmfold2" in k for k in full_execs)
        assert "a2-highgpu-1g" in full_raw
        assert "NVIDIA_TESLA_A100" in full_raw
        assert "pd-ssd" in full_raw
        assert "cache_gcs_path" in full_raw
        assert "nfs_cache_path" not in full_raw
        assert not any("msa-pipeline" in k for k in full_execs)
        _assert_peering_free(full_spec, full_raw)

    def test_rtx_pro_6000_spillover_and_boot_disk_compilation(
        self, mock_env_vars, tmp_path, monkeypatch
    ):
        cfg = ESMFOLD2Config()
        tool = ESMFOLD2Tool({"name": "test"}, cfg)
        hw = tool._get_hardware_config("RTX_PRO_6000", num_tokens=500, model_variant="fast")
        assert hw["predict_machine"] == "g4-standard-48"
        assert hw["predict_accel"] == "NVIDIA_RTX_PRO_6000"
        assert hw["msa_machine"] == "n4-standard-8"

        # Spillover when L4/A100/A100_80GB quota is exhausted
        cfg.set_supported_gpus(["RTX_PRO_6000"])
        spill = tool._get_hardware_config("auto", num_tokens=500, model_variant="fast")
        assert spill["predict_machine"] == "g4-standard-48"
        assert spill["predict_accel"] == "NVIDIA_RTX_PRO_6000"

        monkeypatch.setenv("PREDICT_MACHINE_TYPE", "g4-standard-48")
        monkeypatch.setenv("PREDICT_ACCELERATOR_TYPE", "NVIDIA_RTX_PRO_6000")
        g4_pipeline_fn = load_vertex_pipeline(enable_flex_start=True, use_msa=False)
        g4_yaml_path = tmp_path / "esmfold2_g4.yaml"
        compiler.Compiler().compile(pipeline_func=g4_pipeline_fn, package_path=str(g4_yaml_path))
        g4_raw = g4_yaml_path.read_text(encoding="utf-8")
        assert "g4-standard-48" in g4_raw
        assert "NVIDIA_RTX_PRO_6000" in g4_raw
        assert "hyperdisk-balanced" in g4_raw

    def test_predict_component_gates_esmc_fp8_on_sm89_plus(self):
        """predict_esmfold2 uses fp8 on SM >= 8.9 (L4/H100/RTX PRO 6000) and bf16 on A100 (SM 8.0)."""
        import inspect

        from foldrun_app.models.esmfold2.pipeline.components.predict import predict_esmfold2

        src = inspect.getsource(predict_esmfold2.python_func)
        assert "get_device_capability() >= (8, 9)" in src
        assert '"fp8"' in src
        assert '"bf16"' in src

    def test_dockerfile_slims_toolchain_and_verifies_triton_cc_contract(self):
        """Ensure esmfold2-components drops build-essential/pip/curl while keeping minimal Triton C compiler."""
        from pathlib import Path

        dockerfile_path = (
            Path(__file__).resolve().parents[5] / "src" / "esmfold2-components" / "Dockerfile"
        )
        raw = dockerfile_path.read_text(encoding="utf-8")
        content = "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith("#"))

        assert "build-essential" not in content
        assert "python3-pip" not in content
        assert "\n    curl" not in content
        # Minimal C compiler + Python.h required at runtime for vendored @triton.jit kernels
        assert "\n    gcc" in content
        assert "\n    libc6-dev" in content
        assert "\n    python3-dev" in content
        # Venv creation and python3-venv purge happen in the same RUN layer (no whiteout bloat)
        assert "&& python3 -m venv /opt/venv" in content
        assert "&& apt-get purge -y python3-venv" in content
        assert "--require-hashes" in content
        assert "#include <Python.h>" in content


class TestEsmfold2SubmitPrediction:
    """Tests for ESMFOLD2SubmitPredictionTool and submit_esmfold2_prediction skill wrapper."""

    def test_submit_esmfold2_fast_vs_full(self, mock_env_vars, monkeypatch):
        cfg = ESMFOLD2Config()
        tool = ESMFOLD2SubmitPredictionTool({"name": "esmfold2_submit_prediction"}, cfg)

        mock_pj = MagicMock()
        mock_pj.resource_name = "projects/test-project/locations/us-central1/pipelineJobs/esm-123"
        mock_pj.state.name = "PIPELINE_STATE_PENDING"

        mock_bucket = MagicMock()
        mock_bucket.blob.return_value = MagicMock()
        mock_storage = MagicMock()
        mock_storage.bucket.return_value = mock_bucket

        with (
            patch.object(
                tool,
                "_ensure_storage_config",
                return_value=(
                    "projects/p/global/networks/default",
                    "psp-ref-db-20261214-000000",
                ),
            ) as mock_storage_cfg,
            patch.object(
                tool,
                "_prepare_batch_msa_template",
                return_value="projects/test-project/global/instanceTemplates/tmpl-1",
            ) as mock_tmpl,
            patch("google.cloud.storage.Client", return_value=mock_storage),
            patch("google.cloud.aiplatform.PipelineJob", return_value=mock_pj) as mock_pj_cls,
        ):
            # 1. Default peering-free Fast variant (use_msa=False):
            #    uses gs:// cache URI and makes ZERO Hyperdisk ML or Compute template calls!
            res_fast = tool.run({"input": UBIQUITIN_FASTA, "job_name": "ubq_fast"})
            assert res_fast["status"] == "submitted"
            assert res_fast["model_variant"] == "fast"
            assert res_fast["use_msa"] is False
            assert res_fast["input_info"]["model_variant"] == "fast"
            assert res_fast["input_info"]["use_msa"] is False
            assert "none" in res_fast["hardware"]["msa_pipeline"]
            assert "NVIDIA_TESLA_A100" in res_fast["hardware"]["prediction"]
            mock_storage_cfg.assert_not_called()
            mock_tmpl.assert_not_called()

            fast_params = mock_pj_cls.call_args.kwargs["parameter_values"]
            assert (
                fast_params["cache_gcs_path"]
                == f"gs://{cfg.databases_bucket_name}/{cfg.fast_cache_path}"
            )
            assert "network" not in mock_pj.submit.call_args.kwargs
            assert mock_pj.submit.call_args.kwargs["service_account"] == cfg.pipelines_sa_email

            # 2. Full variant (use_msa=True):
            #    uses gs:// cache URI, resolves Hyperdisk ML for Batch MSA, and prepares Batch template
            res_full = tool.run(
                {"input": UBIQUITIN_FASTA, "job_name": "ubq_full", "model_variant": "full"}
            )
            assert res_full["model_variant"] == "full"
            assert res_full["use_msa"] is True
            assert res_full["input_info"]["model_variant"] == "full"
            assert res_full["input_info"]["use_msa"] is True
            assert "n4-standard-8" in res_full["hardware"]["msa_pipeline"]
            mock_storage_cfg.assert_called_once()
            mock_tmpl.assert_called_once()

            full_params = mock_pj_cls.call_args.kwargs["parameter_values"]
            assert (
                full_params["cache_gcs_path"]
                == f"gs://{cfg.databases_bucket_name}/{cfg.full_cache_path}"
            )
            assert "network" not in mock_pj.submit.call_args.kwargs
            assert mock_pj.submit.call_args.kwargs["service_account"] == cfg.pipelines_sa_email

    @pytest.mark.parametrize("use_msa", [False, True])
    def test_compiled_pipeline_is_peering_free(self, mock_env_vars, tmp_path, use_msa):
        """Compiled ESMFold2 YAML is 100% peering-free (zero network and zero nfs_mounts)."""
        import os

        expected_net = "projects/123/global/networks/test-net"
        base_overrides = {
            "HYPERDISK_ML_DISK_NAME": "psp-ref-db-20261214-000000",
            "HYPERDISK_DEVICE_NAME": "ref-db",
            "HYPERDISK_MOUNT_POINT": "/mnt/disks/ref-db",
            "HYPERDISK_READ_AHEAD_KB": "4096",
            "ESMFOLD2_COMPONENTS_IMAGE": "esmfold2-image:latest",
        }

        with patch.dict(os.environ, base_overrides, clear=False):
            peering_free_pipe = load_vertex_pipeline(enable_flex_start=False, use_msa=use_msa)
            out_pf = tmp_path / f"esmfold2_peering_free_{use_msa}.yaml"
            compiler.Compiler().compile(pipeline_func=peering_free_pipe, package_path=str(out_pf))
        pf_raw = out_pf.read_text(encoding="utf-8")
        pf_spec = yaml.safe_load(pf_raw)
        _assert_peering_free(pf_spec, pf_raw, forbidden_network=expected_net)
        pf_custom_jobs = [
            name
            for name, comp in pf_spec["components"].items()
            if "worker_pool_specs" in comp.get("inputDefinitions", {}).get("parameters", {})
        ]
        assert pf_custom_jobs == ["comp-predict-esmfold2"]
        if use_msa:
            assert "batch-msa-launcher" in pf_spec["root"]["dag"]["tasks"]
        else:
            assert "batch-msa-launcher" not in pf_spec["root"]["dag"]["tasks"]

    def test_skill_wrapper_forwards_to_esmfold2_submit_prediction(self):
        mock_backend = MagicMock()
        mock_backend.run.return_value = {"status": "submitted", "job_id": "esm-456"}
        with patch(
            "foldrun_app.skills.job_submission.tools.get_tool", return_value=mock_backend
        ) as mock_get:
            res = submit_esmfold2_prediction(
                input=UBIQUITIN_FASTA,
                job_name="ubq-wrapper",
                model_variant="fast",
                num_model_seeds=2,
            )
            mock_get.assert_called_once_with("esmfold2_submit_prediction")
            forwarded = mock_backend.run.call_args[0][0]
            assert forwarded["job_name"] == "ubq-wrapper"
            assert forwarded["model_variant"] == "fast"
            assert forwarded["num_model_seeds"] == 2
            assert res["job_id"] == "esm-456"

    def test_cost_estimation_esmfold2_fast_vs_full(self):
        fast_est = estimate_job_cost(job_type="esmfold2_fast", sequence_length=300)
        assert fast_est["job_type"] == "esmfold2_fast"
        assert fast_est["gpu_type"] == "A100"
        assert len(fast_est["dws_flex_start"]["phases"]) == 1
        assert fast_est["dws_flex_start"]["phases"][0]["phase"] == "Predict"

        full_est = estimate_job_cost(job_type="esmfold2", sequence_length=300)
        assert full_est["job_type"] == "esmfold2"
        assert len(full_est["dws_flex_start"]["phases"]) == 2
        assert full_est["dws_flex_start"]["phases"][0]["phase"] == "MSA / Data Pipeline"
        assert full_est["dws_flex_start"]["phases"][1]["phase"] == "Predict"


class TestEsmfold2AnalysisAndCoreTools:
    """Tests covering Gerrit review edge cases in analysis, viewer URL, and core tools."""

    def test_get_analysis_results_builds_viewer_url_without_pkl_uri(
        self, mock_env_vars, monkeypatch
    ):
        monkeypatch.setenv("FOLDRUN_VIEWER_URL", "https://viewer.example.com/")
        cfg = ESMFOLD2Config()
        tool = ESMFOLD2GetAnalysisResultsTool({"name": "esmfold2_get_analysis_results"}, cfg)
        url = tool._build_viewer_url(
            job_id="esmfold2-inference-pipeline-20261109113348",
            summary_uri="gs://test-bucket/pipeline_runs/123/analysis/summary.json",
            summary={
                "job_type": "esmfold2_fast",
                "best_prediction": {
                    "cif_uri": "gs://test-bucket/pipeline_runs/123/seed_1_sample_0_model.cif",
                    "confidences_uri": "gs://test-bucket/pipeline_runs/123/seed_1_sample_0_confidences.json",
                },
            },
        )
        assert url == "https://viewer.example.com/job/esmfold2-inference-pipeline-20261109113348"

    def test_analyze_job_resolves_case_sensitive_query_json_from_parameter_values(
        self, mock_env_vars
    ):
        cfg = ESMFOLD2Config()
        bucket = cfg.bucket_name
        tool = ESMFOLD2JobAnalysisTool({"name": "esmfold2_job_analysis_parallel"}, cfg)

        exact_uri = f"gs://{bucket}/esmfold2_queries/UpperCase.Job_Name_Exceeding_63_Characters_Limit_0123456789ABCDEF.json"
        mock_job = MagicMock()
        mock_job.labels = {
            "query_name": "uppercase_job_name_exceeding_63_characters_limit_0123456789abcd"
        }
        mock_job.runtime_config.gcs_output_directory = f"gs://{bucket}/pipeline_runs/20261109_1200"
        mock_job.runtime_config.parameter_values = {"query_json_path": exact_uri}

        sample = {
            "sample_name": "seed_1_sample_0",
            "seed": 1,
            "sample": 0,
            "cif_uri": f"gs://{bucket}/pipeline_runs/20261109_1200/seed_1_sample_0_model.cif",
            "confidences_uri": f"gs://{bucket}/pipeline_runs/20261109_1200/seed_1_sample_0_confidences.json",
            "pae_uri": f"gs://{bucket}/pipeline_runs/20261109_1200/seed_1_sample_0_pae.npz",
        }
        with patch.object(tool, "_discover_esmfold2_samples", return_value=[sample]):
            res = tool._discover_and_build_task_config(
                job=mock_job,
                job_id="esm-123",
                analysis_path=f"gs://{bucket}/pipeline_runs/20261109_1200/analysis/",
                arguments={},
            )
        assert isinstance(res, tuple)
        task_cfg, count, _ = res
        assert count == 1
        assert task_cfg["query_json_uri"] == exact_uri

        # Also verify path-traversal in labels still raises ValueError under strict_label_validation
        bad_job = MagicMock()
        bad_job.labels = {"query_name": "../secret"}
        bad_job.runtime_config.gcs_output_directory = f"gs://{bucket}/pipeline_runs/20261109_1200"
        bad_job.runtime_config.parameter_values = {"query_json_path": exact_uri}
        with (
            patch.object(tool, "_discover_esmfold2_samples", return_value=[sample]),
            pytest.raises(ValueError, match="Path traversal"),
        ):
            tool._discover_and_build_task_config(
                job=bad_job,
                job_id="esm-123",
                analysis_path=f"gs://{bucket}/pipeline_runs/20261109_1200/analysis/",
                arguments={},
            )

    def test_core_job_and_storage_tools_classify_esmfold2_correctly(self, mock_env_vars):
        cfg = ESMFOLD2Config()
        bucket = cfg.bucket_name

        # 1. GetJobDetailsTool does NOT misclassify ESMFold2 query_json_path as openfold3
        details_tool = GetJobDetailsTool({"name": "get_job_details"}, cfg)
        mock_job = MagicMock()
        mock_job.name = "projects/p/locations/us-central1/pipelineJobs/esm-1"
        mock_job.display_name = "esmfold2-ubq"
        mock_job.state.name = "PIPELINE_STATE_SUCCEEDED"
        mock_job.labels = {
            "model_type": "esmfold2",
            "model_variant": "fast",
            "job_type": "monomer",
            "query_name": "esmfold2-ubq",
            "num_tokens": "76",
            "gpu_type": "l4",
        }
        mock_job.create_time = None
        mock_job.start_time = None
        mock_job.end_time = None
        mock_job.job_detail = None
        mock_job.error = None
        mock_job.runtime_config.gcs_output_directory = f"gs://{bucket}/pipeline_runs/20261109_1200"
        mock_job.runtime_config.parameter_values = {
            "query_json_path": f"gs://{bucket}/esmfold2_queries/esmfold2-ubq.json",
            "num_model_seeds": 1,
            "num_diffusion_samples": 1,
        }

        mock_blob = MagicMock()
        mock_blob.download_as_text.return_value = '{"name": "ubq", "sequences": []}'
        mock_storage_client = MagicMock()
        mock_storage_client.bucket.return_value.blob.return_value = mock_blob

        with (
            patch("foldrun_app.core.tools.get_job_details.get_pipeline_job", return_value=mock_job),
            patch(
                "foldrun_app.core.tools.get_job_details.storage.Client",
                return_value=mock_storage_client,
            ),
        ):
            details = details_tool.run({"job_id": "esm-1"})
        assert details["parameters"]["model_type"] == "esmfold2"
        assert details["resubmission_ready"]["suggested_params"]["model_type"] == "esmfold2"
        assert details["input"]["header"] == "ESMFold2 query JSON"

        # 2. CleanupGCSFilesTool accepts esmfold2_queries/ path in dry-run search mode
        cleanup_tool = CleanupGCSFilesTool({"name": "cleanup_gcs_files"}, cfg)
        mock_blob.exists.return_value = True
        mock_blob.size = 512
        with patch(
            "foldrun_app.core.tools.cleanup_gcs_files.storage.Client",
            return_value=mock_storage_client,
        ):
            cleanup_res = cleanup_tool.run(
                {
                    "gcs_paths": [f"gs://{bucket}/esmfold2_queries/esmfold2-ubq.json"],
                    "search_only": True,
                }
            )
        assert cleanup_res["files_found"] == 1

        # 3. ListJobsTool maps esmfold2 + model_variant to ESMFold2-Fast / ESMFold2
        with patch("google.cloud.storage.Client", return_value=mock_storage_client):
            list_tool = ListJobsTool({"name": "list_jobs"}, cfg)
        with (
            patch("foldrun_app.core.tools.list_jobs.list_pipeline_jobs", return_value=[mock_job]),
            patch(
                "foldrun_app.core.tools.list_jobs.get_job_status",
                return_value={
                    "state": "PIPELINE_STATE_SUCCEEDED",
                    "create_time": "2026-11-09T12:00:00Z",
                    "pipeline_spec": "esmfold2-inference-pipeline",
                    "labels": dict(mock_job.labels),
                },
            ),
            patch.object(list_tool, "_check_analysis_exists_for_job", return_value=True),
            patch.object(list_tool, "_format_state", return_value="Succeeded"),
        ):
            listed = list_tool.run({"check_analysis": True})
        assert listed["jobs"][0]["experiment"] == "ESMFold2-Fast Monomer"

    def test_whitespace_env_vars_compile_cleanly_with_defaults_and_diskless_mode(
        self, mock_env_vars, tmp_path, monkeypatch
    ):
        """Whitespace-only Hyperdisk ML env vars fall back to defaults and diskless core mode compiles cleanly."""
        for var in (
            "GCP_ZONE",
            "HYPERDISK_MOUNT_POINT",
            "HYPERDISK_READ_AHEAD_KB",
        ):
            monkeypatch.setenv(var, "   ")
        pipe = load_vertex_pipeline(enable_flex_start=False, use_msa=True)
        out = tmp_path / "esm_ws.yaml"
        compiler.Compiler().compile(pipeline_func=pipe, package_path=str(out))
        raw = out.read_text(encoding="utf-8")
        _assert_peering_free(yaml.safe_load(raw), raw)

        # Diskless core mode
        monkeypatch.setenv("HYPERDISK_ML_DISK_NAME", "")
        monkeypatch.setenv("HYPERDISK_DEVICE_NAME", "")
        dl_pipe = load_vertex_pipeline(enable_flex_start=False, use_msa=True)
        dl_out = tmp_path / "esm_diskless.yaml"
        compiler.Compiler().compile(pipeline_func=dl_pipe, package_path=str(dl_out))
        dl_spec = yaml.safe_load(dl_out.read_text(encoding="utf-8"))
        msa_params = dl_spec["root"]["dag"]["tasks"]["batch-msa-launcher"]["inputs"]["parameters"]
        assert msa_params["hyperdisk_device_name"]["runtimeValue"]["constant"] == ""

    def test_esmfold2_submit_rejects_unauthorized_gcs_and_local_msa(
        self, mock_env_vars, monkeypatch
    ):
        """ESMFold2 submission rejects cross-bucket gs:// MSAs and all local paths."""
        import json

        monkeypatch.setenv("GCS_DATABASES_BUCKET", "separate-dbs-bucket")
        cfg = ESMFOLD2Config()
        tool = ESMFOLD2SubmitPredictionTool({"name": "esmfold2_submit_prediction"}, cfg)

        # 1. Unauthorized gs:// bucket rejected even on esmfold2_fast
        bad_gcs = json.dumps(
            {
                "sequences": [
                    {
                        "protein": {
                            "id": "A",
                            "sequence": "MQIFVKTLTG",
                            "msa": "gs://unauthorized-bucket/secret.a3m",
                        }
                    }
                ]
            }
        )
        with pytest.raises(ValueError, match="authorized"):
            tool.run({"input": bad_gcs, "job_name": "bad_esm_gcs"})

        # 2. Local paths rejected for both fast and full variants
        for bad_path in (
            "/etc/passwd",
            "/mnt/nfs/foldrun/shared_msas_cache/protein_abc/combined.a3m",
        ):
            bad_local = json.dumps(
                {
                    "sequences": [
                        {
                            "protein": {
                                "id": "A",
                                "sequence": "MQIFVKTLTG",
                                "msa": bad_path,
                            }
                        }
                    ]
                }
            )
            with pytest.raises(ValueError, match="not permitted"):
                tool.run({"input": bad_local, "job_name": "bad_esm_local", "model_variant": "full"})

        # 3. Embedded gs:// pointing to databases_bucket (outside pipeline data bucket) rejected fast
        db_bucket_gcs = json.dumps(
            {
                "sequences": [
                    {
                        "protein": {
                            "id": "A",
                            "sequence": "MQIFVKTLTG",
                            "msa": f"gs://{cfg.databases_bucket_name}/some/file.a3m",
                        }
                    }
                ]
            }
        )
        with pytest.raises(ValueError, match="pipeline data bucket"):
            tool.run({"input": db_bucket_gcs, "job_name": "bad_esm_db_bkt"})
