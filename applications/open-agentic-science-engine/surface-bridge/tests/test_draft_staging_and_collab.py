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

"""Comprehensive offline tests for draft_staging, oase_collab, and portable_archive."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path
from typing import Any

import pytest

from scicore import draft_staging, portable_archive
from scicore.draft_staging import (
    CAPABILITY_LOCAL_DETERMINISTIC,
    DRAFT_STAGING_RECEIPT_SCHEMA,
    GATE_POLICY_LOGGED_NOT_GATED,
    STATUS_APPROVED,
    STATUS_PROMOTED,
    STATUS_REJECTED,
    STATUS_STAGED,
    DraftIntegrityError,
    DraftNotApprovedError,
    DraftStagingError,
    DraftStagingReceipt,
    compute_file_sha256,
    compute_sign_off_signature,
    infer_draft_format,
    list_staged_drafts,
    load_receipt,
    promote_draft,
    record_sign_off,
    stage_draft,
    verify_receipt,
)
from scicore.oase_collab import (
    COSIGN_GATE_SCHEMA,
    PEER_REVIEW_SCHEMA,
    SCIENTIST_HANDOFF_SCHEMA,
    SCIENTIST_NOTE_SCHEMA,
    WETLAB_SUBMISSION_SCHEMA,
    aggregate_cosign_gates,
    build_collaboration_bundle,
    build_cosign_gate_record,
    build_peer_review_record,
    build_scientist_audit_trail,
    build_scientist_handoff_record,
    build_scientist_note_record,
    build_wetlab_submission_record,
    collapse_scientist_handoffs,
    extract_mentions,
    normalize_scientist_principal,
    parse_ndjson_records,
    sanitize_wetlab_filename,
)
from scicore.portable_archive import (
    EXIT_FAILED,
    EXIT_OK,
    MANIFEST_FILENAME,
    PORTABLE_ARCHIVE_SCHEMA,
    README_FILENAME,
    SECRET_RULES,
    STATUS_EXPORTED,
    STATUS_FAILED,
    STATUS_VERIFIED,
    VERIFICATION_REPORT_SCHEMA,
    ArchiveIntegrityError,
    PortableArchiveError,
    SecretDetectedError,
    export_portable_archive,
    scan_bytes_for_secrets,
    scan_file_for_secrets,
    validate_archive_member_path,
    verify_portable_archive,
)

# =============================================================================
# 1. scicore.draft_staging
# =============================================================================


@pytest.fixture(autouse=True)
def _isolate_draft_signing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OASE_SIGNING_KEY_FILE", str(tmp_path / "draft-signing.key"))
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY", raising=False)
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY_FILE", raising=False)


class TestDraftStagingHelpers:
    def test_compute_file_sha256_regular_and_multichunk(self, tmp_path: Path) -> None:
        small = tmp_path / "small.txt"
        small.write_bytes(b"hello oase")
        digest, size = compute_file_sha256(small)
        assert digest == hashlib.sha256(b"hello oase").hexdigest()
        assert size == 10

        large_data = b"x" * (65536 * 2 + 17)
        large = tmp_path / "large.bin"
        large.write_bytes(large_data)
        ldigest, lsize = compute_file_sha256(large)
        assert ldigest == hashlib.sha256(large_data).hexdigest()
        assert lsize == len(large_data)

    def test_compute_file_sha256_errors(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            compute_file_sha256(tmp_path / "missing.txt")
        with pytest.raises(DraftStagingError, match="regular file"):
            compute_file_sha256(tmp_path)

    def test_compute_sign_off_signature_deterministic_and_sensitive(self) -> None:
        kwargs = {
            "receipt_id": "draft-20260101T000000Z-abcdef123456-112233",
            "payload_sha256": "a" * 64,
            "decision": STATUS_APPROVED,
            "reviewer": "alice@example.org",
            "decided_at_utc": "2026-01-01T00:00:00Z",
            "rationale": "Checked potency and selectivity thresholds.",
        }
        sig1 = compute_sign_off_signature(**kwargs)
        sig2 = compute_sign_off_signature(**kwargs)
        assert sig1 == sig2
        assert len(sig1) == 64

        for field, altered in [
            ("receipt_id", "draft-other"),
            ("payload_sha256", "b" * 64),
            ("decision", STATUS_REJECTED),
            ("reviewer", "bob@example.org"),
            ("decided_at_utc", "2026-01-02T00:00:00Z"),
            ("rationale", "Different rationale"),
        ]:
            mutated = {**kwargs, field: altered}
            assert compute_sign_off_signature(**mutated) != sig1

    @pytest.mark.parametrize(
        ("filename", "target_system", "expected"),
        [
            ("assay.adf", "generic", "allotrope_adf"),
            ("assay.bin", "Allotrope-LIMS", "allotrope_adf"),
            ("ligands.sdf", "benchling", "benchling_sdf"),
            ("protocol.sll", "lab", "ecl_sll"),
            ("protocol.wl", "lab", "ecl_sll"),
            ("script.m", "lab", "ecl_sll"),
            ("protocol.txt", "emerald-ecl", "ecl_sll"),
            ("entry.json", "benchling-eln", "benchling_json"),
            ("order.json", "cro-portal", "cro_order_manifest"),
            ("payload.json", "custom-lims", "json"),
            ("dossier.md", "eln", "markdown_dossier"),
            ("dossier.markdown", "eln", "markdown_dossier"),
            ("table.csv", "lims", "text"),
            ("table.tsv", "lims", "text"),
            ("notes.txt", "lims", "text"),
            ("cfg.yaml", "lims", "text"),
            ("cfg.yml", "lims", "text"),
            ("data.xml", "lims", "text"),
            ("image.bin", "lims", "binary"),
        ],
    )
    def test_infer_draft_format(
        self, filename: str, target_system: str, expected: str
    ) -> None:
        assert infer_draft_format(Path(filename), target_system) == expected


class TestDraftStagingLifecycleAndIntegrity:
    def _stage_sample(
        self,
        tmp_path: Path,
        *,
        filename: str = "entry.json",
        content: bytes = b'{"compound": "CMP-001", "ic50_nm": 12.4}\n',
        target_system: str = "benchling",
        with_evidence_lock: bool = False,
    ) -> tuple[DraftStagingReceipt, Path, Path | None]:
        src = tmp_path / "inputs" / filename
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(content)

        ev_path: Path | None = None
        if with_evidence_lock:
            ev_path = tmp_path / "inputs" / "evidence_lock.json"
            ev_path.write_text(
                json.dumps({"claims": ["C1"], "verified": True}), encoding="utf-8"
            )

        receipt, receipt_path = stage_draft(
            src,
            target_system=target_system,
            evidence_lock_path=ev_path,
            staging_dir=tmp_path / "staging",
            actor="alice@example.org",
        )
        return receipt, receipt_path, ev_path

    def test_stage_approve_promote_verify_full_lifecycle(self, tmp_path: Path) -> None:
        receipt, receipt_path, ev_path = self._stage_sample(
            tmp_path, with_evidence_lock=True
        )
        assert ev_path is not None
        assert receipt.schema == DRAFT_STAGING_RECEIPT_SCHEMA
        assert receipt.status == STATUS_STAGED
        assert receipt.human_signoff_required is True
        assert receipt.draft_format == "benchling_json"
        assert receipt.target_path_or_uri == "benchling://drafts/entry.json"
        assert receipt.sha256_payload == receipt.payload_sha256
        assert receipt.evidence_lock_sha256 == compute_file_sha256(ev_path)[0]
        assert receipt.capability_state == CAPABILITY_LOCAL_DETERMINISTIC
        assert receipt.gate_policy == GATE_POLICY_LOGGED_NOT_GATED
        assert receipt.sign_off is None
        assert len(receipt.audit_trail) == 1
        assert receipt.audit_trail[0]["event"] == "DRAFT_STAGED"

        # Readonly review fields include evidence_lock_sha256
        field_keys = {f["key"] for f in receipt.readonly_review_fields}
        assert "evidence_lock_sha256" in field_keys
        assert all(f["readonly"] is True for f in receipt.readonly_review_fields)

        # Diff summary metadata
        assert receipt.diff_summary["is_binary"] is False
        assert receipt.diff_summary["line_count"] == 1
        assert receipt.diff_summary["source_filename"] == "entry.json"

        # Verify while staged
        staged_report = verify_receipt(receipt_path)
        assert staged_report["valid"] is True
        assert staged_report["checks"]["schema"] == "PASS"
        assert staged_report["checks"]["staged_payload_sha256"] == "PASS"
        assert staged_report["checks"]["evidence_lock_sha256"] == "PASS"
        assert staged_report["checks"]["sign_off_signature"] == "NOT_ASSESSED"
        assert staged_report["checks"]["audit_chain"] == "PASS"
        assert staged_report["checks"]["promoted_payload_sha256"] == "NOT_ASSESSED"

        # Approve
        approved = record_sign_off(
            receipt_path,
            decision="approve",
            reviewer="dr.lead@example.org",
            rationale="Verified assay QC and evidence lock.",
        )
        assert approved.status == STATUS_APPROVED
        assert approved.sign_off is not None
        assert approved.sign_off["decision"] == STATUS_APPROVED
        assert approved.sign_off["reviewer"] == "dr.lead@example.org"
        assert len(approved.audit_trail) == 2
        assert approved.audit_trail[1]["event"] == "HUMAN_SIGN_OFF_APPROVED"
        assert (
            approved.audit_trail[1]["prev_entry_sha256"]
            == approved.audit_trail[0]["entry_sha256"]
        )

        approved_report = verify_receipt(receipt_path)
        assert approved_report["valid"] is True
        assert approved_report["checks"]["sign_off_signature"] == "PASS"

        # Promote
        dest_dir = tmp_path / "promoted_out"
        promoted = promote_draft(
            receipt_path, destination_dir=dest_dir, actor="ops@example.org"
        )
        assert promoted.status == STATUS_PROMOTED
        assert promoted.promoted_artifact_path is not None
        assert promoted.promoted_at_utc is not None
        promoted_file = Path(promoted.promoted_artifact_path)
        assert promoted_file.is_file()
        assert compute_file_sha256(promoted_file)[0] == receipt.payload_sha256
        assert len(promoted.audit_trail) == 3
        assert promoted.audit_trail[2]["event"] == "DRAFT_PROMOTED"
        assert promoted.audit_trail[2]["actor"] == "ops@example.org"

        # Verify promoted end-to-end
        final_report = verify_receipt(receipt_path)
        assert final_report["valid"] is True
        assert all(v == "PASS" for v in final_report["checks"].values())

        # Reload round-trip
        reloaded = load_receipt(receipt_path)
        assert reloaded.to_dict() == promoted.to_dict()

    def test_stage_various_formats_binary_invalid_utf8_and_locations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Markdown with >5 lines and long line (>200 chars)
        md_lines = [f"line-{i} " + ("z" * 240) for i in range(8)]
        md_src = tmp_path / "dossier.md"
        md_src.write_text("\n".join(md_lines), encoding="utf-8")
        md_receipt, _ = stage_draft(
            md_src,
            target_system="eln-portal",
            target_path_or_uri="https://hub.example.org/drafts/dossier.md",
            campaign_dir=tmp_path / "campaign_alpha",
        )
        assert md_receipt.draft_format == "markdown_dossier"
        assert md_receipt.diff_summary["line_count"] == 8
        assert len(md_receipt.diff_summary["preview_lines"]) == 5
        assert all(len(ln) == 200 for ln in md_receipt.diff_summary["preview_lines"])
        assert "staged_drafts" in md_receipt.staged_artifact_path
        assert "evidence_lock_sha256" not in {
            f["key"] for f in md_receipt.readonly_review_fields
        }

        # SDF and CSV formats + default cwd staging_dir
        monkeypatch.chdir(tmp_path)
        sdf_src = tmp_path / "ligands.sdf"
        sdf_src.write_text("MOL1\n$$$$\n", encoding="utf-8")
        sdf_receipt, _ = stage_draft(sdf_src, target_system="benchling")
        assert sdf_receipt.draft_format == "benchling_sdf"
        assert Path(sdf_receipt.staged_artifact_path).parent.parent == (
            tmp_path / "staged_drafts"
        )

        # Filename with only special chars before suffix triggers suffix re-attachment
        csv_src = tmp_path / "$$$.csv"
        csv_src.write_text("id,val\n1,2\n", encoding="utf-8")
        csv_receipt, _ = stage_draft(
            csv_src,
            target_system="lims",
            staging_dir=tmp_path / "stage_csv",
        )
        assert csv_receipt.draft_format == "text"
        assert Path(csv_receipt.staged_artifact_path).suffix == ".csv"

        # Binary NUL payload
        nul_src = tmp_path / "raw.bin"
        nul_src.write_bytes(b"\x89PNG\x00\x01\x02")
        nul_receipt, _ = stage_draft(
            nul_src, target_system="lims", staging_dir=tmp_path / "stage_bin"
        )
        assert nul_receipt.draft_format == "binary"
        assert nul_receipt.diff_summary["is_binary"] is True
        assert nul_receipt.diff_summary["line_count"] is None
        assert nul_receipt.diff_summary["preview_lines"] == []

        # Non-NUL invalid UTF-8 payload
        bad_utf8_src = tmp_path / "badutf8.bin"
        bad_utf8_src.write_bytes(b"\xff\xfe\xfd\xfa")
        bad_utf8_receipt, _ = stage_draft(
            bad_utf8_src, target_system="lims", staging_dir=tmp_path / "stage_utf8"
        )
        assert bad_utf8_receipt.diff_summary["is_binary"] is True
        assert bad_utf8_receipt.diff_summary["line_count"] is None

        # Non-JSON evidence lock (e.g., .txt) succeeds without JSON parse
        txt_ev = tmp_path / "evidence.txt"
        txt_ev.write_text("checksum manifest ok\n", encoding="utf-8")
        ev_receipt, ev_rpath = stage_draft(
            csv_src,
            target_system="lims",
            evidence_lock_path=txt_ev,
            staging_dir=tmp_path / "stage_txtev",
        )
        assert ev_receipt.evidence_lock_sha256 == compute_file_sha256(txt_ev)[0]
        assert verify_receipt(ev_rpath)["valid"] is True

    def test_stage_draft_validation_and_error_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(FileNotFoundError):
            stage_draft(tmp_path / "nope.json", target_system="benchling")

        with pytest.raises(DraftStagingError, match="regular file"):
            stage_draft(tmp_path, target_system="benchling")

        empty = tmp_path / "empty.json"
        empty.write_bytes(b"")
        with pytest.raises(DraftStagingError, match="empty"):
            stage_draft(empty, target_system="benchling")

        valid_src = tmp_path / "ok.json"
        valid_src.write_text('{"ok": true}', encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid `target_system`"):
            stage_draft(valid_src, target_system="bad system!")

        with pytest.raises(FileNotFoundError, match="Evidence lock"):
            stage_draft(
                valid_src,
                target_system="benchling",
                evidence_lock_path=tmp_path / "missing_ev.json",
                staging_dir=tmp_path / "st",
            )

        empty_ev = tmp_path / "empty_ev.json"
        empty_ev.write_bytes(b"")
        with pytest.raises(DraftIntegrityError, match="empty"):
            stage_draft(
                valid_src,
                target_system="benchling",
                evidence_lock_path=empty_ev,
                staging_dir=tmp_path / "st",
            )

        bad_ev = tmp_path / "bad_ev.json"
        bad_ev.write_text("{broken json", encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="malformed"):
            stage_draft(
                valid_src,
                target_system="benchling",
                evidence_lock_path=bad_ev,
                staging_dir=tmp_path / "st",
            )

        # Simulate source mutation / corrupted copy during streaming staging
        monkeypatch.setattr(
            draft_staging,
            "_hash_open_fd",
            lambda _fd: ("0" * 64, valid_src.stat().st_size),
        )
        bad_stage = tmp_path / "st_bad"
        with pytest.raises(DraftIntegrityError, match="Staged copy hash mismatch"):
            stage_draft(valid_src, target_system="benchling", staging_dir=bad_stage)
        assert not list(bad_stage.rglob("*.json"))

    def test_atomic_write_json_cleans_up_temp_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "out" / "receipt.json"

        def _boom(src: Any, dst: Any, **_kwargs: Any) -> None:
            raise OSError("simulated replace failure")

        monkeypatch.setattr(draft_staging.os, "replace", _boom)
        with pytest.raises(OSError, match="simulated replace failure"):
            draft_staging._atomic_write_json(target, {"a": 1})
        assert list((tmp_path / "out").iterdir()) == []

    def test_sign_off_decisions_and_state_machine_guards(self, tmp_path: Path) -> None:
        # Reject flow
        _, reject_path, _ = self._stage_sample(tmp_path / "rej")
        rejected = record_sign_off(
            reject_path,
            decision="reject",
            reviewer="bob@example.org",
            rationale="hERG liability exceeds threshold.",
        )
        assert rejected.status == STATUS_REJECTED
        assert verify_receipt(reject_path)["valid"] is True

        # Cannot re-sign a REJECTED receipt
        with pytest.raises(DraftStagingError, match="already REJECTED"):
            record_sign_off(
                reject_path,
                decision="approve",
                reviewer="bob@example.org",
                rationale="Changed mind",
            )

        # Cannot promote a REJECTED receipt
        with pytest.raises(DraftNotApprovedError) as exc_info:
            promote_draft(reject_path, destination_dir=tmp_path / "dest")
        assert isinstance(exc_info.value, PermissionError)

        # Invalid decisions (including request-changes which is unsupported by binary gate)
        _, staged_path, _ = self._stage_sample(tmp_path / "staged")
        for bad_decision in ("request-changes", "REQUEST_CHANGES", "pending", ""):
            with pytest.raises(ValueError, match="Invalid sign-off decision"):
                record_sign_off(
                    staged_path,
                    decision=bad_decision,
                    reviewer="alice@example.org",
                    rationale="Need revision",
                )

        # Empty reviewer / empty rationale
        with pytest.raises(ValueError, match="reviewer"):
            record_sign_off(
                staged_path, decision="approve", reviewer="   ", rationale="ok"
            )
        with pytest.raises(ValueError, match="rationale"):
            record_sign_off(
                staged_path,
                decision="approve",
                reviewer="alice@example.org",
                rationale="",
            )

        # Cannot promote STAGED receipt
        with pytest.raises(DraftNotApprovedError):
            promote_draft(staged_path, destination_dir=tmp_path / "dest")

        # Approve -> cannot re-sign APPROVED -> promote -> cannot re-sign or re-promote PROMOTED
        record_sign_off(
            staged_path,
            decision="APPROVED",
            reviewer="alice@example.org",
            rationale="Looks solid.",
        )
        with pytest.raises(DraftStagingError, match="already APPROVED"):
            record_sign_off(
                staged_path,
                decision="reject",
                reviewer="alice@example.org",
                rationale="Too late",
            )

        promote_draft(staged_path, destination_dir=tmp_path / "dest")
        with pytest.raises(DraftStagingError, match="already PROMOTED"):
            record_sign_off(
                staged_path,
                decision="approve",
                reviewer="alice@example.org",
                rationale="Again",
            )
        with pytest.raises(DraftNotApprovedError):
            promote_draft(staged_path, destination_dir=tmp_path / "dest2")

    def test_tampering_staged_artifact_evidence_lock_signature_and_audit_chain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Tampered staged artifact blocks sign-off and fails verify_receipt
        receipt, rpath, _ = self._stage_sample(tmp_path / "t1")
        Path(receipt.staged_artifact_path).write_bytes(b"TAMPERED")
        with pytest.raises(DraftIntegrityError, match="Staged artifact tampered"):
            record_sign_off(
                rpath, decision="approve", reviewer="a@example.org", rationale="ok"
            )
        rep = verify_receipt(rpath)
        assert rep["valid"] is False
        assert rep["checks"]["staged_payload_sha256"] == "FAIL"

        # Missing staged artifact
        Path(receipt.staged_artifact_path).unlink()
        with pytest.raises(DraftIntegrityError, match="Staged artifact missing"):
            record_sign_off(
                rpath, decision="approve", reviewer="a@example.org", rationale="ok"
            )

        # 2. Tampered & missing evidence lock blocks sign-off and promotion
        _, rpath2, ev_path2 = self._stage_sample(
            tmp_path / "t2", with_evidence_lock=True
        )
        assert ev_path2 is not None
        record_sign_off(
            rpath2, decision="approve", reviewer="a@example.org", rationale="ok"
        )
        ev_path2.write_text('{"claims": ["FORGED"]}', encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="Evidence lock hash mismatch"):
            promote_draft(rpath2, destination_dir=tmp_path / "dest2")
        rep2 = verify_receipt(rpath2)
        assert rep2["valid"] is False
        assert rep2["checks"]["evidence_lock_sha256"] == "FAIL"

        # Missing evidence lock file
        ev_path2.unlink()
        with pytest.raises(DraftIntegrityError, match="Bound evidence lock file"):
            promote_draft(rpath2, destination_dir=tmp_path / "dest2")

        # Receipt binds evidence_lock_sha256 without evidence_lock_path
        raw2 = json.loads(rpath2.read_text(encoding="utf-8"))
        raw2["evidence_lock_path"] = None
        rpath2.write_text(json.dumps(raw2), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="without `evidence_lock_path`"):
            promote_draft(rpath2, destination_dir=tmp_path / "dest2")

        # 3. Forged sign-off signature & missing/incomplete sign-off
        _, rpath3, _ = self._stage_sample(tmp_path / "t3")
        record_sign_off(
            rpath3, decision="approve", reviewer="a@example.org", rationale="ok"
        )
        raw3 = json.loads(rpath3.read_text(encoding="utf-8"))

        # Forged signature
        forged_sig = json.loads(json.dumps(raw3))
        forged_sig["sign_off"]["signature_sha256"] = "0" * 64
        rpath3.write_text(json.dumps(forged_sig), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="signature verification failed"):
            promote_draft(rpath3, destination_dir=tmp_path / "dest3")
        assert verify_receipt(rpath3)["checks"]["sign_off_signature"] == "FAIL"

        # Incomplete sign-off block
        incomplete_so = json.loads(json.dumps(raw3))
        incomplete_so["sign_off"]["rationale"] = ""
        rpath3.write_text(json.dumps(incomplete_so), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="Incomplete `sign_off`"):
            promote_draft(rpath3, destination_dir=tmp_path / "dest3")

        # Missing sign_off block on APPROVED receipt
        no_so = json.loads(json.dumps(raw3))
        no_so["sign_off"] = None
        rpath3.write_text(json.dumps(no_so), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="missing required `sign_off`"):
            promote_draft(rpath3, destination_dir=tmp_path / "dest3")

        # Valid REJECTED signature pasted onto status=APPROVED receipt
        rej_sig = compute_sign_off_signature(
            receipt_id=raw3["receipt_id"],
            payload_sha256=raw3["payload_sha256"],
            decision=STATUS_REJECTED,
            reviewer="a@example.org",
            decided_at_utc=raw3["sign_off"]["decided_at_utc"],
            rationale="no",
            target_system=raw3["target_system"],
            target_path_or_uri=raw3["target_path_or_uri"],
            draft_format=raw3["draft_format"],
            evidence_lock_sha256=raw3["evidence_lock_sha256"],
        )
        mismatched_dec = json.loads(json.dumps(raw3))
        mismatched_dec["sign_off"] = {
            "reviewer": "a@example.org",
            "decision": STATUS_REJECTED,
            "decided_at_utc": raw3["sign_off"]["decided_at_utc"],
            "rationale": "no",
            "signature_sha256": rej_sig,
        }
        rpath3.write_text(json.dumps(mismatched_dec), encoding="utf-8")
        with pytest.raises(DraftNotApprovedError, match=r"sign_off\.decision is not"):
            promote_draft(rpath3, destination_dir=tmp_path / "dest3")
        v_mismatched = verify_receipt(rpath3)
        assert v_mismatched["valid"] is False
        assert v_mismatched["checks"]["sign_off_signature"] == "FAIL"
        assert any("contradicts receipt status" in e for e in v_mismatched["errors"])

        # STAGED receipt carrying an unexpected sign_off block must also fail verify_receipt
        staged_with_so = json.loads(json.dumps(mismatched_dec))
        staged_with_so["status"] = STATUS_STAGED
        rpath3.write_text(json.dumps(staged_with_so), encoding="utf-8")
        v_staged_so = verify_receipt(rpath3)
        assert v_staged_so["valid"] is False
        assert v_staged_so["checks"]["sign_off_signature"] == "FAIL"

        # Non-dict element in audit_trail must be rejected instead of silently dropped
        bad_trail = json.loads(json.dumps(raw3))
        bad_trail["audit_trail"] = ["not-a-dict"]
        with pytest.raises(DraftIntegrityError, match="only JSON object entries"):
            DraftStagingReceipt.from_dict(bad_trail)

        # 4. Broken audit chain: sequence gap, prev_entry_sha256 mismatch, entry tampered
        _, rpath4, _ = self._stage_sample(tmp_path / "t4")
        record_sign_off(
            rpath4, decision="approve", reviewer="a@example.org", rationale="ok"
        )
        raw4 = json.loads(rpath4.read_text(encoding="utf-8"))

        # Sequence gap
        seq_gap = json.loads(json.dumps(raw4))
        seq_gap["audit_trail"][1]["seq"] = 99
        rpath4.write_text(json.dumps(seq_gap), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="sequence gap"):
            promote_draft(rpath4, destination_dir=tmp_path / "dest4")
        assert verify_receipt(rpath4)["checks"]["audit_chain"] == "FAIL"

        # Broken prev_entry_sha256
        prev_broken = json.loads(json.dumps(raw4))
        prev_broken["audit_trail"][1]["prev_entry_sha256"] = "f" * 64
        rpath4.write_text(json.dumps(prev_broken), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="chain broken"):
            promote_draft(rpath4, destination_dir=tmp_path / "dest4")

        # Entry content tampered without recomputing entry_sha256
        entry_tampered = json.loads(json.dumps(raw4))
        entry_tampered["audit_trail"][1]["actor"] = "attacker@example.org"
        rpath4.write_text(json.dumps(entry_tampered), encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="entry tampered"):
            promote_draft(rpath4, destination_dir=tmp_path / "dest4")

        # 5. Staged artifact tampered before atomic promotion & post-promotion tampering
        rec5, rpath5, _ = self._stage_sample(tmp_path / "t5")
        record_sign_off(
            rpath5, decision="approve", reviewer="a@example.org", rationale="ok"
        )
        staged5 = Path(rec5.staged_artifact_path)
        orig_bytes5 = staged5.read_bytes()
        staged5.write_bytes(b"corrupted-before-promote")
        bad_dest_dir = tmp_path / "dest5_bad"
        with pytest.raises(DraftIntegrityError, match="Staged artifact tampered"):
            promote_draft(rpath5, destination_dir=bad_dest_dir)
        # Atomic verification must NOT write corrupted bytes or leave temp files at destination.
        assert not (bad_dest_dir / staged5.name).exists()
        assert list(bad_dest_dir.iterdir()) == []

        staged5.write_bytes(orig_bytes5)
        promoted5 = promote_draft(rpath5, destination_dir=tmp_path / "dest5_ok")
        assert promoted5.promoted_artifact_path is not None

        # Tamper promoted file on disk
        Path(promoted5.promoted_artifact_path).write_bytes(b"altered-after-promote")
        rep5_tampered = verify_receipt(rpath5)
        assert rep5_tampered["valid"] is False
        assert rep5_tampered["checks"]["promoted_payload_sha256"] == "FAIL"

        # Delete promoted file on disk
        Path(promoted5.promoted_artifact_path).unlink()
        rep5_missing = verify_receipt(rpath5)
        assert rep5_missing["valid"] is False
        assert rep5_missing["checks"]["promoted_payload_sha256"] == "FAIL"

        # Clear promoted_artifact_path while status == PROMOTED
        raw5 = json.loads(rpath5.read_text(encoding="utf-8"))
        raw5["promoted_artifact_path"] = None
        rpath5.write_text(json.dumps(raw5), encoding="utf-8")
        rep5_empty = verify_receipt(rpath5)
        assert rep5_empty["valid"] is False
        assert rep5_empty["checks"]["promoted_payload_sha256"] == "FAIL"

    def test_from_dict_and_load_receipt_validation(self, tmp_path: Path) -> None:
        receipt, _, _ = self._stage_sample(tmp_path)
        valid_dict = receipt.to_dict()

        # Missing file / corrupt JSON via load_receipt and verify_receipt
        missing = tmp_path / "missing.receipt.json"
        with pytest.raises(FileNotFoundError):
            load_receipt(missing)
        missing_report = verify_receipt(missing)
        assert missing_report["valid"] is False
        assert missing_report["checks"]["schema"] == "FAIL"
        assert missing_report["receipt_id"] is None

        corrupt = tmp_path / "corrupt.receipt.json"
        corrupt.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(DraftIntegrityError, match="Malformed"):
            load_receipt(corrupt)
        assert verify_receipt(corrupt)["valid"] is False

        # Non-mapping root
        with pytest.raises(DraftStagingError, match="JSON object"):
            DraftStagingReceipt.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]

        # Rebuilds readonly_review_fields when absent & accepts sha256_payload alias
        alias_only = json.loads(json.dumps(valid_dict))
        alias_only.pop("payload_sha256")
        alias_only.pop("readonly_review_fields")
        parsed = DraftStagingReceipt.from_dict(alias_only)
        assert parsed.payload_sha256 == receipt.payload_sha256
        assert len(parsed.readonly_review_fields) >= 8

        # Parametrized invalid field mutations
        bad_cases: list[tuple[dict[str, Any], type[Exception]]] = [
            ({**valid_dict, "schema": "wrong.v0"}, DraftStagingError),
            ({**valid_dict, "receipt_id": ""}, DraftStagingError),
            ({**valid_dict, "created_at_utc": ""}, DraftStagingError),
            ({**valid_dict, "status": "UNKNOWN"}, DraftStagingError),
            ({**valid_dict, "target_system": "bad target!"}, DraftStagingError),
            ({**valid_dict, "target_path_or_uri": ""}, DraftStagingError),
            ({**valid_dict, "draft_format": ""}, DraftStagingError),
            ({**valid_dict, "human_signoff_required": False}, DraftIntegrityError),
            ({**valid_dict, "human_signoff_required": "true"}, DraftIntegrityError),
            ({**valid_dict, "payload_sha256": "not-hex"}, DraftIntegrityError),
            ({**valid_dict, "sha256_payload": "f" * 64}, DraftIntegrityError),
            ({**valid_dict, "payload_bytes": True}, DraftStagingError),
            ({**valid_dict, "payload_bytes": 0}, DraftStagingError),
            ({**valid_dict, "evidence_lock_sha256": "bad"}, DraftIntegrityError),
            ({**valid_dict, "staged_artifact_path": ""}, DraftStagingError),
            ({**valid_dict, "diff_summary": "not-a-dict"}, DraftStagingError),
            ({**valid_dict, "audit_trail": []}, DraftIntegrityError),
        ]
        for mutated, exc_type in bad_cases:
            with pytest.raises(exc_type):
                DraftStagingReceipt.from_dict(mutated)

    def test_list_staged_drafts_filtering_and_ordering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Non-existent dir returns []
        assert list_staged_drafts(tmp_path / "does_not_exist") == []

        staging = tmp_path / "staging"
        staging.mkdir(mode=0o700)
        staging.chmod(0o700)
        assert list_staged_drafts(staging) == []

        # Invalid status_filter raises ValueError
        with pytest.raises(ValueError, match="Invalid status_filter"):
            list_staged_drafts(staging, status_filter="BOGUS")

        # Stage three drafts with controlled timestamps and statuses
        src = tmp_path / "payload.json"
        src.write_text('{"x": 1}', encoding="utf-8")
        timestamps = iter(
            [
                "2026-01-01T00:00:00Z",
                "2026-01-02T00:00:00Z",
                "2026-01-03T00:00:00Z",
            ]
        )
        with monkeypatch.context() as mp:
            mp.setattr(draft_staging, "_now_utc_iso", lambda: next(timestamps))
            _, r1_path = stage_draft(
                src, target_system="benchling", staging_dir=staging
            )
            _, r2_path = stage_draft(
                src, target_system="benchling", staging_dir=staging
            )
            _, r3_path = stage_draft(
                src, target_system="benchling", staging_dir=staging
            )

        record_sign_off(
            r2_path, decision="approve", reviewer="a@example.org", rationale="ok"
        )
        record_sign_off(
            r3_path, decision="reject", reviewer="b@example.org", rationale="no"
        )

        # Also place a flat top-level *.receipt.json copy to cover direct glob
        flat_copy = staging / "flat.receipt.json"
        flat_copy.write_text(r1_path.read_text(encoding="utf-8"), encoding="utf-8")

        all_rows = list_staged_drafts(staging)
        assert len(all_rows) == 4
        # Newest first
        timestamps = [r["created_at_utc"] for r in all_rows]
        assert timestamps == sorted(timestamps, reverse=True)
        assert all("receipt_path" in r for r in all_rows)

        approved_rows = list_staged_drafts(staging, status_filter="approved")
        assert len(approved_rows) == 1
        assert approved_rows[0]["status"] == STATUS_APPROVED

        rejected_rows = list_staged_drafts(staging, status_filter=STATUS_REJECTED)
        assert len(rejected_rows) == 1
        assert rejected_rows[0]["status"] == STATUS_REJECTED

    def test_list_staged_drafts_rejects_symlinks_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        external = tmp_path / "external_0700"
        external.mkdir(mode=0o700)
        external.chmod(0o700)
        src = tmp_path / "payload.json"
        src.write_text('{"x": 1}', encoding="utf-8")
        _, ext_receipt = stage_draft(
            src, target_system="benchling", staging_dir=external
        )

        # 1. Symlinked staging_dir pointing to a valid 0700 directory
        link_staging = tmp_path / "staging_link"
        link_staging.symlink_to(external)
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(link_staging)

        # 2. Dangling symlink as staging_dir fails closed (never returns [])
        dangling_staging = tmp_path / "dangling_staging"
        dangling_staging.symlink_to(tmp_path / "does_not_exist")
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(dangling_staging)

        # 3. Symlinked ancestor of staging_dir
        ancestor_parent = tmp_path / "real_parent"
        (ancestor_parent / "staged").mkdir(parents=True, mode=0o700)
        ancestor_parent.chmod(0o700)
        (ancestor_parent / "staged").chmod(0o700)
        link_parent = tmp_path / "link_parent"
        link_parent.symlink_to(ancestor_parent)
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(link_parent / "staged")

        # 4. Top-level symlinked *.receipt.json pointing to external 0700 receipt
        staging_top = tmp_path / "staging_top"
        staging_top.mkdir(mode=0o700)
        staging_top.chmod(0o700)
        (staging_top / "linked.receipt.json").symlink_to(ext_receipt)
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(staging_top)

        # 5. Symlinked subdirectory pointing to external 0700 receipt directory
        staging_sub = tmp_path / "staging_sub"
        staging_sub.mkdir(mode=0o700)
        staging_sub.chmod(0o700)
        (staging_sub / "linked_dir").symlink_to(ext_receipt.parent)
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(staging_sub)

        # 6. Nested symlinked *.receipt.json inside a real subdirectory
        staging_nested = tmp_path / "staging_nested"
        nested_sub = staging_nested / "draft-real"
        nested_sub.mkdir(parents=True, mode=0o700)
        staging_nested.chmod(0o700)
        nested_sub.chmod(0o700)
        (nested_sub / "evil.receipt.json").symlink_to(ext_receipt)
        with pytest.raises(DraftIntegrityError, match="symlink"):
            list_staged_drafts(staging_nested)

        # 7. Real non-symlink staging directory succeeds and preserves unresolved receipt_path
        rows = list_staged_drafts(external)
        assert len(rows) == 1
        assert rows[0]["receipt_path"] == str(ext_receipt)

        # 8. Non-dir_fd fallback works cleanly even when O_DIRECTORY/O_NOFOLLOW are absent
        with monkeypatch.context() as mp:
            mp.setattr(
                draft_staging.figure_waiver, "_POSIX_PINNED_DIR_SUPPORTED", False
            )
            mp.delattr(draft_staging.os, "O_DIRECTORY", raising=False)
            mp.delattr(draft_staging.os, "O_NOFOLLOW", raising=False)
            fallback_rows = list_staged_drafts(external)
            assert len(fallback_rows) == 1
            assert fallback_rows[0]["receipt_path"] == str(ext_receipt)
            with pytest.raises(DraftIntegrityError, match="symlink"):
                list_staged_drafts(staging_sub)


# =============================================================================
# 2. scicore.oase_collab
# =============================================================================


class TestOaseCollabUtilities:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", ""),
            ("   ", ""),
            (None, ""),
            ("@", ""),
            ("@   ", ""),
            ("alice@example.org", "user:alice@example.org"),
            ("@bob", "user:bob"),
            ("@ bob@example.org ", "user:bob@example.org"),
            ("user:carol@example.org", "user:carol@example.org"),
        ],
    )
    def test_normalize_scientist_principal(self, raw: Any, expected: str) -> None:
        assert normalize_scientist_principal(raw) == expected

    def test_extract_mentions(self) -> None:
        assert extract_mentions("") == []
        assert extract_mentions("No mentions here.") == []
        text = "Ping @alice@example.org, @bob.chem, and @alice@example.org plus @lead+1"
        assert extract_mentions(text) == [
            "@alice@example.org",
            "@bob.chem",
            "@lead+1",
        ]

    def test_parse_ndjson_records(self) -> None:
        raw = "\n".join(
            [
                "",
                "   ",
                '{"id": 1, "kind": "ok"}',
                "{malformed json",
                '["not", "a", "dict"]',
                '"just a string"',
                "42",
                '  {"id": 2, "nested": {"k": "v"}}  ',
            ]
        )
        # Fail-closed by default (strict=True) on malformed JSON lines
        with pytest.raises(ValueError, match="Malformed NDJSON record"):
            parse_ndjson_records(raw)
        # Explicit lenient mode (strict=False) skips malformed/non-object lines
        parsed = parse_ndjson_records(raw, strict=False)
        assert parsed == [
            {"id": 1, "kind": "ok"},
            {"id": 2, "nested": {"k": "v"}},
        ]
        assert parse_ndjson_records("") == []

    def test_sanitize_wetlab_filename(self) -> None:
        assert sanitize_wetlab_filename("spr_kinetics.csv") == "spr_kinetics.csv"
        assert (
            sanitize_wetlab_filename("../../etc/spr data (1).csv") == "spr_data_1_.csv"
        )
        assert sanitize_wetlab_filename("C:\\tmp\\assay#2.tsv") == "assay_2.tsv"
        assert len(sanitize_wetlab_filename("a" * 200)) == 120

        for invalid in ("", "   ", "..", "...", "///", "!!!"):
            with pytest.raises(ValueError, match="valid `filename`"):
                sanitize_wetlab_filename(invalid)


class TestOaseCollabRecordsAndAggregation:
    def test_peer_review_record_happy_and_errors(self) -> None:
        rec = build_peer_review_record(
            target_kind="Work_Order",
            target_id="WO-001",
            author="@alice@example.org",
            body="Looks good @bob, minor comment on selectivity.",
            stance="concur",
            notify_agent=False,
            project_id="proj-1",
            program_slug="prog-a",
            timestamp_utc="2026-01-01T10:00:00Z",
        )
        assert rec["schema"] == PEER_REVIEW_SCHEMA
        assert rec["review_id"].startswith("REV-")
        assert rec["target_kind"] == "work_order"
        assert rec["stance"] == "CONCUR"
        assert rec["author"] == "user:alice@example.org"
        assert rec["mentions"] == ["@bob"]
        assert rec["notify_agent"] is False
        assert len(rec["sha256"]) == 64

        # REQUEST_CHANGES automatically forces notify_agent=True
        req_changes = build_peer_review_record(
            target_kind="artifact",
            target_id="ART-9",
            author="bob@example.org",
            body="Re-run with matched DMSO controls.",
            stance="REQUEST_CHANGES",
            notify_agent=False,
        )
        assert req_changes["notify_agent"] is True

        with pytest.raises(ValueError, match="target_kind"):
            build_peer_review_record(
                target_kind="invalid", target_id="X", author="a", body="b"
            )
        with pytest.raises(ValueError, match="target_id"):
            build_peer_review_record(
                target_kind="decision", target_id="", author="a", body="b"
            )
        with pytest.raises(ValueError, match="body"):
            build_peer_review_record(
                target_kind="decision", target_id="D1", author="a", body="  "
            )
        with pytest.raises(ValueError, match="stance"):
            build_peer_review_record(
                target_kind="decision",
                target_id="D1",
                author="a",
                body="ok",
                stance="VETO",
            )
        with pytest.raises(ValueError, match="principal"):
            build_peer_review_record(
                target_kind="decision", target_id="D1", author="", body="ok"
            )

    def test_cosign_gate_records_and_quorum_aggregation(self) -> None:
        # Validation errors
        with pytest.raises(ValueError, match="stage_id"):
            build_cosign_gate_record(
                stage_id="", stage_name="S", actor="a", actor_role="Chem", rationale="r"
            )
        with pytest.raises(ValueError, match="Invalid co-sign action"):
            build_cosign_gate_record(
                stage_id="G1",
                stage_name="Lead Opt",
                actor="a",
                actor_role="Chem",
                action="APPROVE",
                rationale="r",
            )
        with pytest.raises(ValueError, match="principal"):
            build_cosign_gate_record(
                stage_id="G1",
                stage_name="Lead Opt",
                actor="",
                actor_role="Chem",
                rationale="r",
            )
        with pytest.raises(ValueError, match="rationale"):
            build_cosign_gate_record(
                stage_id="G1",
                stage_name="Lead Opt",
                actor="a",
                actor_role="Chem",
                action="SIGN",
                rationale="",
            )
        with pytest.raises(ValueError, match="rationale"):
            build_cosign_gate_record(
                stage_id="G1",
                stage_name="Lead Opt",
                actor="a",
                actor_role="Chem",
                action="DISSENT",
                rationale="",
            )
        with pytest.raises(ValueError, match="requested_colleague"):
            build_cosign_gate_record(
                stage_id="G1",
                stage_name="Lead Opt",
                actor="a",
                actor_role="Chem",
                action="REQUEST_COSIGN",
            )

        # Stage 1: Pending -> Request -> Dedup sign -> Quorum met
        r_req = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Hit-to-Lead",
            actor="alice@example.org",
            actor_role="MedChem",
            action="REQUEST_COSIGN",
            requested_colleague="@bob@example.org",
            required_roles=["MedChem", "Toxicology"],
            quorum_min=1,  # clamped to 2
            timestamp_utc="2026-01-01T08:00:00Z",
        )
        assert r_req["schema"] == COSIGN_GATE_SCHEMA
        assert r_req["cosign_id"].startswith("CSG-")
        assert r_req["quorum_min"] == 2
        assert r_req["requested_colleague"] == "user:bob@example.org"

        r_s1_first = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Hit-to-Lead",
            actor="alice@example.org",
            actor_role="MedChem",
            action="SIGN",
            rationale="Initial SAR review complete.",
            required_roles=["MedChem", "Toxicology"],
            timestamp_utc="2026-01-01T09:00:00Z",
        )
        r_s1_updated = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Hit-to-Lead",
            actor="alice@example.org",
            actor_role="MedChem",
            action="SIGN",
            rationale="Updated SAR rationale with solubility data.",
            timestamp_utc="2026-01-01T09:30:00Z",
        )

        # Before bob signs: quorum NOT met, alice deduplicated to 1 signature
        partial = aggregate_cosign_gates(
            ["not-a-dict", {"stage_id": ""}, r_req, r_s1_first, r_s1_updated]  # type: ignore[list-item]
        )
        g1_partial = partial["G1"]
        assert g1_partial["signed_count"] == 1
        assert g1_partial["signatures"][0]["rationale"].startswith("Updated SAR")
        assert g1_partial["pending_roles"] == ["Toxicology"]
        assert len(g1_partial["pending_requests"]) == 1
        assert g1_partial["quorum_met"] is False

        # Bob signs (case-insensitive role match) -> clears pending request & meets quorum
        r_s2 = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Hit-to-Lead",
            actor="bob@example.org",
            actor_role="toxicology",
            action="SIGN",
            rationale="Safety margins clean.",
            timestamp_utc="2026-01-01T10:00:00Z",
        )
        # Re-requesting colleague who already signed does not re-add to pending_requests
        r_req_after = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Hit-to-Lead",
            actor="alice@example.org",
            actor_role="MedChem",
            action="REQUEST_COSIGN",
            requested_colleague="bob@example.org",
            timestamp_utc="2026-01-01T10:05:00Z",
        )
        met = aggregate_cosign_gates(
            [r_req, r_s1_first, r_s1_updated, r_s2, r_req_after]
        )
        g1_met = met["G1"]
        assert g1_met["signed_count"] == 2
        assert g1_met["pending_roles"] == []
        assert g1_met["pending_requests"] == []
        assert g1_met["dissent_count"] == 0
        assert g1_met["quorum_met"] is True

        # Stage 2: Veto / DISSENT blocks quorum even when >= quorum_min signed
        r_g2_a = build_cosign_gate_record(
            stage_id="G2",
            stage_name="Candidate Selection",
            actor="alice@example.org",
            actor_role="MedChem",
            action="SIGN",
            rationale="Potency met.",
            required_roles=["MedChem"],
            quorum_min=2,
        )
        r_g2_b = build_cosign_gate_record(
            stage_id="G2",
            stage_name="Candidate Selection",
            actor="bob@example.org",
            actor_role="DMPK",
            action="SIGN",
            rationale="PK acceptable.",
            required_roles=["DMPK"],
            quorum_min=2,
        )
        r_g2_veto = build_cosign_gate_record(
            stage_id="G2",
            stage_name="Candidate Selection",
            actor="carol@example.org",
            actor_role="Toxicology",
            action="DISSENT",
            rationale="CYP3A4 time-dependent inhibition observed.",
        )
        vetoed = aggregate_cosign_gates([r_g2_a, r_g2_b, r_g2_veto])["G2"]
        assert vetoed["signed_count"] == 2
        assert vetoed["dissent_count"] == 1
        assert vetoed["quorum_met"] is False

    def test_scientist_handoffs_and_collapse(self) -> None:
        with pytest.raises(ValueError, match="from_scientist"):
            build_scientist_handoff_record(
                from_scientist="", to_scientist="bob", question="q"
            )
        with pytest.raises(ValueError, match="to_scientist"):
            build_scientist_handoff_record(
                from_scientist="alice", to_scientist="", question="q"
            )
        with pytest.raises(ValueError, match="question"):
            build_scientist_handoff_record(
                from_scientist="alice", to_scientist="bob", question=""
            )
        with pytest.raises(ValueError, match="priority"):
            build_scientist_handoff_record(
                from_scientist="alice",
                to_scientist="bob",
                question="q",
                priority="CRITICAL",
            )
        with pytest.raises(ValueError, match="status"):
            build_scientist_handoff_record(
                from_scientist="alice",
                to_scientist="bob",
                question="q",
                status="CLOSED",
            )

        h_open_normal = build_scientist_handoff_record(
            from_scientist="alice@example.org",
            to_scientist="@bob@example.org",
            question="Confirm binding stoichiometry?",
            priority="NORMAL",
            handoff_id="HND-001",
            timestamp_utc="2026-01-01T09:00:00Z",
        )
        h_open_urgent = build_scientist_handoff_record(
            from_scientist="alice@example.org",
            to_scientist="carol@example.org",
            question="Urgent hERG rerun check?",
            priority="URGENT",
            handoff_id="HND-002",
            target_ref="WO-9",
            timestamp_utc="2026-01-01T10:00:00Z",
        )
        h_ack_open = build_scientist_handoff_record(
            from_scientist="bob@example.org",
            to_scientist="alice@example.org",
            question="Review PK fit?",
            handoff_id="HND-003",
            timestamp_utc="2026-01-01T08:00:00Z",
        )
        h_ack_update = build_scientist_handoff_record(
            from_scientist="bob@example.org",
            to_scientist="alice@example.org",
            question="",
            status="ACKNOWLEDGED",
            handoff_id="HND-003",
            timestamp_utc="2026-01-01T08:30:00Z",
        )
        h_res_open = build_scientist_handoff_record(
            from_scientist="carol@example.org",
            to_scientist="bob@example.org",
            question="Need raw SPR trace?",
            handoff_id="HND-004",
            timestamp_utc="2026-01-01T07:00:00Z",
        )
        h_res_close = build_scientist_handoff_record(
            from_scientist="carol@example.org",
            to_scientist="bob@example.org",
            question="",
            status="RESOLVED",
            handoff_id="HND-004",
            resolution_note="Uploaded raw trace.",
            resolved_by="@bob@example.org",
            timestamp_utc="2026-01-01T07:45:00Z",
        )

        assert h_open_normal["schema"] == SCIENTIST_HANDOFF_SCHEMA

        collapsed = collapse_scientist_handoffs(
            [
                "skip-me",  # type: ignore[list-item]
                {"handoff_id": ""},
                h_res_open,
                h_open_normal,
                h_ack_open,
                h_open_urgent,
                h_ack_update,
                h_res_close,
            ]
        )
        # Order: OPEN+URGENT, OPEN+NORMAL, ACKNOWLEDGED, RESOLVED
        assert [h["handoff_id"] for h in collapsed] == [
            "HND-002",
            "HND-001",
            "HND-003",
            "HND-004",
        ]
        resolved = collapsed[-1]
        assert resolved["status"] == "RESOLVED"
        assert resolved["resolution_note"] == "Uploaded raw trace."
        assert resolved["resolved_by"] == "user:bob@example.org"
        assert resolved["updated_at_utc"] == "2026-01-01T07:45:00Z"
        assert resolved["latest_sha256"] == h_res_close["sha256"]

    def test_scientist_note_and_wetlab_submission_records(self) -> None:
        note = build_scientist_note_record(
            author="@alice@example.org",
            body="Let us align with @bob@example.org before scaling.",
            topic="   ",
            promoted_to_agent="head-of-discovery",
            timestamp_utc="2026-01-01T11:00:00Z",
        )
        assert note["schema"] == SCIENTIST_NOTE_SCHEMA
        assert note["note_id"].startswith("NOTE-")
        assert note["topic"] == "Program Discussion"
        assert note["mentions"] == ["@bob@example.org"]
        assert note["promoted_to_agent"] == "head-of-discovery"

        with pytest.raises(ValueError, match="principal"):
            build_scientist_note_record(author="", body="hi")
        with pytest.raises(ValueError, match="body"):
            build_scientist_note_record(author="alice", body="   ")

        rec, dav_path, raw_bytes = build_wetlab_submission_record(
            submitted_by="bob@example.org",
            filename="../uploads/spr_data.csv",
            payload_text="compound,kd_nm\nCMP-1,4.2\n",
            assay_name="SPR Kinetics",
            work_order_id="WO-42",
            resume_agents=True,
            timestamp_utc="2026-01-01T12:00:00Z",
        )
        assert rec["schema"] == WETLAB_SUBMISSION_SCHEMA
        assert rec["submission_id"].startswith("WET-")
        assert dav_path == f"wetlab-uploads/{rec['submission_id']}_spr_data.csv"
        assert rec["artifact_dav_path"] == dav_path
        assert rec["payload_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
        assert rec["payload_bytes"] == len(raw_bytes)
        assert "Uploaded spr_data.csv" in rec["summary"]

        with pytest.raises(ValueError, match="principal"):
            build_wetlab_submission_record(
                submitted_by="", filename="a.csv", payload_text="x"
            )
        with pytest.raises(ValueError, match="non-empty"):
            build_wetlab_submission_record(
                submitted_by="bob", filename="a.csv", payload_text="   "
            )
        with pytest.raises(ValueError, match="200 KB"):
            build_wetlab_submission_record(
                submitted_by="bob", filename="big.csv", payload_text="x" * 200_001
            )

    def test_audit_trail_filtering_and_collaboration_bundle(self) -> None:
        review = build_peer_review_record(
            target_kind="work_order",
            target_id="WO-1",
            author="alice@example.org",
            body="Concur with docking panel.",
            stance="CONCUR",
            timestamp_utc="2026-01-01T10:00:00Z",
        )
        cosign_req = build_cosign_gate_record(
            stage_id="G1",
            stage_name="Gate 1",
            actor="alice@example.org",
            actor_role="MedChem",
            action="REQUEST_COSIGN",
            requested_colleague="bob@example.org",
            timestamp_utc="2026-01-01T11:00:00Z",
        )
        handoff_open = build_scientist_handoff_record(
            from_scientist="bob@example.org",
            to_scientist="alice@example.org",
            question="Check selectivity?",
            handoff_id="HND-10",
            timestamp_utc="2026-01-01T12:00:00Z",
        )
        handoff_done = build_scientist_handoff_record(
            from_scientist="bob@example.org",
            to_scientist="alice@example.org",
            question="",
            status="RESOLVED",
            handoff_id="HND-10",
            resolution_note="Selectivity >100x confirmed.",
            resolved_by="alice@example.org",
            timestamp_utc="2026-01-01T13:00:00Z",
        )
        handoff_still_open = build_scientist_handoff_record(
            from_scientist="carol@example.org",
            to_scientist="bob@example.org",
            question="Confirm synthesis route?",
            handoff_id="HND-11",
            timestamp_utc="2026-01-01T14:00:00Z",
        )
        note = build_scientist_note_record(
            author="carol@example.org",
            body="Route B uses safer solvent.",
            topic="Synthesis",
            promoted_to_agent="medchem-lead",
            timestamp_utc="2026-01-01T15:00:00Z",
        )
        wetlab, _, _ = build_wetlab_submission_record(
            submitted_by="bob@example.org",
            filename="assay.csv",
            payload_text="id,val\n1,5\n",
            summary="Batch 3 assay uploaded.",
            timestamp_utc="2026-01-01T16:00:00Z",
        )
        decisions = [
            {
                "id": "DEC-001",
                "title": "Advance Series A",
                "decided_by": "dave@example.org",
                "date": "2026-01-01T17:00:00Z",
                "summary": "Unanimous go.",
            },
            {
                "id": "DEC-002",
                "title": "Agent triage",
                "decided_by": "science-program-lead",
                "date": "2026-01-01T18:00:00Z",
                "summary": "Ignored because not a scientist principal.",
            },
        ]

        bundle = build_collaboration_bundle(
            peer_reviews=[review, "bad"],  # type: ignore[list-item]
            cosign_gates=[cosign_req],
            handoffs=[handoff_open, handoff_done, handoff_still_open],
            notes=[note],
            wetlab_submissions=[wetlab],
            decision_log=decisions,
        )
        assert bundle["open_handoffs_count"] == 1
        assert len(bundle["peer_reviews"]) == 1
        assert "G1" in bundle["cosign_gates"]
        assert len(bundle["cosign_records"]) == 1
        assert len(bundle["handoffs"]) == 2
        assert bundle["scientists"] == [
            "user:alice@example.org",
            "user:bob@example.org",
            "user:carol@example.org",
            "user:dave@example.org",
        ]
        # 7 scientist audit entries (DEC-002 excluded) sorted newest first
        trail = bundle["audit_trail"]
        assert len(trail) == 7
        assert [e["kind"] for e in trail] == [
            "decision",
            "wetlab_submission",
            "scientist_note",
            "handoff",
            "handoff",
            "cosign_gate",
            "peer_review",
        ]
        assert "(promoted -> @medchem-lead)" in next(
            e["title"] for e in trail if e["kind"] == "scientist_note"
        )
        assert "Requested co-sign from user:bob@example.org" in next(
            e["detail"] for e in trail if e["kind"] == "cosign_gate"
        )

        # Direct filter by scientist (accepts @handle / email / user:...)
        filtered, all_scientists = build_scientist_audit_trail(
            peer_reviews=[review],
            cosign_gates=[cosign_req],
            handoffs=bundle["handoffs"],
            notes=[note, {"author": "", "body": "anon", "timestamp_utc": "2025-01-01"}],
            wetlab_submissions=[wetlab],
            decision_log=decisions,
            scientist_filter="@BOB@EXAMPLE.ORG",
        )
        assert len(filtered) == 1
        assert filtered[0]["kind"] == "wetlab_submission"
        assert "user:alice@example.org" in all_scientists


# =============================================================================
# 3. scicore.portable_archive
# =============================================================================


def _synthetic_secret_samples() -> list[tuple[str, str]]:
    """Builds synthetic secret strings dynamically so no literal triggers secret scanners."""
    return [
        ("google_api_key", "AI" + "za" + "A" * 35),
        ("github_classic_pat", "gh" + "p_" + "a" * 36),
        ("github_fine_grained_pat", "github_" + "pat_" + "a" * 12),
        ("sk_api_key", "sk-" + "live-" + "a" * 24),
        ("private_key_block", "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"),
        ("session_cookie_header", "__Ho" + "st-session_id=placeholder"),
        ("google_oauth_access_token", "ya" + "29." + "a" * 12),
        ("http_bearer_token", "Bear" + "er " + "a" * 24),
        ("aws_access_key_id", "AK" + "IA" + "0" * 16),
        ("slack_token", "xo" + "xb-" + "0" * 12),
        ("private_corp_hostname", "service.example." + "in" + "ternal"),
        ("oauth_credential_json_field", '"access' + 'Token": "' + "a" * 20 + '"'),
    ]


def _make_sample_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    campaign_dir = tmp_path / "demo_campaign"
    (campaign_dir / "reports").mkdir(parents=True)
    (campaign_dir / "reports" / "summary.md").write_text(
        "# Campaign Summary\nAll clean.\n", encoding="utf-8"
    )
    (campaign_dir / "config.toml").write_text('mode = "offline"\n', encoding="utf-8")
    (campaign_dir / "evidence_lock.json").write_text(
        json.dumps({"locked": True}), encoding="utf-8"
    )
    (campaign_dir / "audit").mkdir()
    (campaign_dir / "audit" / "campaign_audit.json").write_text(
        json.dumps({"entries": 1}), encoding="utf-8"
    )
    # Skipped junk files & dirs should not be exported
    (campaign_dir / ".git").mkdir()
    (campaign_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (campaign_dir / ".DS_Store").write_bytes(b"junk")
    (campaign_dir / "temp.pyc").write_bytes(b"\x00\x01")

    audit_dir = tmp_path / "extra_audit"
    audit_dir.mkdir()
    (audit_dir / "economics.json").write_text(
        json.dumps({"usd": 12.5}), encoding="utf-8"
    )

    skills_dir = tmp_path / "skills_repo"
    skill_a = skills_dir / "alpha"
    skill_a.mkdir(parents=True)
    (skill_a / "SKILL.md").write_text("# Alpha Skill\n", encoding="utf-8")
    run_sh = skill_a / "run.sh"
    run_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    run_sh.chmod(0o755)
    # Hidden dir and non-skill dir under skills_dir should be ignored
    (skills_dir / ".hidden").mkdir()
    (skills_dir / ".hidden" / "SKILL.md").write_text("hidden\n", encoding="utf-8")
    (skills_dir / "not_a_skill").mkdir()

    return campaign_dir, audit_dir, skills_dir


class TestPortableArchiveSecretsAndPaths:
    def test_all_secret_rules_detected_and_redacted(self, tmp_path: Path) -> None:
        samples = _synthetic_secret_samples()
        assert {name for name, _ in samples} == {r.rule_name for r in SECRET_RULES}

        for expected_rule, sample_value in samples:
            findings = scan_bytes_for_secrets(
                "notes.txt", f"line1\nval={sample_value}\n".encode()
            )
            matched_rules = {f.rule_name for f in findings}
            assert expected_rule in matched_rules
            finding = next(f for f in findings if f.rule_name == expected_rule)
            assert finding.line_number == 2
            d = finding.to_dict()
            assert d["path"] == "notes.txt"
            assert sample_value not in json.dumps(d)

            err = SecretDetectedError(findings)
            assert sample_value not in str(err)
            assert expected_rule in str(err)

        # Clean text, empty bytes, clean binary PNG/non-UTF-8; NUL/non-UTF-8 secret evasion is caught
        assert scan_bytes_for_secrets("clean.md", b"Safe content only.\n") == []
        assert scan_bytes_for_secrets("empty.txt", b"") == []
        assert (
            scan_bytes_for_secrets("img.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            == []
        )
        assert scan_bytes_for_secrets("blob.bin", b"\xff\xfe\xfd") == []
        nul_evasion = scan_bytes_for_secrets("img.png", b"\x00AI" + b"za" + b"A" * 35)
        assert [f.rule_name for f in nul_evasion] == ["google_api_key"]

        # Text extension with invalid UTF-8 byte still scanned via errors="replace"
        secret_sample = "AK" + "IA" + "1" * 16
        bad_utf8_text = b"\xff\xfe " + secret_sample.encode("ascii")
        assert len(scan_bytes_for_secrets("leak.txt", bad_utf8_text)) == 1
        # Unknown extension with valid UTF-8 is still scanned
        assert len(scan_bytes_for_secrets("leak.custom", secret_sample.encode())) == 1

        # scan_file_for_secrets happy & non-file error
        f = tmp_path / "scan_me.txt"
        f.write_text(f"token={secret_sample}\n", encoding="utf-8")
        file_findings = scan_file_for_secrets(f, display_path="custom/scan_me.txt")
        assert len(file_findings) == 1
        assert file_findings[0].path == "custom/scan_me.txt"

        with pytest.raises(PortableArchiveError, match="regular file"):
            scan_file_for_secrets(tmp_path)

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "bad\x00name.txt",
            "dir\\file.txt",
            "/etc/passwd",
            "C:foo.txt",
            "C:/windows/win.ini",
            "./C:/windows/win.ini",
            "././C:/windows/win.ini",
            "./C:evil.txt",
            "campaign/C:/evil.txt",
            "campaign/file.txt:Zone.Identifier",
            "../escape.txt",
            "a/../../escape.txt",
            ".",
            "./.",
        ],
    )
    def test_validate_archive_member_path_rejects_unsafe(self, bad_path: str) -> None:
        with pytest.raises(ArchiveIntegrityError):
            validate_archive_member_path(bad_path)

    def test_validate_archive_member_path_normalizes_valid(self) -> None:
        assert (
            validate_archive_member_path("campaign/./reports/summary.md")
            == "campaign/reports/summary.md"
        )


class TestPortableArchiveExportVerifyAndCLI:
    def test_export_and_verify_targz_and_dir_roundtrip(self, tmp_path: Path) -> None:
        campaign_dir, audit_dir, skills_dir = _make_sample_workspace(tmp_path)

        # Export .tar.gz
        tar_out = tmp_path / "out" / "bundle.tar.gz"
        exp = export_portable_archive(
            out_path=tar_out,
            campaign_dir=campaign_dir,
            audit_dir=audit_dir,
            skills_dir=skills_dir,
        )
        assert exp["status"] == STATUS_EXPORTED
        assert exp["schema"] == PORTABLE_ARCHIVE_SCHEMA
        assert exp["archive_format"] == "tar.gz"
        assert exp["campaign_id"] == "demo_campaign"
        assert exp["skills_included"] == ["alpha"]
        assert exp["archive_sha256"] is not None
        assert tar_out.is_file()

        report = verify_portable_archive(tar_out)
        assert report["schema"] == VERIFICATION_REPORT_SCHEMA
        assert report["valid"] is True
        assert report["status"] == STATUS_VERIFIED
        assert report["archive_format"] == "tar.gz"
        assert report["campaign_id"] == "demo_campaign"
        assert report["skills_included"] == ["alpha"]
        assert all(v == "PASS" for v in report["checks"].values())

        # Verify categories & skipped junk inside manifest
        with tarfile.open(tar_out, "r:gz") as tar:
            names = set(tar.getnames())
            assert MANIFEST_FILENAME in names
            assert README_FILENAME in names
            assert "campaign/reports/summary.md" in names
            assert "audit/campaign_audit.json" in names
            assert "audit/economics.json" in names
            assert "skills/alpha/SKILL.md" in names
            assert not any(
                ".git" in n or ".DS_Store" in n or ".pyc" in n for n in names
            )
            sh_member = tar.getmember("skills/alpha/run.sh")
            assert sh_member.mode == 0o755
            manifest = json.loads(tar.extractfile(MANIFEST_FILENAME).read().decode())  # type: ignore[union-attr]
            cats = {f["path"]: f["category"] for f in manifest["files"]}
            assert cats["campaign/config.toml"] == "config"
            assert cats["campaign/evidence_lock.json"] == "audit"
            assert cats["skills/alpha/SKILL.md"] == "skills"
            assert cats[README_FILENAME] == "docs"

        # Export dir format + overwrite managed archive + empty dir overwrite
        dir_out = tmp_path / "out_dir"
        dir_out.mkdir()  # empty existing dir allowed
        exp_dir = export_portable_archive(
            out_path=dir_out,
            campaign_dir=campaign_dir,
            skills=["alpha, alpha"],
            skills_dir=skills_dir,
            archive_format="dir",
        )
        assert exp_dir["archive_format"] == "dir"
        assert exp_dir["archive_sha256"] is None
        assert bool(
            os.stat(dir_out / "skills" / "alpha" / "run.sh").st_mode & stat.S_IXUSR
        )

        # Re-exporting over managed archive dir succeeds
        export_portable_archive(
            out_path=dir_out,
            campaign_dir=campaign_dir,
            skills_dir=skills_dir,
            archive_format="dir",
        )
        dir_report = verify_portable_archive(dir_out)
        assert dir_report["valid"] is True
        assert dir_report["archive_format"] == "dir"

    def test_export_error_paths_symlinks_secrets_and_overwrite_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        campaign_dir, _, skills_dir = _make_sample_workspace(tmp_path)

        # Unsupported format
        with pytest.raises(PortableArchiveError, match="Unsupported archive format"):
            export_portable_archive(
                out_path=tmp_path / "x.zip",
                campaign_dir=campaign_dir,
                archive_format="zip",
            )

        # Nothing to export
        with pytest.raises(PortableArchiveError, match="Nothing to export"):
            export_portable_archive(out_path=tmp_path / "empty.tar.gz")

        # Missing campaign_dir / audit_dir
        with pytest.raises(FileNotFoundError, match="Campaign directory"):
            export_portable_archive(
                out_path=tmp_path / "x.tar.gz", campaign_dir=tmp_path / "nope"
            )
        with pytest.raises(FileNotFoundError, match="Audit directory"):
            export_portable_archive(
                out_path=tmp_path / "x.tar.gz", audit_dir=tmp_path / "nope"
            )

        # Duplicate archive entry path collision (campaign/audit/x.json + audit_dir/x.json)
        dup_audit = tmp_path / "dup_audit"
        dup_audit.mkdir()
        (dup_audit / "campaign_audit.json").write_text("{}", encoding="utf-8")
        with pytest.raises(PortableArchiveError, match="Duplicate archive entry"):
            export_portable_archive(
                out_path=tmp_path / "dup.tar.gz",
                campaign_dir=campaign_dir,
                audit_dir=dup_audit,
            )

        # Skill resolution errors & single-skill skills_dir
        with pytest.raises(
            PortableArchiveError, match="Skills directory does not exist"
        ):
            export_portable_archive(
                out_path=tmp_path / "s.tar.gz", skills_dir=tmp_path / "no_skills"
            )
        with pytest.raises(PortableArchiveError, match="Default skills directory"):
            export_portable_archive(
                out_path=tmp_path / "s.tar.gz",
                skills=["alpha"],
                repo_root=tmp_path / "no_repo",
            )
        with pytest.raises(PortableArchiveError, match="Invalid skill name"):
            export_portable_archive(
                out_path=tmp_path / "s.tar.gz",
                skills=["../escape"],
                skills_dir=skills_dir,
            )
        with pytest.raises(PortableArchiveError, match="not found"):
            export_portable_archive(
                out_path=tmp_path / "s.tar.gz",
                skills=["missing_skill"],
                skills_dir=skills_dir,
            )
        empty_skills = tmp_path / "empty_skills"
        empty_skills.mkdir()
        with pytest.raises(
            PortableArchiveError, match=r"No skills containing SKILL\.md"
        ):
            export_portable_archive(
                out_path=tmp_path / "s.tar.gz", skills_dir=empty_skills
            )

        # Single-skill directory passed directly as skills_dir
        single_out = tmp_path / "single_skill.tar.gz"
        single_res = export_portable_archive(
            out_path=single_out, skills_dir=skills_dir / "alpha"
        )
        assert single_res["skills_included"] == ["alpha"]
        assert verify_portable_archive(single_out)["valid"] is True

        # Default repo_root/skills lookup when skills_dir is omitted
        fake_repo = tmp_path / "fake_repo"
        (fake_repo / "skills" / "beta").mkdir(parents=True)
        (fake_repo / "skills" / "beta" / "SKILL.md").write_text(
            "# Beta Skill\n", encoding="utf-8"
        )
        repo_skill_out = tmp_path / "repo_skill.tar.gz"
        repo_skill_res = export_portable_archive(
            out_path=repo_skill_out, skills=["beta"], repo_root=fake_repo
        )
        assert repo_skill_res["skills_included"] == ["beta"]
        assert verify_portable_archive(repo_skill_out)["valid"] is True

        # Internal symlink to file, broken internal symlink, and FIFO are handled safely;
        # escaping symlink is refused
        sym_camp = tmp_path / "sym_camp"
        sym_camp.mkdir()
        real_file = sym_camp / "data.txt"
        real_file.write_text("safe data\n", encoding="utf-8")
        sub_dir = sym_camp / "sub"
        sub_dir.mkdir()
        (sym_camp / "link_to_file.txt").symlink_to(real_file)
        (sym_camp / "link_to_dir").symlink_to(sub_dir)
        (sym_camp / "dangling_inside.txt").symlink_to(sym_camp / "not_created.txt")
        os.mkfifo(sym_camp / "ignored_fifo")
        sym_ok_out = tmp_path / "sym_ok.tar.gz"
        export_portable_archive(out_path=sym_ok_out, campaign_dir=sym_camp)
        assert verify_portable_archive(sym_ok_out)["valid"] is True

        outside = tmp_path / "outside_secret.txt"
        outside.write_text("outside", encoding="utf-8")
        (sym_camp / "escape.txt").symlink_to(outside)
        with pytest.raises(ArchiveIntegrityError, match="Symlink escapes"):
            export_portable_archive(
                out_path=tmp_path / "sym_bad.tar.gz", campaign_dir=sym_camp
            )

        # Secret detected aborts before creating archive
        secret_camp = tmp_path / "secret_camp"
        secret_camp.mkdir()
        fake_pat = "gh" + "p_" + "9" * 36
        (secret_camp / "env.txt").write_text(f"TOKEN={fake_pat}\n", encoding="utf-8")
        secret_out = tmp_path / "must_not_exist.tar.gz"
        with pytest.raises(SecretDetectedError) as exc_info:
            export_portable_archive(out_path=secret_out, campaign_dir=secret_camp)
        assert not secret_out.exists()
        assert fake_pat not in str(exc_info.value)

        # Dir format overwrite protections
        existing_file = tmp_path / "a_file"
        existing_file.write_text("hello", encoding="utf-8")
        with pytest.raises(PortableArchiveError, match="regular file"):
            export_portable_archive(
                out_path=existing_file, campaign_dir=campaign_dir, archive_format="dir"
            )

        non_archive_dir = tmp_path / "non_archive_dir"
        non_archive_dir.mkdir()
        (non_archive_dir / "keep.txt").write_text("precious", encoding="utf-8")
        with pytest.raises(PortableArchiveError, match="non-archive directory"):
            export_portable_archive(
                out_path=non_archive_dir,
                campaign_dir=campaign_dir,
                archive_format="dir",
            )
        assert (non_archive_dir / "keep.txt").is_file()

        corrupt_manifest_dir = tmp_path / "corrupt_manifest_dir"
        corrupt_manifest_dir.mkdir()
        (corrupt_manifest_dir / MANIFEST_FILENAME).write_text("{bad", encoding="utf-8")
        with pytest.raises(PortableArchiveError, match="non-archive directory"):
            export_portable_archive(
                out_path=corrupt_manifest_dir,
                campaign_dir=campaign_dir,
                archive_format="dir",
            )

        # Atomic temp cleanup on os.replace error (both tar.gz and dir)
        real_replace = portable_archive.os.replace

        def _fail_replace(src: Any, dst: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(portable_archive.os, "replace", _fail_replace)
        fail_parent = tmp_path / "fail_atomic"
        fail_parent.mkdir()
        with pytest.raises(OSError, match="disk full"):
            export_portable_archive(
                out_path=fail_parent / "a.tar.gz", campaign_dir=campaign_dir
            )
        assert list(fail_parent.iterdir()) == []

        with pytest.raises(OSError, match="disk full"):
            export_portable_archive(
                out_path=fail_parent / "a_dir",
                campaign_dir=campaign_dir,
                archive_format="dir",
            )
        assert list(fail_parent.iterdir()) == []
        monkeypatch.setattr(portable_archive.os, "replace", real_replace)

    def test_verify_tamper_manifest_path_safety_and_secret_failures(
        self, tmp_path: Path
    ) -> None:
        # 1. Missing archive
        missing_rep = verify_portable_archive(tmp_path / "does_not_exist.tar.gz")
        assert missing_rep["valid"] is False
        assert missing_rep["status"] == STATUS_FAILED
        assert missing_rep["archive_format"] == "unknown"
        assert any("ARCHIVE_NOT_FOUND" in e for e in missing_rep["errors"])

        # 2. Unreadable tar
        bad_tar = tmp_path / "corrupt.tar.gz"
        bad_tar.write_bytes(b"not a valid tar gz archive")
        bad_tar_rep = verify_portable_archive(bad_tar)
        assert bad_tar_rep["valid"] is False
        assert any("ARCHIVE_UNREADABLE" in e for e in bad_tar_rep["errors"])

        # 3. Tar with symlink, hardlink, FIFO, traversal, directory, and duplicate member
        evil_tar = tmp_path / "evil.tar.gz"
        with tarfile.open(evil_tar, "w:gz") as tar:
            dir_ti = tarfile.TarInfo(name="campaign")
            dir_ti.type = tarfile.DIRTYPE
            tar.addfile(dir_ti)

            sym_ti = tarfile.TarInfo(name="campaign/link.txt")
            sym_ti.type = tarfile.SYMTYPE
            sym_ti.linkname = "/etc/passwd"
            tar.addfile(sym_ti)

            lnk_ti = tarfile.TarInfo(name="campaign/hard.txt")
            lnk_ti.type = tarfile.LNKTYPE
            lnk_ti.linkname = "campaign/a.txt"
            tar.addfile(lnk_ti)

            fifo_ti = tarfile.TarInfo(name="campaign/pipe")
            fifo_ti.type = tarfile.FIFOTYPE
            tar.addfile(fifo_ti)

            trav_ti = tarfile.TarInfo(name="../escape.txt")
            trav_ti.size = 1
            tar.addfile(trav_ti, io.BytesIO(b"x"))

            for _ in range(2):
                dup_ti = tarfile.TarInfo(name="campaign/dup.txt")
                dup_ti.size = 2
                tar.addfile(dup_ti, io.BytesIO(b"ok"))

        evil_rep = verify_portable_archive(evil_tar)
        assert evil_rep["valid"] is False
        assert evil_rep["checks"]["path_safety"] == "FAIL"
        err_blob = "\n".join(evil_rep["errors"])
        assert "symlink/hardlink rejected" in err_blob
        assert "special non-file member rejected" in err_blob
        assert "Path traversal" in err_blob
        assert "duplicate member path rejected" in err_blob
        assert "MISSING_MANIFEST" in err_blob

        # 4. Directory archive tampered scenarios
        campaign_dir, _, _ = _make_sample_workspace(tmp_path)
        dir_arc = tmp_path / "dir_arc"
        export_portable_archive(
            out_path=dir_arc, campaign_dir=campaign_dir, archive_format="dir"
        )

        # Tampered file SHA-256 + size mismatch
        summary = dir_arc / "campaign" / "reports" / "summary.md"
        original_summary = summary.read_bytes()
        summary.write_bytes(b"TAMPERED!")
        rep_tamper = verify_portable_archive(dir_arc)
        assert rep_tamper["valid"] is False
        assert rep_tamper["checks"]["file_digests"] == "FAIL"
        assert any("SHA256_MISMATCH" in e for e in rep_tamper["errors"])
        assert any("SIZE_MISMATCH" in e for e in rep_tamper["errors"])
        summary.write_bytes(original_summary)

        # Missing file listed in manifest
        summary.unlink()
        rep_missing_file = verify_portable_archive(dir_arc)
        assert rep_missing_file["valid"] is False
        assert any("MISSING_FILE" in e for e in rep_missing_file["errors"])
        summary.write_bytes(original_summary)

        # Unlisted / unexpected extra file
        extra = dir_arc / "campaign" / "sneaky.txt"
        extra.write_text("unlisted", encoding="utf-8")
        rep_unlisted = verify_portable_archive(dir_arc)
        assert rep_unlisted["valid"] is False
        assert rep_unlisted["checks"]["unlisted_files"] == "FAIL"
        assert any(
            "UNLISTED_FILE: campaign/sneaky.txt" in e for e in rep_unlisted["errors"]
        )
        extra.unlink()

        # Symlink and FIFO inside dir archive
        sym_in_dir = dir_arc / "bad_sym.txt"
        sym_in_dir.symlink_to(summary)
        fifo_in_dir = dir_arc / "bad_pipe"
        os.mkfifo(fifo_in_dir)
        rep_dir_safety = verify_portable_archive(dir_arc)
        assert rep_dir_safety["valid"] is False
        assert rep_dir_safety["checks"]["path_safety"] == "FAIL"
        assert any("symlink rejected" in e for e in rep_dir_safety["errors"])
        assert any("non-regular file rejected" in e for e in rep_dir_safety["errors"])
        sym_in_dir.unlink()
        fifo_in_dir.unlink()

        # Secret injected into verified archive (with recomputed manifest so only secret_scan fails)
        manifest_path = dir_arc / MANIFEST_FILENAME
        orig_manifest_text = manifest_path.read_text(encoding="utf-8")
        fake_key = "AI" + "za" + "Z" * 35
        summary.write_text(f"leaked={fake_key}\n", encoding="utf-8")
        mdata = json.loads(orig_manifest_text)
        for entry in mdata["files"]:
            if entry["path"] == "campaign/reports/summary.md":
                raw = summary.read_bytes()
                entry["sha256"] = hashlib.sha256(raw).hexdigest()
                entry["bytes"] = len(raw)
        mdata["total_bytes"] = sum(e["bytes"] for e in mdata["files"])
        mdata["manifest_sha256"] = portable_archive._compute_manifest_sha256(mdata)
        manifest_path.write_text(json.dumps(mdata), encoding="utf-8")

        rep_secret = verify_portable_archive(dir_arc)
        assert rep_secret["valid"] is False
        assert rep_secret["checks"]["file_digests"] == "PASS"
        assert rep_secret["checks"]["manifest_integrity"] == "PASS"
        assert rep_secret["checks"]["secret_scan"] == "FAIL"
        assert len(rep_secret["secret_findings"]) == 1
        assert fake_key not in json.dumps(rep_secret)

        # Restore clean summary & test manifest integrity / schema / count mismatches
        summary.write_bytes(original_summary)
        manifest_path.write_text(orig_manifest_text, encoding="utf-8")
        assert verify_portable_archive(dir_arc)["valid"] is True

        # Tampered manifest_sha256
        m_bad_sha = json.loads(orig_manifest_text)
        m_bad_sha["manifest_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(m_bad_sha), encoding="utf-8")
        rep_msha = verify_portable_archive(dir_arc)
        assert rep_msha["checks"]["manifest_integrity"] == "FAIL"
        assert any("MANIFEST_SHA256_MISMATCH" in e for e in rep_msha["errors"])

        # Wrong file_count & total_bytes with recomputed manifest_sha256
        m_bad_counts = json.loads(orig_manifest_text)
        m_bad_counts["file_count"] = 999
        m_bad_counts["total_bytes"] = 999999
        m_bad_counts["manifest_sha256"] = portable_archive._compute_manifest_sha256(
            m_bad_counts
        )
        manifest_path.write_text(json.dumps(m_bad_counts), encoding="utf-8")
        rep_counts = verify_portable_archive(dir_arc)
        assert any("FILE_COUNT_MISMATCH" in e for e in rep_counts["errors"])
        assert any("TOTAL_BYTES_MISMATCH" in e for e in rep_counts["errors"])

        # Schema & entry validation errors
        m_bad_schema = {
            "schema": "wrong.v0",
            "capability_state": "REMOTE",
            "files": [
                "not-an-object",
                {"path": "", "sha256": "short", "bytes": -1},
            ],
        }
        manifest_path.write_text(json.dumps(m_bad_schema), encoding="utf-8")
        rep_schema = verify_portable_archive(dir_arc)
        schema_errs = "\n".join(rep_schema["errors"])
        assert "INVALID_MANIFEST_SCHEMA" in schema_errs
        assert "INVALID_CAPABILITY_STATE" in schema_errs
        assert "must be an object" in schema_errs
        assert "missing path" in schema_errs
        assert "invalid sha256" in schema_errs
        assert "invalid bytes" in schema_errs

        # Empty files list
        manifest_path.write_text(
            json.dumps(
                {
                    "schema": PORTABLE_ARCHIVE_SCHEMA,
                    "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
                    "files": [],
                }
            ),
            encoding="utf-8",
        )
        assert any(
            "INVALID_MANIFEST_FILES" in e
            for e in verify_portable_archive(dir_arc)["errors"]
        )

        # Non-object JSON manifest & malformed JSON manifest
        manifest_path.write_text("[1, 2, 3]", encoding="utf-8")
        assert any(
            "root must be a JSON object" in e
            for e in verify_portable_archive(dir_arc)["errors"]
        )

        manifest_path.write_text("{corrupt json", encoding="utf-8")
        assert any(
            "INVALID_MANIFEST_JSON" in e
            for e in verify_portable_archive(dir_arc)["errors"]
        )

    @pytest.mark.parametrize(
        "evil_member",
        [
            "./C:/Windows/win.ini",
            "./C:evil.txt",
            "campaign/file.txt:Zone.Identifier",
        ],
    )
    def test_verify_tar_rejects_drive_and_colon_members(
        self, tmp_path: Path, evil_member: str
    ) -> None:
        evil_tar = tmp_path / "evil_member.tar.gz"
        with tarfile.open(evil_tar, mode="w:gz") as tf:
            payload = b"evil"
            info = tarfile.TarInfo(name=evil_member)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        rep = verify_portable_archive(evil_tar)
        assert rep["valid"] is False
        assert rep["checks"]["path_safety"] == "FAIL"
        assert any("PATH_SAFETY" in e for e in rep["errors"])

    def test_cli_main_verify_ok_failed_and_missing_arg(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        campaign_dir, _, _ = _make_sample_workspace(tmp_path)
        archive = tmp_path / "cli_ok.tar.gz"
        export_portable_archive(out_path=archive, campaign_dir=campaign_dir)

        rc_ok = portable_archive.main(["--verify", str(archive)])
        assert rc_ok == EXIT_OK
        out_ok = json.loads(capsys.readouterr().out)
        assert out_ok["valid"] is True

        rc_fail = portable_archive.main(
            ["--verify", str(tmp_path / "nonexistent.tar.gz")]
        )
        assert rc_fail == EXIT_FAILED
        out_fail = json.loads(capsys.readouterr().out)
        assert out_fail["valid"] is False

        with pytest.raises(SystemExit) as sys_exc:
            portable_archive.main([])
        assert sys_exc.value.code == 2

    def test_patchset8_hardening_regressions(self, tmp_path: Path) -> None:
        # 1. Lowercase "open" handoff with empty question is rejected
        with pytest.raises(ValueError, match="`question` is required"):
            build_scientist_handoff_record(
                from_scientist="alice@example.org",
                to_scientist="bob@example.org",
                question="",
                status="open",
            )
        with pytest.raises(ValueError, match="`question` is required"):
            build_scientist_handoff_record(
                from_scientist="alice@example.org",
                to_scientist="bob@example.org",
                question="   ",
                status=" OPEN ",
            )

        # 2. export_portable_archive refuses symlink out_path (dir & tar.gz)
        campaign_dir, _, _ = _make_sample_workspace(tmp_path)
        real_target_dir = tmp_path / "real_target_dir"
        real_target_dir.mkdir()
        dir_symlink = tmp_path / "dir_link"
        dir_symlink.symlink_to(real_target_dir)
        with pytest.raises(PortableArchiveError, match="Refusing to overwrite symlink"):
            export_portable_archive(
                out_path=dir_symlink,
                campaign_dir=campaign_dir,
                archive_format="dir",
            )

        real_target_file = tmp_path / "real_target.tar.gz"
        real_target_file.write_bytes(b"keep")
        tar_symlink = tmp_path / "tar_link.tar.gz"
        tar_symlink.symlink_to(real_target_file)
        with pytest.raises(PortableArchiveError, match="Refusing to overwrite symlink"):
            export_portable_archive(
                out_path=tar_symlink,
                campaign_dir=campaign_dir,
                archive_format="tar.gz",
            )
        assert real_target_file.read_bytes() == b"keep"

        # 3. _read_dir_archive_safely rejects symlinked directories inside dir archive
        dir_arc = tmp_path / "dir_with_symlink_dir"
        export_portable_archive(
            out_path=dir_arc,
            campaign_dir=campaign_dir,
            archive_format="dir",
        )
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "secret.txt").write_text("outside", encoding="utf-8")
        (dir_arc / "linked_subdir").symlink_to(outside_dir)
        v_dir_link = verify_portable_archive(dir_arc)
        assert v_dir_link["valid"] is False
        assert v_dir_link["checks"]["path_safety"] == "FAIL"
        assert any("symlink directory rejected" in e for e in v_dir_link["errors"])
        (dir_arc / "linked_subdir").unlink()

        # 4. verify_portable_archive rejects bool byte counts in manifest schema
        manifest_path = dir_arc / MANIFEST_FILENAME
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_data["files"][0]["bytes"] = True
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
        v_bool = verify_portable_archive(dir_arc)
        assert v_bool["valid"] is False
        assert v_bool["checks"]["manifest_schema"] == "FAIL"
        assert any("invalid bytes" in e for e in v_bool["errors"])
