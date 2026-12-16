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

"""Tests for OF3 pipeline: source inspection, ParallelFor over seeds, templates, and GCS MSA cache."""

import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class _InMemoryBlob:
    def __init__(self, store: dict[str, bytes], key: str):
        self._store = store
        self.name = key

    @property
    def size(self) -> int:
        data = self._store.get(self.name)
        return len(data) if data is not None else 0

    def exists(self) -> bool:
        return self.name in self._store

    def download_to_filename(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as f:
            f.write(self._store[self.name])

    def upload_from_filename(self, path: str, content_type=None, if_generation_match=None) -> None:
        if if_generation_match == 0 and self.name in self._store:
            from google.api_core import exceptions as gexc

            raise gexc.PreconditionFailed("already exists")
        with open(path, "rb") as f:
            self._store[self.name] = f.read()


class _InMemoryBucket:
    def __init__(self, store: dict[str, bytes], name: str):
        self._store = store
        self.name = name

    def blob(self, blob_name: str) -> _InMemoryBlob:
        return _InMemoryBlob(self._store, f"{self.name}/{blob_name}")

    def get_blob(self, blob_name: str):
        key = f"{self.name}/{blob_name}"
        return _InMemoryBlob(self._store, key) if key in self._store else None


class _InMemoryStorageClient:
    def __init__(self):
        self.store: dict[str, bytes] = {}

    def bucket(self, name: str) -> _InMemoryBucket:
        return _InMemoryBucket(self.store, name)


class TestOF3PipelineSource:
    """Inspect OF3 pipeline source for correctness."""

    @staticmethod
    def _read_pipeline_source():
        pipeline_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "..",
            "foldrun_app",
            "models",
            "of3",
            "pipeline",
            "pipelines",
            "of3_inference_pipeline.py",
        )
        with open(pipeline_path) as f:
            return f.read()

    def test_pipeline_has_three_steps(self):
        """Pipeline has configure_seeds, Cloud Batch MSA launcher, and predict steps."""
        source = self._read_pipeline_source()
        assert "ConfigureSeedsOF3" in source
        assert "BatchMSALauncherOF3" in source
        assert "PredictOF3" in source

    def test_no_relax_step(self):
        """OF3 pipeline should NOT have a relax step."""
        source = self._read_pipeline_source()
        assert "relax_protein" not in source
        assert "JobRelaxOp" not in source

    def test_parallel_for_over_seeds(self):
        """OF3 uses ParallelFor over seed configs."""
        source = self._read_pipeline_source()
        assert "dsl.ParallelFor" in source
        assert "seed_configs" in source
        assert 'name="seed-predict"' in source

    def test_pipeline_has_retry_policies(self):
        """MSA and predict steps should have retry policies."""
        source = self._read_pipeline_source()
        retry_count = source.count(".set_retry(")
        assert retry_count == 2, f"Expected 2 set_retry() calls (MSA, predict), found {retry_count}"

    def test_peering_free_zero_nfs_mounts(self):
        """KFP pipeline tasks have zero VPC peering network= and zero nfs_mounts=, and wire Hyperdisk ML."""
        source = self._read_pipeline_source()
        assert "nfs_mounts=" not in source
        assert "network=" not in source
        assert "hyperdisk_device_name=" in source
        assert "hyperdisk_mount_path=" in source

    def test_flex_start_on_predict(self):
        """Predict step uses configurable strategy (STANDARD or FLEX_START)."""
        source = self._read_pipeline_source()
        assert "strategy=strategy" in source

    def test_passes_num_diffusion_samples(self):
        """Pipeline passes num_diffusion_samples to predict step."""
        source = self._read_pipeline_source()
        assert "num_diffusion_samples" in source

    def test_passes_seed_value(self):
        """Pipeline passes seed_value from ParallelFor to predict."""
        source = self._read_pipeline_source()
        assert "seed_value=seed_config.seed_value" in source

    def test_passes_params_gcs_path(self):
        """Pipeline passes params_gcs_path to predict step."""
        source = self._read_pipeline_source()
        assert "params_gcs_path=params_gcs_path" in source

    def test_pipeline_has_use_templates_parameter(self):
        """Pipeline has use_templates parameter (default True)."""
        source = self._read_pipeline_source()
        assert "use_templates: bool = True" in source

    def test_pipeline_passes_use_templates_to_msa(self):
        """Pipeline passes use_templates to MSA step."""
        source = self._read_pipeline_source()
        assert "use_templates=use_templates" in source

    def test_pipeline_passes_template_bundle_to_predict(self):
        """Pipeline passes matched GCS template bundle and PDB_MMCIF_PATH metadata."""
        source = self._read_pipeline_source()
        assert "template_bundle_gcs_uri" in source
        assert "PDB_MMCIF_PATH" in source

    def test_pipeline_passes_use_cueq_triangle_kernels(self):
        """Pipeline passes use_cueq_triangle_kernels to predict step."""
        source = self._read_pipeline_source()
        assert "use_cueq_triangle_kernels: bool = True" in source
        assert "use_cueq_triangle_kernels=use_cueq_triangle_kernels" in source


