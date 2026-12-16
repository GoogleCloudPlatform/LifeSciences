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

"""Tests for AF2 pipeline compilation — load, compile to YAML, verify DAG."""

import os
import sys
import tempfile
from unittest.mock import patch

import pytest
import yaml


@pytest.fixture(autouse=True)
def mock_env():
    env = {
        "GCP_PROJECT_ID": "test-project",
        "GCP_REGION": "us-central1",
        "GCS_BUCKET_NAME": "test-bucket",
        "VPC_NETWORK": "projects/test-project/global/networks/foldrun-network",
        "ALPHAFOLD_COMPONENTS_IMAGE": "af2-image:latest",
        "BATCH_LAUNCHER_IMAGE": "us-central1-docker.pkg.dev/test-project/foldrun-repo/batch-launcher:latest",
        "BOLTZ2_COMPONENTS_IMAGE": "boltz2-image:stable",
        "OPENFOLD3_COMPONENTS_IMAGE": "of3-image:latest",
        "HYPERDISK_ML_DISK_NAME": "psp-ref-db-20261214-000000",
        "HYPERDISK_DEVICE_NAME": "ref-db",
        "HYPERDISK_MOUNT_POINT": "/mnt/disks/ref-db",
        "HYPERDISK_READ_AHEAD_KB": "4096",
        "NETWORK": "projects/123/global/networks/test-net",
        "DATA_PIPELINE_MACHINE_TYPE": "n4-standard-8",
        "PREDICT_MACHINE_TYPE": "a2-highgpu-1g",
        "PREDICT_ACCELERATOR_TYPE": "NVIDIA_TESLA_A100",
        "PREDICT_ACCELERATOR_COUNT": "1",
        "RELAX_MACHINE_TYPE": "a2-highgpu-1g",
        "RELAX_ACCELERATOR_TYPE": "NVIDIA_TESLA_A100",
        "RELAX_ACCELERATOR_COUNT": "1",
        "PARALLELISM": "5",
        "DWS_MAX_WAIT_HOURS": "168",
        "MODEL_PARAMS_GCS_LOCATION": "gs://test-bucket/alphafold2",
        "GOOGLE_CLOUD_PROJECT": "test-project",
        "GOOGLE_CLOUD_LOCATION": "global",
    }
    with patch.dict(os.environ, env, clear=False):
        yield


def _clear_config_cache():
    for key in list(sys.modules.keys()):
        if key == "config" or "pipeline.pipelines" in key:
            del sys.modules[key]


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


