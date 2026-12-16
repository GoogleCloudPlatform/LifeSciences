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

"""Tests for OF3 pipeline compilation and config isolation."""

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
        "OPENFOLD3_COMPONENTS_IMAGE": "of3-image:stable",
        "HYPERDISK_ML_DISK_NAME": "psp-ref-db-20261214-000000",
        "HYPERDISK_DEVICE_NAME": "ref-db",
        "HYPERDISK_MOUNT_POINT": "/mnt/disks/ref-db",
        "HYPERDISK_READ_AHEAD_KB": "4096",
        "NETWORK": "projects/123/global/networks/test-net",
        "PREDICT_MACHINE_TYPE": "a2-highgpu-1g",
        "PREDICT_ACCELERATOR_TYPE": "NVIDIA_TESLA_A100",
        "PREDICT_ACCELERATOR_COUNT": "1",
        "GOOGLE_CLOUD_PROJECT": "test-project",
        "GOOGLE_CLOUD_LOCATION": "global",
    }
    with patch.dict(os.environ, env, clear=False):
        yield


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


class TestConfigModuleIsolation:
    """Verify AF2 and OF3 get their own config module (no cache collision)."""

    def test_af2_then_of3_config_isolation(self):
        """Loading AF2 pipeline then OF3 pipeline uses correct base images."""
        # Clear any cached config and pipeline modules
        for key in list(sys.modules.keys()):
            if (
                key
                in {
                    "foldrun_app.models.af2.pipeline.config",
                    "foldrun_app.models.of3.pipeline.config",
                }
                or "pipeline.pipelines" in key
            ):
                del sys.modules[key]
        for pkg_name in ("foldrun_app.models.af2.pipeline", "foldrun_app.models.of3.pipeline"):
            pkg = sys.modules.get(pkg_name)
            if pkg and hasattr(pkg, "config"):
                delattr(pkg, "config")

        # Load AF2 pipeline
        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline as load_af2

        af2_pipeline = load_af2(enable_flex_start=False)

        # Verify AF2's config was used (check the cached config module)
        # The AF2 component imports should have used af2's config
        from foldrun_app.models.af2.pipeline import config as af2_config

        assert af2_config.ALPHAFOLD_COMPONENTS_IMAGE == "af2-image:latest"

        # Now load OF3 pipeline (in same process)
        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline as load_of3

        of3_pipeline = load_of3(enable_flex_start=False)

        # Verify OF3's config was used
        from foldrun_app.models.of3.pipeline import config as of3_config

        assert of3_config.OPENFOLD3_COMPONENTS_IMAGE == "of3-image:stable"

        # Both pipelines should be callable
        assert callable(af2_pipeline)
        assert callable(of3_pipeline)

    def test_of3_then_af2_config_isolation(self):
        """Loading OF3 pipeline then AF2 pipeline uses correct base images."""
        for key in list(sys.modules.keys()):
            if (
                key
                in {
                    "foldrun_app.models.af2.pipeline.config",
                    "foldrun_app.models.of3.pipeline.config",
                }
                or "pipeline.pipelines" in key
            ):
                del sys.modules[key]
        for pkg_name in ("foldrun_app.models.af2.pipeline", "foldrun_app.models.of3.pipeline"):
            pkg = sys.modules.get(pkg_name)
            if pkg and hasattr(pkg, "config"):
                delattr(pkg, "config")

        # Load OF3 first
        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline as load_of3

        load_of3(enable_flex_start=True)

        from foldrun_app.models.of3.pipeline import config as of3_config

        assert of3_config.OPENFOLD3_COMPONENTS_IMAGE == "of3-image:stable"

        # Then AF2
        from foldrun_app.models.af2.utils.pipeline_utils import load_vertex_pipeline as load_af2

        load_af2(enable_flex_start=True, msa_method="jackhmmer")

        from foldrun_app.models.af2.pipeline import config as af2_config

        assert af2_config.ALPHAFOLD_COMPONENTS_IMAGE == "af2-image:latest"