class TestOF3MSARunnerSource:
    """Inspect Cloud Batch MSA runner source for OF3 invariants."""

    @staticmethod
    def _read_msa_source():
        path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "..",
            "..",
            "packages",
            "batch-runner",
            "batch_runner",
            "msa_runner.py",
        )
        with open(path) as f:
            return f.read()

    def test_msa_iterates_queries_chains_format(self):
        """OF3 branch of shared MSA runner iterates over queries.*.chains."""
        import inspect

        from batch_runner import msa_runner

        of3_src = inspect.getsource(msa_runner._run_of3_msa)
        assert 'query_data.get("queries", {}).items()' in of3_src
        assert '.get("chains", [])' in of3_src
        assert 'query_data.get("sequences", [])' not in of3_src

    def test_msa_writes_to_gcs_caches(self):
        """MSA runner writes protein MSAs to shared GCS cache and RNA to of3 GCS cache."""
        source = self._read_msa_source()
        assert "protein_msa_cache_uri" in source
        assert "rna_msa_cache_uri" in source
        assert "upload_file_atomic" in source

    def test_msa_runs_jackhmmer_uniref90_and_mgnify(self):
        """MSA runner uses canonical _hits.sto basenames required by OF3 MSASettings."""
        source = self._read_msa_source()
        assert "uniref90_hits.sto" in source
        assert "mgnify_hits.sto" in source

    def test_msa_template_search_against_pdb_seqres(self):
        """MSA runner runs jackhmmer against pdb_seqres and bundles matched mmCIF templates."""
        source = self._read_msa_source()
        assert "pdb_seqres.sto" in source
        assert "pdb_seqres_path" in source
        assert "template_alignment_file_path" in source
        assert "build_templates_tar" in source

    def test_msa_template_search_guarded_by_use_templates(self):
        """Template search is only done when use_templates=True."""
        source = self._read_msa_source()
        assert "ctx.use_templates" in source

    def test_msa_injects_main_msa_file_paths_per_chain(self):
        """MSA runner injects main_msa_file_paths into each chain dict."""
        source = self._read_msa_source()
        assert 'chain["main_msa_file_paths"]' in source

    def test_msa_injects_template_path_per_chain(self):
        """MSA runner injects template_alignment_file_path into each chain dict."""
        source = self._read_msa_source()
        assert 'chain["template_alignment_file_path"]' in source

    def test_msa_handles_rna_chains(self):
        """MSA runner handles RNA chains with nhmmer."""
        source = self._read_msa_source()
        assert "nhmmer" in source
        assert "rfam" in source
        assert "rnacentral" in source

    def test_msa_pdb_seqres_existence_check(self):
        """Template search skips gracefully if pdb_seqres not present as a file on DB mount."""
        source = self._read_msa_source()
        assert "os.path.isfile(pdb_seqres_path)" in source


