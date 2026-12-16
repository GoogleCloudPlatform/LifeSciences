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

"""Cross-model contract tests for GCS shared protein MSA caching and parallel HMMER."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

from batch_runner.af2_runner import run_af2_request
from batch_runner.gcs_cache import protein_msa_cache_uri
from batch_runner.msa_runner import run_msa_request
from tests.unit.helpers.fake_gcp import InMemoryGCSClient as _FakeGCSClient

_REAL_OPEN = open
_TEST_BUCKET = "test-foldrun-bucket"


def _setup_db_mount(
    tmp_path: Path, include_dbs: bool = True, include_rna_dbs: bool = False
) -> tuple[Path, dict[str, str], Path]:
    db_mount = tmp_path / "db_mount"
    db_mount.mkdir(parents=True, exist_ok=True)
    work_dir = tmp_path / "batch_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    if include_dbs:
        for db_name in ("uniref90.fasta", "mgnify.fasta", "pdb_seqres.fasta"):
            (db_mount / db_name).write_text(">dummy\nACDEFGHIK\n")
    if include_rna_dbs:
        for db_name in ("rfam.fasta", "rnacentral.fasta"):
            (db_mount / db_name).write_text(">dummy_rna\nACGUACGU\n")
    db_paths = {
        "uniref90": "uniref90.fasta",
        "mgnify": "mgnify.fasta",
        "pdb_seqres": "pdb_seqres.fasta",
        "rfam": "rfam.fasta" if include_rna_dbs else "",
        "rnacentral": "rnacentral.fasta" if include_rna_dbs else "",
    }
    return db_mount, db_paths, work_dir


def _write_sto_for_cmd(cmd: list[str], seq: str) -> None:
    """Write realistic Stockholm output with #=GC RF, insertions, and cross-DB overlap."""
    out_path = cmd[cmd.index("-A") + 1]
    db_path = cmd[-1]
    seq_hash = hashlib.sha256(seq.strip().encode()).hexdigest()
    # 9-residue seq "ACDEFGHIK" represented across 11 columns (2 insertion columns at idx 2, 7)
    assert len(seq.strip()) == 9
    s = seq.strip()
    q_blk1 = f"{s[:2]}.{s[2:5]}"
    q_blk2 = f"{s[5:6]}.{s[6:]}"
    rf_blk1 = "xx.xxx"
    rf_blk2 = "x.xxx"
    if db_path.endswith("uniref90.fasta"):
        content = (
            "# STOCKHOLM 1.0\n"
            f"protein_{seq_hash} {q_blk1}\n"
            f"uni_hit_1 {s[:2]}a{s[2:5]}\n"
            f"shared_hit {s[:2]}.{s[2:4]}-\n"
            f"malformed_hit {s[:4]}\n"
            f"#=GC RF {rf_blk1}\n"
            "\n"
            f"protein_{seq_hash} {q_blk2}\n"
            f"uni_hit_1 {s[5:6]}b{s[6:]}\n"
            f"shared_hit {s[5:6]}.{s[6:]}\n"
            f"malformed_hit {s[5:]}\n"
            f"#=GC RF {rf_blk2}\n"
            "//\n"
        )
    elif db_path.endswith("mgnify.fasta"):
        content = (
            "# STOCKHOLM 1.0\n"
            f"protein_{seq_hash} {q_blk1}{q_blk2}\n"
            f"shared_hit_dup {s[:2]}.{s[2:4]}-{s[5:6]}.{s[6:]}\n"
            f"mgy_hit_1 -{s[1:2]}g{s[2:5]}{s[5:6]}.{s[6:8]}.\n"
            f"#=GC RF {rf_blk1}{rf_blk2}\n"
            "//\n"
        )
    else:
        content = f"# STOCKHOLM 1.0\nprotein_{seq_hash} {s}\ntpl_hit {s}\n//\n"
    with _REAL_OPEN(out_path, "w") as f:
        f.write(content)


def _run_of3(
    gcs: _FakeGCSClient,
    db_mount: Path,
    db_paths: dict[str, str],
    work_dir: Path,
    seq: str | None,
    tag: str,
    use_templates: bool = True,
    extra_chain_fields: dict | None = None,
) -> tuple[dict, dict]:
    chain = {"molecule_type": "protein", "chain_ids": ["A"], "sequence": seq}
    if extra_chain_fields:
        chain.update(extra_chain_fields)
    in_uri = f"gs://{_TEST_BUCKET}/runs/of3_{tag}/input_query.json"
    out_uri = f"gs://{_TEST_BUCKET}/runs/of3_{tag}/updated_query.json"
    resp_uri = f"gs://{_TEST_BUCKET}/runs/of3_{tag}/response.json"
    gcs.put_text(in_uri, json.dumps({"queries": {f"q_{tag}": {"chains": [chain]}}}))
    resp = run_msa_request(
        {
            "model_format": "of3",
            "query_gcs_uri": in_uri,
            "output_query_gcs_uri": out_uri,
            "response_gcs_uri": resp_uri,
            "cache_bucket": _TEST_BUCKET,
            "db_mount_path": str(db_mount),
            "db_paths": db_paths,
            "use_templates": use_templates,
            "work_dir": str(work_dir),
        },
        storage_client=gcs,
    )
    updated = json.loads(gcs.get_text(out_uri))
    return updated["queries"][f"q_{tag}"]["chains"][0], resp


def _run_boltz2(
    gcs: _FakeGCSClient,
    db_mount: Path,
    db_paths: dict[str, str],
    work_dir: Path,
    seq: str | None,
    tag: str,
    extra_protein_fields: dict | None = None,
) -> tuple[dict, dict]:
    protein: dict = {"id": "A", "sequence": seq}
    if extra_protein_fields:
        protein.update(extra_protein_fields)
    in_uri = f"gs://{_TEST_BUCKET}/runs/boltz2_{tag}/input_query.yaml"
    out_uri = f"gs://{_TEST_BUCKET}/runs/boltz2_{tag}/updated_query.yaml"
    resp_uri = f"gs://{_TEST_BUCKET}/runs/boltz2_{tag}/response.json"
    gcs.put_text(in_uri, yaml.safe_dump({"version": 1, "sequences": [{"protein": protein}]}))
    resp = run_msa_request(
        {
            "model_format": "boltz2",
            "query_gcs_uri": in_uri,
            "output_query_gcs_uri": out_uri,
            "response_gcs_uri": resp_uri,
            "cache_bucket": _TEST_BUCKET,
            "db_mount_path": str(db_mount),
            "db_paths": db_paths,
            "use_templates": False,
            "work_dir": str(work_dir),
        },
        storage_client=gcs,
    )
    updated = yaml.safe_load(gcs.get_text(out_uri))
    return updated["sequences"][0]["protein"], resp


