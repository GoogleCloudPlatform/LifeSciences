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

"""Tests for AF2 pipeline source structure."""

import os


def _read_pipeline_source():
    path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "..",
        "..",
        "..",
        "foldrun_app",
        "models",
        "af2",
        "pipeline",
        "pipelines",
        "alphafold_inference_pipeline.py",
    )
    with open(os.path.normpath(path)) as f:
        return f.read()


def _read_component(name: str) -> str:
    path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "..",
        "..",
        "..",
        "foldrun_app",
        "models",
        "af2",
        "pipeline",
        "components",
        f"{name}.py",
    )
    with open(os.path.normpath(path)) as f:
        return f.read()


class TestAF2PipelineSource:
    """Inspect AF2 pipeline source for structural correctness."""

    def test_pipeline_has_configure_step(self):
        assert "ConfigureRunOp" in _read_pipeline_source()

    def test_pipeline_has_data_pipeline_step(self):
        assert "data_pipeline" in _read_pipeline_source()

    def test_pipeline_has_predict_step(self):
        src = _read_pipeline_source()
        assert "PredictOp" in src or "predict" in src.lower()

    def test_pipeline_has_relax_step(self):
        """AF2 has AMBER relaxation — unlike OF3 and Boltz-2."""
        src = _read_pipeline_source()
        assert "RelaxOp" in src or "relax" in src.lower()

    def test_pipeline_uses_parallel_for(self):
        """Predict/relax tasks use ParallelFor for concurrent model seeds."""
        assert "dsl.ParallelFor" in _read_pipeline_source()

    def test_pipeline_has_retry_policies(self):
        src = _read_pipeline_source()
        assert src.count(".set_retry(") >= 2

    def test_pipeline_peering_free_zero_nfs_mounts(self):
        """AF2 KFP pipeline tasks are peering-free (zero nfs_mounts= and zero network=) and wire Hyperdisk ML."""
        src = _read_pipeline_source()
        assert "nfs_mounts=" not in src
        assert "network=" not in src
        assert "batch_data_pipeline" in src
        assert "hyperdisk_device_name=" in src
        assert "hyperdisk_mount_path=" in src

    def test_pipeline_accepts_model_preset(self):
        """Pipeline accepts model_preset parameter (monomer/multimer)."""
        assert "model_preset" in _read_pipeline_source()

    def test_pipeline_accepts_is_run_relax(self):
        """Pipeline accepts is_run_relax parameter to toggle AMBER."""
        assert "is_run_relax" in _read_pipeline_source()

    def test_pipeline_accepts_use_small_bfd(self):
        """Pipeline accepts use_small_bfd for database selection."""
        assert "use_small_bfd" in _read_pipeline_source()

    def test_pipeline_flex_start_on_gpu_tasks(self):
        """FLEX_START strategy is applied to GPU tasks (predict/relax), not CPU data pipeline."""
        src = _read_pipeline_source()
        assert "strategy" in src
        assert '"STANDARD"' in src  # CPU data pipeline always STANDARD

    def test_mmseqs2_path_in_pipeline(self):
        """Pipeline has a code path for mmseqs2 GPU-accelerated MSA."""
        src = _read_pipeline_source()
        assert "mmseqs2" in src

    def test_pipeline_parallelism_limit(self):
        """Pipeline applies a parallelism limit to prevent GPU over-scheduling."""
        src = _read_pipeline_source()
        assert "PARALLELISM" in src or "parallelism" in src.lower()