class TestOF3PipelineCompilation:
    """Actually compile the OF3 pipeline to YAML and verify structure."""

    def test_pipeline_compiles_to_yaml(self):
        """OF3 pipeline compiles to valid YAML without error."""
        for key in list(sys.modules.keys()):
            if key == "config":
                del sys.modules[key]

        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=True)

        # Compile to YAML
        output_path = os.path.join(tempfile.gettempdir(), "of3_test_pipeline.yaml")
        from kfp import compiler

        compiler.Compiler().compile(
            pipeline_func=pipeline,
            package_path=output_path,
        )

        # Verify valid YAML
        with open(output_path) as f:
            pipeline_yaml = yaml.safe_load(f)

        assert "pipelineSpec" in pipeline_yaml or "components" in pipeline_yaml
        os.remove(output_path)

    def test_compiled_pipeline_has_two_tasks(self):
        """Compiled pipeline has MSA and predict tasks."""
        for key in list(sys.modules.keys()):
            if key == "config":
                del sys.modules[key]

        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)

        output_path = os.path.join(tempfile.gettempdir(), "of3_test_pipeline2.yaml")
        from kfp import compiler

        compiler.Compiler().compile(
            pipeline_func=pipeline,
            package_path=output_path,
        )

        with open(output_path) as f:
            pipeline_yaml = yaml.safe_load(f)

        # Check pipeline spec for task names
        pipeline_spec = yaml.dump(pipeline_yaml)
        assert "predict" in pipeline_spec.lower()
        assert "msa" in pipeline_spec.lower()

        os.remove(output_path)

    def test_compiled_pipeline_no_relax(self):
        """Compiled pipeline YAML contains no relax references."""
        for key in list(sys.modules.keys()):
            if key == "config":
                del sys.modules[key]

        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline

        pipeline = load_vertex_pipeline(enable_flex_start=False)

        output_path = os.path.join(tempfile.gettempdir(), "of3_test_pipeline3.yaml")
        from kfp import compiler

        compiler.Compiler().compile(
            pipeline_func=pipeline,
            package_path=output_path,
        )

        with open(output_path) as f:
            pipeline_spec = f.read()

        assert "relax" not in pipeline_spec.lower()
        os.remove(output_path)

    def test_compiled_pipeline_is_peering_free_and_air_gapped(self, tmp_path):
        """Compiled OF3 YAML has zero network/nfs_mounts and runs air-gapped with params_gcs_path."""
        from kfp import compiler

        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline

        for key in list(sys.modules.keys()):
            if key == "config":
                del sys.modules[key]

        with patch.dict(os.environ, {"BATCH_LAUNCHER_IMAGE": "launcher:airgap"}, clear=False):
            pipeline = load_vertex_pipeline(enable_flex_start=False)
            out_default = tmp_path / "of3_peering_free.yaml"
            compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out_default))
        raw_default = out_default.read_text(encoding="utf-8")
        spec_default = yaml.safe_load(raw_default)
        _assert_peering_free(spec_default, raw_default)

        components_default = spec_default["components"]
        custom_job_default = [
            name
            for name, comp in components_default.items()
            if "worker_pool_specs" in comp.get("inputDefinitions", {}).get("parameters", {})
        ]
        assert custom_job_default == ["comp-predict-of3"]
        # Predict container skips runtime pip install (air-gap parity)
        predict_wps = components_default["comp-predict-of3"]["inputDefinitions"]["parameters"][
            "worker_pool_specs"
        ]["defaultValue"]
        assert "pip install" not in " ".join(predict_wps[0]["container_spec"]["command"])
        # Launcher & seed config use air-gapped BATCH_LAUNCHER_IMAGE with no runtime pip install
        executors_default = spec_default["deploymentSpec"]["executors"]
        for exec_name in ("exec-batch-msa-launcher", "exec-configure-seeds"):
            c = executors_default[exec_name]["container"]
            assert c["image"] == "launcher:airgap"
            assert "pip install" not in " ".join(c.get("command", []) + c.get("args", []))
        # db_metadata includes pdb_mmcif, template_bundle_uri is wired, and params_gcs_path is used
        assert "pdb_mmcif" in raw_default
        assert "template_bundle_uri" in raw_default
        assert "template_bundle_gcs_uri" in raw_default
        assert "params_gcs_path" in raw_default
        assert "nfs_params_path" not in raw_default
        assert "nfs_mmcif_dir" not in raw_default

    def test_empty_string_env_vars_fall_back_to_hyperdisk_defaults_and_diskless_mode(
        self, tmp_path
    ):
        """Empty-string env overrides fall back safely to Hyperdisk ML defaults and support diskless core mode."""
        from kfp import compiler

        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline

        with patch.dict(
            os.environ,
            {
                "HYPERDISK_READ_AHEAD_KB": "",
                "HYPERDISK_MOUNT_POINT": "",
                "GCP_ZONE": "",
            },
            clear=False,
        ):
            pipeline = load_vertex_pipeline(enable_flex_start=False)
            from foldrun_app.models.of3.pipeline import config as of3_config

            assert of3_config.HYPERDISK_READ_AHEAD_KB == 4096
            assert of3_config.HYPERDISK_MOUNT_POINT == "/mnt/disks/ref-db"
            assert of3_config.GCP_ZONE == "us-central1-a"
            assert not hasattr(of3_config, "STORAGE_BACKEND")
            assert not hasattr(of3_config, "NFS_SERVER")

            out = tmp_path / "of3_empty_env.yaml"
            compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(out))

        raw = out.read_text(encoding="utf-8")
        spec = yaml.safe_load(raw)
        _assert_peering_free(spec, raw)

        # Diskless core mode
        with patch.dict(
            os.environ, {"HYPERDISK_ML_DISK_NAME": "", "HYPERDISK_DEVICE_NAME": ""}, clear=False
        ):
            dl_pipeline = load_vertex_pipeline(enable_flex_start=False)
            out_dl = tmp_path / "of3_diskless.yaml"
            compiler.Compiler().compile(pipeline_func=dl_pipeline, package_path=str(out_dl))
        dl_spec = yaml.safe_load(out_dl.read_text(encoding="utf-8"))
        msa_params = dl_spec["root"]["dag"]["tasks"]["batch-msa-launcher"]["inputs"]["parameters"]
        assert msa_params["hyperdisk_device_name"]["runtimeValue"]["constant"] == ""