def _run_esmfold2(
    gcs: _FakeGCSClient,
    db_mount: Path,
    db_paths: dict[str, str],
    work_dir: Path,
    seq: str | None,
    tag: str,
    extra_protein_fields: dict | None = None,
) -> tuple[dict, dict]:
    protein: dict = {"id": "B", "sequence": seq}
    if extra_protein_fields:
        protein.update(extra_protein_fields)
    in_uri = f"gs://{_TEST_BUCKET}/runs/esm_{tag}/input_query.json"
    out_uri = f"gs://{_TEST_BUCKET}/runs/esm_{tag}/updated_query.json"
    resp_uri = f"gs://{_TEST_BUCKET}/runs/esm_{tag}/response.json"
    gcs.put_text(in_uri, json.dumps({"sequences": [{"protein": protein}]}))
    resp = run_msa_request(
        {
            "model_format": "esmfold2",
            "query_gcs_uri": in_uri,
            "output_query_gcs_uri": out_uri,
            "response_gcs_uri": resp_uri,
            "cache_bucket": _TEST_BUCKET,
            "db_mount_path": str(db_mount),
            "db_paths": db_paths,
            "use_templates": False,
            "work_dir": str(work_dir),
        },
        storage_client=gcs,
    )
    updated = json.loads(gcs.get_text(out_uri))
    return updated["sequences"][0]["protein"], resp


class TestSharedMSACacheCrossModel:
    """Verify cross-model GCS cache reuse across OF3, Boltz-2, and ESMFold 2."""

    def test_of3_warms_cache_for_boltz2_and_esmfold2_via_lazy_a3m(self, tmp_path, monkeypatch):
        """OF3 -> Boltz-2 (lazy A3M, 0 jackhmmer) -> ESMFold2 (direct A3M hit, 0 jackhmmer)."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()

        called_cmds: list[list[str]] = []

        def _fake_run(cmd, check=True):
            called_cmds.append(cmd)
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        # 1. Cold OF3 run populates GCS shared_msas_cache with .sto files (no combined.a3m yet)
        of3_chain, _ = _run_of3(gcs, db_mount, db_paths, work_dir, seq, "1", use_templates=True)
        assert len(called_cmds) == 3
        uniref_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "uniref90_hits.sto")
        mgnify_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "mgnify_hits.sto")
        pdb_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "pdb_seqres.sto")
        a3m_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "combined.a3m")

        assert gcs.exists(uniref_uri)
        assert gcs.exists(mgnify_uri)
        assert gcs.exists(pdb_uri)
        assert not gcs.exists(a3m_uri)
        assert not gcs.exists(protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "query.fasta"))
        assert of3_chain["template_alignment_file_path"] == pdb_uri

        # 2. Boltz-2 lazily derives combined.a3m from shared .sto files with 0 jackhmmer calls
        boltz_prot, boltz_resp = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "2")
        assert len(called_cmds) == 3
        assert boltz_prot["msa"] == a3m_uri
        assert boltz_resp["lazy_a3m_derivations"] == 1
        assert gcs.exists(a3m_uri)

        # 3. ESMFold2 hits combined.a3m directly with 0 jackhmmer calls
        esm_prot, esm_resp = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "3")
        assert len(called_cmds) == 3
        assert esm_prot["msa"] == a3m_uri
        assert esm_resp["lazy_a3m_derivations"] == 0
        assert esm_resp["cache_hits"] == 1

    def test_of3_warms_cache_for_esmfold2_first_via_lazy_a3m(self, tmp_path, monkeypatch):
        """OF3 -> ESMFold2 (lazy A3M, 0 jackhmmer) -> Boltz-2 (direct A3M hit, 0 jackhmmer)."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()
        a3m_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "combined.a3m")

        called_cmds: list[list[str]] = []

        def _fake_run(cmd, check=True):
            called_cmds.append(cmd)
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        _run_of3(gcs, db_mount, db_paths, work_dir, seq, "1", use_templates=False)
        assert len(called_cmds) == 2

        esm_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "2")
        assert len(called_cmds) == 2
        assert esm_prot["msa"] == a3m_uri

        boltz_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "3")
        assert len(called_cmds) == 2
        assert boltz_prot["msa"] == a3m_uri

    @pytest.mark.parametrize("first_model", ["boltz2", "esmfold2"])
    def test_a3m_model_warms_cache_for_peer_and_of3_partial_template_hit(
        self, tmp_path, monkeypatch, first_model
    ):
        """Boltz-2/ESMFold2 -> peer (0 calls) -> OF3 no-tpl (0 calls) -> OF3 with-tpl (1 pdb_seqres call)."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()
        cache_prefix = f"caches/shared_msas_cache/protein_{seq_hash}/"
        uniref_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "uniref90_hits.sto")
        mgnify_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "mgnify_hits.sto")
        pdb_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "pdb_seqres.sto")
        a3m_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "combined.a3m")

        called_cmds: list[list[str]] = []

        def _fake_run(cmd, check=True):
            called_cmds.append(cmd)
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        if first_model == "boltz2":
            _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "1")
        else:
            _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "1")
        assert len(called_cmds) == 2

        assert gcs.names_under(cache_prefix, _TEST_BUCKET) == {
            "uniref90_hits.sto",
            "mgnify_hits.sto",
            "combined.a3m",
        }

        # Peer A3M model gets instant hit
        if first_model == "boltz2":
            peer_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "2")
        else:
            peer_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "2")
        assert len(called_cmds) == 2
        assert peer_prot["msa"] == a3m_uri

        # OF3 without templates gets instant full hit (0 jackhmmer calls)
        of3_no_tpl, _ = _run_of3(gcs, db_mount, db_paths, work_dir, seq, "3", use_templates=False)
        assert len(called_cmds) == 2
        assert of3_no_tpl["main_msa_file_paths"] == [uniref_uri, mgnify_uri]

        # OF3 with templates gets a partial hit -> runs ONLY pdb_seqres (1 jackhmmer call)
        called_cmds.clear()
        of3_with_tpl, _ = _run_of3(gcs, db_mount, db_paths, work_dir, seq, "4", use_templates=True)
        assert len(called_cmds) == 1
        assert called_cmds[0][-1] == str(db_mount.resolve() / "pdb_seqres.fasta")
        assert of3_with_tpl["template_alignment_file_path"] == pdb_uri
        assert gcs.exists(pdb_uri)
        assert gcs.exists(a3m_uri)

    def test_whitespace_padded_sequences_share_identical_cache_key(self, tmp_path, monkeypatch):
        """Leading/trailing whitespace is stripped consistently before SHA-256 hashing."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        called_cmds: list[list[str]] = []

        def _fake_run(cmd, check=True):
            called_cmds.append(cmd)
            _write_sto_for_cmd(cmd, "ACDEFGHIK")

        monkeypatch.setattr(subprocess, "run", _fake_run)

        _run_boltz2(gcs, db_mount, db_paths, work_dir, "  ACDEFGHIK\n", "1")
        assert len(called_cmds) == 2
        _run_esmfold2(gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "2")
        _run_of3(gcs, db_mount, db_paths, work_dir, "\tACDEFGHIK ", "3", use_templates=False)
        assert len(called_cmds) == 2


