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

"""Unit tests for ``batch_runner`` HMMER helpers, MSA/AF2 runners, CLI, and security boundaries."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
import yaml

from batch_runner import af2_runner, cli, gcs_cache, hmmer, msa_runner
from tests.unit.helpers.fake_gcp import InMemoryGCSClient


class TestHmmerHelpers:
    """Direct tests for ``batch_runner.hmmer`` pure bioinformatics utilities."""

    def test_resolve_hmmer_cpus_nominal_and_real_file_sizes(self, tmp_path):
        db1 = tmp_path / "mgnify.fasta"
        db2 = tmp_path / "uniref90.fasta"
        db1.write_text("x")
        db2.write_text("x")
        jobs = [
            ("mgnify", ["jackhmmer", str(db1)], 2.0),
            ("uniref90", ["jackhmmer", str(db2)], 1.0),
            ("pdb_seqres", ["jackhmmer", str(db2)], 1.0),
        ]
        assert hmmer.resolve_hmmer_cpus(jobs, total_cpus=8) == [5, 3, 3]
        assert hmmer.resolve_hmmer_cpus(jobs[:1], total_cpus=8) == [8]
        assert hmmer.resolve_hmmer_cpus(jobs, total_cpus=1) == [1, 1, 1]

        with mock.patch("os.path.getsize", side_effect=[150_000_000, 50_000_000]):
            assert hmmer.resolve_hmmer_cpus(jobs, total_cpus=8) == [6, 2, 2]

    def test_extract_matched_pdb_ids_and_build_templates_tar_with_symlinks(self, tmp_path):
        sto = tmp_path / "pdb_seqres.sto"
        sto.write_text(
            "# STOCKHOLM 1.0\nprotein_abc ACDEF\n1ABC_A ACDEF\n1abc_B ACDEF\n2XYZ_1 ACDEF\n//\n"
        )
        assert hmmer.extract_matched_pdb_ids(str(sto)) == ["1abc", "2xyz"]
        assert hmmer.extract_matched_pdb_ids(str(sto), max_templates=1) == ["1abc"]

        db_root = tmp_path / "db"
        mmcif = db_root / "mmcif"
        real_store = db_root / "store"
        mmcif.mkdir(parents=True)
        real_store.mkdir(parents=True)
        (real_store / "1abc.cif").write_text("data_1abc\n")
        os.symlink(real_store / "1abc.cif", mmcif / "1abc.cif")

        outside = tmp_path / "secret.cif"
        outside.write_text("SECRET")
        os.symlink(outside, mmcif / "2xyz.cif")

        tar_path = tmp_path / "templates.tar"
        count, bundled = hmmer.build_templates_tar(
            ["1abc", "2xyz", "9999"],
            str(mmcif),
            str(tar_path),
            allowed_root=str(db_root),
        )
        # 1abc symlink inside db_root is dereferenced safely; 2xyz escaping db_root is skipped!
        assert count == 1
        assert bundled == ["1abc"]

        extract_dir = tmp_path / "extracted"
        extracted = gcs_cache.safe_extract_tar(str(tar_path), str(extract_dir))
        assert len(extracted) == 1
        assert (extract_dir / "1abc.cif").read_text() == "data_1abc\n"


class TestMsaRunnerEndToEndAndSecurity:
    """Tests for ``run_msa_request`` across OF3, Boltz-2, and ESMFold 2."""

    def test_of3_cold_miss_warm_hit_templates_rna_and_multi_query_custom_templates(
        self, tmp_path, monkeypatch
    ):
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "db"
        mmcif = db_mount / "mmcif"
        mmcif.mkdir(parents=True)
        for f in (
            "uniref90.fasta",
            "mgnify.fasta",
            "pdb_seqres.fasta",
            "rfam.fasta",
            "rnacentral.fasta",
        ):
            (db_mount / f).write_text(">x\nACDEF\n")
        (mmcif / "1abc.cif").write_text("data_1abc\n")
        (mmcif / "2xyz.cif").write_text("data_2xyz\n")

        seq = "ACDEFGHIK"
        seq_h = hashlib.sha256(seq.encode()).hexdigest()

        def _fake_hmmer(cmd, check=True):
            out = cmd[cmd.index("-A") + 1]
            if cmd[-1].endswith("pdb_seqres.fasta"):
                Path(out).write_text(f"# STOCKHOLM 1.0\nprotein_{seq_h} {seq}\n1ABC_A {seq}\n//\n")
            else:
                Path(out).write_text(f"# STOCKHOLM 1.0\nprotein_{seq_h} {seq}\n//\n")

        monkeypatch.setattr(subprocess, "run", _fake_hmmer)

        in_uri = "gs://bkt/runs/of3_1/in.json"
        out_uri = "gs://bkt/runs/of3_1/out.json"
        tpl_uri = "gs://bkt/runs/of3_1/templates.tar"
        resp_uri = "gs://bkt/runs/of3_1/resp.json"
        gcs.put_text(
            in_uri,
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {"molecule_type": "protein", "chain_ids": ["A"], "sequence": seq},
                                {"molecule_type": "rna", "chain_ids": ["R"], "sequence": "ACGU"},
                                {
                                    "molecule_type": "ligand",
                                    "chain_ids": ["L"],
                                    "smiles": "CCO",
                                    "main_msa_file_paths": ["gs://bkt/ignored.sto"],
                                },
                            ]
                        }
                    }
                }
            ),
        )
        req = {
            "model_format": "of3",
            "query_gcs_uri": in_uri,
            "output_query_gcs_uri": out_uri,
            "template_bundle_gcs_uri": tpl_uri,
            "response_gcs_uri": resp_uri,
            "cache_bucket": "bkt",
            "db_mount_path": str(db_mount),
            "db_paths": {
                "uniref90": "uniref90.fasta",
                "mgnify": "mgnify.fasta",
                "pdb_seqres": "pdb_seqres.fasta",
                "pdb_mmcif": "mmcif",
                "rfam": "rfam.fasta",
                "rnacentral": "rnacentral.fasta",
            },
            "use_templates": True,
            "work_dir": str(tmp_path / "work"),
        }
        resp1 = msa_runner.run_msa_request(req, storage_client=gcs)
        assert resp1["matched_pdb_ids"] == ["1abc"]
        assert resp1["template_bundle_gcs_uri"] == tpl_uri
        updated = json.loads(gcs.get_text(out_uri))
        # Non-protein/RNA chain had alignment fields stripped
        assert "main_msa_file_paths" not in updated["queries"]["q1"]["chains"][2]

        # Warm hit runs 0 HMMER calls and still bundles templates
        monkeypatch.setattr(
            subprocess, "run", mock.MagicMock(side_effect=AssertionError("should not run"))
        )
        resp2 = msa_runner.run_msa_request(req, storage_client=gcs)
        assert resp2["cache_misses"] == 0
        assert resp2["matched_pdb_ids"] == ["1abc"]

        # Multi-query custom gs:// templates do not overwrite each other (bundles BOTH 1abc and 2xyz)
        gcs.put_text("gs://bkt/custom/t1.sto", "# STOCKHOLM 1.0\n1ABC_A ACDEF\n//\n")
        gcs.put_text("gs://bkt/custom/t2.sto", "# STOCKHOLM 1.0\n2XYZ_A ACDEF\n//\n")
        gcs.put_text("gs://bkt/custom/m.sto", "# STOCKHOLM 1.0\n//\n")
        gcs.put_text(
            "gs://bkt/runs/mq/in.json",
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "main_msa_file_paths": ["gs://bkt/custom/m.sto"],
                                    "template_alignment_file_path": "gs://bkt/custom/t1.sto",
                                }
                            ]
                        },
                        "q2": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "main_msa_file_paths": ["gs://bkt/custom/m.sto"],
                                    "template_alignment_file_path": "gs://bkt/custom/t2.sto",
                                }
                            ]
                        },
                    }
                }
            ),
        )
        mq_resp = msa_runner.run_msa_request(
            {
                **req,
                "query_gcs_uri": "gs://bkt/runs/mq/in.json",
                "output_query_gcs_uri": "gs://bkt/runs/mq/out.json",
                "template_bundle_gcs_uri": "gs://bkt/runs/mq/templates.tar",
                "response_gcs_uri": "gs://bkt/runs/mq/resp.json",
            },
            storage_client=gcs,
        )
        assert set(mq_resp["matched_pdb_ids"]) == {"1abc", "2xyz"}

    def test_of3_core_mode_custom_gcs_template_and_fail_closed_local_paths_and_types(
        self, tmp_path
    ):
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "db_core"
        mmcif = db_mount / "mmcif"
        mmcif.mkdir(parents=True)
        (mmcif / "1abc.cif").write_text("data_1abc\n")
        gcs.put_text("gs://bkt/custom/tpl.sto", "# STOCKHOLM 1.0\n1ABC_A ACDEF\n//\n")
        gcs.put_text(
            "gs://bkt/runs/core/in.json",
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "template_alignment_file_path": "gs://bkt/custom/tpl.sto",
                                }
                            ]
                        }
                    }
                }
            ),
        )
        base_req = {
            "model_format": "of3",
            "query_gcs_uri": "gs://bkt/runs/core/in.json",
            "output_query_gcs_uri": "gs://bkt/runs/core/out.json",
            "template_bundle_gcs_uri": "gs://bkt/runs/core/tpl.tar",
            "response_gcs_uri": "gs://bkt/runs/core/resp.json",
            "cache_bucket": "bkt",
            "db_mount_path": str(db_mount),
            "db_paths": {"pdb_mmcif": "mmcif"},
            "use_templates": True,
            "work_dir": str(tmp_path / "work"),
        }
        resp = msa_runner.run_msa_request(base_req, storage_client=gcs)
        assert resp["matched_pdb_ids"] == ["1abc"]
        assert gcs.names_under("caches/shared_msas_cache/", "bkt") == set()

        # Fail closed on non-list main_msa_file_paths and local paths across all 3 formats
        gcs.put_text(
            "gs://bkt/runs/badtype/in.json",
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "main_msa_file_paths": "gs://bkt/not-a-list.sto",
                                }
                            ]
                        }
                    }
                }
            ),
        )
        with pytest.raises(ValueError, match="must be a list of strings"):
            msa_runner.run_msa_request(
                {**base_req, "query_gcs_uri": "gs://bkt/runs/badtype/in.json"}, storage_client=gcs
            )

        gcs.put_text(
            "gs://bkt/runs/local_of3/in.json",
            json.dumps(
                {
                    "queries": {
                        "q": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "ACDEF",
                                    "main_msa_file_paths": ["/mnt/nfs/custom.sto"],
                                }
                            ]
                        }
                    }
                }
            ),
        )
        with pytest.raises(ValueError, match="Local MSA path"):
            msa_runner.run_msa_request(
                {**base_req, "query_gcs_uri": "gs://bkt/runs/local_of3/in.json"}, storage_client=gcs
            )

        gcs.put_text(
            "gs://bkt/runs/local_b2/in.yaml",
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [{"protein": {"id": "A", "sequence": "AC", "msa": "/tmp/a.a3m"}}],
                }
            ),
        )
        with pytest.raises(ValueError, match="Local MSA path"):
            msa_runner.run_msa_request(
                {
                    **base_req,
                    "model_format": "boltz2",
                    "query_gcs_uri": "gs://bkt/runs/local_b2/in.yaml",
                    "output_query_gcs_uri": "gs://bkt/runs/local_b2/out.yaml",
                },
                storage_client=gcs,
            )


class TestAf2RunnerAndSecurityBoundaries:
    """Tests for ``run_af2_request``, path containment, bucket allowlists, and CLI dispatch."""

    def test_af2_runner_hit_miss_mmseqs2_and_fallback_isolation(self, tmp_path):
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "db"
        db_mount.mkdir()
        gcs.put_text("gs://bkt/runs/1/seq.fasta", ">q\nACDEFGHIK\n")

        # 1. Cache miss (jackhmmer) pre-hydrates shared MSA, promotes features & uncached MSA
        seq_h = hashlib.sha256(b"ACDEFGHIK").hexdigest()
        gcs.put_text(
            gcs_cache.protein_msa_cache_uri("bkt", seq_h, "uniref90_hits.sto"),
            "# STOCKHOLM 1.0\n//\n",
        )
        fake_af_mod = types.ModuleType("alphafold_utils")

        def _fake_run_dp(**kwargs):
            # Confirm uniref90 was pre-hydrated into shared_msa_cache_dir
            pre_u = Path(kwargs["shared_msa_cache_dir"]) / f"protein_{seq_h}" / "uniref90_hits.sto"
            assert pre_u.is_file()
            # Simulate AF2 writing mgnify_hits.sto + features.pkl + msa file
            (
                Path(kwargs["shared_msa_cache_dir"]) / f"protein_{seq_h}" / "mgnify_hits.sto"
            ).write_text("# STOCKHOLM 1.0\n//\n")
            Path(kwargs["features_output_path"]).write_bytes(b"FEAT_BYTES")
            (Path(kwargs["msa_output_path"]) / "bfd.sto").write_text("sto")
            return (
                {"num_alignments": np.array([12]), "template_domain_names": np.array([b"1abc"])},
                {"uniref90_hits": 10},
            )

        def _fake_mmseqs2(**kwargs):
            Path(kwargs["features_output_path"]).write_bytes(b"FALLBACK_FEAT")
            return (
                {"num_alignments": np.array([1]), "template_domain_names": np.array([])},
                {"single_sequence_fallback": 1},
            )

        fake_af_mod.run_data_pipeline = _fake_run_dp  # type: ignore[attr-defined]
        fake_af_mod.run_mmseqs2_data_pipeline = _fake_mmseqs2  # type: ignore[attr-defined]

        base_req = {
            "sequence_gcs_uri": "gs://bkt/runs/1/seq.fasta",
            "features_gcs_uri": "gs://bkt/runs/1/features",
            "msas_gcs_uri": "gs://bkt/runs/1/msas",
            "response_gcs_uri": "gs://bkt/runs/1/resp.json",
            "cache_bucket": "bkt",
            "db_mount_path": str(db_mount),
            "db_paths": {},
            "model_preset": "monomer",
            "use_small_bfd": True,
            "max_template_date": "2025-01-01",
            "msa_method": "jackhmmer",
            "work_dir": str(tmp_path / "work"),
        }
        with mock.patch.dict(sys.modules, {"alphafold_utils": fake_af_mod}):
            resp_miss = af2_runner.run_af2_request(base_req, storage_client=gcs)
            assert resp_miss["cache_hit"] is False
            assert gcs.exists(gcs_cache.protein_msa_cache_uri("bkt", seq_h, "mgnify_hits.sto"))
            assert gcs.get_bytes("gs://bkt/runs/1/features") == b"FEAT_BYTES"

            # 2. Second run hits GCS AF2 feature cache via server-side copy
            resp_hit = af2_runner.run_af2_request(
                {**base_req, "features_gcs_uri": "gs://bkt/runs/2/features"}, storage_client=gcs
            )
            assert resp_hit["cache_hit"] is True
            assert gcs.get_bytes("gs://bkt/runs/2/features") == b"FEAT_BYTES"

            # 3. Single-sequence fallback (mmseqs2) NEVER promotes to GCS AF2 feature cache
            gcs.put_text("gs://bkt/runs/m/seq.fasta", ">A\nACDEF\n>B\nMNPQR\n")
            resp_fb = af2_runner.run_af2_request(
                {
                    **base_req,
                    "sequence_gcs_uri": "gs://bkt/runs/m/seq.fasta",
                    "features_gcs_uri": "gs://bkt/runs/m/features",
                    "model_preset": "multimer",
                    "msa_method": "mmseqs2",
                },
                storage_client=gcs,
            )
            assert resp_fb["features_metadata"]["single_sequence_fallback"] is True
            fb_key = resp_fb["cache_key"]
            assert not gcs.exists(f"gs://bkt/caches/af2_features_cache/{fb_key}/features.pkl")

    def test_runner_security_boundaries_containment_work_dir_and_untrusted_bucket_override(
        self, tmp_path
    ):
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "db"
        db_mount.mkdir()
        base = {
            "model_format": "of3",
            "query_gcs_uri": "gs://bkt/in.json",
            "output_query_gcs_uri": "gs://bkt/out.json",
            "response_gcs_uri": "gs://bkt/resp.json",
            "cache_bucket": "bkt",
            "db_mount_path": str(db_mount),
            "db_paths": {},
            "work_dir": str(tmp_path / "work"),
        }

        # db_mount_path = '/' rejected
        with pytest.raises(ValueError, match="filesystem root"):
            msa_runner.run_msa_request({**base, "db_mount_path": "/"}, storage_client=gcs)
        # Path traversal in db_paths rejected
        with pytest.raises(ValueError, match="Path traversal"):
            msa_runner.run_msa_request(
                {**base, "db_paths": {"uniref90": "../../etc/passwd"}}, storage_client=gcs
            )
        # work_dir outside temp scratch root rejected
        with pytest.raises(ValueError, match="allowed temporary scratch root"):
            msa_runner.run_msa_request({**base, "work_dir": "/etc/foldrun"}, storage_client=gcs)
        # Cross-bucket URI rejected even if untrusted request injects allowed_gcs_buckets!
        with pytest.raises(ValueError, match="Unauthorized GCS bucket"):
            msa_runner.run_msa_request(
                {
                    **base,
                    "query_gcs_uri": "gs://evil-bkt/in.json",
                    "allowed_gcs_buckets": ["bkt", "evil-bkt"],
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )

    def test_cli_dispatch_and_error_exit_codes(self):
        gcs = InMemoryGCSClient()
        gcs.put_text("gs://bkt/req.json", json.dumps({"cache_bucket": "bkt", "mode": "msa"}))
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch.object(cli, "run_msa_request", return_value={"ok": True}) as mock_msa,
            mock.patch.object(cli, "run_af2_request", return_value={"ok": True}) as mock_af2,
        ):
            assert cli.main(["--mode", "msa", "--request-gcs-uri", "gs://bkt/req.json"]) == 0
            assert mock_msa.call_args.kwargs["allowed_buckets"] == {"bkt"}

            assert cli.main(["--mode", "af2", "--request-gcs-uri", "gs://bkt/req.json"]) == 0
            assert mock_af2.call_args.kwargs["allowed_buckets"] == {"bkt"}

        gcs.put_text("gs://bkt/bad.json", json.dumps(["not-a-dict"]))
        with mock.patch("google.cloud.storage.Client", return_value=gcs):
            assert cli.main(["--mode", "af2", "--request-gcs-uri", "gs://bkt/bad.json"]) == 1

    def test_af2_runner_fails_fast_on_unreadable_pdb70_permissions(self, tmp_path):
        """af2_runner raises an actionable PermissionError before running jackhmmer if pdb70 is 0600."""
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "ref-db"
        pdb70_dir = db_mount / "pdb70"
        pdb70_dir.mkdir(parents=True)
        unreadable_file = pdb70_dir / "pdb70_cs219.ffdata"
        unreadable_file.write_bytes(b"stub")
        gcs.put_text("gs://bkt/runs/p/seq.fasta", ">q\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ\n")

        with (
            mock.patch("batch_runner.af2_runner.os.access", return_value=False),
            pytest.raises(PermissionError, match=r"setup_data\.py --fix-permissions"),
        ):
            af2_runner.run_af2_request(
                {
                    "sequence_gcs_uri": "gs://bkt/runs/p/seq.fasta",
                    "features_gcs_uri": "gs://bkt/runs/p/features",
                    "msas_gcs_uri": "gs://bkt/runs/p/msas",
                    "response_gcs_uri": "gs://bkt/runs/p/resp.json",
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {"pdb70": "pdb70/pdb70"},
                    "model_preset": "monomer",
                    "max_template_date": "2026-12-01",
                    "use_small_bfd": True,
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=gcs,
            )

    def test_msa_and_af2_runners_emit_gcs_progress_milestones(self, tmp_path):
        """Workers write structured JSONL milestones for db_check, cache, searches, templates, and promote."""
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "ref-db"
        mmcif_dir = db_mount / "pdb_mmcif" / "mmcif_files"
        mmcif_dir.mkdir(parents=True)
        (db_mount / "uniref90.fasta").write_text(">u\nACDE\n", encoding="utf-8")
        (db_mount / "mgnify.fasta").write_text(">m\nACDE\n", encoding="utf-8")
        (db_mount / "pdb_seqres.txt").write_text(">1abc_A\nACDE\n", encoding="utf-8")
        (mmcif_dir / "1abc.cif").write_text("data_1abc\n", encoding="utf-8")

        query_uri = "gs://bkt/runs/prog/in.json"
        prog_uri = "gs://bkt/runs/prog/batch_progress.jsonl"
        gcs.put_text(
            query_uri,
            json.dumps(
                {
                    "queries": {
                        "q1": {
                            "chains": [
                                {
                                    "molecule_type": "protein",
                                    "chain_ids": ["A"],
                                    "sequence": "MKTAYIAK",
                                }
                            ]
                        }
                    }
                }
            ),
        )

        def _fake_subprocess(cmd, check=True):
            out_path = cmd[cmd.index("-A") + 1]
            if out_path.endswith("pdb_seqres.sto"):
                Path(out_path).write_text(
                    "# STOCKHOLM 1.0\n1abc_A MKTAYIAK\n//\n", encoding="utf-8"
                )
            else:
                Path(out_path).write_text("# STOCKHOLM 1.0\nq MKTAYIAK\n//\n", encoding="utf-8")

        with mock.patch("batch_runner.hmmer.subprocess.run", side_effect=_fake_subprocess):
            msa_runner.run_msa_request(
                {
                    "model_format": "of3",
                    "query_gcs_uri": query_uri,
                    "output_query_gcs_uri": "gs://bkt/runs/prog/out.json",
                    "template_bundle_gcs_uri": "gs://bkt/runs/prog/templates.tar",
                    "response_gcs_uri": "gs://bkt/runs/prog/resp.json",
                    "progress_gcs_uri": prog_uri,
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {
                        "uniref90": "uniref90.fasta",
                        "mgnify": "mgnify.fasta",
                        "pdb_seqres": "pdb_seqres.txt",
                        "pdb_mmcif": "pdb_mmcif/mmcif_files",
                    },
                    "use_templates": True,
                    "work_dir": str(tmp_path / "work"),
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )

        events = [json.loads(line) for line in gcs.get_text(prog_uri).splitlines() if line.strip()]
        phases = [e["phase"] for e in events]
        assert "db_check" in phases
        assert "cache_miss" in phases
        assert "hmmer_start" in phases
        assert "hmmer_done" in phases
        assert "cache_promote" in phases
        assert "template_bundle" in phases
        assert phases[-1] == "completed"

        # AF2 runner forwards alphafold_utils search milestones + emits db_check / cache_promote / completed
        af2_prog_uri = "gs://bkt/runs/af2p/batch_progress.jsonl"
        gcs.put_text("gs://bkt/runs/af2p/seq.fasta", ">q\nMKTAYIAK\n")

        import logging as _logging

        fake_af2_logger = _logging.getLogger("test_fake_alphafold_utils")
        fake_af2_logger.setLevel(_logging.INFO)

        def _fake_run_data_pipeline(**kwargs):
            fake_af2_logger.info("Running uniref90 search (--cpu 4)")
            fake_af2_logger.info("Completed uniref90 (--cpu 4) in 1.2s")
            fake_af2_logger.info("Completed template search (pdb_hits.hhr): 5 hits in 0.4s")
            Path(kwargs["features_output_path"]).write_bytes(b"fake-pkl")
            return (
                {
                    "num_alignments": [12],
                    "template_domain_names": types.SimpleNamespace(shape=(5,)),
                },
                {"uniref90": 12},
            )

        fake_af2_mod = types.SimpleNamespace(
            logger=fake_af2_logger,
            run_data_pipeline=_fake_run_data_pipeline,
            run_mmseqs2_data_pipeline=mock.MagicMock(),
        )
        with mock.patch.dict(sys.modules, {"alphafold_utils": fake_af2_mod}):
            af2_runner.run_af2_request(
                {
                    "sequence_gcs_uri": "gs://bkt/runs/af2p/seq.fasta",
                    "features_gcs_uri": "gs://bkt/runs/af2p/features",
                    "msas_gcs_uri": "gs://bkt/runs/af2p/msas",
                    "response_gcs_uri": "gs://bkt/runs/af2p/resp.json",
                    "progress_gcs_uri": af2_prog_uri,
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {"uniref90": "uniref90.fasta", "mgnify": "mgnify.fasta"},
                    "model_preset": "monomer",
                    "max_template_date": "2026-12-01",
                    "use_small_bfd": True,
                    "msa_method": "jackhmmer",
                    "work_dir": str(tmp_path / "af2_work"),
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )

        af2_events = [
            json.loads(line) for line in gcs.get_text(af2_prog_uri).splitlines() if line.strip()
        ]
        af2_phases = [e["phase"] for e in af2_events]
        assert "cache_miss" in af2_phases
        assert "db_check" in af2_phases
        assert "af2_search" in af2_phases
        assert any("Completed uniref90" in e["message"] for e in af2_events)
        assert any("Completed template search" in e["message"] for e in af2_events)
        assert "cache_promote" in af2_phases
        assert af2_phases[-1] == "completed"

    def test_msa_runner_cleans_work_dir_checks_db_readability_and_rejects_bad_schemas(
        self, tmp_path
    ):
        """run_msa_request cleans run_work_dir on early errors, checks os.R_OK, and rejects unsafe schemas."""
        gcs = InMemoryGCSClient()
        db_mount = tmp_path / "ref-db"
        db_mount.mkdir()
        (db_mount / "uniref90.fasta").write_text(">u\nACDE\n", encoding="utf-8")
        work_root = tmp_path / "msa_work"

        # 1. Early resolve_db_path traversal error must NOT leak run_work_dir
        with pytest.raises(ValueError, match="Path traversal"):
            msa_runner.run_msa_request(
                {
                    "model_format": "of3",
                    "query_gcs_uri": "gs://bkt/runs/p/in.json",
                    "output_query_gcs_uri": "gs://bkt/runs/p/out.json",
                    "response_gcs_uri": "gs://bkt/runs/p/resp.json",
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {"uniref90": "../../etc/passwd"},
                    "work_dir": str(work_root),
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )
        assert not work_root.exists() or list(work_root.iterdir()) == []

        # 2. Unreadable 0600 reference DB raises actionable --fix-permissions PermissionError
        with (
            mock.patch("batch_runner.msa_runner.os.access", return_value=False),
            pytest.raises(PermissionError, match=r"setup_data\.py --fix-permissions"),
        ):
            msa_runner.run_msa_request(
                {
                    "model_format": "of3",
                    "query_gcs_uri": "gs://bkt/runs/p/in.json",
                    "output_query_gcs_uri": "gs://bkt/runs/p/out.json",
                    "response_gcs_uri": "gs://bkt/runs/p/resp.json",
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {"uniref90": "uniref90.fasta"},
                    "work_dir": str(work_root),
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )
        assert list(work_root.iterdir()) == []

        # 3. Rejects Boltz-2 top-level templates, OF3 traversal query_name, paired_msa_file_paths, sdf_file_path
        gcs.put_text(
            "gs://bkt/runs/p/bad_boltz.yaml",
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [{"protein": {"id": "A", "sequence": "ACDEF"}}],
                    "templates": [{"cif": "/etc/passwd"}],
                }
            ),
        )
        with pytest.raises(ValueError, match="templates"):
            msa_runner.run_msa_request(
                {
                    "model_format": "boltz2",
                    "query_gcs_uri": "gs://bkt/runs/p/bad_boltz.yaml",
                    "output_query_gcs_uri": "gs://bkt/runs/p/out.yaml",
                    "response_gcs_uri": "gs://bkt/runs/p/resp.json",
                    "cache_bucket": "bkt",
                    "db_mount_path": str(db_mount),
                    "db_paths": {},
                    "work_dir": str(work_root),
                },
                storage_client=gcs,
                allowed_buckets={"bkt"},
            )

        for fname, payload, pat in (
            (
                "trav_q.json",
                {
                    "queries": {
                        "../caches/evil": {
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
                "paired_q.json",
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
                "sdf_q.json",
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
            uri = f"gs://bkt/runs/p/{fname}"
            gcs.put_text(uri, json.dumps(payload))
            with pytest.raises(ValueError, match=pat):
                msa_runner.run_msa_request(
                    {
                        "model_format": "of3",
                        "query_gcs_uri": uri,
                        "output_query_gcs_uri": "gs://bkt/runs/p/out.json",
                        "response_gcs_uri": "gs://bkt/runs/p/resp.json",
                        "cache_bucket": "bkt",
                        "db_mount_path": str(db_mount),
                        "db_paths": {},
                        "work_dir": str(work_root),
                    },
                    storage_client=gcs,
                    allowed_buckets={"bkt"},
                )