class TestOF3PredictTemplateArgs:
    """Verify predict_of3 component template and GCS staging handling."""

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

    def test_predict_has_use_templates_parameter(self):
        source = self._read_predict_source()
        assert "use_templates: bool = True" in source

    def test_predict_has_params_gcs_path_and_template_bundle_parameters(self):
        source = self._read_predict_source()
        assert "params_gcs_path: str" in source
        assert "template_bundle_gcs_uri: str" in source
        assert "nfs_mmcif_dir" not in source
        assert "nfs_params_path" not in source

    def test_predict_writes_runner_yaml_for_templates(self):
        source = self._read_predict_source()
        assert "runner.yaml" in source
        assert "template_preprocessor_settings" in source

    def test_predict_sets_structure_directory_in_runner_yaml(self):
        source = self._read_predict_source()
        assert "structure_directory" in source
        assert "effective_mmcif_dir" in source

    def test_predict_disables_fetch_missing_in_runner_yaml(self):
        source = self._read_predict_source()
        assert "fetch_missing_structures" in source
        assert "False" in source

    def test_predict_passes_runner_yaml_to_run_openfold(self):
        source = self._read_predict_source()
        assert "--runner_yaml=" in source

    def test_predict_disables_msa_output_copies_in_runner_yaml(self):
        source = self._read_predict_source()
        assert "msa_computation_settings" in source
        assert "save_openfold_outputs" in source
        assert "save_colabfold_outputs" in source
        assert "save_mappings" in source

    def test_predict_has_use_cueq_triangle_kernels_parameter(self):
        source = self._read_predict_source()
        assert "use_cueq_triangle_kernels: bool = True" in source

    def test_predict_configures_cueq_triangle_kernels_in_runner_yaml(self):
        source = self._read_predict_source()
        assert "if use_cueq_triangle_kernels:" in source
        assert "model_update" in source
        assert "use_cueq_triangle_kernels" in source
        assert "use_deepspeed_evo_attention" in source

    def test_predict_rejects_legacy_checkpoints(self, tmp_path, monkeypatch):
        """predict_of3 raises ValueError when given a deprecated pre-OpenBind checkpoint."""
        import sys

        from foldrun_app.models.of3.pipeline import config as of3_config

        monkeypatch.setitem(sys.modules, "config", of3_config)
        from foldrun_app.models.of3.pipeline.components.predict import predict_of3

        with pytest.raises(ValueError, match="deprecated checkpoint"):
            predict_of3.python_func(
                updated_query_json=SimpleNamespace(path=str(tmp_path / "q.json"), uri="gs://b/q"),
                seed_value=42,
                num_diffusion_samples=1,
                params_gcs_path="gs://b/of3/params/of3-p2-155k.pt",
                predicted_structure=SimpleNamespace(
                    path=str(tmp_path / "p"), uri="gs://b/p", metadata={}
                ),
                confidence_json=SimpleNamespace(
                    path=str(tmp_path / "c"), uri="gs://b/c", metadata={}
                ),
                authorized_weights_bucket="b",
            )

    def test_predict_selects_matching_cif_for_winning_confidence_sample(
        self, tmp_path, monkeypatch
    ):
        """Verify predict_of3 selects the CIF matching the winning confidence sample."""
        import sys

        import yaml

        from foldrun_app.models.of3.pipeline import config as of3_config

        monkeypatch.setitem(sys.modules, "config", of3_config)
        from foldrun_app.models.of3.pipeline.components.predict import predict_of3

        client = _InMemoryStorageClient()
        client.store["weights-bkt/of3/params/of3-ob-2025-06-30-174k.pt"] = b"ckpt-bytes"

        query_json_path = tmp_path / "query.json"
        query_json_path.write_text(
            json.dumps({"queries": {"test_query": {"chains": [{"sequence": "ACDE"}]}}})
        )

        output_dir = tmp_path / "outputs"
        output_dir.mkdir()
        predicted_structure_path = output_dir / "predicted_structure"
        confidence_json_path = output_dir / "confidence_json"

        seed_dir = output_dir / "test_query" / "seed_42"
        seed_dir.mkdir(parents=True)

        # Sample 0 has lower score
        (seed_dir / "test_query_seed_42_sample_0_confidences_aggregated.json").write_text(
            json.dumps({"ptm": 0.45, "sample_ranking_score": 0.45})
        )
        (seed_dir / "test_query_seed_42_sample_0_model.cif").write_text("SAMPLE_0_CIF_CONTENT")

        # Sample 1 has higher score
        (seed_dir / "test_query_seed_42_sample_1_confidences_aggregated.json").write_text(
            json.dumps({"ptm": 0.92, "sample_ranking_score": 0.92})
        )
        (seed_dir / "test_query_seed_42_sample_1_model.cif").write_text("SAMPLE_1_CIF_CONTENT")

        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
        orig_listdir = os.listdir
        monkeypatch.setattr(os, "listdir", lambda path: sorted(orig_listdir(path)))

        updated_query_json = SimpleNamespace(
            path=str(query_json_path), uri="gs://bucket/runs/q.json"
        )
        predicted_structure = SimpleNamespace(
            path=str(predicted_structure_path), uri="gs://bucket/pred", metadata={}
        )
        confidence_json = SimpleNamespace(
            path=str(confidence_json_path), uri="gs://bucket/conf", metadata={}
        )

        with patch("google.cloud.storage.Client", return_value=client):
            predict_of3.python_func(
                updated_query_json=updated_query_json,
                seed_value=42,
                num_diffusion_samples=2,
                params_gcs_path="gs://weights-bkt/of3/params/of3-ob-2025-06-30-174k.pt",
                predicted_structure=predicted_structure,
                confidence_json=confidence_json,
                use_templates=False,
                authorized_weights_bucket="weights-bkt",
            )

        selected_conf = json.loads(confidence_json_path.read_text())
        selected_cif = predicted_structure_path.read_text()
        runner_cfg = yaml.safe_load((output_dir / "runner.yaml").read_text())

        assert selected_conf["ptm"] == 0.92
        assert selected_cif == "SAMPLE_1_CIF_CONTENT"
        assert runner_cfg["msa_computation_settings"]["save_openfold_outputs"] is False
        assert predicted_structure.metadata["checkpoint"] == "of3-ob-2025-06-30-174k.pt"
        assert confidence_json.metadata["checkpoint"] == "of3-ob-2025-06-30-174k.pt"