class TestA3MParityAndFormat:
    """Verify Boltz-2 and ESMFold2 produce byte-for-byte identical, valid combined.a3m."""

    def test_boltz2_and_esmfold2_produce_identical_validated_a3m(self, tmp_path, monkeypatch):
        """Verify #=GC RF columns, single query header, dedup, insertion lowercasing, and filtering."""
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()

        def _fake_run(cmd, check=True):
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        gcs1 = _FakeGCSClient()
        db1, paths1, work1 = _setup_db_mount(tmp_path / "run_boltz2")
        boltz_prot, _ = _run_boltz2(gcs1, db1, paths1, work1, seq, "b")

        gcs2 = _FakeGCSClient()
        db2, paths2, work2 = _setup_db_mount(tmp_path / "run_esm")
        esm_prot, _ = _run_esmfold2(gcs2, db2, paths2, work2, seq, "e")

        boltz_a3m = gcs1.get_text(boltz_prot["msa"])
        esm_a3m = gcs2.get_text(esm_prot["msa"])
        assert boltz_a3m == esm_a3m

        expected_a3m = (
            f">protein_{seq_hash}\n"
            "ACDEFGHIK\n"
            ">uni_hit_1\n"
            "ACaDEFGbHIK\n"
            ">shared_hit\n"
            "ACDE-GHIK\n"
            ">mgy_hit_1\n"
            "-CgDEFGHI-\n"
        )
        assert boltz_a3m == expected_a3m
        assert boltz_a3m.count(f">protein_{seq_hash}") == 1
        assert "malformed_hit" not in boltz_a3m
        assert "shared_hit_dup" not in boltz_a3m
        a3m_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "combined.a3m")
        assert gcs1.exists(a3m_uri)
        assert gcs2.exists(a3m_uri)

    def test_query_only_sto_emits_valid_single_row_a3m(self, tmp_path, monkeypatch):
        """Zero homolog hits still produces a valid single-sequence combined.a3m."""
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()

        def _fake_empty_hits(cmd, check=True):
            out_path = cmd[cmd.index("-A") + 1]
            with _REAL_OPEN(out_path, "w") as f:
                f.write(f"# STOCKHOLM 1.0\nprotein_{seq_hash} {seq}\n#=GC RF xxxxxxxxx\n//\n")

        monkeypatch.setattr(subprocess, "run", _fake_empty_hits)

        gcs1 = _FakeGCSClient()
        db1, paths1, work1 = _setup_db_mount(tmp_path / "qonly_b")
        boltz_prot, _ = _run_boltz2(gcs1, db1, paths1, work1, seq, "b")

        gcs2 = _FakeGCSClient()
        db2, paths2, work2 = _setup_db_mount(tmp_path / "qonly_e")
        esm_prot, _ = _run_esmfold2(gcs2, db2, paths2, work2, seq, "e")

        expected = f">protein_{seq_hash}\n{seq}\n"
        assert gcs1.get_text(boltz_prot["msa"]) == expected
        assert gcs2.get_text(esm_prot["msa"]) == expected

    @pytest.mark.parametrize("model_name", ["boltz2", "esmfold2"])
    def test_combined_a3m_enforces_16384_sequence_cap(self, tmp_path, monkeypatch, model_name):
        """combined.a3m caps total unique sequences (including query) at 16384."""
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()
        alphabet = "ACDEFGHIKLMNPQRSTVWY"

        def _make_unique_seqs(prefix: str, count: int, offset: int) -> list[str]:
            lines = ["# STOCKHOLM 1.0", f"protein_{seq_hash} {seq}"]
            for idx in range(count):
                n = idx + offset
                # Encode n in base-20 across 4 positions + fixed suffix -> 160,000 unique 9-mers
                c0 = alphabet[n % 20]
                c1 = alphabet[(n // 20) % 20]
                c2 = alphabet[(n // 400) % 20]
                c3 = alphabet[(n // 8000) % 20]
                cand = f"{c0}{c1}{c2}{c3}FGHIK"
                if cand != seq:
                    lines.append(f"{prefix}_{idx} {cand}")
            lines.append("#=GC RF xxxxxxxxx")
            lines.append("//")
            return lines

        uniref_text = "\n".join(_make_unique_seqs("u", 10000, 1)) + "\n"
        mgnify_text = "\n".join(_make_unique_seqs("m", 8000, 12000)) + "\n"

        def _fake_large_run(cmd, check=True):
            out_path = cmd[cmd.index("-A") + 1]
            text = uniref_text if cmd[-1].endswith("uniref90.fasta") else mgnify_text
            with _REAL_OPEN(out_path, "w") as f:
                f.write(text)

        monkeypatch.setattr(subprocess, "run", _fake_large_run)

        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / f"cap_{model_name}")
        if model_name == "boltz2":
            prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "cap")
        else:
            prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "cap")

        headers = [line for line in gcs.get_text(prot["msa"]).splitlines() if line.startswith(">")]
        assert len(headers) == 16384
        assert headers[0] == f">protein_{seq_hash}"


class TestHMMERFlagsAndParallelExecution:
    """Verify HMMER CLI standardization, dynamic CPU budgeting, concurrency, and error cleanup."""

    @pytest.mark.parametrize(
        "host_cpus,expected_mgnify_cpu,expected_other_cpu",
        [(8, "5", "3"), (16, "11", "5"), (4, "3", "1"), (2, "1", "1"), (1, "1", "1")],
    )
    def test_jackhmmer_flags_and_dynamic_cpu_splitting(
        self, tmp_path, monkeypatch, host_cpus, expected_mgnify_cpu, expected_other_cpu
    ):
        """All 3 models enforce tuned flags and database-size-weighted CPU splitting."""
        monkeypatch.setattr(os, "cpu_count", lambda: host_cpus)
        seq = "ACDEFGHIK"

        for model_name in ("of3", "boltz2", "esmfold2"):
            gcs = _FakeGCSClient()
            db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / f"{model_name}_{host_cpus}")
            cmds: list[list[str]] = []

            def _fake_run(cmd, check=True, _cmds=cmds):
                _cmds.append(cmd)
                _write_sto_for_cmd(cmd, seq)

            monkeypatch.setattr(subprocess, "run", _fake_run)

            if model_name == "of3":
                _run_of3(gcs, db_mount, db_paths, work_dir, seq, "run", use_templates=True)
                assert len(cmds) == 3
            elif model_name == "boltz2":
                _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "run")
                assert len(cmds) == 2
            else:
                _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "run")
                assert len(cmds) == 2

            real_db_mount = db_mount.resolve()
            for cmd in cmds:
                assert cmd[0] == "jackhmmer"
                assert "--max" not in cmd
                assert "--noali" in cmd
                assert cmd[cmd.index("-o") + 1] == os.devnull
                assert cmd[cmd.index("-N") + 1] == "1"
                if cmd[-1] == str(real_db_mount / "mgnify.fasta"):
                    assert cmd[cmd.index("--cpu") + 1] == expected_mgnify_cpu
                    assert cmd[cmd.index("-E") + 1] == "0.0001"
                    assert cmd[cmd.index("--incE") + 1] == "0.0001"
                elif cmd[-1] == str(real_db_mount / "uniref90.fasta"):
                    assert cmd[cmd.index("--cpu") + 1] == expected_other_cpu
                    assert cmd[cmd.index("-E") + 1] == "0.0001"
                    assert cmd[cmd.index("--incE") + 1] == "0.0001"
                else:
                    assert cmd[cmd.index("--cpu") + 1] == expected_other_cpu

        # Partial template hit in OF3 (1 job) gets all host_cpus
        gcs_partial = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / f"of3_partial_{host_cpus}")
        cmds_partial: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, check=True: (cmds_partial.append(cmd), _write_sto_for_cmd(cmd, seq)),
        )
        _run_of3(gcs_partial, db_mount, db_paths, work_dir, seq, "no_tpl", use_templates=False)
        cmds_partial.clear()
        _run_of3(gcs_partial, db_mount, db_paths, work_dir, seq, "with_tpl", use_templates=True)
        assert len(cmds_partial) == 1
        assert cmds_partial[0][cmds_partial[0].index("--cpu") + 1] == str(host_cpus)

    @pytest.mark.parametrize(
        "mgnify_bytes,uniref_bytes,host_cpus,expected_mgnify,expected_uniref",
        [
            (128_579_703_018, 62_746_679_540, 8, "5", "3"),
            (128_579_703_018, 62_746_679_540, 16, "11", "5"),
            (150_000_000_000, 50_000_000_000, 8, "6", "2"),
            (80_000_000_000, 80_000_000_000, 8, "4", "4"),
        ],
    )
    def test_file_size_weighted_cpu_allocation_uses_real_db_sizes(
        self,
        tmp_path,
        monkeypatch,
        mgnify_bytes,
        uniref_bytes,
        host_cpus,
        expected_mgnify,
        expected_uniref,
    ):
        """Real multi-GiB DB files split vCPUs dynamically in proportion to os.path.getsize."""
        monkeypatch.setattr(os, "cpu_count", lambda: host_cpus)
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        seq = "ACDEFGHIK"
        real_getsize = os.path.getsize

        def _fake_getsize(path: str) -> int:
            if path.endswith("mgnify.fasta"):
                return mgnify_bytes
            if path.endswith("uniref90.fasta"):
                return uniref_bytes
            return real_getsize(path)

        monkeypatch.setattr(os.path, "getsize", _fake_getsize)
        cmds: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, check=True: (cmds.append(cmd), _write_sto_for_cmd(cmd, seq)),
        )
        _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "weighted")
        cpu_by_db = {os.path.basename(cmd[-1]): cmd[cmd.index("--cpu") + 1] for cmd in cmds}
        assert cpu_by_db == {
            "mgnify.fasta": expected_mgnify,
            "uniref90.fasta": expected_uniref,
        }

    @pytest.mark.parametrize("model_name", ["of3", "boltz2", "esmfold2"])
    def test_protein_databases_execute_concurrently(self, tmp_path, monkeypatch, model_name):
        """A threading.Barrier(2) proves mgnify and uniref90 run simultaneously in ThreadPoolExecutor."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / model_name)
        seq = "ACDEFGHIK"
        barrier = threading.Barrier(2, timeout=2.0)

        def _fake_concurrent_run(cmd, check=True):
            barrier.wait()
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_concurrent_run)

        if model_name == "of3":
            _run_of3(gcs, db_mount, db_paths, work_dir, seq, "c", use_templates=False)
        elif model_name == "boltz2":
            _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "c")
        else:
            _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "c")

    def test_of3_rna_nhmmer_executes_concurrently_with_tuned_flags(self, tmp_path, monkeypatch):
        """OF3 RNA nhmmer runs rfam + rnacentral concurrently with -o /dev/null and split CPUs."""
        monkeypatch.setattr(os, "cpu_count", lambda: 16)
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(
            tmp_path / "rna", include_dbs=False, include_rna_dbs=True
        )

        in_uri = f"gs://{_TEST_BUCKET}/runs/rna/input.json"
        out_uri = f"gs://{_TEST_BUCKET}/runs/rna/output.json"
        resp_uri = f"gs://{_TEST_BUCKET}/runs/rna/response.json"
        gcs.put_text(
            in_uri,
            json.dumps(
                {
                    "queries": {
                        "rna_q": {
                            "chains": [
                                {"molecule_type": "rna", "chain_ids": ["R"], "sequence": "ACGUACGU"}
                            ]
                        }
                    }
                }
            ),
        )
        barrier = threading.Barrier(2, timeout=2.0)
        cmds: list[list[str]] = []

        def _fake_nhmmer(cmd, check=True):
            cmds.append(cmd)
            barrier.wait()
            out_idx = cmd.index("-A") + 1
            with _REAL_OPEN(cmd[out_idx], "w") as f:
                f.write("# STOCKHOLM 1.0\n//\n")

        monkeypatch.setattr(subprocess, "run", _fake_nhmmer)

        run_msa_request(
            {
                "model_format": "of3",
                "query_gcs_uri": in_uri,
                "output_query_gcs_uri": out_uri,
                "response_gcs_uri": resp_uri,
                "cache_bucket": _TEST_BUCKET,
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": False,
                "work_dir": str(work_dir),
            },
            storage_client=gcs,
        )
        assert len(cmds) == 2
        cpu_by_db: dict[str, str] = {}
        for cmd in cmds:
            assert cmd[0] == "nhmmer"
            assert "--noali" in cmd
            assert cmd[cmd.index("-o") + 1] == os.devnull
            cpu_by_db[os.path.basename(cmd[-1])] = cmd[cmd.index("--cpu") + 1]
        assert cpu_by_db == {"rnacentral.fasta": "14", "rfam.fasta": "2"}
        updated_chain = json.loads(gcs.get_text(out_uri))["queries"]["rna_q"]["chains"][0]
        assert len(updated_chain["main_msa_file_paths"]) == 2
        assert all("caches/of3_msas_cache/rna_" in u for u in updated_chain["main_msa_file_paths"])

    @pytest.mark.parametrize("model_name", ["of3", "boltz2", "esmfold2"])
    def test_failed_hmmer_cleans_up_work_dir_and_leaves_gcs_cache_untouched(
        self, tmp_path, monkeypatch, model_name
    ):
        """A subprocess failure cleans up the scratch run directory and leaves GCS cache untouched."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / model_name)
        seq = "ACDEFGHIK"

        def _fake_fail(cmd, check=True):
            if cmd[-1].endswith("mgnify.fasta"):
                raise subprocess.CalledProcessError(1, cmd)
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_fail)

        with pytest.raises(subprocess.CalledProcessError):
            if model_name == "of3":
                _run_of3(gcs, db_mount, db_paths, work_dir, seq, "err", use_templates=False)
            elif model_name == "boltz2":
                _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "err")
            else:
                _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "err")

        assert list(work_dir.iterdir()) == []
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()