class TestAF2ComponentSources:
    """Verify key component CLI args and structure."""

    def test_predict_relax_uses_alphafold_utils(self):
        """predict_relax delegates to the alphafold_utils module."""
        src = _read_component("predict_relax")
        assert "alphafold_utils" in src
        assert "predict_relax" in src

    def test_predict_relax_handles_run_relax_flag(self):
        """predict_relax respects the is_run_relax parameter."""
        src = _read_component("predict_relax")
        assert "is_run_relax" in src
        assert 'run_relax=(is_run_relax == "relax")' in src

    def test_predict_relax_outputs_three_artifacts(self):
        """predict_relax produces raw_predictions, unrelaxed_proteins, relaxed_proteins."""
        src = _read_component("predict_relax")
        assert "raw_predictions" in src
        assert "unrelaxed_proteins" in src
        assert "relaxed_proteins" in src

    def test_predict_relax_sets_memory_env_vars(self):
        """predict_relax sets TF and XLA memory flags for GPU."""
        src = _read_component("predict_relax")
        assert "TF_FORCE_UNIFIED_MEMORY" in src
        assert "XLA_PYTHON_CLIENT_MEM_FRACTION" in src

    def test_batch_data_pipeline_uses_af2_runner(self):
        """batch_data_pipeline dispatches AF2 data generation via batch_launcher to batch_runner."""
        import inspect

        from batch_runner import batch_launcher

        src = _read_component("batch_data_pipeline")
        assert "run_container_batch_job" in src
        assert 'mode="af2"' in src
        assert "batch_runner.cli" in inspect.getsource(batch_launcher)

    def test_configure_run_sets_model_preset(self):
        """configure_run uses model_preset to select monomer vs multimer models."""
        src = _read_component("configure_run")
        assert "model_preset" in src
        assert "monomer" in src
        assert "multimer" in src

    def test_version_component_exists(self):
        """version.py component tracks AF2 component image version."""
        src = _read_component("version")
        assert len(src) > 0