class TestOF3MSAPipelineCacheBehavior:
    """Validate OF3 GCS MSA cache lookup, list injection, RNA nhmmer, core isolation, and custom gs:// paths."""

    @staticmethod
    def _fake_hmmer_writer(invoked: list[list[str]]):
        def _run(cmd, check=False, **kwargs):
            invoked.append(list(cmd))
            out_idx = cmd.index("-A") + 1
            out_sto = cmd[out_idx]
            with open(out_sto, "w", encoding="utf-8") as f:
                f.write("# STOCKHOLM 1.0\nprotein_q ACDEFGHIK\n//\n")
            return subprocess.CompletedProcess(cmd, 0)

        return _run

    def test_main_msa_file_paths_is_list_on_cache_miss_and_hit(self, tmp_path, monkeypatch):
        """chain['main_msa_file_paths'] must be a list of gs:// URIs on both cache miss and hit."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        for db_name in ("uniref90.fasta", "mgnify.fasta", "pdb_seqres.fasta"):
            (db_mount / db_name).write_text(">dummy\nACDEFGHIK\n")

        client = _InMemoryStorageClient()
        query_payload = {
            "queries": {
                "q1": {
                    "chains": [
                        {
                            "molecule_type": "protein",
                            "chain_ids": ["A"],
                            "sequence": "ACDEFGHIKLMNPQRSTVWY",
                        }
                    ]
                }
            }
        }
        client.store["data-bkt/runs/r1/query.json"] = json.dumps(query_payload).encode("utf-8")
        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))

        db_paths = {
            "uniref90": "uniref90.fasta",
            "mgnify": "mgnify.fasta",
            "pdb_seqres": "pdb_seqres.fasta",
        }
        # Run 1: cold miss
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/r1/query.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/r1/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/r1/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": True,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert len(invoked) == 3
        out1 = json.loads(client.store["data-bkt/runs/r1/out.json"].decode("utf-8"))
        paths1 = out1["queries"]["q1"]["chains"][0]["main_msa_file_paths"]
        assert isinstance(paths1, list) and len(paths1) == 2
        assert all(p.startswith("gs://data-bkt/caches/shared_msas_cache/") for p in paths1)

        # Run 2: warm cache hit -> zero HMMER invocations
        invoked.clear()
        client.store["data-bkt/runs/r2/query.json"] = json.dumps(query_payload).encode("utf-8")
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/r2/query.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/r2/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/r2/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": True,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert invoked == []
        out2 = json.loads(client.store["data-bkt/runs/r2/out.json"].decode("utf-8"))
        assert out2["queries"]["q1"]["chains"][0]["main_msa_file_paths"] == paths1

    def test_template_alignment_added_when_protein_msa_already_cached(self, tmp_path, monkeypatch):
        """When protein .sto hits exist in GCS without pdb_seqres.sto, only pdb_seqres jackhmmer runs."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        for db_name in ("uniref90.fasta", "mgnify.fasta", "pdb_seqres.fasta"):
            (db_mount / db_name).write_text(">dummy\nACDEFGHIK\n")

        client = _InMemoryStorageClient()
        query_payload = {
            "queries": {
                "q1": {
                    "chains": [
                        {
                            "molecule_type": "protein",
                            "chain_ids": ["A"],
                            "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
                        }
                    ]
                }
            }
        }
        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))
        db_paths = {
            "uniref90": "uniref90.fasta",
            "mgnify": "mgnify.fasta",
            "pdb_seqres": "pdb_seqres.fasta",
        }

        # Run 1 without templates -> warms uniref90 + mgnify only
        client.store["data-bkt/runs/no_tpl/q.json"] = json.dumps(query_payload).encode("utf-8")
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/no_tpl/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/no_tpl/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/no_tpl/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert len(invoked) == 2

        # Run 2 with templates -> ONLY pdb_seqres runs
        invoked.clear()
        client.store["data-bkt/runs/with_tpl/q.json"] = json.dumps(query_payload).encode("utf-8")
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/with_tpl/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/with_tpl/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/with_tpl/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": True,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert len(invoked) == 1
        assert invoked[0][-1].endswith("pdb_seqres.fasta")
        out2 = json.loads(client.store["data-bkt/runs/with_tpl/out.json"].decode("utf-8"))
        assert out2["queries"]["q1"]["chains"][0]["template_alignment_file_path"].endswith(
            "/pdb_seqres.sto"
        )

    def test_rna_msa_executes_nhmmer_against_default_databases_yaml_paths(
        self, tmp_path, monkeypatch
    ):
        """RNA chains run nhmmer against rfam and rnacentral and populate GCS RNA cache."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        (db_mount / "rfam").mkdir(parents=True)
        (db_mount / "rnacentral").mkdir(parents=True)
        (db_mount / "rfam" / "rfam.fasta").write_text(">rfam1\nGGGCUAUUAGCUCAGUUGG\n")
        (db_mount / "rnacentral" / "rnacentral.fasta").write_text(">rnac1\nGGGCUAUUAGCUCAGUUGG\n")

        client = _InMemoryStorageClient()
        query_payload = {
            "queries": {
                "rna_q": {
                    "chains": [
                        {
                            "molecule_type": "rna",
                            "chain_ids": ["R"],
                            "sequence": "GGGCUAUUAGCUCAGUUGGUUAGAGCGCACCCCUGAUAAGGGUGAGGUCGCUGAUUCGAAUUCAGCAUAGCCCA",
                        }
                    ]
                }
            }
        }
        client.store["data-bkt/runs/rna/q.json"] = json.dumps(query_payload).encode("utf-8")
        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))

        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/rna/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/rna/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/rna/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": {
                    "rfam": "rfam/rfam.fasta",
                    "rnacentral": "rnacentral/rnacentral.fasta",
                },
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert len(invoked) == 2
        assert all(cmd[0] == "nhmmer" for cmd in invoked)
        out = json.loads(client.store["data-bkt/runs/rna/out.json"].decode("utf-8"))
        rna_paths = out["queries"]["rna_q"]["chains"][0]["main_msa_file_paths"]
        assert len(rna_paths) == 2
        assert any(p.endswith("/rfam_hits.sto") for p in rna_paths)
        assert any(p.endswith("/rnacentral_hits.sto") for p in rna_paths)

    def test_rna_msa_empty_metadata_paths_do_not_execute_against_mount_root(
        self, tmp_path, monkeypatch
    ):
        """Empty rfam/rnacentral metadata entries skip nhmmer cleanly."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        client = _InMemoryStorageClient()
        client.store["data-bkt/runs/rna_empty/q.json"] = json.dumps(
            {
                "queries": {
                    "q1": {
                        "chains": [
                            {
                                "molecule_type": "rna",
                                "chain_ids": ["R"],
                                "sequence": "GGGCUAUUAGCUCAGUUGG",
                            }
                        ]
                    }
                }
            }
        ).encode("utf-8")
        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))

        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/rna_empty/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/rna_empty/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/rna_empty/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": {"rfam": "", "rnacentral": ""},
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert invoked == []

    def test_core_mode_missing_databases_writes_isolated_sto_and_upgrades_later(
        self, tmp_path, monkeypatch
    ):
        """Core mode writes single-seq .sto outside shared cache; once DBs arrive, full MSA runs."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        client = _InMemoryStorageClient()
        query_payload = {
            "queries": {
                "q1": {
                    "chains": [
                        {
                            "molecule_type": "protein",
                            "chain_ids": ["A"],
                            "sequence": "ACDEFGHIKLMNPQRSTVWY",
                        }
                    ]
                }
            }
        }
        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))
        db_paths = {"uniref90": "uniref90.fasta", "mgnify": "mgnify.fasta"}

        # Run 1: DBs missing -> isolated core_msas/, zero shared cache writes
        client.store["data-bkt/runs/core/q.json"] = json.dumps(query_payload).encode("utf-8")
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/core/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/core/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/core/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert invoked == []
        assert not any(k.startswith("data-bkt/caches/") for k in client.store)
        out_core = json.loads(client.store["data-bkt/runs/core/out.json"].decode("utf-8"))
        assert "/core_msas/" in out_core["queries"]["q1"]["chains"][0]["main_msa_file_paths"][0]

        # Run 2: DBs now present -> full jackhmmer runs and promotes to shared_msas_cache
        (db_mount / "uniref90.fasta").write_text(">u\nACDEFGHIK\n")
        (db_mount / "mgnify.fasta").write_text(">m\nACDEFGHIK\n")
        client.store["data-bkt/runs/full/q.json"] = json.dumps(query_payload).encode("utf-8")
        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/full/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/full/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/full/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        assert len(invoked) == 2
        assert any(k.startswith("data-bkt/caches/shared_msas_cache/") for k in client.store)

    def test_preserves_custom_gcs_msa_and_template_paths_and_rejects_local(
        self, tmp_path, monkeypatch
    ):
        """Authorized gs:// custom MSA/template paths are preserved; local paths raise ValueError."""
        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        (db_mount / "pdb_seqres.fasta").write_text(">1abc_A\nACDEFGHIK\n")

        client = _InMemoryStorageClient()
        custom_msa = "gs://data-bkt/custom/my_msa.sto"
        custom_tpl = "gs://data-bkt/custom/my_tpl.sto"
        client.store["data-bkt/custom/my_msa.sto"] = b"# STOCKHOLM 1.0\nq ACDEFGHIK\n//\n"
        client.store["data-bkt/custom/my_tpl.sto"] = b"# STOCKHOLM 1.0\n1abc_A/1-9 ACDEFGHIK\n//\n"
        client.store["data-bkt/runs/custom/q.json"] = json.dumps(
            {
                "queries": {
                    "q1": {
                        "chains": [
                            {
                                "molecule_type": "protein",
                                "chain_ids": ["A"],
                                "sequence": "ACDEFGHIK",
                                "main_msa_file_paths": [custom_msa],
                                "template_alignment_file_path": custom_tpl,
                            },
                            {
                                "molecule_type": "protein",
                                "chain_ids": ["B"],
                                "sequence": "MNPQRSTVW",
                                "main_msa_file_paths": [custom_msa],
                            },
                        ]
                    }
                }
            }
        ).encode("utf-8")

        invoked: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", self._fake_hmmer_writer(invoked))

        resp = run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": "gs://data-bkt/runs/custom/q.json",
                "output_query_gcs_uri": "gs://data-bkt/runs/custom/out.json",
                "response_gcs_uri": "gs://data-bkt/runs/custom/resp.json",
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": {"pdb_seqres": "pdb_seqres.fasta"},
                "use_templates": True,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )
        # Only chain B needed pdb_seqres template search
        assert len(invoked) == 1
        out = json.loads(client.store["data-bkt/runs/custom/out.json"].decode("utf-8"))
        chain_a, chain_b = out["queries"]["q1"]["chains"]
        assert chain_a["main_msa_file_paths"] == [custom_msa]
        assert chain_a["template_alignment_file_path"] == custom_tpl
        assert chain_b["main_msa_file_paths"] == [custom_msa]
        assert chain_b["template_alignment_file_path"].endswith("pdb_seqres.sto")
        assert resp["query_metadata"]["msa_chains"] == 2
        assert resp["query_metadata"]["template_chains"] == 2

        # Local path must fail closed
        client.store["data-bkt/runs/local_bad/q.json"] = json.dumps(
            {
                "queries": {
                    "q1": {
                        "chains": [
                            {
                                "molecule_type": "protein",
                                "chain_ids": ["A"],
                                "sequence": "ACDEFGHIK",
                                "main_msa_file_paths": ["/mnt/nfs/foldrun/custom_msas/local.sto"],
                            }
                        ]
                    }
                }
            }
        ).encode("utf-8")
        with pytest.raises(ValueError, match=r"Local MSA path .* is not permitted"):
            run_msa_request(
                {
                    "model_format": "of3",
                    "query_gcs_uri": "gs://data-bkt/runs/local_bad/q.json",
                    "output_query_gcs_uri": "gs://data-bkt/runs/local_bad/out.json",
                    "response_gcs_uri": "gs://data-bkt/runs/local_bad/resp.json",
                    "cache_bucket": "data-bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {},
                    "use_templates": False,
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )


class TestOF3SubmitPredictionToolCuEq:
    """Verify OF3SubmitPredictionTool handling of cuEquivariance triangle kernels."""

    @staticmethod
    def _run_tool_with_mock_job(args: dict, env_overrides: dict | None = None):
        from foldrun_app.models.of3.tools.submit_prediction import OF3SubmitPredictionTool

        mock_job = MagicMock()
        with patch("google.cloud.aiplatform.init"), patch("google.cloud.storage.Client"):
            tool = OF3SubmitPredictionTool(tool_config={"name": "of3_submit_prediction"})

        query_content = json.dumps(
            {
                "queries": {
                    "test_q": {
                        "chains": [
                            {
                                "molecule_type": "protein",
                                "chain_ids": ["A"],
                                "sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG",
                            }
                        ]
                    }
                }
            }
        )
        base_args = {"input": query_content, "job_name": "test_cueq"}
        base_args.update(args)

        env = env_overrides or {}
        with (
            patch.dict(os.environ, env),
            patch.object(tool, "_upload_to_gcs"),
            patch.object(
                tool,
                "_ensure_storage_config",
                return_value=(
                    "projects/123/global/networks/test-net",
                    "psp-ref-db-20261214-000000",
                ),
            ),
            patch.object(
                tool,
                "_prepare_batch_msa_template",
                return_value="projects/test-project/global/instanceTemplates/tmpl-1",
            ),
            patch.object(tool.storage_client, "bucket") as mock_bucket,
            patch(
                "foldrun_app.models.of3.tools.submit_prediction.vertex_ai.PipelineJob",
                return_value=mock_job,
            ) as mock_pipeline_job_cls,
        ):
            mock_blob = MagicMock()
            mock_blob.exists.return_value = True
            mock_bucket.return_value.blob.return_value = mock_blob

            result = tool.run(base_args)
            call_kwargs = mock_pipeline_job_cls.call_args[1]
            return result, call_kwargs

    def test_default_enables_cueq(self):
        """When use_cueq_triangle_kernels is omitted, it defaults to True and uses params_gcs_path."""
        result, call_kwargs = self._run_tool_with_mock_job({})
        assert result["status"] == "submitted"
        assert call_kwargs["parameter_values"]["use_cueq_triangle_kernels"] is True
        assert call_kwargs["parameter_values"]["params_gcs_path"].startswith("gs://")
        assert "nfs_params_path" not in call_kwargs["parameter_values"]
        assert call_kwargs["labels"]["use_cueq"] == "true"

    def test_explicit_false_disables_cueq(self):
        """When use_cueq_triangle_kernels=False is passed, it is respected."""
        result, call_kwargs = self._run_tool_with_mock_job({"use_cueq_triangle_kernels": False})
        assert result["status"] == "submitted"
        assert call_kwargs["parameter_values"]["use_cueq_triangle_kernels"] is False
        assert call_kwargs["labels"]["use_cueq"] == "false"

    def test_env_var_override_disables_cueq(self):
        """When OF3_USE_CUEQ_TRIANGLE_KERNELS=false, default becomes False."""
        result, call_kwargs = self._run_tool_with_mock_job(
            {}, env_overrides={"OF3_USE_CUEQ_TRIANGLE_KERNELS": "false"}
        )
        assert result["status"] == "submitted"
        assert call_kwargs["parameter_values"]["use_cueq_triangle_kernels"] is False
        assert call_kwargs["labels"]["use_cueq"] == "false"