class TestOF3PredictComponentArgs:
    """Verify predict component has correct CLI args for run_openfold."""

    @staticmethod
    def _read_predict_source():
        path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "..",
            "foldrun_app",
            "models",
            "of3",
            "pipeline",
            "components",
            "predict.py",
        )
        with open(path) as f:
            return f.read()

    def test_uses_run_openfold_cli(self):
        """Predict component uses run_openfold CLI entrypoint (not python -m)."""
        source = self._read_predict_source()
        assert '"run_openfold"' in source
        assert '"predict"' in source

    def test_passes_query_json(self):
        """Predict passes --query_json flag."""
        source = self._read_predict_source()
        assert "--query_json=" in source

    def test_passes_inference_ckpt_path(self):
        """Predict passes --inference_ckpt_path for GCS-staged weights."""
        source = self._read_predict_source()
        assert "--inference_ckpt_path=" in source

    def test_no_ccd_path_flag(self):
        """OF3 resolves CCD internally — no --ccd_path flag."""
        source = self._read_predict_source()
        assert "--ccd_path" not in source

    def test_disables_msa_server(self):
        """Predict uses --use_msa_server=False (precomputed MSAs)."""
        source = self._read_predict_source()
        assert "--use_msa_server=False" in source

    def test_templates_flag_is_dynamic(self):
        """Predict passes --use_templates dynamically (not hardcoded False)."""
        source = self._read_predict_source()
        # Must be a dynamic flag — template support is now configurable
        assert "--use_templates=" in source
        # Should NOT be hardcoded to False (was the old behaviour, now configurable)
        assert '"--use_templates=False"' not in source

    def test_patches_query_json_seeds(self):
        """Predict patches query JSON seeds field for correct output directory naming."""
        source = self._read_predict_source()
        assert "patched_query" in source
        assert '["seeds"]' in source

    def test_num_model_seeds_is_one(self):
        """Each predict task runs with --num_model_seeds=1 (one seed per GPU)."""
        source = self._read_predict_source()
        assert '"--num_model_seeds=1"' in source

    def test_passes_num_diffusion_samples(self):
        """Predict passes --num_diffusion_samples to OF3 CLI."""
        source = self._read_predict_source()
        assert "--num_diffusion_samples=" in source

    def test_no_bare_seed_flag(self):
        """OF3 predict doesn't use --seed (no such flag)."""
        source = self._read_predict_source()
        assert "'--seed=" not in source

    def test_passes_output_dir(self):
        """Predict passes --output_dir flag."""
        source = self._read_predict_source()
        assert "--output_dir=" in source

    def test_outputs_cif(self):
        """Predict outputs .cif format (not .pdb)."""
        source = self._read_predict_source()
        assert ".cif" in source
        assert ".pdb" not in source

    def test_outputs_confidence_json(self):
        """Predict captures confidences_aggregated.json."""
        source = self._read_predict_source()
        assert "confidences_aggregated.json" in source
