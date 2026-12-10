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

"""Unit tests for shared Predict GCS staging and OF3/Boltz-2/ESMFold 2 Predict components."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

from batch_runner import predict_staging
from tests.unit.helpers.fake_gcp import InMemoryGCSClient, make_artifact


def _make_tar_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestPredictStagingHelpers:
    """Direct tests for ``batch_runner.predict_staging``."""

    def test_derive_authorized_buckets_and_validation(self):
        a1 = make_artifact("/tmp/q.json", "gs://pipe-bkt/runs/1/q.json")
        a2 = make_artifact("/tmp/out.cif", "gs://pipe-bkt/runs/1/out")
        pipe_bkts, weight_bkts = predict_staging.derive_authorized_buckets(
            (a1, a2), authorized_weights_bucket="weights-bkt"
        )
        assert pipe_bkts == {"pipe-bkt"}
        # Two-bucket isolation: writable pipeline bucket must NOT be admitted as weights bucket
        assert weight_bkts == {"weights-bkt"}
        with pytest.raises(ValueError, match="Unauthorized GCS bucket"):
            predict_staging.validate_allowed_gcs_uri(
                "gs://pipe-bkt/pipeline_runs/1/evil.pt", weight_bkts, label="weights URI"
            )

        # Single-bucket fallback when authorized_weights_bucket is empty/unset
        pipe_single, weight_single = predict_staging.derive_authorized_buckets(
            (a1, a2), authorized_weights_bucket=""
        )
        assert pipe_single == {"pipe-bkt"}
        assert weight_single == {"pipe-bkt"}

        with pytest.raises(ValueError, match="Unauthorized GCS bucket"):
            predict_staging.validate_allowed_gcs_uri(
                "gs://evil-bkt/secret.a3m", pipe_bkts, label="MSA URI"
            )
        with pytest.raises(ValueError, match="Invalid GCS URI"):
            predict_staging.validate_allowed_gcs_uri(
                "gs://pipe-bkt/bad path/a.a3m", pipe_bkts, label="MSA URI"
            )

    def test_stage_gcs_alignment_dedup_and_rejections(self, tmp_path):
        client = InMemoryGCSClient()
        uri = "gs://pipe-bkt/caches/shared_msas_cache/protein_1234/combined.a3m"
        client.put_text(uri, ">q\nACDEF\n")
        cache: dict[str, str] = {}

        p1 = predict_staging.stage_gcs_alignment(
            uri,
            str(tmp_path),
            "msas",
            allowed_buckets={"pipe-bkt"},
            downloaded_cache=cache,
            client=client,
        )
        p2 = predict_staging.stage_gcs_alignment(
            uri,
            str(tmp_path),
            "msas",
            allowed_buckets={"pipe-bkt"},
            downloaded_cache=cache,
            client=client,
        )
        assert p1 == p2
        assert Path(p1).name == "combined.a3m"
        assert Path(p1).read_text() == ">q\nACDEF\n"

        with pytest.raises(ValueError, match="Local alignment path"):
            predict_staging.stage_gcs_alignment(
                "/mnt/nfs/a.a3m",
                str(tmp_path),
                "msas",
                allowed_buckets={"pipe-bkt"},
                downloaded_cache={},
                client=client,
            )
        with pytest.raises(ValueError, match="Unauthorized GCS bucket"):
            predict_staging.stage_gcs_alignment(
                "gs://other-bkt/a.a3m",
                str(tmp_path),
                "msas",
                allowed_buckets={"pipe-bkt"},
                downloaded_cache={},
                client=client,
            )

    def test_stage_gcs_tar_extracts_and_removes_archive(self, tmp_path):
        client = InMemoryGCSClient()
        client.put_bytes("gs://pipe-bkt/t.tar", _make_tar_bytes({"1abc.cif": b"data_1abc"}))
        dest = tmp_path / "mmcif"
        extracted = predict_staging.stage_gcs_tar(
            "gs://pipe-bkt/t.tar",
            str(dest),
            allowed_buckets={"pipe-bkt"},
            tar_filename="temp.tar",
            staging_dir=str(tmp_path),
            client=client,
        )
        assert len(extracted) == 1
        assert (dest / "1abc.cif").read_bytes() == b"data_1abc"
        assert not (tmp_path / "temp.tar").exists()

        # Pre-download tar size limit rejects oversized tarballs before downloading
        with pytest.raises(ValueError, match="exceeds safety limit"):
            predict_staging.stage_gcs_tar(
                "gs://pipe-bkt/t.tar",
                str(tmp_path / "too_big"),
                allowed_buckets={"pipe-bkt"},
                tar_filename="temp.tar",
                staging_dir=str(tmp_path),
                client=client,
                max_tar_bytes=16,
            )


class TestPredictComponentsGcs:
    """End-to-end wiring tests for ``predict_of3``, ``predict_boltz2``, and ``predict_esmfold2``."""

    def test_predict_of3_stages_weights_msas_templates_and_enforces_airgap_and_allowlists(
        self, tmp_path, monkeypatch
    ):
        from foldrun_app.models.of3.pipeline import config as of3_config

        monkeypatch.setitem(sys.modules, "config", of3_config)
        from foldrun_app.models.of3.pipeline.components.predict import predict_of3

        client = InMemoryGCSClient()
        client.put_bytes("gs://weights-bkt/of3/of3-ob-2025-06-30-174k.pt", b"ckpt")
        client.put_text("gs://pipe-bkt/caches/p/uniref90_hits.sto", "# STOCKHOLM 1.0\n//\n")
        client.put_text("gs://pipe-bkt/caches/p/pdb_seqres.sto", "# STOCKHOLM 1.0\n1abc_A AC\n//\n")
        client.put_bytes(
            "gs://pipe-bkt/runs/1/templates.tar",
            _make_tar_bytes({"1abc.cif": b"data_1abc\n"}),
        )

        q_path = tmp_path / "query.json"
        q_path.write_text(
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "main_msa_file_paths": [
                                        "gs://pipe-bkt/caches/p/uniref90_hits.sto"
                                    ],
                                    "template_alignment_file_path": "gs://pipe-bkt/caches/p/pdb_seqres.sto",
                                }
                            ]
                        }
                    }
                }
            )
        )

        captured_runner: dict = {}
        captured_query: dict = {}

        def _fake_run(cmd, check=True):
            runner_arg = next(a for a in cmd if a.startswith("--runner_yaml=")).split("=", 1)[1]
            query_arg = next(a for a in cmd if a.startswith("--query_json=")).split("=", 1)[1]
            out_arg = next(a for a in cmd if a.startswith("--output_dir=")).split("=", 1)[1]
            captured_runner.update(yaml.safe_load(Path(runner_arg).read_text()))
            captured_query.update(json.loads(Path(query_arg).read_text()))
            # Verify template CIF was extracted and tarball was cleaned up before CLI ran
            tpl_dir = Path(captured_runner["template_preprocessor_settings"]["structure_directory"])
            assert (tpl_dir / "1abc.cif").read_bytes() == b"data_1abc\n"
            assert not (tpl_dir.parent / "of3_templates.tar").exists()
            seed_dir = Path(out_arg) / "q1" / "seed_42"
            seed_dir.mkdir(parents=True, exist_ok=True)
            (seed_dir / "q1_seed_42_sample_0_model.cif").write_text("data_out\n")
            (seed_dir / "q1_seed_42_sample_0_confidences_aggregated.json").write_text(
                json.dumps({"ptm": 0.88, "sample_ranking_score": 0.4})
            )

        monkeypatch.setattr(subprocess, "run", _fake_run)

        out_dir = tmp_path / "out_with_tpl"
        struct_art = make_artifact(str(out_dir / "struct"), "gs://pipe-bkt/runs/1/struct")
        conf_art = make_artifact(str(out_dir / "conf"), "gs://pipe-bkt/runs/1/conf")
        with mock.patch("google.cloud.storage.Client", return_value=client):
            predict_of3.python_func(
                updated_query_json=make_artifact(str(q_path), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=42,
                num_diffusion_samples=1,
                params_gcs_path="gs://weights-bkt/of3/of3-ob-2025-06-30-174k.pt",
                predicted_structure=struct_art,
                confidence_json=conf_art,
                use_templates=True,
                template_bundle_gcs_uri="gs://pipe-bkt/runs/1/templates.tar",
                authorized_weights_bucket="weights-bkt",
            )

        assert (
            captured_runner["template_preprocessor_settings"]["fetch_missing_structures"] is False
        )
        staged_msa = captured_query["queries"]["q1"]["chains"][0]["main_msa_file_paths"][0]
        assert os.path.basename(staged_msa) == "uniref90_hits.sto"
        assert conf_art.metadata["ranking_score"] == pytest.approx(0.88)

        # Zero matched templates: empty dir + fetch_missing_structures=False
        captured_runner.clear()

        def _fake_run_zero(cmd, check=True):
            runner_arg = next(a for a in cmd if a.startswith("--runner_yaml=")).split("=", 1)[1]
            captured_runner.update(yaml.safe_load(Path(runner_arg).read_text()))
            tpl_dir = Path(captured_runner["template_preprocessor_settings"]["structure_directory"])
            assert tpl_dir.is_dir() and list(tpl_dir.iterdir()) == []

        monkeypatch.setattr(subprocess, "run", _fake_run_zero)
        out_zero = tmp_path / "out_zero"
        with mock.patch("google.cloud.storage.Client", return_value=client):
            predict_of3.python_func(
                updated_query_json=make_artifact(str(q_path), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=42,
                num_diffusion_samples=1,
                params_gcs_path="gs://weights-bkt/of3/of3-ob-2025-06-30-174k.pt",
                predicted_structure=make_artifact(str(out_zero / "s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(out_zero / "c"), "gs://pipe-bkt/runs/1/c"),
                use_templates=True,
                template_bundle_gcs_uri="",
                authorized_weights_bucket="weights-bkt",
            )
        assert (
            captured_runner["template_preprocessor_settings"]["fetch_missing_structures"] is False
        )

        # Reject local params_gcs_path and unauthorized weights bucket
        with pytest.raises(ValueError, match="authorized gs:// URI"):
            predict_of3.python_func(
                updated_query_json=make_artifact(str(q_path), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=42,
                num_diffusion_samples=1,
                params_gcs_path="/mnt/nfs/of3-ob-2025-06-30-174k.pt",
                predicted_structure=make_artifact(str(tmp_path / "x/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "x/c"), "gs://pipe-bkt/runs/1/c"),
            )
        with (
            mock.patch("google.cloud.storage.Client", return_value=client),
            pytest.raises(ValueError, match="Unauthorized GCS bucket"),
        ):
            predict_of3.python_func(
                updated_query_json=make_artifact(str(q_path), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=42,
                num_diffusion_samples=1,
                params_gcs_path="gs://untrusted-bkt/of3-ob-2025-06-30-174k.pt",
                predicted_structure=make_artifact(str(tmp_path / "y/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "y/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

        # Reject path-traversal query_name and unsupported OF3 path-bearing fields
        for bad_name, bad_payload, err_pat in (
            (
                "bad_qname.json",
                {
                    "queries": {
                        "../../caches/evil": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                }
                            ]
                        }
                    }
                },
                "Invalid OpenFold 3 query_name",
            ),
            (
                "bad_paired.json",
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "paired_msa_file_paths": ["/etc/passwd"],
                                }
                            ]
                        }
                    }
                },
                "paired_msa_file_paths",
            ),
            (
                "bad_sdf.json",
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "ligand",
                                    "chain_ids": ["B"],
                                    "sdf_file_path": "/etc/passwd",
                                }
                            ]
                        }
                    }
                },
                "sdf_file_path",
            ),
        ):
            bad_p = tmp_path / bad_name
            bad_p.write_text(json.dumps(bad_payload))
            with (
                mock.patch("google.cloud.storage.Client", return_value=client),
                pytest.raises(ValueError, match=err_pat),
            ):
                predict_of3.python_func(
                    updated_query_json=make_artifact(str(bad_p), "gs://pipe-bkt/runs/1/bad.json"),
                    seed_value=42,
                    num_diffusion_samples=1,
                    params_gcs_path="gs://weights-bkt/of3/of3-ob-2025-06-30-174k.pt",
                    predicted_structure=make_artifact(
                        str(tmp_path / f"bad_{bad_name}/s"), "gs://pipe-bkt/runs/1/s"
                    ),
                    confidence_json=make_artifact(
                        str(tmp_path / f"bad_{bad_name}/c"), "gs://pipe-bkt/runs/1/c"
                    ),
                    use_templates=False,
                    authorized_weights_bucket="weights-bkt",
                )

    def test_predict_boltz2_mols_tar_and_mols_dir_fallback_and_rejections(
        self, tmp_path, monkeypatch
    ):
        from foldrun_app.models.boltz2.pipeline import config as boltz2_config

        monkeypatch.setitem(sys.modules, "config", boltz2_config)
        from foldrun_app.models.boltz2.pipeline.components.predict import predict_boltz2

        q_yaml = tmp_path / "query.yaml"
        q_yaml.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [
                        {
                            "protein": {
                                "id": "A",
                                "sequence": "ACDEF",
                                "msa": "gs://pipe-bkt/caches/p/combined.a3m",
                            }
                        }
                    ],
                }
            )
        )

        # Case 1: mols.tar fast path
        client1 = InMemoryGCSClient()
        client1.put_bytes("gs://weights-bkt/boltz2/cache/boltz2_conf.ckpt", b"conf")
        client1.put_bytes("gs://weights-bkt/boltz2/cache/boltz2_aff.ckpt", b"aff")
        client1.put_bytes(
            "gs://weights-bkt/boltz2/cache/mols.tar",
            _make_tar_bytes({"mols/ATP.pkl": b"atp"}),
        )
        client1.put_text("gs://pipe-bkt/caches/p/combined.a3m", ">q\nACDEF\n")

        def _fake_boltz(cmd, check=True):
            cache_dir = Path(next(a for a in cmd if a.startswith("--cache=")).split("=", 1)[1])
            assert (cache_dir / "boltz2_conf.ckpt").is_file()
            assert (cache_dir / "boltz2_aff.ckpt").is_file()
            assert (cache_dir / "mols" / "ATP.pkl").read_bytes() == b"atp"
            assert not (cache_dir / "mols.tar").exists()

        monkeypatch.setattr(subprocess, "run", _fake_boltz)
        with mock.patch("google.cloud.storage.Client", return_value=client1):
            predict_boltz2.python_func(
                updated_query_json=make_artifact(str(q_yaml), "gs://pipe-bkt/runs/1/q.yaml"),
                seed_value=7,
                num_diffusion_samples=1,
                cache_gcs_path="gs://weights-bkt/boltz2/cache",
                predicted_structure=make_artifact(str(tmp_path / "b1/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "b1/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

        # Case 2: mols/ fallback without double-nesting
        client2 = InMemoryGCSClient()
        client2.put_bytes("gs://weights-bkt/boltz2/cache/boltz2_conf.ckpt", b"conf")
        client2.put_bytes("gs://weights-bkt/boltz2/cache/mols/HEM.pkl", b"hem")
        client2.put_text("gs://pipe-bkt/caches/p/combined.a3m", ">q\nACDEF\n")

        def _fake_boltz_fallback(cmd, check=True):
            cache_dir = Path(next(a for a in cmd if a.startswith("--cache=")).split("=", 1)[1])
            assert (cache_dir / "mols" / "HEM.pkl").read_bytes() == b"hem"
            assert not (cache_dir / "mols" / "mols").exists()

        monkeypatch.setattr(subprocess, "run", _fake_boltz_fallback)
        with mock.patch("google.cloud.storage.Client", return_value=client2):
            predict_boltz2.python_func(
                updated_query_json=make_artifact(str(q_yaml), "gs://pipe-bkt/runs/1/q.yaml"),
                seed_value=7,
                num_diffusion_samples=1,
                cache_gcs_path="gs://weights-bkt/boltz2/cache",
                predicted_structure=make_artifact(str(tmp_path / "b2/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "b2/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

        # Case 3: rejects local cache_gcs_path and local MSA path
        with pytest.raises(ValueError, match="authorized gs:// URI"):
            predict_boltz2.python_func(
                updated_query_json=make_artifact(str(q_yaml), "gs://pipe-bkt/runs/1/q.yaml"),
                seed_value=7,
                num_diffusion_samples=1,
                cache_gcs_path="/mnt/nfs/boltz2/cache",
                predicted_structure=make_artifact(str(tmp_path / "b3/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "b3/c"), "gs://pipe-bkt/runs/1/c"),
            )

        local_msa_yaml = tmp_path / "local_msa.yaml"
        local_msa_yaml.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [{"protein": {"id": "A", "sequence": "AC", "msa": "/etc/passwd"}}],
                }
            )
        )
        with (
            mock.patch("google.cloud.storage.Client", return_value=client1),
            pytest.raises(ValueError, match="Local MSA path"),
        ):
            predict_boltz2.python_func(
                updated_query_json=make_artifact(
                    str(local_msa_yaml), "gs://pipe-bkt/runs/1/q.yaml"
                ),
                seed_value=7,
                num_diffusion_samples=1,
                cache_gcs_path="gs://weights-bkt/boltz2/cache",
                predicted_structure=make_artifact(str(tmp_path / "b4/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "b4/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

        # Case 4: rejects top-level Boltz-2 'templates' local cif/pdb paths
        tpl_yaml = tmp_path / "bad_templates.yaml"
        tpl_yaml.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [{"protein": {"id": "A", "sequence": "ACDEF", "msa": "empty"}}],
                    "templates": [{"cif": "/etc/passwd"}],
                }
            )
        )
        with (
            mock.patch("google.cloud.storage.Client", return_value=client1),
            pytest.raises(ValueError, match="templates"),
        ):
            predict_boltz2.python_func(
                updated_query_json=make_artifact(str(tpl_yaml), "gs://pipe-bkt/runs/1/t.yaml"),
                seed_value=7,
                num_diffusion_samples=1,
                cache_gcs_path="gs://weights-bkt/boltz2/cache",
                predicted_structure=make_artifact(str(tmp_path / "b5/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "b5/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

    def test_predict_esmfold2_stages_gcs_weights_and_rejects_local_or_unauthorized(
        self, tmp_path, monkeypatch
    ):
        from foldrun_app.models.esmfold2.pipeline import config as esm_config

        monkeypatch.setitem(sys.modules, "config", esm_config)
        from foldrun_app.models.esmfold2.pipeline.components.predict import predict_esmfold2

        client = InMemoryGCSClient()
        client.put_text("gs://weights-bkt/esmfold2/full/config.json", '{"model": "esmfold2"}')
        client.put_bytes("gs://weights-bkt/esmfold2/full/model.safetensors", b"weights")
        client.put_text("gs://pipe-bkt/caches/p/combined.a3m", ">q\nACDEF\n")

        q_json = tmp_path / "esm_q.json"
        q_json.write_text(
            json.dumps(
                {
                    "sequences": [
                        {
                            "protein": {
                                "id": "A",
                                "sequence": "ACDEF",
                                "msa": "gs://pipe-bkt/caches/p/combined.a3m",
                            }
                        }
                    ]
                }
            )
        )

        # Fake esm + torch modules
        fake_res = types.SimpleNamespace(
            complex=types.SimpleNamespace(to_mmcif=lambda: "data_esm\n"),
            plddt=None,
            ptm=0.82,
            iptm=None,
            pair_chains_iptm=None,
            pae=None,
        )

        class _FakeMSA:
            entries = ("q",)

            @classmethod
            def from_a3m(cls, path, remove_insertions=True, max_sequences=1024):
                assert Path(path).is_file()
                return cls()

        class _FakeModel:
            @classmethod
            def from_pretrained(cls, cache_dir, esmc_precision="fp32", device="cpu"):
                assert (Path(cache_dir) / "config.json").is_file()
                assert (Path(cache_dir) / "model.safetensors").is_file()
                return cls()

        class _FakeBuilder:
            def __init__(self, ccd_cache):
                self.ccd_cache = ccd_cache

            def fold(self, *args, **kwargs):
                return [fake_res]

        fake_esm_mod = types.ModuleType("esm.models.esmfold2")
        fake_esm_mod.MSA = _FakeMSA  # type: ignore[attr-defined]
        fake_esm_mod.DNAInput = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.RNAInput = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.LigandInput = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.Modification = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.ProteinInput = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.StructurePredictionInput = lambda **kw: kw  # type: ignore[attr-defined]
        fake_esm_mod.EsmFold2Model = _FakeModel  # type: ignore[attr-defined]
        fake_esm_mod.ESMFold2InputBuilder = _FakeBuilder  # type: ignore[attr-defined]

        fake_torch = types.ModuleType("torch")
        fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False)  # type: ignore[attr-defined]

        fake_mods = {
            "torch": fake_torch,
            "esm": types.ModuleType("esm"),
            "esm.models": types.ModuleType("esm.models"),
            "esm.models.esmfold2": fake_esm_mod,
        }

        for mod_name, mod_obj in fake_mods.items():
            monkeypatch.setitem(sys.modules, mod_name, mod_obj)

        out_dir = tmp_path / "esm_out"
        conf_art = make_artifact(str(out_dir / "conf"), "gs://pipe-bkt/runs/1/conf")
        with mock.patch("google.cloud.storage.Client", return_value=client):
            predict_esmfold2.python_func(
                updated_query_json=make_artifact(str(q_json), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=1,
                num_diffusion_samples=1,
                num_loops=4,
                num_sampling_steps=20,
                cache_gcs_path="gs://weights-bkt/esmfold2/full",
                predicted_structure=make_artifact(str(out_dir / "s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=conf_art,
                authorized_weights_bucket="weights-bkt",
            )
        assert conf_art.metadata["ranking_score"] > 0.6

        # Reject local cache_gcs_path
        with pytest.raises(ValueError, match="authorized gs:// URI"):
            predict_esmfold2.python_func(
                updated_query_json=make_artifact(str(q_json), "gs://pipe-bkt/runs/1/q.json"),
                seed_value=1,
                num_diffusion_samples=1,
                num_loops=4,
                num_sampling_steps=20,
                cache_gcs_path="/mnt/nfs/esmfold2/full",
                predicted_structure=make_artifact(str(tmp_path / "e2/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "e2/c"), "gs://pipe-bkt/runs/1/c"),
            )

        # Verify fasta_to_esmfold2_json output (including top-level "name") passes ESMFold2 schema & predict_esmfold2
        from batch_runner._validation import validate_esmfold2_query_schema
        from foldrun_app.models.esmfold2.utils.input_converter import fasta_to_esmfold2_json

        fasta_esm_json = fasta_to_esmfold2_json(">p1\nACDEFGHIKLMNPQRS\n", job_name="ubiquitin_run")
        parsed_fasta_esm = json.loads(fasta_esm_json)
        assert parsed_fasta_esm["name"] == "ubiquitin_run"
        validate_esmfold2_query_schema(parsed_fasta_esm)
        fasta_esm_q = tmp_path / "fasta_esm.json"
        fasta_esm_q.write_text(fasta_esm_json)
        conf_fasta = make_artifact(str(tmp_path / "esm_fasta/conf"), "gs://pipe-bkt/runs/2/conf")
        with mock.patch("google.cloud.storage.Client", return_value=client):
            predict_esmfold2.python_func(
                updated_query_json=make_artifact(str(fasta_esm_q), "gs://pipe-bkt/runs/2/q.json"),
                seed_value=1,
                num_diffusion_samples=1,
                num_loops=4,
                num_sampling_steps=20,
                cache_gcs_path="gs://weights-bkt/esmfold2/full",
                predicted_structure=make_artifact(
                    str(tmp_path / "esm_fasta/s"), "gs://pipe-bkt/runs/2/s"
                ),
                confidence_json=conf_fasta,
                authorized_weights_bucket="weights-bkt",
            )
        assert conf_fasta.metadata["ranking_score"] > 0.6

        # Reject non-string top-level "name" or unknown ESMFold2 schema keys
        with pytest.raises(ValueError, match="ESMFold 2 'name' must be a string"):
            validate_esmfold2_query_schema({"name": 123, "sequences": []})
        bad_esm_q = tmp_path / "bad_esm.json"
        bad_esm_q.write_text(json.dumps({"sequences": [], "evil_key": "/etc/passwd"}))
        with pytest.raises(ValueError, match="Unsupported top-level ESMFold 2 JSON key"):
            predict_esmfold2.python_func(
                updated_query_json=make_artifact(str(bad_esm_q), "gs://pipe-bkt/runs/1/bad.json"),
                seed_value=1,
                num_diffusion_samples=1,
                num_loops=4,
                num_sampling_steps=20,
                cache_gcs_path="gs://weights-bkt/esmfold2/full",
                predicted_structure=make_artifact(str(tmp_path / "e3/s"), "gs://pipe-bkt/runs/1/s"),
                confidence_json=make_artifact(str(tmp_path / "e3/c"), "gs://pipe-bkt/runs/1/c"),
                authorized_weights_bucket="weights-bkt",
            )

        from batch_runner._validation import validate_of3_query_schema

        with pytest.raises(ValueError, match="must match the outer query key"):
            validate_of3_query_schema(
                {"queries": {"safe_name": {"query_name": "other_name", "chains": []}}}
            )
        with pytest.raises(ValueError, match="Invalid OpenFold 3 query_name"):
            validate_of3_query_schema(
                {"queries": {"safe_name": {"query_name": "../../etc/passwd", "chains": []}}}
            )
