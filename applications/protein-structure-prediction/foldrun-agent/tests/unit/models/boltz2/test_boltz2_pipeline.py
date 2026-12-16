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

"""Tests for BOLTZ2 pipeline: source inspection, ParallelFor over seeds, no relax."""

import os

import pytest
import yaml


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


class TestBOLTZ2PipelineSource:
    """Inspect BOLTZ2 pipeline source for correctness."""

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
            "boltz2",
            "pipeline",
            "pipelines",
            "boltz2_inference_pipeline.py",
        )
        with open(pipeline_path) as f:
            return f.read()

    def test_pipeline_has_three_steps(self):
        """Pipeline has configure_seeds, Cloud Batch MSA launcher, and predict steps."""
        source = self._read_pipeline_source()
        assert "ConfigureSeedsBOLTZ2" in source
        assert "BatchMSALauncherBOLTZ2" in source
        assert "PredictBOLTZ2" in source

    def test_no_relax_step(self):
        """BOLTZ2 pipeline should NOT have a relax step."""
        source = self._read_pipeline_source()
        assert "relax_protein" not in source
        assert "JobRelaxOp" not in source

    def test_parallel_for_over_seeds(self):
        """BOLTZ2 uses ParallelFor over seed configs."""
        source = self._read_pipeline_source()
        assert "dsl.ParallelFor" in source
        assert "seed_configs" in source
        assert 'name="seed-predict"' in source

    def test_pipeline_has_retry_policies(self):
        """MSA and predict steps should have retry policies."""
        source = self._read_pipeline_source()
        retry_count = source.count(".set_retry(")
        assert retry_count == 2, f"Expected 2 set_retry() calls (MSA, predict), found {retry_count}"

    def test_peering_free_zero_nfs_mounts_on_kfp_tasks(self):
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

    def test_passes_cache_gcs_path(self):
        """Pipeline passes cache_gcs_path (GCS weights+CCD URI) to predict step."""
        source = self._read_pipeline_source()
        assert "cache_gcs_path=cache_gcs_path" in source


class TestBOLTZ2MSARunnerSource:
    """Inspect Cloud Batch MSA runner source for Boltz-2 invariants."""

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

    def test_msa_writes_to_gcs_cache(self):
        """MSA runner uses content-addressed GCS cache URIs and atomic uploads."""
        source = self._read_msa_source()
        assert "protein_msa_cache_uri" in source
        assert "upload_file_atomic" in source

    def test_msa_uses_sequence_hash_for_cache_key(self):
        """MSA runner uses SHA256 sequence hash as cache key."""
        source = self._read_msa_source()
        assert "chain_sequence_hash" in source
        assert "seq_hash" in source

    def test_msa_cache_hit_skips_jackhmmer(self):
        """Cache hit path reuses combined.a3m without running jackhmmer."""
        source = self._read_msa_source()
        assert "GCS cache hit (combined.a3m)" in source
        assert 'combined.a3m"' in source

    def test_msa_runs_jackhmmer_uniref90_and_mgnify(self):
        """MSA runner runs jackhmmer against uniref90 and mgnify."""
        source = self._read_msa_source()
        assert "uniref90_path" in source
        assert "mgnify_path" in source
        assert "jackhmmer" in source

    def test_msa_injects_combined_a3m_as_msa_field(self):
        """MSA runner injects combined.a3m GCS URI as msa: field in protein chain."""
        source = self._read_msa_source()
        assert 'prot_data["msa"]' in source
        assert "combined.a3m" in source

    def test_msa_skips_non_protein_chains(self):
        """MSA runner skips RNA, DNA, and ligand chains (Boltz-2 schema)."""
        source = self._read_msa_source()
        assert '"protein" not in seq_entry' in source

    def test_msa_retains_canonical_sto_for_cross_model_reuse(self):
        """Canonical .sto + combined.a3m filenames are retained for cross-model reuse."""
        source = self._read_msa_source()
        assert "uniref90_hits.sto" in source
        assert "mgnify_hits.sto" in source
        assert "uniref90.a3m" not in source
        assert "mgnify.a3m" not in source