class TestAF2RunnerNumAlignments:
    """Verify safe integer conversion of features_dict["num_alignments"] and fallback isolation in af2_runner."""

    @staticmethod
    def _make_in_memory_gcs():
        class _Blob:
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

            def upload_from_filename(
                self, path: str, content_type=None, if_generation_match=None
            ) -> None:
                if if_generation_match == 0 and self.name in self._store:
                    from google.api_core import exceptions as gexc

                    raise gexc.PreconditionFailed("exists")
                with open(path, "rb") as f:
                    self._store[self.name] = f.read()

        class _Bucket:
            def __init__(self, store: dict[str, bytes], name: str):
                self._store = store
                self.name = name

            def blob(self, blob_name: str) -> _Blob:
                return _Blob(self._store, f"{self.name}/{blob_name}")

            def get_blob(self, blob_name: str):
                key = f"{self.name}/{blob_name}"
                return _Blob(self._store, key) if key in self._store else None

            def copy_blob(self, src_blob, dst_bucket, dst_name):
                self._store[f"{dst_bucket.name}/{dst_name}"] = self._store[src_blob.name]

        class _Client:
            def __init__(self):
                self.store: dict[str, bytes] = {}

            def bucket(self, name: str) -> _Bucket:
                return _Bucket(self.store, name)

        return _Client()

    def _run_af2_runner_with_num_alignments(self, tmp_path, num_alignments_val):
        import sys
        from types import ModuleType
        from unittest.mock import patch

        from batch_runner.af2_runner import run_af2_request

        fake_alphafold_utils = ModuleType("alphafold_utils")

        def _fake_run_data_pipeline(**kwargs):
            with open(kwargs["features_output_path"], "wb") as f:
                f.write(b"fake_features")
            return {"num_alignments": num_alignments_val}, {"msa_count": 1}

        fake_alphafold_utils.run_data_pipeline = _fake_run_data_pipeline
        fake_alphafold_utils.run_mmseqs2_data_pipeline = _fake_run_data_pipeline

        db_dir = tmp_path / "db"
        db_dir.mkdir()
        client = self._make_in_memory_gcs()
        client.store["test-bucket/runs/r1/seq.fasta"] = b">chainA\nACDEFG\n>chainB\nACDEFG\n"

        with patch.dict(sys.modules, {"alphafold_utils": fake_alphafold_utils}):
            resp = run_af2_request(
                {
                    "sequence_gcs_uri": "gs://test-bucket/runs/r1/seq.fasta",
                    "features_gcs_uri": "gs://test-bucket/runs/r1/features",
                    "msas_gcs_uri": "gs://test-bucket/runs/r1/msas",
                    "response_gcs_uri": "gs://test-bucket/runs/r1/response.json",
                    "cache_bucket": "test-bucket",
                    "db_mount_path": str(db_dir),
                    "db_paths": {
                        "uniref90": "uniref90",
                        "mgnify": "mgnify",
                        "uniref30": "uniref30",
                        "bfd": "bfd",
                        "small_bfd": "small_bfd",
                        "uniprot": "uniprot",
                        "pdb70": "pdb70",
                        "pdb_obsolete": "pdb_obsolete",
                        "pdb_seqres": "pdb_seqres",
                        "pdb_mmcif": "pdb_mmcif",
                    },
                    "model_preset": "multimer",
                    "run_multimer_system": True,
                    "use_small_bfd": True,
                    "max_template_date": "2022-01-01",
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )
        return resp["features_metadata"]["final_dedup_msa_size"]

    def test_multimer_num_alignments_1d_numpy_array(self, tmp_path):
        import numpy as np

        arr = np.array([128, 128, 128], dtype=np.int32)
        result = self._run_af2_runner_with_num_alignments(tmp_path, arr)
        assert result == 128
        assert isinstance(result, int)

    def test_multimer_num_alignments_scalar(self, tmp_path):
        result = self._run_af2_runner_with_num_alignments(tmp_path, 256)
        assert result == 256
        assert isinstance(result, int)

    def test_single_sequence_fallback_skips_af2_features_cache_promotion(self, tmp_path):
        """Fallback runs set single_sequence_fallback=True and skip GCS af2_features_cache promotion."""
        import sys
        from types import ModuleType
        from unittest.mock import patch

        from batch_runner.af2_runner import run_af2_request

        fake_alphafold_utils = ModuleType("alphafold_utils")

        def _fake_fallback_pipeline(**kwargs):
            with open(kwargs["features_output_path"], "wb") as f:
                f.write(b"fallback_features")
            return (
                {"num_alignments": 1},
                {"msas/uniref90_hits.sto": 1, "single_sequence_fallback": 1},
            )

        fake_alphafold_utils.run_data_pipeline = _fake_fallback_pipeline
        fake_alphafold_utils.run_mmseqs2_data_pipeline = _fake_fallback_pipeline

        db_dir = tmp_path / "db"
        db_dir.mkdir()
        client = self._make_in_memory_gcs()
        client.store["test-bucket/runs/r_fb/seq.fasta"] = b">chainA\nACDEFG\n>chainB\nACDEFG\n"

        with patch.dict(sys.modules, {"alphafold_utils": fake_alphafold_utils}):
            resp = run_af2_request(
                {
                    "sequence_gcs_uri": "gs://test-bucket/runs/r_fb/seq.fasta",
                    "features_gcs_uri": "gs://test-bucket/runs/r_fb/features",
                    "msas_gcs_uri": "gs://test-bucket/runs/r_fb/msas",
                    "response_gcs_uri": "gs://test-bucket/runs/r_fb/response.json",
                    "cache_bucket": "test-bucket",
                    "db_mount_path": str(db_dir),
                    "db_paths": {
                        "uniref90": "uniref90",
                        "mgnify": "mgnify",
                        "uniref30": "uniref30",
                        "bfd": "bfd",
                        "small_bfd": "small_bfd",
                        "uniprot": "uniprot",
                        "pdb70": "pdb70",
                        "pdb_obsolete": "pdb_obsolete",
                        "pdb_seqres": "pdb_seqres",
                        "pdb_mmcif": "pdb_mmcif",
                    },
                    "model_preset": "multimer",
                    "run_multimer_system": True,
                    "use_small_bfd": True,
                    "max_template_date": "2022-01-01",
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )

        assert resp["features_metadata"]["single_sequence_fallback"] is True
        assert "single_sequence_fallback" not in resp["msas_metadata"]
        assert resp["msas_metadata"] == {"msas/uniref90_hits.sto": 1}
        assert not any(k.startswith("test-bucket/caches/af2_features_cache/") for k in client.store)


class TestAF2PerformanceOptimizations:
    """Tests for decoupled configure_run, normalized feature cache, and inline predict+relax."""

    def test_configure_run_uses_slim_python_image_and_no_pip_packages(self):
        src = _read_component("configure_run")
        assert "python:3.13-slim@sha256:" in src
        assert "BATCH_LAUNCHER_IMAGE" in src
        assert "install_kfp_package=install_kfp" in src
        assert "packages_to_install" not in src
        assert "google.cloud" not in src
        assert "from alphafold" not in src

    def test_af2_image_components_skip_runtime_kfp_install(self):
        for comp in (
            "model_predict",
            "relax_protein",
            "predict_relax",
            "aggregate_features",
            "hhblits",
            "hhsearch",
            "hmmsearch",
            "jackhmmer",
        ):
            src = _read_component(comp)
            assert "install_kfp_package=False" in src, (
                f"{comp}.py missing install_kfp_package=False"
            )

    def test_configure_run_python_func_monomer_and_multimer(self, tmp_path, monkeypatch):
        import sys
        from types import SimpleNamespace

        import pytest

        from foldrun_app.models.af2.pipeline import config as af2_config

        monkeypatch.setitem(sys.modules, "config", af2_config)
        from foldrun_app.models.af2.pipeline.components.configure_run import configure_run

        mono_fasta = tmp_path / "mono.fasta"
        mono_fasta.write_text(">crambin\nTTCCPSIVARSNFNVCRLPGTPEAICATYTGCIIIPGATCPGDYAN\n")
        out_mono = configure_run.python_func(
            sequence=SimpleNamespace(path=str(mono_fasta)),
            model_preset="monomer",
            random_seed=100,
        )
        assert out_mono.run_multimer_system is False
        assert out_mono.num_ensemble == 1
        assert [r["model_name"] for r in out_mono.model_runners] == [
            "model_1",
            "model_2",
            "model_3",
            "model_4",
            "model_5",
        ]
        assert [r["random_seed"] for r in out_mono.model_runners] == [100, 101, 102, 103, 104]

        multi_fasta = tmp_path / "multi.fasta"
        multi_fasta.write_text(">A\nACDEFGHIKL\n>B\nMNPQRSTVWY\n")
        out_multi = configure_run.python_func(
            sequence=SimpleNamespace(path=str(multi_fasta)),
            model_preset="multimer",
            num_multimer_predictions_per_model=2,
        )
        assert out_multi.run_multimer_system is True
        assert len(out_multi.model_runners) == 10
        assert len({r["random_seed"] for r in out_multi.model_runners}) == 10
        assert all(r["model_name"].endswith("_multimer_v3") for r in out_multi.model_runners)

        with pytest.raises(ValueError, match="More than one sequence"):
            configure_run.python_func(
                sequence=SimpleNamespace(path=str(multi_fasta)),
                model_preset="monomer",
            )

    def test_af2_runner_normalizes_feature_cache_key_across_headers_and_passes_shared_cache(
        self, tmp_path
    ):
        """Identical sequences with different FASTA headers/casing hit GCS af2_features_cache."""
        import sys
        from types import ModuleType
        from unittest.mock import patch

        from batch_runner.af2_runner import run_af2_request

        calls: list[dict] = []
        fake_alphafold_utils = ModuleType("alphafold_utils")

        def _fake_run_data_pipeline(**kwargs):
            calls.append(kwargs)
            with open(kwargs["features_output_path"], "wb") as f:
                f.write(b"cached_features_payload")
            import numpy as np

            return (
                {
                    "num_alignments": np.array([42], dtype=np.int32),
                    "template_domain_names": np.array([b"1crn_A"], dtype=object),
                },
                {"msas/uniref90_hits.sto": 42},
            )

        fake_alphafold_utils.run_data_pipeline = _fake_run_data_pipeline
        fake_alphafold_utils.run_mmseqs2_data_pipeline = _fake_run_data_pipeline

        db_dir = tmp_path / "db"
        db_dir.mkdir()
        client = TestAF2RunnerNumAlignments._make_in_memory_gcs()
        client.store["test-bucket/runs/r1/seq1.fasta"] = (
            b">sequence\nTTCCPSIVARSNFNVCRLPGTPEAICATYTGCIIIPGATCPGDYAN\n"
        )
        client.store["test-bucket/runs/r2/seq2.fasta"] = (
            b">crambin\nttccpsivarsnfnvcrlpgtpeaicatytgciiipgatcpgdyan\n"
        )
        db_paths = {
            "uniref90": "uniref90",
            "mgnify": "mgnify",
            "uniref30": "uniref30",
            "bfd": "bfd",
            "small_bfd": "small_bfd",
            "uniprot": "uniprot",
            "pdb70": "pdb70",
            "pdb_obsolete": "pdb_obsolete",
            "pdb_seqres": "pdb_seqres",
            "pdb_mmcif": "pdb_mmcif",
        }

        with patch.dict(sys.modules, {"alphafold_utils": fake_alphafold_utils}):
            run_af2_request(
                {
                    "sequence_gcs_uri": "gs://test-bucket/runs/r1/seq1.fasta",
                    "features_gcs_uri": "gs://test-bucket/runs/r1/features",
                    "msas_gcs_uri": "gs://test-bucket/runs/r1/msas",
                    "response_gcs_uri": "gs://test-bucket/runs/r1/response.json",
                    "cache_bucket": "test-bucket",
                    "db_mount_path": str(db_dir),
                    "db_paths": db_paths,
                    "model_preset": "monomer",
                    "run_multimer_system": False,
                    "use_small_bfd": True,
                    "max_template_date": "2025-04-01",
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )
            assert len(calls) == 1
            assert calls[0]["shared_msa_cache_dir"].endswith("shared_msas_cache")
            assert calls[0]["shared_msa_tmp_dir"].endswith("shared_msas_tmp")
            assert calls[0]["run_multimer_system"] is False

            # Second call with different header and lowercase sequence -> GCS cache HIT (0 calls)
            resp2 = run_af2_request(
                {
                    "sequence_gcs_uri": "gs://test-bucket/runs/r2/seq2.fasta",
                    "features_gcs_uri": "gs://test-bucket/runs/r2/features",
                    "msas_gcs_uri": "gs://test-bucket/runs/r2/msas",
                    "response_gcs_uri": "gs://test-bucket/runs/r2/response.json",
                    "cache_bucket": "test-bucket",
                    "db_mount_path": str(db_dir),
                    "db_paths": db_paths,
                    "model_preset": "monomer",
                    "run_multimer_system": False,
                    "use_small_bfd": True,
                    "max_template_date": "2025-04-01",
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=client,
            )
            assert len(calls) == 1
            assert resp2["cache_hit"] is True
            assert client.store["test-bucket/runs/r2/features"] == b"cached_features_payload"
            assert resp2["features_metadata"]["final_dedup_msa_size"] == 42

    def test_predict_inline_relax_skip_and_fallback(self, tmp_path):
        """predict runs subprocess-isolated inference + inline relax, handles skip & RELAX_FALLBACK."""
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest.mock import patch

        pipeline_dir = os.path.normpath(
            os.path.join(
                os.path.dirname(__file__),
                "..",
                "..",
                "..",
                "..",
                "foldrun_app",
                "models",
                "af2",
                "pipeline",
            )
        )
        events: list[str] = []
        fake_alphafold_utils = ModuleType("alphafold_utils")

        def _fake_predict(**kwargs):
            events.append("direct_predict")
            with open(kwargs["raw_prediction_path"], "wb") as f:
                f.write(b"raw")
            with open(kwargs["unrelaxed_protein_path"], "w") as f:
                f.write("UNRELAXED_PDB\n")
            return {"ranking_confidence": 92.3}

        def _fake_predict_subproc(**kwargs):
            events.append("subproc_predict")
            with open(kwargs["raw_prediction_path"], "wb") as f:
                f.write(b"raw")
            with open(kwargs["unrelaxed_protein_path"], "w") as f:
                f.write("UNRELAXED_PDB\n")
            return {"ranking_confidence": 92.3}

        def _fake_relax(**kwargs):
            events.append("relax")
            with open(kwargs["relaxed_protein_path"], "w") as f:
                f.write("RELAXED_PDB\n")

        fake_alphafold_utils.predict = _fake_predict
        fake_alphafold_utils.predict_in_subprocess = _fake_predict_subproc
        fake_alphafold_utils.relax_protein = _fake_relax

        with patch.dict(sys.modules, {"alphafold_utils": fake_alphafold_utils}):
            if pipeline_dir not in sys.path:
                sys.path.insert(0, pipeline_dir)
            from foldrun_app.models.af2.pipeline.components.model_predict import predict

            def _make_arts(prefix: str):
                raw_p = tmp_path / f"{prefix}_raw"
                unrel_p = tmp_path / f"{prefix}_unrel"
                rel_p = tmp_path / f"{prefix}_rel"
                return (
                    SimpleNamespace(path=str(raw_p), uri=str(raw_p), metadata={}),
                    SimpleNamespace(path=str(unrel_p), uri=str(unrel_p), metadata={}),
                    SimpleNamespace(path=str(rel_p), uri=str(rel_p), metadata={}),
                )

            # 1. Inline relax enabled
            raw1, unrel1, rel1 = _make_arts("ok")
            predict.python_func(
                model_features=SimpleNamespace(path="f.pkl"),
                model_params=SimpleNamespace(path="p"),
                model_name="model_1",
                prediction_index=0,
                num_ensemble=1,
                run_multimer_system=False,
                random_seed=42,
                tf_force_unified_memory="1",
                xla_python_client_mem_fraction="4.0",
                raw_prediction=raw1,
                unrelaxed_protein=unrel1,
                relaxed_protein=rel1,
                is_run_relax="relax",
            )
            assert events == ["subproc_predict", "relax"]
            assert rel1.metadata["relax_failed"] is False
            assert open(rel1.path).read() == "RELAXED_PDB\n"

            # 2. Inline relax skipped (is_run_relax="")
            events.clear()
            raw2, unrel2, rel2 = _make_arts("skip")
            predict.python_func(
                model_features=SimpleNamespace(path="f.pkl"),
                model_params=SimpleNamespace(path="p"),
                model_name="model_1",
                prediction_index=0,
                num_ensemble=1,
                run_multimer_system=False,
                random_seed=42,
                tf_force_unified_memory="1",
                xla_python_client_mem_fraction="4.0",
                raw_prediction=raw2,
                unrelaxed_protein=unrel2,
                relaxed_protein=rel2,
                is_run_relax="",
            )
            assert events == ["direct_predict"]
            assert rel2.metadata["relax_skipped"] is True
            assert not os.path.exists(rel2.path)

            # 3. RELAX_FALLBACK on ValueError copies unrelaxed -> relaxed and exits 0
            events.clear()
            fake_alphafold_utils.relax_protein = lambda **kwargs: (_ for _ in ()).throw(
                ValueError("Minimization failed after 100 attempts")
            )
            raw3, unrel3, rel3 = _make_arts("fallback")
            predict.python_func(
                model_features=SimpleNamespace(path="f.pkl"),
                model_params=SimpleNamespace(path="p"),
                model_name="model_1",
                prediction_index=0,
                num_ensemble=1,
                run_multimer_system=False,
                random_seed=42,
                tf_force_unified_memory="1",
                xla_python_client_mem_fraction="4.0",
                raw_prediction=raw3,
                unrelaxed_protein=unrel3,
                relaxed_protein=rel3,
                is_run_relax="relax",
            )
            assert events == ["subproc_predict"]
            assert rel3.metadata["relax_failed"] is True
            assert "Minimization failed" in rel3.metadata["relax_warning"]
            assert open(rel3.path).read() == "UNRELAXED_PDB\n"

            # 4. RELAX_FALLBACK catches openmm.OpenMMException (direct Exception subclass)
            class _FakeOpenMMException(Exception):
                pass

            fake_openmm = ModuleType("openmm")
            fake_openmm.OpenMMException = _FakeOpenMMException
            events.clear()
            fake_alphafold_utils.relax_protein = lambda **kwargs: (_ for _ in ()).throw(
                _FakeOpenMMException("CUDA platform init failed")
            )
            with patch.dict(sys.modules, {"openmm": fake_openmm}):
                raw4, unrel4, rel4 = _make_arts("openmm_fb")
                predict.python_func(
                    model_features=SimpleNamespace(path="f.pkl"),
                    model_params=SimpleNamespace(path="p"),
                    model_name="model_1",
                    prediction_index=0,
                    num_ensemble=1,
                    run_multimer_system=False,
                    random_seed=42,
                    tf_force_unified_memory="1",
                    xla_python_client_mem_fraction="4.0",
                    raw_prediction=raw4,
                    unrelaxed_protein=unrel4,
                    relaxed_protein=rel4,
                    is_run_relax="relax",
                )
                assert rel4.metadata["relax_failed"] is True
                assert "CUDA platform init failed" in rel4.metadata["relax_warning"]
                assert open(rel4.path).read() == "UNRELAXED_PDB\n"

                # Legacy relax_protein.py mirrors the same OpenMMException handling
                from foldrun_app.models.af2.pipeline.components.relax_protein import relax

                legacy_rel = SimpleNamespace(
                    path=str(tmp_path / "legacy_rel.pdb"),
                    uri=str(tmp_path / "legacy_rel"),
                    metadata={},
                )
                relax.python_func(
                    unrelaxed_protein=unrel4,
                    relaxed_protein=legacy_rel,
                )
                assert legacy_rel.metadata["relax_failed"] is True
                assert "CUDA platform init failed" in legacy_rel.metadata["relax_warning"]
                assert open(legacy_rel.path).read() == "UNRELAXED_PDB\n"

    def test_configure_run_and_af2_runner_reject_invalid_inputs(self, tmp_path, monkeypatch):
        """Reject non-positive multimer prediction counts, empty FASTA records, and headerless input."""
        import sys
        from types import SimpleNamespace

        import pytest

        from foldrun_app.models.af2.pipeline import config as af2_config

        monkeypatch.setitem(sys.modules, "config", af2_config)
        from batch_runner.af2_runner import parse_fasta_sequences
        from foldrun_app.models.af2.pipeline.components.configure_run import configure_run

        valid_multi = tmp_path / "valid_multi.fasta"
        valid_multi.write_text(">A\nACDEFG\n>B\nMNPQRS\n")
        for bad_count in (0, -1):
            with pytest.raises(ValueError, match="num_multimer_predictions_per_model must be >= 1"):
                configure_run.python_func(
                    sequence=SimpleNamespace(path=str(valid_multi)),
                    model_preset="multimer",
                    num_multimer_predictions_per_model=bad_count,
                )

        empty_rec = tmp_path / "empty_rec.fasta"
        empty_rec.write_text(">empty\n\n>real\nACDEFGHIKL\n")
        trailing_empty = tmp_path / "trailing_empty.fasta"
        trailing_empty.write_text(">real\nACDEFGHIKL\n>empty\n")
        headerless = tmp_path / "headerless.fasta"
        headerless.write_text("ACDEFGHIKL\n")

        for path, pattern in (
            (empty_rec, "Empty FASTA record"),
            (trailing_empty, "Empty FASTA record"),
            (headerless, "must start with '>' header"),
        ):
            with pytest.raises(ValueError, match=pattern):
                configure_run.python_func(
                    sequence=SimpleNamespace(path=str(path)),
                    model_preset="monomer",
                )
            with pytest.raises(ValueError, match=pattern):
                parse_fasta_sequences(path.read_text(encoding="utf-8"))