class TestAF2PipelineCompilation:
    """Compile the AF2 pipeline to YAML and verify the result."""

    def test_monomer_pipeline_compiles(self):
        """Standard jackhmmer monomer pipeline compiles without error."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False, msa_method="jackhmmer")
        out = os.path.join(tempfile.gettempdir(), "af2_mono_test.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            spec = yaml.safe_load(f)
        assert "pipelineSpec" in spec or "components" in spec
        os.remove(out)

    def test_flex_start_pipeline_compiles(self):
        """FLEX_START pipeline compiles without error."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=True, msa_method="jackhmmer")
        out = os.path.join(tempfile.gettempdir(), "af2_flex_test.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            spec = yaml.safe_load(f)
        assert "pipelineSpec" in spec or "components" in spec
        os.remove(out)

    def test_compiled_pipeline_contains_predict(self):
        """Compiled YAML references a predict task."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)
        out = os.path.join(tempfile.gettempdir(), "af2_check_predict.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            content = f.read()
        assert "predict" in content.lower()
        os.remove(out)

    def test_compiled_pipeline_contains_relax(self):
        """Compiled YAML references a relax task — AF2-specific."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)
        out = os.path.join(tempfile.gettempdir(), "af2_check_relax.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            content = f.read()
        assert "relax" in content.lower()
        os.remove(out)

    def test_compiled_pipeline_contains_data_pipeline(self):
        """Compiled YAML references a data pipeline (MSA) task."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)
        out = os.path.join(tempfile.gettempdir(), "af2_check_msa.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            content = f.read()
        assert "data" in content.lower() or "pipeline" in content.lower()
        os.remove(out)

    def test_compiled_pipeline_has_sequence_path_parameter(self):
        """Compiled YAML exposes sequence_path as a required input parameter."""
        _clear_config_cache()
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)
        out = os.path.join(tempfile.gettempdir(), "af2_check_seqpath.yaml")
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=out)

        with open(out) as f:
            content = f.read()
        # AF2 uses PARALLELISM as a baked-in env var, not a pipeline parameter.
        # Verify the pipeline has sequence_path and model_preset as user-facing inputs.
        assert "sequence_path" in content
        assert "model_preset" in content
        os.remove(out)

    def test_compiled_pipeline_sets_pd_ssd_for_a2_gpu_and_is_peering_free(self, tmp_path):
        """Compiled AF2 peering-free YAML uses pd-ssd for A2 predict and zero network/nfs_mounts."""
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        _clear_config_cache()
        pipeline = load_vertex_pipeline(enable_flex_start=False, msa_method="jackhmmer")
        out_default = tmp_path / "af2_default_boot_disk.yaml"
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out_default))
        default_raw = out_default.read_text(encoding="utf-8")
        default_spec = yaml.safe_load(default_raw)
        assert "pd-ssd" in default_raw
        _assert_peering_free(default_spec, default_raw)

    def test_compiled_pipeline_decouples_configure_fuses_relax_and_skips_pip_install(
        self, tmp_path
    ):
        """Compiled AF2 DAG runs configure-run in parallel, fuses relax into predict, and bakes kfp."""
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        _clear_config_cache()
        pipeline = load_vertex_pipeline(enable_flex_start=True, msa_method="jackhmmer")
        out = tmp_path / "af2_optimized_dag_default.yaml"
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out))
        raw = out.read_text(encoding="utf-8")
        spec = yaml.safe_load(raw)
        _assert_peering_free(spec, raw)

        cfg_container = spec["deploymentSpec"]["executors"]["exec-configure-run"]["container"]
        assert (
            cfg_container["image"]
            == "us-central1-docker.pkg.dev/test-project/foldrun-repo/batch-launcher:latest"
        )
        cfg_cmd = " ".join(cfg_container.get("command", []) + cfg_container.get("args", []))
        assert "google-cloud-storage" not in cfg_cmd
        assert "pip install" not in cfg_cmd

        root_tasks = spec["root"]["dag"]["tasks"]
        dp_task = root_tasks["batch-data-pipeline"]
        assert "configure-run" not in dp_task.get("dependentTasks", [])
        seq_producer = dp_task["inputs"]["artifacts"]["sequence"]["taskOutputArtifact"][
            "producerTask"
        ]
        assert seq_producer != "configure-run"

        predict_wps = spec["components"]["comp-predict"]["inputDefinitions"]["parameters"][
            "worker_pool_specs"
        ]["defaultValue"]
        assert "pip install" not in " ".join(predict_wps[0]["container_spec"]["command"])
        assert "exec-relax" not in spec["deploymentSpec"]["executors"]
        predict_outputs = spec["components"]["comp-predict"]["outputDefinitions"]["artifacts"]
        assert {"raw_prediction", "unrelaxed_protein", "relaxed_protein"}.issubset(
            predict_outputs.keys()
        )

        # Air-gapped BATCH_LAUNCHER_IMAGE skips runtime pip install on configure-run and batch-data-pipeline
        with patch.dict(os.environ, {"BATCH_LAUNCHER_IMAGE": "launcher:airgap"}, clear=False):
            _clear_config_cache()
            airgap_pipe = load_vertex_pipeline(enable_flex_start=True, msa_method="jackhmmer")
            out_airgap = tmp_path / "af2_airgap.yaml"
            compiler.Compiler().compile(pipeline_func=airgap_pipe, package_path=str(out_airgap))
            airgap_spec = yaml.safe_load(out_airgap.read_text(encoding="utf-8"))
        for exec_name in ("exec-configure-run", "exec-batch-data-pipeline"):
            c = airgap_spec["deploymentSpec"]["executors"][exec_name]["container"]
            assert c["image"] == "launcher:airgap"
            assert "pip install" not in " ".join(c.get("command", []) + c.get("args", []))

    @pytest.mark.parametrize("msa_method", ["jackhmmer", "mmseqs2"])
    def test_compiled_pipeline_is_peering_free(self, tmp_path, msa_method):
        """Compiled AF2 YAML has zero network/nfs_mounts for both jackhmmer and mmseqs2."""
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        _clear_config_cache()
        pipeline = load_vertex_pipeline(enable_flex_start=True, msa_method=msa_method)
        out_default = tmp_path / f"af2_peering_free_{msa_method}.yaml"
        compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out_default))
        raw_default = out_default.read_text(encoding="utf-8")
        spec_default = yaml.safe_load(raw_default)
        _assert_peering_free(spec_default, raw_default)

        dp_inputs = spec_default["root"]["dag"]["tasks"]["batch-data-pipeline"]["inputs"][
            "parameters"
        ]
        assert dp_inputs["is_gpu"]["runtimeValue"]["constant"] is (msa_method == "mmseqs2")
        assert dp_inputs["enable_flex_start"]["runtimeValue"]["constant"] is (
            msa_method == "mmseqs2"
        )

    def test_empty_string_env_vars_fall_back_to_hyperdisk_defaults_and_diskless_mode(
        self, tmp_path
    ):
        """Empty-string env overrides fall back safely to Hyperdisk ML defaults and support diskless core mode."""
        from kfp import compiler

        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline

        with patch.dict(
            os.environ,
            {
                "HYPERDISK_READ_AHEAD_KB": "",
                "HYPERDISK_MOUNT_POINT": "",
                "GCP_ZONE": "",
            },
            clear=False,
        ):
            _clear_config_cache()
            pipeline = load_vertex_pipeline(enable_flex_start=False, msa_method="jackhmmer")
            from foldrun_app.models.af2.pipeline import config as af2_config

            assert af2_config.HYPERDISK_READ_AHEAD_KB == 4096
            assert af2_config.HYPERDISK_MOUNT_POINT == "/mnt/disks/ref-db"
            assert af2_config.GCP_ZONE == "us-central1-a"
            assert not hasattr(af2_config, "STORAGE_BACKEND")
            assert not hasattr(af2_config, "NFS_SERVER")

            out = tmp_path / "af2_empty_env.yaml"
            compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out))

        raw = out.read_text(encoding="utf-8")
        spec = yaml.safe_load(raw)
        _assert_peering_free(spec, raw)

        # Diskless core mode: explicit empty HYPERDISK_DEVICE_NAME compiles with empty device name
        with patch.dict(
            os.environ,
            {
                "HYPERDISK_ML_DISK_NAME": "",
                "HYPERDISK_DEVICE_NAME": "",
            },
            clear=False,
        ):
            _clear_config_cache()
            dl_pipeline = load_vertex_pipeline(enable_flex_start=False, msa_method="jackhmmer")
            from foldrun_app.models.af2.pipeline import config as af2_dl_config

            assert af2_dl_config.HYPERDISK_DEVICE_NAME == ""
            out_dl = tmp_path / "af2_diskless.yaml"
            compiler.Compiler().compile(pipeline_func=dl_pipeline, package_path=str(out_dl))
        dl_raw = out_dl.read_text(encoding="utf-8")
        dl_spec = yaml.safe_load(dl_raw)
        _assert_peering_free(dl_spec, dl_raw)
        dp_inputs = dl_spec["root"]["dag"]["tasks"]["batch-data-pipeline"]["inputs"]["parameters"]
        assert dp_inputs["hyperdisk_device_name"]["runtimeValue"]["constant"] == ""


class TestAF2ConfigModuleIsolation:
    """Verify AF2 config module doesn't collide with OF3 or Boltz-2."""

    def test_af2_then_of3_config_isolation(self):
        """Loading AF2 pipeline then OF3 pipeline uses correct base images."""
        _clear_config_cache()
        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline as load_af2

        af2_pipeline = load_af2(enable_flex_start=False)

        from foldrun_app.models.af2.pipeline import config as af2_config

        assert af2_config.ALPHAFOLD_COMPONENTS_IMAGE == "af2-image:latest"

        _clear_config_cache()
        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline as load_of3

        of3_pipeline = load_of3(enable_flex_start=False)

        from foldrun_app.models.of3.pipeline import config as of3_config

        assert of3_config.OPENFOLD3_COMPONENTS_IMAGE == "of3-image:latest"

        assert callable(af2_pipeline)
        assert callable(of3_pipeline)

    def test_af2_then_boltz2_config_isolation(self):
        """Loading AF2 pipeline then Boltz-2 pipeline uses correct base images."""
        _clear_config_cache()
        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline as load_af2

        load_af2(enable_flex_start=False)

        from foldrun_app.models.af2.pipeline import config as af2_config

        assert af2_config.ALPHAFOLD_COMPONENTS_IMAGE == "af2-image:latest"

        _clear_config_cache()
        from foldrun_app.models.boltz2.utils.pipeline_utils import load_vertex_pipeline as load_b2

        load_b2(enable_flex_start=False)

        from foldrun_app.models.boltz2.pipeline import config as b2_config

        assert b2_config.BOLTZ2_COMPONENTS_IMAGE == "boltz2-image:stable"