class TestConcurrencyRaceAndCoreIsolation:
    """Verify atomic 412 race handling, strict core-mode isolation, and fail-closed custom paths."""

    @pytest.mark.parametrize("model_name", ["boltz2", "esmfold2"])
    def test_concurrent_of3_race_promotes_combined_a3m_on_412(
        self, tmp_path, monkeypatch, model_name
    ):
        """If OF3 wins GCS .sto promotion first (412 PreconditionFailed), Boltz-2/ESMFold2 still publishes combined.a3m."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / model_name)
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()
        uniref_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "uniref90_hits.sto")
        mgnify_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "mgnify_hits.sto")
        pdb_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "pdb_seqres.sto")
        a3m_uri = protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "combined.a3m")

        def _fake_run_with_race(cmd, check=True):
            _write_sto_for_cmd(cmd, seq)
            # Simulate OF3 publishing .sto objects to GCS mid-run without combined.a3m
            if cmd[-1].endswith("uniref90.fasta"):
                sto_stub = f"# STOCKHOLM 1.0\nprotein_{seq_hash} {seq}\n//\n"
                gcs.put_text(uniref_uri, sto_stub)
                gcs.put_text(mgnify_uri, sto_stub)
                gcs.put_text(pdb_uri, sto_stub)

        monkeypatch.setattr(subprocess, "run", _fake_run_with_race)

        if model_name == "boltz2":
            prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "race")
        else:
            prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "race")

        assert prot["msa"] == a3m_uri
        assert gcs.exists(a3m_uri)
        assert gcs.exists(pdb_uri)
        assert list(work_dir.iterdir()) == []

    def test_of3_core_mode_fallback_never_pollutes_shared_cache(self, tmp_path, monkeypatch):
        """OF3 core-mode fallback stays under run core_msas; Boltz-2/ESMFold2 emit msa: empty."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path, include_dbs=False)
        seq = "ACDEFGHIK"
        called: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", lambda cmd, check=True: called.append(cmd))

        of3_chain, _ = _run_of3(gcs, db_mount, db_paths, work_dir, seq, "core", use_templates=True)
        assert called == []
        assert "/core_msas/" in of3_chain["main_msa_file_paths"][0]
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()

        boltz_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "core")
        esm_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, seq, "core")
        assert called == []
        assert boltz_prot["msa"] == "empty"
        assert esm_prot["msa"] == "empty"
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()
        assert list(work_dir.iterdir()) == []

    def test_of3_core_mode_with_pdb_seqres_runs_template_search(self, tmp_path, monkeypatch):
        """OF3 core mode with pdb_seqres present runs template jackhmmer without touching shared cache."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path, include_dbs=False)
        pdb_seqres_file = db_mount / db_paths["pdb_seqres"]
        pdb_seqres_file.write_text(">1abc_A mol:protein\nACDEFGHIK\n")

        seq = "ACDEFGHIK"
        called: list[list[str]] = []

        def fake_run(cmd, check=True):
            called.append(list(cmd))
            if "-A" in cmd:
                out_file = cmd[cmd.index("-A") + 1]
                with _REAL_OPEN(out_file, "w") as fout:
                    fout.write("# STOCKHOLM 1.0\n//\n")

        monkeypatch.setattr(subprocess, "run", fake_run)

        of3_chain, _ = _run_of3(
            gcs, db_mount, db_paths, work_dir, seq, "core_tpl", use_templates=True
        )
        assert len(called) == 1
        assert called[0][0] == "jackhmmer"
        assert str(pdb_seqres_file.resolve()) in called[0]
        assert "--cpu" in called[0]
        assert "/core_msas/" in of3_chain["main_msa_file_paths"][0]
        assert of3_chain["template_alignment_file_path"].endswith("pdb_seqres.sto")
        assert "/core_msas/" in of3_chain["template_alignment_file_path"]
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()

    def test_unknown_model_format_raises_value_error(self, tmp_path):
        """Cloud Batch MSA runner rejects unsupported model_format values."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        with pytest.raises(ValueError, match="Unsupported model_format"):
            run_msa_request(
                {
                    "model_format": "unknown_model",
                    "query_gcs_uri": f"gs://{_TEST_BUCKET}/in.json",
                    "output_query_gcs_uri": f"gs://{_TEST_BUCKET}/out.json",
                    "response_gcs_uri": f"gs://{_TEST_BUCKET}/resp.json",
                    "cache_bucket": _TEST_BUCKET,
                    "db_mount_path": str(db_mount),
                    "db_paths": db_paths,
                    "work_dir": str(work_dir),
                },
                storage_client=gcs,
            )

    def test_factory_preserves_distinct_images_and_air_gapped_launchers_across_models(
        self, tmp_path, monkeypatch
    ):
        """Compiling OF3, Boltz-2, and ESMFold2 in sequence binds each model's image and model_format."""
        from kfp import compiler

        monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
        monkeypatch.setenv("GCP_REGION", "us-central1")
        monkeypatch.setenv("GCS_BUCKET_NAME", "test-bucket")
        monkeypatch.setenv("VPC_NETWORK", "projects/test-project/global/networks/foldrun-network")
        monkeypatch.setenv("HYPERDISK_ML_DISK_NAME", "psp-ref-db-20261214-000000")
        monkeypatch.setenv("HYPERDISK_DEVICE_NAME", "ref-db")
        monkeypatch.setenv("HYPERDISK_MOUNT_POINT", "/mnt/disks/ref-db")
        monkeypatch.setenv("HYPERDISK_READ_AHEAD_KB", "4096")
        monkeypatch.setenv("OPENFOLD3_COMPONENTS_IMAGE", "of3-img:v1")
        monkeypatch.setenv("BOLTZ2_COMPONENTS_IMAGE", "boltz2-img:v1")
        monkeypatch.setenv("ESMFOLD2_COMPONENTS_IMAGE", "esmfold2-img:v1")
        monkeypatch.setenv("BATCH_LAUNCHER_IMAGE", "launcher-img:v1")

        from foldrun_app.models.boltz2.utils.pipeline_utils import (
            load_vertex_pipeline as load_boltz2,
        )
        from foldrun_app.models.esmfold2.utils.pipeline_utils import (
            load_vertex_pipeline as load_esmfold2,
        )
        from foldrun_app.models.of3.utils.pipeline_utils import load_vertex_pipeline as load_of3

        compiled_specs = {}
        for name, pipe_fn in (
            ("of3", load_of3(enable_flex_start=False)),
            ("boltz2", load_boltz2(enable_flex_start=False)),
            ("esmfold2", load_esmfold2(enable_flex_start=False, use_msa=True)),
        ):
            out_yaml = tmp_path / f"{name}_batch_compiled.yaml"
            compiler.Compiler().compile(pipeline_func=pipe_fn, package_path=str(out_yaml))
            compiled_specs[name] = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))

        for name, expected_img in (
            ("of3", "of3-img:v1"),
            ("boltz2", "boltz2-img:v1"),
            ("esmfold2", "esmfold2-img:v1"),
        ):
            execs = compiled_specs[name]["deploymentSpec"]["executors"]
            assert "exec-batch-msa-launcher" in execs
            assert "exec-msa-pipeline" not in execs
            launcher_container = execs["exec-batch-msa-launcher"]["container"]
            assert launcher_container["image"] == "launcher-img:v1"
            assert "pip install" not in " ".join(launcher_container.get("command", []))
            task_params = compiled_specs[name]["root"]["dag"]["tasks"]["batch-msa-launcher"][
                "inputs"
            ]["parameters"]
            assert task_params["worker_image"]["runtimeValue"]["constant"] == expected_img
            assert task_params["model_format"]["runtimeValue"]["constant"] == name

    def test_lowercase_sequence_normalizes_query_row_dedup_and_cache_key(
        self, tmp_path, monkeypatch
    ):
        """Lowercase/mixed-case inputs hash canonically, emit uppercase A3M query row, and dedup exact hits."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        upper_seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(upper_seq.encode()).hexdigest()
        called_cmds: list[list[str]] = []

        def _fake_run(cmd, check=True):
            called_cmds.append(cmd)
            out_path = cmd[cmd.index("-A") + 1]
            with _REAL_OPEN(out_path, "w") as f:
                f.write(
                    "# STOCKHOLM 1.0\n"
                    f"protein_{seq_hash} {upper_seq}\n"
                    f"exact_dup {upper_seq}\n"
                    "homolog_1 ACDEFGHIL\n"
                    "#=GC RF xxxxxxxxx\n"
                    "//\n"
                )

        monkeypatch.setattr(subprocess, "run", _fake_run)

        # Lowercase Boltz-2 input writes uppercase query row, deduplicates exact_dup, and warms canonical key
        b2_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, "acdefghik", "lower_b2")
        assert len(called_cmds) == 2
        a3m_text = gcs.get_text(b2_prot["msa"])
        assert a3m_text == f">protein_{seq_hash}\n{upper_seq}\n>homolog_1\nACDEFGHIL\n"
        assert "exact_dup" not in a3m_text

        # Mixed-case ESMFold2 and uppercase OF3 both hit the exact same canonical cache entry (0 calls)
        esm_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, "AcDeFgHiK", "mixed_esm")
        of3_chain, _ = _run_of3(gcs, db_mount, db_paths, work_dir, upper_seq, "upper_of3", False)
        assert len(called_cmds) == 2
        assert esm_prot["msa"] == b2_prot["msa"]
        assert of3_chain["main_msa_file_paths"] == [
            protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "uniref90_hits.sto"),
            protein_msa_cache_uri(_TEST_BUCKET, seq_hash, "mgnify_hits.sto"),
        ]

    def test_null_sequence_is_skipped_without_invoking_hmmer(self, tmp_path, monkeypatch):
        """Explicit JSON/YAML null sequence does not coerce to literal 'None' or invoke jackhmmer."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        called: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", lambda cmd, check=True: called.append(cmd))

        _run_of3(gcs, db_mount, db_paths, work_dir, None, "null_of3", use_templates=True)
        _run_boltz2(gcs, db_mount, db_paths, work_dir, None, "null_b2")
        _run_esmfold2(gcs, db_mount, db_paths, work_dir, None, "null_esm")

        assert called == []
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()

    def test_empty_db_metadata_falls_back_to_core_mode_without_running_hmmer(
        self, tmp_path, monkeypatch
    ):
        """Empty uniref90/mgnify/pdb_seqres metadata must not match db_mount_path directory."""
        gcs = _FakeGCSClient()
        db_mount = tmp_path / "db_empty_meta"
        db_mount.mkdir()
        work_dir = tmp_path / "work_empty_meta"
        work_dir.mkdir()
        db_paths = {"uniref90": "", "mgnify": "", "pdb_seqres": "", "rfam": "", "rnacentral": ""}
        called: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", lambda cmd, check=True: called.append(cmd))

        of3_chain, _ = _run_of3(gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "empty_meta", True)
        b2_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "empty_meta")
        esm_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "empty_meta")

        assert called == []
        assert "/core_msas/" in of3_chain["main_msa_file_paths"][0]
        assert "template_alignment_file_path" not in of3_chain
        assert b2_prot["msa"] == "empty"
        assert esm_prot["msa"] == "empty"
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()

    @pytest.mark.parametrize("model_name", ["boltz2", "esmfold2"])
    def test_whitespace_padded_custom_gcs_msa_path_is_normalized_and_local_rejected(
        self, tmp_path, monkeypatch, model_name
    ):
        """Pre-populated gs:// msa paths are stripped and preserved; local paths fail closed."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / f"ws_{model_name}")
        custom_uri = f"gs://{_TEST_BUCKET}/custom/chain.a3m"
        gcs.put_text(custom_uri, ">q\nACDEFGHIK\n")
        padded = f"  {custom_uri}\n"

        called: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", lambda cmd, check=True: called.append(cmd))

        if model_name == "boltz2":
            prot, _ = _run_boltz2(
                gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "ws", {"msa": padded}
            )
            with pytest.raises(ValueError, match="Local MSA path"):
                _run_boltz2(
                    gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "local", {"msa": "/mnt/a.a3m"}
                )
        else:
            prot, _ = _run_esmfold2(
                gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "ws", {"msa": padded}
            )
            with pytest.raises(ValueError, match="Local MSA path"):
                _run_esmfold2(
                    gcs, db_mount, db_paths, work_dir, "ACDEFGHIK", "local", {"msa": "/mnt/a.a3m"}
                )

        assert called == []
        assert prot["msa"] == custom_uri

    def test_normalized_sequence_persisted_into_updated_query_json(self, tmp_path, monkeypatch):
        """Lowercase/whitespace sequences are written back normalized across all 3 models (fresh & pre-populated)."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / "norm_seq")
        raw_seq = "  acdefghik \n"
        canonical_seq = "ACDEFGHIK"
        custom_uri = f"gs://{_TEST_BUCKET}/custom/custom_norm.a3m"
        gcs.put_text(custom_uri, f">q\n{canonical_seq}\n")

        monkeypatch.setattr(
            subprocess, "run", lambda cmd, check=True: _write_sto_for_cmd(cmd, canonical_seq)
        )

        # Fresh runs across all 3 models
        of3_chain, _ = _run_of3(gcs, db_mount, db_paths, work_dir, raw_seq, "of3_fresh", False)
        b2_prot, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, raw_seq, "b2_fresh")
        esm_prot, _ = _run_esmfold2(gcs, db_mount, db_paths, work_dir, raw_seq, "esm_fresh")
        assert of3_chain["sequence"] == canonical_seq
        assert b2_prot["sequence"] == canonical_seq
        assert esm_prot["sequence"] == canonical_seq

        # Pre-populated GCS MSA paths across OF3, Boltz-2 (empty & custom gs://), and ESMFold2 (custom gs://)
        of3_pre, _ = _run_of3(
            gcs,
            db_mount,
            db_paths,
            work_dir,
            raw_seq,
            "of3_pre",
            False,
            {"main_msa_file_paths": [custom_uri]},
        )
        assert of3_pre["sequence"] == canonical_seq

        b2_in_uri = f"gs://{_TEST_BUCKET}/runs/b2_pre/in.yaml"
        b2_out_uri = f"gs://{_TEST_BUCKET}/runs/b2_pre/out.yaml"
        b2_resp_uri = f"gs://{_TEST_BUCKET}/runs/b2_pre/resp.json"
        gcs.put_text(
            b2_in_uri,
            yaml.safe_dump(
                {
                    "version": 1,
                    "sequences": [
                        {"protein": {"id": "A", "sequence": raw_seq, "msa": "empty"}},
                        {"protein": {"id": "B", "sequence": raw_seq, "msa": custom_uri}},
                    ],
                }
            ),
        )
        run_msa_request(
            {
                "model_format": "boltz2",
                "query_gcs_uri": b2_in_uri,
                "output_query_gcs_uri": b2_out_uri,
                "response_gcs_uri": b2_resp_uri,
                "cache_bucket": _TEST_BUCKET,
                "db_mount_path": str(db_mount),
                "db_paths": db_paths,
                "use_templates": False,
                "work_dir": str(work_dir),
            },
            storage_client=gcs,
        )
        b2_seqs = yaml.safe_load(gcs.get_text(b2_out_uri))["sequences"]
        assert b2_seqs[0]["protein"]["sequence"] == canonical_seq
        assert b2_seqs[1]["protein"]["sequence"] == canonical_seq

        esm_pre, _ = _run_esmfold2(
            gcs, db_mount, db_paths, work_dir, raw_seq, "esm_pre", {"msa": custom_uri}
        )
        assert esm_pre["sequence"] == canonical_seq

    def test_trailing_hmmer_job_caps_cpus_at_min_when_first_db_smaller(self, tmp_path, monkeypatch):
        """When mgnify < uniref90 on disk, trailing pdb_seqres gets min(cpu0, cpu1) so active threads <= total."""
        monkeypatch.setattr(os, "cpu_count", lambda: 8)
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / "inverted_sizes")
        seq = "ACDEFGHIK"
        real_getsize = os.path.getsize

        def _fake_getsize(path: str) -> int:
            if path.endswith("mgnify.fasta"):
                return 10_000_000  # smaller -> 2 CPUs
            if path.endswith("uniref90.fasta"):
                return 30_000_000  # larger -> 6 CPUs
            return real_getsize(path)

        monkeypatch.setattr(os.path, "getsize", _fake_getsize)
        cmds: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, check=True: (cmds.append(cmd), _write_sto_for_cmd(cmd, seq)),
        )
        _run_of3(gcs, db_mount, db_paths, work_dir, seq, "inv", use_templates=True)
        cpu_by_db = {os.path.basename(cmd[-1]): int(cmd[cmd.index("--cpu") + 1]) for cmd in cmds}
        assert cpu_by_db == {"mgnify.fasta": 2, "uniref90.fasta": 6, "pdb_seqres.fasta": 2}
        assert cpu_by_db["uniref90.fasta"] + cpu_by_db["pdb_seqres.fasta"] <= 8

    @pytest.mark.parametrize("failing_db", ["mgnify.fasta", "uniref90.fasta"])
    def test_failed_hmmer_cancels_queued_pdb_seqres_job(self, tmp_path, monkeypatch, failing_db):
        """When either mgnify or uniref90 fails in a 3-job OF3 run, queued pdb_seqres is not started."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / f"cancel_{failing_db}")
        seq = "ACDEFGHIK"
        barrier = threading.Barrier(2, timeout=2.0)
        failed_started = threading.Event()
        invoked_dbs: list[str] = []

        def _fake_run(cmd, check=True):
            db = os.path.basename(cmd[-1])
            invoked_dbs.append(db)
            if db in ("mgnify.fasta", "uniref90.fasta"):
                barrier.wait()
            if db == failing_db:
                failed_started.set()
                raise subprocess.CalledProcessError(1, cmd)
            # Keep the surviving worker active briefly while the failure propagates
            failed_started.wait(timeout=2.0)
            threading.Event().wait(0.05)
            _write_sto_for_cmd(cmd, seq)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        with pytest.raises(subprocess.CalledProcessError):
            _run_of3(gcs, db_mount, db_paths, work_dir, seq, "fail", True)

        assert "pdb_seqres.fasta" not in invoked_dbs
        assert list(work_dir.iterdir()) == []
        assert gcs.names_under("caches/shared_msas_cache/", _TEST_BUCKET) == set()

    def test_lazy_a3m_skips_mgnify_sto_when_uniref90_fills_cap(self, tmp_path, monkeypatch):
        """When uniref90_hits.sto alone fills MAX_COMBINED_A3M_SEQS (16,384), mgnify_hits.sto is not opened."""
        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path / "lazy_skip")
        seq = "ACDEFGHIK"
        seq_hash = hashlib.sha256(seq.encode()).hexdigest()

        def _write_deep_uniref(cmd, check=True):
            out_sto = cmd[cmd.index("-A") + 1]
            if out_sto.endswith("uniref90_hits.sto"):
                lines = ["# STOCKHOLM 1.0\n", f"protein_{seq_hash} {seq}\n"]
                alphabet = "ACDEFGHIKLMNPQRSTVWY"
                for idx in range(16500):
                    a = alphabet[(idx // 8000) % 20]
                    b = alphabet[(idx // 400) % 20]
                    c = alphabet[(idx // 20) % 20]
                    d = alphabet[idx % 20]
                    lines.append(f"UniRef_{idx} {a}{b}{c}{d}FGHIK\n")
                lines.append("#=GC RF xxxxxxxxx\n//\n")
                with _REAL_OPEN(out_sto, "w") as f:
                    f.writelines(lines)
            else:
                with _REAL_OPEN(out_sto, "w") as f:
                    f.write("# STOCKHOLM 1.0\n//\n")

        monkeypatch.setattr(subprocess, "run", _write_deep_uniref)

        opened_mgnify_sto = False

        def _tracking_open(file, mode="r", *args, **kwargs):
            nonlocal opened_mgnify_sto
            if "r" in mode and str(file).endswith("mgnify_hits.sto"):
                opened_mgnify_sto = True
            return _REAL_OPEN(file, mode, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _tracking_open)
        prot_out, _ = _run_boltz2(gcs, db_mount, db_paths, work_dir, seq, "lazy")

        assert not opened_mgnify_sto
        headers = [ln for ln in gcs.get_text(prot_out["msa"]).splitlines() if ln.startswith(">")]
        assert len(headers) == 16384


class TestAF2CrossModelSharedMSACache:
    """Verify bidirectional GCS shared_msas_cache reuse between AF2 and OF3/Boltz-2/ESMFold2."""

    def test_of3_warms_shared_cache_for_af2_and_af2_warms_for_of3_boltz2_esmfold2(
        self, tmp_path, monkeypatch
    ):
        """OF3 -> AF2 skips uniref90/mgnify via GCS pre-hydration; AF2 -> OF3/Boltz-2/ESMFold2 runs 0 jackhmmer calls."""
        from tests.unit.models.af2.test_alphafold_utils import _build_fake_alphafold_modules

        gcs = _FakeGCSClient()
        db_mount, db_paths, work_dir = _setup_db_mount(tmp_path)
        (db_mount / "small_bfd.fasta").write_text(">dummy\nACDEFGHIK\n")
        (db_mount / "pdb70_a3m.ffdata").write_text("idx")
        (db_mount / "obsolete.dat").write_text("")
        af2_db_paths = {
            **db_paths,
            "small_bfd": "small_bfd.fasta",
            "pdb70": "pdb70",
            "pdb_obsolete": "obsolete.dat",
            "pdb_mmcif": ".",
        }
        # Note: _resolve_db_path rejects "." — create a real mmcif subdir
        (db_mount / "mmcif_files").mkdir()
        af2_db_paths["pdb_mmcif"] = "mmcif_files"

        seq_of3_first = "ACDEFGHIK"
        seq_af2_first = "MNPQRSTVW"

        called_cmds: list[list[str]] = []

        def _fake_subproc_run(cmd, check=True):
            called_cmds.append(cmd)
            target_seq = (
                seq_of3_first if seq_of3_first in Path(cmd[-2]).read_text() else seq_af2_first
            )
            _write_sto_for_cmd(cmd, target_seq)

        monkeypatch.setattr(subprocess, "run", _fake_subproc_run)

        # Load AF2 alphafold_utils with fake alphafold runtime modules
        fake_af_mods = _build_fake_alphafold_modules()
        af_utils_path = (
            Path(__file__).resolve().parents[3]
            / "src"
            / "alphafold-components"
            / "src"
            / "components"
            / "alphafold_utils.py"
        )

        with mock.patch.dict(sys.modules, fake_af_mods):
            spec = importlib.util.spec_from_file_location(
                "af2_utils_cross_model_test", af_utils_path
            )
            assert spec is not None and spec.loader is not None
            af_utils = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(af_utils)

            af2_jh_calls: list[str] = []

            def _make_af2_jh(binary_path=None, database_path="", n_cpu=8):
                db_name = os.path.basename(database_path)

                def _query(fasta_in):
                    af2_jh_calls.append(db_name)
                    lines = Path(fasta_in).read_text().splitlines()
                    seq = lines[1].strip()
                    seq_h = hashlib.sha256(seq.encode()).hexdigest()
                    return [
                        {
                            "sto": (
                                "# STOCKHOLM 1.0\n"
                                f"protein_{seq_h} {seq}\n"
                                f"{db_name}_hit {seq}\n"
                                "#=GC RF xxxxxxxxx\n"
                                "//\n"
                            )
                        }
                    ]

                inst = mock.MagicMock()
                inst.query.side_effect = _query
                return inst

            fake_hh = mock.MagicMock()
            fake_hh.query.return_value = "Hit1\n"
            fake_hh.get_template_hits.return_value = []
            fake_feat = mock.MagicMock()
            fake_feat.get_templates.side_effect = lambda query_sequence, hits: (
                types.SimpleNamespace(
                    features=af_utils._make_empty_template_features(len(query_sequence))
                )
            )

            with (
                mock.patch.dict(sys.modules, {"alphafold_utils": af_utils}),
                mock.patch.object(
                    fake_af_mods["alphafold.data.tools.jackhmmer"],
                    "Jackhmmer",
                    side_effect=_make_af2_jh,
                ),
                mock.patch.object(
                    fake_af_mods["alphafold.data.tools.hhsearch"],
                    "HHSearch",
                    return_value=fake_hh,
                ),
                mock.patch.object(
                    fake_af_mods["alphafold.data.templates"],
                    "HhsearchHitFeaturizer",
                    return_value=fake_feat,
                ),
            ):
                # Direction 1: OF3 runs cold -> AF2 pre-hydrates shared GCS uniref90 + mgnify (runs ONLY small_bfd)
                _run_of3(
                    gcs,
                    db_mount,
                    db_paths,
                    work_dir,
                    seq_of3_first,
                    "of3_cold",
                    use_templates=False,
                )
                assert len(called_cmds) == 2

                seq1_uri = f"gs://{_TEST_BUCKET}/runs/af2_warm/input.fasta"
                gcs.put_text(seq1_uri, f">from_of3\n{seq_of3_first}\n")
                run_af2_request(
                    {
                        "sequence_gcs_uri": seq1_uri,
                        "features_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_warm/features.pkl",
                        "msas_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_warm/msas",
                        "response_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_warm/response.json",
                        "cache_bucket": _TEST_BUCKET,
                        "db_mount_path": str(db_mount),
                        "db_paths": af2_db_paths,
                        "model_preset": "monomer",
                        "run_multimer_system": False,
                        "use_small_bfd": True,
                        "max_template_date": "2025-01-01",
                        "msa_method": "jackhmmer",
                        "work_dir": str(work_dir),
                    },
                    storage_client=gcs,
                )
                assert af2_jh_calls == ["small_bfd.fasta"]

                # Direction 2: AF2 runs cold -> promotes to GCS -> OF3, Boltz-2, ESMFold2 run 0 jackhmmer calls!
                af2_jh_calls.clear()
                called_cmds.clear()
                seq2_uri = f"gs://{_TEST_BUCKET}/runs/af2_cold/input.fasta"
                gcs.put_text(seq2_uri, f">af2_first\n{seq_af2_first}\n")
                run_af2_request(
                    {
                        "sequence_gcs_uri": seq2_uri,
                        "features_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_cold/features.pkl",
                        "msas_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_cold/msas",
                        "response_gcs_uri": f"gs://{_TEST_BUCKET}/runs/af2_cold/response.json",
                        "cache_bucket": _TEST_BUCKET,
                        "db_mount_path": str(db_mount),
                        "db_paths": af2_db_paths,
                        "model_preset": "monomer",
                        "run_multimer_system": False,
                        "use_small_bfd": True,
                        "max_template_date": "2025-01-01",
                        "msa_method": "jackhmmer",
                        "work_dir": str(work_dir),
                    },
                    storage_client=gcs,
                )
                assert set(af2_jh_calls) == {"mgnify.fasta", "uniref90.fasta", "small_bfd.fasta"}

                of3_chain, _ = _run_of3(
                    gcs,
                    db_mount,
                    db_paths,
                    work_dir,
                    seq_af2_first,
                    "of3_warm",
                    use_templates=False,
                )
                boltz_prot, _ = _run_boltz2(
                    gcs, db_mount, db_paths, work_dir, seq_af2_first, "b2_warm"
                )
                esm_prot, _ = _run_esmfold2(
                    gcs, db_mount, db_paths, work_dir, seq_af2_first, "esm_warm"
                )

                assert called_cmds == []
                seq2_hash = hashlib.sha256(seq_af2_first.encode()).hexdigest()
                assert of3_chain["main_msa_file_paths"] == [
                    protein_msa_cache_uri(_TEST_BUCKET, seq2_hash, "uniref90_hits.sto"),
                    protein_msa_cache_uri(_TEST_BUCKET, seq2_hash, "mgnify_hits.sto"),
                ]
                assert boltz_prot["msa"] == protein_msa_cache_uri(
                    _TEST_BUCKET, seq2_hash, "combined.a3m"
                )
                assert esm_prot["msa"] == protein_msa_cache_uri(
                    _TEST_BUCKET, seq2_hash, "combined.a3m"
                )