class TestBOLTZ2MSAPipelineCoreAndCustomMSA:
    """Validate Boltz-2 core-mode single-sequence fallback and gs://-only custom MSA handling."""

    def test_core_mode_missing_databases_emits_msa_empty_without_polluting_cache(
        self, tmp_path, monkeypatch
    ):
        """When uniref90/mgnify are absent on DB mount, msa_runner emits msa: empty and skips jackhmmer."""
        import subprocess

        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        client = _InMemoryStorageClient()
        query_uri = "gs://data-bkt/pipeline_runs/r1/query.yaml"
        out_uri = "gs://data-bkt/pipeline_runs/r1/updated_query.yaml"
        resp_uri = "gs://data-bkt/pipeline_runs/r1/response.json"
        client.store["data-bkt/pipeline_runs/r1/query.yaml"] = yaml.safe_dump(
            {
                "version": 1,
                "sequences": [
                    {"protein": {"id": "A", "sequence": "ACDEFGHIKLMNPQRSTVWY"}},
                    {"ligand": {"id": "L", "smiles": "CC(=O)O"}},
                ],
            }
        ).encode("utf-8")

        invoked = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: invoked.append((a, kw)))

        resp = run_msa_request(
            {
                "model_format": "boltz2",
                "query_gcs_uri": query_uri,
                "output_query_gcs_uri": out_uri,
                "response_gcs_uri": resp_uri,
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": {
                    "uniref90": "uniref90/uniref90.fasta",
                    "mgnify": "mgnify/mgy_clusters_2022_05.fa",
                },
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )

        assert invoked == [], "jackhmmer must not be called when reference DBs are absent"
        updated = yaml.safe_load(
            client.store["data-bkt/pipeline_runs/r1/updated_query.yaml"].decode("utf-8")
        )
        assert updated["sequences"][0]["protein"]["msa"] == "empty"
        assert "msa" not in updated["sequences"][1]["ligand"]
        assert resp["query_metadata"]["msa_sequences"] == 0
        assert not any(k.startswith("data-bkt/caches/") for k in client.store)

    def test_preserves_custom_gcs_a3m_and_empty_and_rejects_local_path(self, tmp_path, monkeypatch):
        """Authorized gs:// custom .a3m and msa: empty are preserved; local paths raise ValueError."""
        import subprocess

        from batch_runner.msa_runner import run_msa_request

        db_mount = tmp_path / "db"
        db_mount.mkdir()
        client = _InMemoryStorageClient()
        custom_gcs_uri = "gs://data-bkt/custom/alignment.a3m"
        client.store["data-bkt/custom/alignment.a3m"] = b">A\nACDEFGHIKL\n>homolog_1\nACDEFGHIKM\n"

        query_uri = "gs://data-bkt/pipeline_runs/r2/query.yaml"
        out_uri = "gs://data-bkt/pipeline_runs/r2/updated_query.yaml"
        resp_uri = "gs://data-bkt/pipeline_runs/r2/response.json"
        client.store["data-bkt/pipeline_runs/r2/query.yaml"] = yaml.safe_dump(
            {
                "version": 1,
                "sequences": [
                    {
                        "protein": {
                            "id": "A",
                            "sequence": "ACDEFGHIKL",
                            "msa": f"  {custom_gcs_uri}  ",
                        }
                    },
                    {
                        "protein": {
                            "id": "B",
                            "sequence": "MNPQRSTVWY",
                            "msa": " EMPTY ",
                        }
                    },
                ],
            }
        ).encode("utf-8")

        invoked = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: invoked.append((a, kw)))

        resp = run_msa_request(
            {
                "model_format": "boltz2",
                "query_gcs_uri": query_uri,
                "output_query_gcs_uri": out_uri,
                "response_gcs_uri": resp_uri,
                "cache_bucket": "data-bkt",
                "db_mount_path": str(db_mount),
                "db_paths": {
                    "uniref90": "uniref90/uniref90.fasta",
                    "mgnify": "mgnify/mgy_clusters_2022_05.fa",
                },
                "use_templates": False,
                "work_dir": str(tmp_path / "work"),
            },
            storage_client=client,
        )

        assert invoked == []
        updated = yaml.safe_load(
            client.store["data-bkt/pipeline_runs/r2/updated_query.yaml"].decode("utf-8")
        )
        assert updated["sequences"][0]["protein"]["msa"] == custom_gcs_uri
        assert updated["sequences"][1]["protein"]["msa"] == "empty"
        assert resp["query_metadata"]["msa_sequences"] == 2

        # Local filesystem MSA path must be rejected fail-closed
        client.store["data-bkt/pipeline_runs/r3/query.yaml"] = yaml.safe_dump(
            {
                "version": 1,
                "sequences": [
                    {
                        "protein": {
                            "id": "C",
                            "sequence": "ACDEFGHIKL",
                            "msa": "/mnt/nfs/foldrun/custom_msas/local.a3m",
                        }
                    }
                ],
            }
        ).encode("utf-8")
        with pytest.raises(ValueError, match=r"Local MSA path .* is not permitted"):
            run_msa_request(
                {
                    "model_format": "boltz2",
                    "query_gcs_uri": "gs://data-bkt/pipeline_runs/r3/query.yaml",
                    "output_query_gcs_uri": "gs://data-bkt/pipeline_runs/r3/updated.yaml",
                    "response_gcs_uri": "gs://data-bkt/pipeline_runs/r3/resp.json",
                    "cache_bucket": "data-bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {},
                    "use_templates": False,
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )
