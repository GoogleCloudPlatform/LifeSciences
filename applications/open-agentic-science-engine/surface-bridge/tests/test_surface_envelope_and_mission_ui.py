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

"""Comprehensive offline pytest suite for surface_envelope, mission_snapshot, mission_a2ui, and a2ui."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

import pytest

from scicore import (
    a2ui,
    mission_a2ui,
    mission_snapshot,
    platform_config,
    surface_envelope,
)
from scicore.a2ui import (
    NOT_ASSESSED,
    A2UIAction,
    A2UIBadge,
    A2UICardFactory,
    A2UICardSpec,
    A2UIMetric,
    A2UIRenderer,
    _json_for_script,
    _json_string_values,
    assert_relays_surfaced,
)
from scicore.decision_record import UnsurfacedDegradationRelay
from scicore.mission_a2ui import (
    build_a2ui_v09_mission_control,
    render_mission_control_mcp_app_html,
)
from scicore.mission_snapshot import (
    _is_generic_wo_title,
    _normalize_project_members_and_rbac,
    _normalize_scion_decisions,
    _normalize_wo_doc_status,
    _parse_liability_tracker_md,
    _synthesize_work_orders_from_campaign,
    build_mission_control_snapshot,
)
from scicore.surface_envelope import (
    OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA,
    OASE_SURFACE_ENVELOPE_SCHEMA,
    _base_wo,
    _clean_agent_name,
    _dedupe_preserve_order,
    _detect_status_from_text,
    _events_to_corpus,
    _extract_headline_and_bullets,
    _extract_metrics_from_verbatim,
    _infer_message_severity,
    _map_runtime_agent_state,
    _map_severity_to_state,
    _normalize_dav_rel_path,
    _normalize_supplied_metrics,
    _now_utc_iso,
    _parse_events_ndjson_lines,
    _verify_tri_card_summary,
    build_oase_surface_envelope,
    compute_verbatim_sha256,
    sanitize_human_view,
)

# =============================================================================
# 1. scicore.surface_envelope
# =============================================================================


class TestSurfaceEnvelopeHelpers:
    def test_clean_agent_name_and_dav_path_and_dedupe_and_base_wo(self):
        assert _clean_agent_name("agent:controller") == "controller"
        assert _clean_agent_name("@science-program-lead") == "science-program-lead"
        assert _clean_agent_name("agent: @medicinal-chemist") == "medicinal-chemist"
        assert _clean_agent_name("   ") == "unknown-agent"
        assert _clean_agent_name(None) == "unknown-agent"

        assert (
            _normalize_dav_rel_path("/workspace/onc/reports/r1.md.")
            == "onc/reports/r1.md"
        )
        assert (
            _normalize_dav_rel_path("/workspace/prog/file.json);") == "prog/file.json"
        )
        assert _normalize_dav_rel_path("///nested/a/b.csv'") == "nested/a/b.csv"
        assert _normalize_dav_rel_path("") == ""
        assert _normalize_dav_rel_path(None) == ""  # type: ignore[arg-type]

        assert _dedupe_preserve_order([" a ", "", "b", "a", "   ", "c", "b"]) == [
            "a",
            "b",
            "c",
        ]

        assert _base_wo("WO-004-r2") == "WO-004"
        assert _base_wo("WO-004") == "WO-004"
        assert _base_wo("CUSTOM-9") == "CUSTOM-9"
        assert _base_wo("") is None
        assert _base_wo(None) is None

        ts = _now_utc_iso()
        assert ts.endswith("Z")
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None

    def test_compute_verbatim_sha256_valid_and_type_error(self):
        sample = "IC50 = 12.5 nM — potency ≥ 95% on Stage 1"
        expected = hashlib.sha256(sample.encode("utf-8")).hexdigest()
        assert compute_verbatim_sha256(sample) == expected
        assert len(expected) == 64

        with pytest.raises(TypeError, match="must be str"):
            compute_verbatim_sha256(b"raw-bytes")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="must be str"):
            compute_verbatim_sha256(123)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("WO-001 PASS then GATE_REQUIRED for sponsor sign-off", "GATE_REQUIRED"),
            ("FAIL followed by CRITICAL_ALERT on assay", "ALERT"),
            ("ALERT triggered while WAITING", "ALERT"),
            ("Task FAIL despite COMPLETED subtask", "FAIL"),
            ("BLOCKED on external input after PASS", "WAITING"),
            ("Currently WAITING for upstream output", "WAITING"),
            ("Result SCIENTIFICALLY_ACCEPTED for WO-002", "PASS"),
            ("Stage 1 COMPLETED cleanly", "PASS"),
            ("All checks PASS", "PASS"),
            ("Routine progress update without tokens", "PROGRESS"),
            ("", "PROGRESS"),
        ],
    )
    def test_detect_status_from_text_precedence(self, text: str, expected: str):
        assert _detect_status_from_text(text) == expected

    @pytest.mark.parametrize(
        ("severity", "detected", "expected"),
        [
            ("GATE_REQUIRED", "PROGRESS", "Needs You"),
            ("NEEDS_YOU", "PASS", "Needs You"),
            ("APPROVAL_REQUIRED", "PROGRESS", "Needs You"),
            ("ALERT", "PASS", "Alert"),
            ("CRITICAL_ALERT", "PROGRESS", "Alert"),
            ("ERROR", "PROGRESS", "Alert"),
            ("CRITICAL", "PROGRESS", "Alert"),
            ("FAIL", "PROGRESS", "Alert"),
            ("FAILED", "PROGRESS", "Alert"),
            ("WAITING", "PROGRESS", "Waiting"),
            ("BLOCKED", "PROGRESS", "Waiting"),
            ("IDLE", "PROGRESS", "Waiting"),
            ("PAUSED", "PROGRESS", "Waiting"),
            ("SLEEPING", "PROGRESS", "Waiting"),
            ("DONE", "PROGRESS", "Done"),
            ("PASS", "PROGRESS", "Done"),
            ("PASSED", "PROGRESS", "Done"),
            ("COMPLETED", "PROGRESS", "Done"),
            ("ACCEPTED", "PROGRESS", "Done"),
            ("SCIENTIFICALLY_ACCEPTED", "PROGRESS", "Done"),
            ("PROGRESS", "GATE_REQUIRED", "Needs You"),
            ("PROGRESS", "ALERT", "Alert"),
            ("PROGRESS", "FAIL", "Alert"),
            ("PROGRESS", "WAITING", "Waiting"),
            ("PROGRESS", "PASS", "Done"),
            ("PROGRESS", "PROGRESS", "Working"),
        ],
    )
    def test_map_severity_to_state(self, severity: str, detected: str, expected: str):
        assert _map_severity_to_state(severity, detected) == expected

    def test_extract_and_normalize_metrics(self):
        text = (
            "project=123 id=99 version=2 timestamp=1000 "
            "IC50=12.5 nM dG=-8.4 kcal/mol purity=98.2% "
            "IC50=12.5 nM kd=3.1e-2 uM gate=PASS evidence=PARTIALLY_SUPPORTED"
        )
        extracted = _extract_metrics_from_verbatim(text)
        by_key = {m["key"]: m for m in extracted}
        assert "project" not in by_key
        assert "id" not in by_key
        assert "version" not in by_key
        assert "timestamp" not in by_key
        assert by_key["IC50"]["value"] == "12.5 nM"
        assert by_key["dG"]["value"] == "-8.4 kcal/mol"
        assert by_key["purity"]["value"] == "98.2%"
        assert by_key["kd"]["value"] == "3.1e-2 uM"
        assert by_key["gate"]["value"] == "PASS"
        assert by_key["evidence"]["value"] == "PARTIALLY_SUPPORTED"
        # Duplicate IC50=12.5 nM must be deduplicated
        assert sum(1 for m in extracted if m["key"] == "IC50") == 1

        assert _normalize_supplied_metrics(None) == []
        assert _normalize_supplied_metrics(42) == []
        assert _normalize_supplied_metrics({"IC50": "10 nM", "Elo": 1450}) == [
            {"key": "IC50", "value": "10 nM"},
            {"key": "Elo", "value": "1450"},
        ]
        norm_list = _normalize_supplied_metrics(
            [
                {
                    "label": "Potency",
                    "value": 0,
                    "unit": "nM",
                    "raw_match": "Potency=0",
                },
                {"name": "Selectivity", "value": None},
                {"value": "PASS"},
                "ignore-non-dict",
            ]
        )
        assert norm_list == [
            {"key": "Potency", "value": "0", "unit": "nM", "raw_match": "Potency=0"},
            {"key": "Selectivity", "value": ""},
            {"key": "metric", "value": "PASS"},
        ]

    def test_extract_headline_and_bullets_filtering_and_truncation(self):
        boilerplate_only = (
            "----- BEGIN VERBATIM -----\n"
            "[OASE_INBOUND_MESSAGE id=1]\n"
            "MANDATORY VERBATIM RELAY\n"
            "----- END VERBATIM -----\n"
        )
        assert _extract_headline_and_bullets(boilerplate_only, agent="lead") == (
            "Update from lead",
            [],
        )

        single_line = "# " + ("A" * 180)
        hl_single, bullets_single = _extract_headline_and_bullets(
            single_line, agent="lead"
        )
        assert len(hl_single) == 160
        assert hl_single.endswith("...")
        assert len(bullets_single) == 1

        multi = "\n".join(
            [
                "----- BEGIN VERBATIM -----",
                "",
                "## Stage 1 Gate Report",
                "   ",
                "- First bullet item",
                "* Second bullet item",
                "• Third bullet item",
                "1. Fourth bullet item",
                "2) " + ("B" * 250),
                "- Sixth bullet should be capped",
                "- First bullet item",
                "----- END VERBATIM -----",
            ]
        )
        hl, bullets = _extract_headline_and_bullets(multi, agent="lead")
        assert hl == "Stage 1 Gate Report"
        assert len(bullets) == 5
        assert bullets[0] == "First bullet item"
        assert bullets[1] == "Second bullet item"
        assert bullets[2] == "Third bullet item"
        assert bullets[3] == "Fourth bullet item"
        assert len(bullets[4]) == 220
        assert bullets[4].endswith("...")

    def test_infer_message_severity_and_events_to_corpus(self):
        assert _infer_message_severity("GATE_REQUIRED for WO-001") == "GATE_REQUIRED"
        assert _infer_message_severity("routine", "sponsor_gate") == "GATE_REQUIRED"
        assert _infer_message_severity("CRITICAL_ALERT on worker") == "ALERT"
        assert _infer_message_severity("routine", "blocker") == "ALERT"
        assert _infer_message_severity("WAITING on assay") == "WAITING"
        assert _infer_message_severity("routine", "blocked") == "WAITING"
        assert _infer_message_severity("WO-002 PASS") == "DONE"
        assert _infer_message_severity("routine", "task_completed") == "DONE"
        assert _infer_message_severity("working on docking", "info") == "PROGRESS"

        assert _events_to_corpus(None) == ""
        assert _events_to_corpus([]) == ""
        corpus = _events_to_corpus(["plain-event", {"b": 2, "a": 1}, 99])
        assert "plain-event" in corpus
        assert '{"a": 1, "b": 2}' in corpus
        assert "99" in corpus

    def test_parse_events_ndjson_lines(self):
        lines = [
            "",
            "   ",
            "{not valid json",
            "42",
            json.dumps(
                {
                    "event": "wo_completed",
                    "timestamp": "2026-04-01T10:00:00Z",
                    "agent": "@chemist",
                    "work_order_id": "WO-003-r1",
                    "stage": "Stage 1",
                    "status": "SCIENTIFICALLY_ACCEPTED",
                    "artifact_path": "/workspace/onc/runs/WO-003-r1.json",
                }
            ),
            json.dumps(
                {
                    "type": "dispatch",
                    "ts": "2026-04-01T10:05:00Z",
                    "actor": "agent:controller",
                    "note": "Running WO-004 in stage2_leadopt",
                    "run_record_path": "/workspace/onc/runs/WO-004.json",
                }
            ),
        ]
        parsed = _parse_events_ndjson_lines(lines)
        assert len(parsed) == 4
        assert parsed[0]["event"] == "unparsed_line"
        assert "parse_error" in parsed[0]
        assert parsed[1]["event"] == "json_scalar"
        assert parsed[2]["event"] == "wo_completed"
        assert parsed[2]["agent"] == "chemist"
        assert parsed[2]["work_order_id"] == "WO-003-r1"
        assert parsed[2]["artifact_path"] == "onc/runs/WO-003-r1.json"
        assert parsed[3]["event"] == "dispatch"
        assert parsed[3]["agent"] == "controller"
        assert parsed[3]["work_order_id"] == "WO-004"
        assert parsed[3]["stage"] == "stage2_leadopt"
        assert parsed[3]["artifact_path"] == "onc/runs/WO-004.json"

    @pytest.mark.parametrize(
        ("agent_obj", "latest_env", "expected"),
        [
            ({"status": "running"}, {"state": "Needs You"}, "Needs You"),
            ({"status": "running"}, {"state": "Alert"}, "Alert"),
            ({"status": "awaiting_user"}, None, "Needs You"),
            ({"status": "running", "activity": "crash loop"}, None, "Alert"),
            ({"phase": "idle"}, None, "Waiting"),
            ({"state": "exited"}, None, "Done"),
            ({"status": "running", "activity": "waiting on gate"}, None, "Waiting"),
            ({"status": "running", "activity": "task_completed ok"}, None, "Done"),
            ({"status": "running", "activity": "docking ligands"}, None, "Working"),
            ({"status": "", "activity": "paused by user"}, None, "Waiting"),
            ({"status": "", "activity": "completed stage"}, None, "Done"),
            ({"status": "", "activity": "working on synthesis"}, None, "Working"),
            ({"status": "mystery", "activity": ""}, {"state": "Done"}, "Done"),
            ({"status": "mystery", "activity": ""}, None, "Waiting"),
        ],
    )
    def test_map_runtime_agent_state(
        self,
        agent_obj: dict[str, Any],
        latest_env: dict[str, Any] | None,
        expected: str,
    ):
        assert _map_runtime_agent_state(agent_obj, latest_env) == expected


class TestSurfaceEnvelopeAndSanitizer:
    def test_build_oase_surface_envelope_gate_and_non_gate_and_errors(self):
        with pytest.raises(TypeError, match="must be str"):
            build_oase_surface_envelope(agent="lead", verbatim_raw=None)  # type: ignore[arg-type]

        raw = (
            "## Stage 1 Sponsor Gate — WO-002-r1\n"
            "- Decision DEC-004.1 ready for review (GATE_REQUIRED)\n"
            "- Potency IC50=14.2 nM and selectivity=42.0\n"
            "- Report at /workspace/kinase-prog/reports/wo-002.md and kinase-prog/summary.csv\n"
        )
        env = build_oase_surface_envelope(
            agent="agent:@science-program-lead",
            verbatim_raw=raw,
            severity="GATE_REQUIRED",
            project_id="proj-1",
            program_slug="kinase-prog",
            timestamp_utc="2026-04-01T12:00:00Z",
            artifact_paths=["kinase-prog/summary.csv", "kinase-prog/unmentioned.txt"],
        )
        assert env["schema"] == OASE_SURFACE_ENVELOPE_SCHEMA
        assert env["agent"] == "science-program-lead"
        assert env["verbatim_raw"] == raw
        assert env["sha256_verbatim"] == compute_verbatim_sha256(raw)
        assert env["auto_expand_verbatim"] is True
        assert env["state"] == "Needs You"
        assert env["detected_status"] == "GATE_REQUIRED"
        assert env["work_order_id"] == "WO-002-r1"
        assert env["verification"]["status"] == "VERIFIED"

        hv = env["human_view"]
        assert hv["work_order_ids"] == ["WO-002-r1"]
        assert hv["decision_ids"] == ["DEC-004.1"]
        dec_chips = [c for c in hv["provenance_chips"] if c["kind"] == "decision"]
        assert (
            dec_chips[0]["artifact_path"] == "kinase-prog/program-state/decision-log.md"
        )
        art_labels = {
            c["label"] for c in hv["provenance_chips"] if c["kind"] == "artifact"
        }
        assert "wo-002.md" in art_labels
        assert "summary.csv" in art_labels
        # Unmentioned supplied path is in artifact_paths, not fabricated into chips
        assert "unmentioned.txt" not in art_labels
        assert "kinase-prog/unmentioned.txt" in env["artifact_paths"]

        gate_keys = [gf["key"] for gf in hv["gate_fields"]]
        assert gate_keys[:3] == ["agent", "work_order_id", "sha256_verbatim"]
        assert "IC50" in gate_keys
        assert all(gf["readonly"] is True for gf in hv["gate_fields"])
        assert [a["action_id"] for a in hv["actions"]] == [
            "gate_approve",
            "gate_revise",
            "gate_defer",
        ]

        # Explicit work_order_id absent from verbatim_raw is prepended & flagged unverified
        env_ungrounded_wo = build_oase_surface_envelope(
            agent="controller",
            verbatim_raw="Routine progress on docking with score=88.5",
            severity="PROGRESS",
            work_order_id="WO-999",
            human_headline="Custom Headline",
            summary_bullets=["Custom bullet", "  "],
            metrics=[{"key": "score", "value": "88.5"}],
            actions=[{"action_id": "custom_act", "label": "Inspect"}],
        )
        assert env_ungrounded_wo["auto_expand_verbatim"] is False
        assert env_ungrounded_wo["human_view"]["headline"] == "Custom Headline"
        assert env_ungrounded_wo["human_view"]["summary_bullets"] == ["Custom bullet"]
        assert env_ungrounded_wo["human_view"]["gate_fields"] == []
        assert env_ungrounded_wo["human_view"]["actions"] == [
            {"action_id": "custom_act", "label": "Inspect"}
        ]
        assert env_ungrounded_wo["verification"]["status"] == "UNVERIFIED_CLAIMS"
        assert any(
            u["kind"] == "work_order_id" and u["value"] == "WO-999"
            for u in env_ungrounded_wo["verification"]["unverified_items"]
        )

    def test_sanitize_human_view_grounding_and_unverified_flags(self):
        with pytest.raises(TypeError, match="must be dict"):
            sanitize_human_view("not-a-dict")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="must be a string"):
            sanitize_human_view({"verbatim_raw": 123})

        verbatim = (
            "Observed IC50=15 nM for WO-001 referencing DEC-001 and /workspace/p/a.md"
        )
        good_sha = compute_verbatim_sha256(verbatim)
        events = [
            {
                "event": "assay",
                "work_order_id": "WO-002",
                "LogP": "2.4",
                "ref": "DEC-002",
            }
        ]

        # Grounded across verbatim + events passes cleanly
        grounded_env: dict[str, Any] = {
            "agent": "@chemist",
            "verbatim_raw": verbatim,
            "sha256_verbatim": good_sha,
            "work_order_id": "WO-001",
            "human_view": {
                "metrics": [
                    {"key": "IC50", "value": "15 nM"},
                    {"key": "LogP", "value": "2.4"},
                    {"key": "", "value": "15 nM"},
                ],
                "work_order_ids": ["WO-001", "WO-002"],
                "decision_ids": ["DEC-001", "DEC-002", ""],
                "provenance_chips": [
                    {"label": "wo1", "ref": "WO-001"},
                    {"label": "DEC-001", "ref": "missing-ref"},
                    {
                        "label": "missing-lbl",
                        "ref": "missing-ref",
                        "artifact_path": "p/a.md",
                    },
                    "skip-non-dict",
                ],
            },
        }
        res_ok = sanitize_human_view(
            grounded_env,
            known_agents=["agent:chemist"],
            known_events=events,
        )
        assert res_ok["verification"]["status"] == "VERIFIED"
        assert res_ok["verification"]["unverified_items"] == []
        assert res_ok["human_view"]["metrics"][0]["verified"] is True
        assert res_ok["human_view"]["metrics"][1]["verified"] is True
        assert res_ok["human_view"]["metrics"][2]["verified"] is True
        assert all(
            c["verified"] is True
            for c in res_ok["human_view"]["provenance_chips"]
            if isinstance(c, dict)
        )

        # Ungrounded claims (tampered SHA, unknown agent, hallucinated number/key, bogus WO/DEC/chip)
        bad_env: dict[str, Any] = {
            "agent": "rogue-agent",
            "verbatim_raw": verbatim,
            "sha256_verbatim": "0" * 64,
            "work_order_id": "WO-777",
            "human_view": {
                "metrics": [
                    {"key": "IC50", "value": "0.001 nM"},
                    {"key": "FabricatedKey", "value": "15 nM"},
                    "non-dict-metric",
                ],
                "work_order_ids": ["WO-777", "WO-888"],
                "decision_ids": ["DEC-999"],
                "provenance_chips": [
                    {
                        "label": "ghost.md",
                        "ref": "/workspace/ghost.md",
                        "artifact_path": "ghost.md",
                    }
                ],
            },
        }
        res_bad = sanitize_human_view(bad_env, known_agents=["chemist"])
        assert res_bad["verification"]["status"] == "UNVERIFIED_CLAIMS"
        kinds = [u["kind"] for u in res_bad["verification"]["unverified_items"]]
        assert "sha256_verbatim" in kinds
        assert "agent" in kinds
        assert kinds.count("metric") == 3
        assert kinds.count("work_order_id") == 2
        assert "decision_id" in kinds
        assert "provenance_chip" in kinds
        metric_reasons = [
            u["reason"]
            for u in res_bad["verification"]["unverified_items"]
            if u["kind"] == "metric"
        ]
        assert any("metric value not found" in r for r in metric_reasons)
        assert any("metric key not found" in r for r in metric_reasons)

        # Missing/non-dict human_view is initialized cleanly
        minimal = {
            "agent": "chemist",
            "verbatim_raw": "ok",
            "sha256_verbatim": compute_verbatim_sha256("ok"),
            "human_view": "bad",
        }
        res_min = sanitize_human_view(minimal)
        assert isinstance(res_min["human_view"], dict)
        assert res_min["verification"]["status"] == "VERIFIED"

    def test_verify_tri_card_summary_variants(self):
        assert _verify_tri_card_summary(None) is None
        assert _verify_tri_card_summary("bad") is None  # type: ignore[arg-type]
        assert _verify_tri_card_summary({"results": "ok", "analysis_ai": None}) == {
            "results": "ok",
            "analysis_ai": None,
        }

        # String analysis_ai without verbatim_raw -> NOT_ASSESSED
        no_verbatim = {"analysis_ai": "Preliminary interpretation"}
        out_nv = _verify_tri_card_summary(no_verbatim)
        assert out_nv is not None
        assert out_nv["analysis_ai"]["verification"]["status"] == "NOT_ASSESSED"
        # Input must not be mutated
        assert no_verbatim["analysis_ai"] == "Preliminary interpretation"

        # Parent-level verbatim_raw + auto extraction from text/bullets
        v_raw = "WO-005 DEC-003 IC50=22 nM verified in Stage 1."
        tri_auto = {
            "verbatim_raw": v_raw,
            "analysis_ai": {
                "headline": "WO-005 summary",
                "summary": "IC50=22 nM for DEC-003",
                "bullets": ["Confirmed IC50=22 nM"],
            },
        }
        out_auto = _verify_tri_card_summary(
            tri_auto, known_agents=["science-program-lead"]
        )
        assert out_auto is not None
        assert out_auto["analysis_ai"]["verification"]["status"] == "VERIFIED"
        assert out_auto["analysis_ai"]["sha256_verbatim"] == compute_verbatim_sha256(
            v_raw
        )

        # Hallucinated metric & explicit arrays flagged UNVERIFIED_CLAIMS
        tri_bad = {
            "analysis_ai": {
                "agent": "science-program-lead",
                "verbatim_raw": v_raw,
                "sha256_verbatim": "f" * 64,
                "work_order_id": "WO-005",
                "metrics": [{"key": "IC50", "value": "0.1 nM"}],
                "work_order_ids": ["WO-005"],
                "decision_ids": ["DEC-999"],
                "provenance_chips": [{"label": "fake", "ref": "fake"}],
            }
        }
        out_bad = _verify_tri_card_summary(tri_bad)
        assert out_bad is not None
        assert out_bad["analysis_ai"]["verification"]["status"] == "UNVERIFIED_CLAIMS"
        assert out_bad["analysis_ai"]["metrics"][0]["verified"] is False


# =============================================================================
# 2. scicore.mission_snapshot
# =============================================================================


class TestMissionSnapshotHelpers:
    def test_is_generic_wo_title_and_normalize_wo_doc_status(self):
        assert _is_generic_wo_title("") is True
        assert _is_generic_wo_title(None) is True
        assert _is_generic_wo_title("WO-001") is True
        assert _is_generic_wo_title("Work Order WO-002-r1") is True
        assert _is_generic_wo_title("WO-003 Execution") is True
        assert _is_generic_wo_title("Work Order WO-010-r2 Execution") is True
        assert _is_generic_wo_title("Screen kinase selectivity panel") is False

        assert _normalize_wo_doc_status("") == "Working"
        assert _normalize_wo_doc_status("gate_required") == "Needs You"
        assert _normalize_wo_doc_status("awaiting-sign-off") == "Needs You"
        assert _normalize_wo_doc_status("blocked") == "Alert"
        assert _normalize_wo_doc_status("FAILED") == "Alert"
        assert _normalize_wo_doc_status("scientifically_accepted") == "Done"
        assert _normalize_wo_doc_status("completed") == "Done"
        assert _normalize_wo_doc_status("queued") == "Waiting"
        assert _normalize_wo_doc_status("draft") == "Waiting"
        assert _normalize_wo_doc_status("in-progress") == "Working"
        assert _normalize_wo_doc_status("unrecognized-custom") == "Working"

    def test_synthesize_work_orders_from_campaign(self):
        docs = [
            "skip-non-dict",
            {"title": "Missing ID"},
            {
                "work_order_id": "WO-001-r2",
                "decision_question": "Does Series A achieve <20 nM cellular IC50?",
                "stage": "Stage 1",
                "state": "SCIENTIFICALLY_ACCEPTED",
                "status": "completed",
                "revision": 2,
                "requested_role": "medicinal-chemist",
                "cycle": 1,
                "context": {"series": "A"},
                "source_path": "prog/.dde/WO-001-r2.json",
                "full_text": '{"wo":"WO-001-r2"}',
                "updated_at": "2026-04-01T10:00:00Z",
                "agents": ["assay-specialist"],
                "provenance_chips": [
                    {"kind": "artifact", "ref": "a.csv", "artifact_path": "a.csv"}
                ],
            },
            {
                "id": "WO-002",
                "title": "WO-002",
                "state": "completed",
                "updated_at": "2026-04-01T09:00:00Z",
            },
        ]
        storyline = [
            "skip-non-dict",
            {"title": "No WO"},
            {
                # Should NOT downgrade authoritative Done WO-001-r2 to Working
                "work_order_id": "WO-001",
                "stage": "Stage 1",
                "title": "WO-001 Execution",
                "status": "Working",
                "updated_at": "2026-04-01T11:00:00Z",
                "agents": ["controller"],
                "provenance_chips": [
                    {"kind": "artifact", "ref": "b.csv", "artifact_path": "b.csv"}
                ],
            },
            {
                # Escalates authoritative Done WO-002 to Needs You and replaces generic title
                "work_order_id": "WO-002",
                "stage": "Stage 2",
                "title": "Gate review for hERG selectivity",
                "status": "Needs You",
                "updated_at": "2026-04-01T12:00:00Z",
                "summary": "Sponsor gate required",
            },
            {
                # Exercises empty title/status/agent guards on merge helpers
                "work_order_id": "WO-002",
                "title": "",
                "status": "",
                "agents": [""],
            },
        ]
        roster = [
            "skip-non-dict",
            {"name": "no-wo-agent"},
            {
                "name": "@structural-biologist",
                "work_order_id": "WO-003",
                "task_summary": "Dock 50 analogs into active site",
                "state": "Working",
                "updated_at": "2026-04-01T13:00:00Z",
                "latest_envelope": {
                    "human_view": {
                        "provenance_chips": [
                            {
                                "kind": "artifact",
                                "ref": "dock.sdf",
                                "artifact_path": "dock.sdf",
                            }
                        ]
                    }
                },
            },
        ]
        events_tail = [
            "skip-non-dict",
            {"event": "heartbeat"},
            {
                "work_order_id": "WO-003",
                "stage": "Stage 2",
                "event": "wo_progress",
                "status": "running",
                "agent": "structural-biologist",
                "timestamp_utc": "2026-04-01T13:30:00Z",
            },
            {
                "work_order_id": "WO-004",
                "stage": "Stage 1",
                "event": "run_failed",
                "status": "error",
                "agent": "compute-worker",
                "timestamp_utc": "2026-04-01T08:00:00Z",
                "sha256": "abc123",
                "artifact_path": "prog/logs/wo4.log",
            },
            {
                "work_order_id": "WO-005",
                "event": "gate_waiting",
                "status": "gate_required",
                "agent": "lead",
                "timestamp_utc": "2026-04-01T07:00:00Z",
            },
            {
                "work_order_id": "WO-006",
                "event": "wo_done",
                "status": "pass",
                "agent": "lead",
                "timestamp_utc": "2026-04-01T06:00:00Z",
            },
            {
                "work_order_id": "WO-007",
                "event": "wo_wait",
                "status": "blocked",
                "agent": "lead",
                "timestamp_utc": "2026-04-01T05:00:00Z",
            },
            {
                "work_order_id": "WO-008",
                "event": "wo_started",
                "status": "running",
                "agent": "lead",
                "timestamp_utc": "2026-04-01T14:00:00Z",
            },
        ]
        wos = _synthesize_work_orders_from_campaign(
            storyline=storyline,
            roster=roster,
            events_tail=events_tail,
            work_order_docs=docs,
        )
        by_id = {w["work_order_id"]: w for w in wos}
        # Deduplicated WO-001-r2 stays Done (not downgraded to Working)
        assert by_id["WO-001-r2"]["status"] == "Done"
        assert by_id["WO-001-r2"]["revision"] == 2
        assert "medicinal-chemist" in by_id["WO-001-r2"]["agents"]
        assert "controller" in by_id["WO-001-r2"]["agents"]
        # WO-002 escalated to Needs You and got specific title
        assert by_id["WO-002"]["status"] == "Needs You"
        assert by_id["WO-002"]["title"] == "Gate review for hERG selectivity"
        # WO-003 synthesized from roster with provenance chip
        assert by_id["WO-003"]["agents"] == ["structural-biologist"]
        assert any(c["ref"] == "dock.sdf" for c in by_id["WO-003"]["provenance_chips"])
        # Events statuses mapped accurately
        assert by_id["WO-004"]["status"] == "Alert"
        assert any(c["label"] == "wo4.log" for c in by_id["WO-004"]["provenance_chips"])
        assert by_id["WO-005"]["status"] == "Needs You"
        assert by_id["WO-006"]["status"] == "Done"
        assert by_id["WO-007"]["status"] == "Waiting"
        assert by_id["WO-008"]["status"] == "Working"
        # Urgent items (Needs You, then Alert) come before normal items
        assert [w["work_order_id"] for w in wos[:3]] == ["WO-002", "WO-005", "WO-004"]

    def test_normalize_scion_decisions(self):
        empty = {
            "supported": False,
            "counts": {"waiting_on_you": 0, "waiting_on_others": 0},
            "pending": [],
            "made": [],
        }
        assert _normalize_scion_decisions(None) == empty
        assert _normalize_scion_decisions({"supported": False}) == empty

        camel_payload = {
            "counts": {"waitingOnYou": 2, "waitingOnOthers": 1},
            "pending_prompts": [
                "skip-non-mapping",
                {"promptMessageId": "pm-no-decs", "decisions": "not-list"},
                {
                    "promptMessageId": "pm-1",
                    "askerAgentId": "ag-1",
                    "askerAgentName": "science-program-lead",
                    "createdAt": "2026-04-01T10:00:00Z",
                    "conversationLabel": "Stage 1 Gate",
                    "waitingOnYou": True,
                    "canAnswer": True,
                    "waitingReasons": ["Needs sponsor sign-off", "Budget threshold"],
                    "decisions": [
                        "skip-non-mapping",
                        {
                            "rowId": "row-1",
                            "key": "gate_signoff",
                            "ref": "DEC-001",
                            "version": 2,
                            "question": "Approve Stage 1?",
                            "defaultChoiceId": "approve",
                            "choices": [
                                "skip-choice",
                                {
                                    "id": "approve",
                                    "label": "Approve",
                                    "description": "Advance",
                                },
                            ],
                            "other": False,
                            "dismissAvailableAt": "2026-04-02T00:00:00Z",
                        },
                        {
                            "rowId": "row-2",
                            "question": "Select backup scaffold",
                            "choices": [
                                {"id": "a", "label": "Scaffold A"},
                                {"id": "b", "label": "Scaffold B"},
                            ],
                            "other": {
                                "enabled": True,
                                "label": "Custom",
                                "placeholder": "Enter SMILES",
                            },
                        },
                    ],
                },
                {
                    "prompt_message_id": "pm-2",
                    "waiting_reasons": "Waiting on peer review",
                    "disabled_reason": "Role restricted",
                    "decisions": [
                        {
                            "row_id": "row-3",
                            "question": "Confirm assay",
                            "choices": [{"id": "yes", "label": "Yes"}],
                            "other": True,
                        }
                    ],
                },
            ],
            "made_entries": [
                "skip-entry",
                {
                    "answerId": "ans-1",
                    "decision": {
                        "rowId": "row-0",
                        "promptMessageId": "pm-0",
                        "ref": "DEC-000",
                        "question": "Kick off tournament?",
                        "askerAgentName": "controller",
                    },
                    "choiceId": "yes",
                    "label": "Yes",
                    "matchedDefault": True,
                    "answeredByName": "Dr. Sponsor",
                    "provenance": "ui",
                    "outcome": "accepted",
                    "surface": "mission-control",
                    "awaitingConfirmation": False,
                    "at": "2026-03-31T10:00:00Z",
                },
            ],
        }
        norm = _normalize_scion_decisions(camel_payload)
        assert norm["supported"] is True
        assert norm["counts"] == {"waiting_on_you": 2, "waiting_on_others": 1}
        assert len(norm["pending"]) == 3
        assert norm["pending"][0]["is_single_choice_signoff"] is True
        assert (
            norm["pending"][0]["waiting_reason"]
            == "Needs sponsor sign-off; Budget threshold"
        )
        assert norm["pending"][1]["is_single_choice_signoff"] is False
        assert norm["pending"][1]["other_enabled"] is True
        assert norm["pending"][1]["other_placeholder"] == "Enter SMILES"
        assert norm["pending"][2]["other_label"] == "Other"
        assert norm["pending"][2]["disabled_reason"] == "Role restricted"
        assert len(norm["made"]) == 1
        assert norm["made"][0]["row_id"] == "row-0"
        assert norm["made"][0]["matched_default"] is True

        # Fallback keys `prompts` and `entries`
        fallback_norm = _normalize_scion_decisions(
            {
                "prompts": [
                    {
                        "decisions": [
                            {
                                "row_id": "r-f",
                                "question": "Q?",
                                "choices": [],
                                "other": None,
                            }
                        ]
                    }
                ],
                "entries": [
                    {
                        "answer_id": "a-f",
                        "row_id": "r-f",
                        "outcome": "dismissed",
                        "dismiss_reason": "obsolete",
                    }
                ],
            }
        )
        assert fallback_norm["pending"][0]["other_enabled"] is False
        assert fallback_norm["made"][0]["dismiss_reason"] == "obsolete"

    def test_parse_liability_tracker_md_sections_bullets_and_malformed(self):
        assert _parse_liability_tracker_md(None) == []
        assert _parse_liability_tracker_md("   ") == []
        # Pipe table without L-NNN headings or bullets returns [] safely
        malformed_table = "| ID | Title |\n|---|---|\n| X | malformed |"
        assert _parse_liability_tracker_md(malformed_table) == []

        sections_md = """# Liability Tracker

## L-001: hERG Channel Blockade
- **Liability:** IC50 < 1 uM on patch clamp
- **Source:** ADMET profiler WO-003
- **Affected Series:** Series A
- **Severity:** High
- **Receiving Role(s):** medicinal-chemist
- **Status:** Open
- **Resolution:** Lower pKa of basic amine
- **Unknown Field:** ignored line
Plain commentary line ignored.

## L-002.1 — CYP3A4 Time-Dependent Inhibition
- **Severity:** Medium
- **Status:** Mitigated

## L-003
- **Liability:** Low aqueous solubility
"""
        parsed = _parse_liability_tracker_md(
            sections_md, dav_path="prog/program-state/liability-tracker.md"
        )
        assert len(parsed) == 3
        assert parsed[0]["id"] == "L-001"
        assert parsed[0]["title"] == "hERG Channel Blockade"
        assert parsed[0]["affected_series"] == "Series A"
        assert parsed[0]["receiving_roles"] == "medicinal-chemist"
        assert parsed[0]["status"] == "Open"
        assert parsed[0]["dav_path"] == "prog/program-state/liability-tracker.md"
        assert parsed[1]["id"] == "L-002.1"
        assert parsed[1]["status"] == "Mitigated"
        assert parsed[2]["title"] == "L-003"
        assert parsed[2]["liability"] == "Low aqueous solubility"
        assert parsed[2]["status"] == "Open"

        bullets_md = """# Concise Liabilities
- **L-010 (Off-Target Toxicity):** Severe hepatocyte signal. **Status:** Active. Switching scaffold
- **L-011: Metabolic Instability** — Rapid clearance. **Severity:** Critical
- **L-012 (Solubility):** Monitor and avoid high logD analogs.
- **L-013:** Plain note without severity keywords.
"""
        parsed_b = _parse_liability_tracker_md(bullets_md, dav_path="prog/liab.md")
        assert len(parsed_b) == 4
        assert parsed_b[0]["title"] == "Off-Target Toxicity"
        assert parsed_b[0]["status"] == "Active"
        assert parsed_b[0]["resolution"] == "Switching scaffold"
        assert parsed_b[0]["severity"] == "High"
        assert parsed_b[1]["severity"] == "Critical"
        assert parsed_b[2]["severity"] == "Monitor"
        assert parsed_b[3]["severity"] == ""
        assert parsed_b[3]["status"] == "Open"

    def test_normalize_project_members_and_rbac_roles(self):
        admin_roles = {
            "roles": [
                "skip-non-mapping",
                {"id": "r-hub", "name": "hub-admin", "scopeType": "hub"},
                {"id": "", "name": "broken", "scopeType": "project"},
                {
                    "id": "r-owner",
                    "name": "project-owner",
                    "scopeType": "project",
                    "displayName": "Project Owner",
                },
                {"id": "r-admin", "name": "project-admin", "scope_type": "project"},
                {"id": "r-member", "name": "project-member", "scopeType": "project"},
            ]
        }
        members_raw = {
            "totalCount": 3,
            "_capabilities": {
                "canManageMembers": False,
                "canManageAdmins": False,
                "canManageOwners": False,
                "canTransfer": True,
                "actions": ["list", ""],
            },
            "items": [
                "skip-non-mapping",
                {
                    "id": "b-1",
                    "principalId": "alice@example.org",
                    "principalType": "user",
                    "principalDisplayName": "Alice",
                    "roleName": "project-member",
                    "roleDefinitionId": "r-member",
                    "source": "direct",
                    "createdAt": "2026-04-01T00:00:00Z",
                },
                {
                    "id": "b-2",
                    "principalId": "alice@example.org",
                    "roleName": "project-owner",
                    "roleDefinitionId": "r-owner",
                },
                {
                    "id": "b-3",
                    "principal_id": "bob@example.org",
                    "role_name": "project-admin",
                },
            ],
        }

        # 1. Hub admin gets full privileges
        rbac_admin, pm_admin = _normalize_project_members_and_rbac(
            {
                "user": {
                    "id": "u-admin",
                    "email": "admin@example.org",
                    "role": "admin",
                },
                "displayName": "Admin User",
            },
            members_raw,
            admin_roles,
        )
        assert rbac_admin["is_admin"] is True
        assert rbac_admin["can_kickoff_campaign"] is True
        assert rbac_admin["can_manage_owners"] is True
        assert pm_admin["total_count"] == 3
        assert len(pm_admin["available_roles"]) == 3
        assert pm_admin["capabilities"]["can_transfer"] is True
        assert pm_admin["capabilities"]["actions"] == ["list"]

        # 2. Project owner (highest rank selected over project-member)
        rbac_owner, _ = _normalize_project_members_and_rbac(
            {"id": "u-alice", "email": "alice@example.org", "role": "user"},
            members_raw,
            admin_roles["roles"],
        )
        assert rbac_owner["is_admin"] is False
        assert rbac_owner["project_role"] == "project-owner"
        assert rbac_owner["can_kickoff_campaign"] is False
        assert rbac_owner["can_manage_members"] is True
        assert rbac_owner["can_manage_admins"] is True
        assert rbac_owner["can_manage_owners"] is True

        # 3. Project admin
        rbac_padmin, _ = _normalize_project_members_and_rbac(
            {"email": "bob@example.org", "role": "contributor"},
            members_raw,
            {"items": admin_roles["roles"]},
        )
        assert rbac_padmin["project_role"] == "project-admin"
        assert rbac_padmin["can_manage_members"] is True
        assert rbac_padmin["can_manage_admins"] is False
        assert rbac_padmin["can_manage_owners"] is False

        # 4. Viewer / unknown role + invalid totalCount / total_count + raw list members
        rbac_viewer, pm_bad_count = _normalize_project_members_and_rbac(
            {"email": "viewer@example.org", "role": "viewer"},
            {
                "totalCount": "not-an-int",
                "capabilities": {"can_manage_members": True},
                "items": [],
            },
            None,
        )
        assert rbac_viewer["project_role"] is None
        assert rbac_viewer["can_manage_members"] is True
        assert pm_bad_count["total_count"] == 0

        rbac_none, pm_list = _normalize_project_members_and_rbac(
            None,
            [{"principal_id": "carol@example.org", "role_name": "project-member"}],
            None,
        )
        assert rbac_none["hub_role"] == "unknown"
        assert pm_list["total_count"] == 1

        _, pm_snake_count = _normalize_project_members_and_rbac(
            None,
            {"total_count": "bad", "items": [{"principal_id": "x"}]},
            None,
        )
        assert pm_snake_count["total_count"] == 1

        _, pm_snake_valid = _normalize_project_members_and_rbac(
            None,
            {"total_count": 5, "items": []},
            None,
        )
        assert pm_snake_valid["total_count"] == 5


class TestBuildMissionControlSnapshot:
    def test_build_mission_control_snapshot_end_to_end(self):
        gate_raw = (
            "## Stage 1 Gate — WO-001\n"
            "GATE_REQUIRED for DEC-001 with IC50=11.0 nM at /workspace/onc/reports/s1.md"
        )
        pre_built_ok = build_oase_surface_envelope(
            agent="science-program-lead",
            verbatim_raw=gate_raw,
            severity="GATE_REQUIRED",
            project_id="proj-uuid-1",
            program_slug="onc",
            timestamp_utc="2026-04-01T12:00:00Z",
        )
        pre_built_tampered = build_oase_surface_envelope(
            agent="assay-worker",
            verbatim_raw="Stage 1 assay report for WO-002",
            severity="PROGRESS",
            timestamp_utc="2026-04-01T11:30:00Z",
        )
        pre_built_tampered["sha256_verbatim"] = "0" * 64

        events_lines = [
            json.dumps(
                {
                    "event": "wo_accepted",
                    "timestamp": "2026-04-01T09:00:00Z",
                    "agent": "chemist",
                    "work_order_id": "WO-003",
                    "stage": "Stage 1",
                    "status": "SCIENTIFICALLY_ACCEPTED",
                    "artifact_path": "/workspace/onc/runs/WO-003.json",
                }
            ),
            json.dumps(
                {
                    "event": "worker_crash",
                    "timestamp": "2026-04-01T10:30:00Z",
                    "agent": "docking-worker",
                    "work_order_id": "WO-004",
                    "stage": "Stage 2",
                    "status": "error",
                }
            ),
            json.dumps(
                {
                    "event": "heartbeat",
                    "timestamp": "2026-04-01T10:45:00Z",
                    "agent": "controller",
                    "stage": "Control Plane",
                }
            ),
        ]

        agents = [
            "skip-non-dict",
            {
                "id": "ag-lead",
                "name": "science-program-lead",
                "status": "running",
                "taskSummary": "Lead Stage 1 sign-off for WO-001",
                "template": "program-lead",
                "updatedAt": "2026-04-01T12:00:00Z",
            },
            {
                "id": "ag-chem",
                "name": "chemist",
                "status": "completed",
                "taskSummary": "X" * 230,
                "appliedConfig": {"task": "Y" * 290},
                "startedAt": "2026-04-01T08:00:00Z",
            },
            {
                "id": "ag-wait",
                "name": "admet-worker",
                "status": "waiting",
                "waitingReason": "Waiting on WO-002 assay CSV",
                "activity": "waiting",
                "taskSummary": "idle",
            },
            {
                "id": "ag-alert",
                "name": "docking-worker",
                "status": "error",
                "error": "GPU OOM on WO-004",
                "activity": "failed",
            },
            {
                "id": "ag-work",
                "name": "assay-worker",
                "status": "running",
                "activity": "executing WO-002",
                "work_order_id": "WO-002",
            },
        ]

        messages = [
            "skip-non-dict",
            {"sender": "chemist", "msg": "   "},
            pre_built_ok,
            pre_built_tampered,
            {
                "id": "m-alert",
                "sender": "docking-worker",
                "msg": "CRITICAL_ALERT on WO-004 GPU worker OOM",
                "type": "ALERT",
                "createdAt": "2026-04-01T11:45:00Z",
            },
            {
                "id": "m-comm",
                "sender": "controller",
                "msg": "Program status update for DEC-009 in Stage 2: PASS",
                "createdAt": "2026-04-01T11:50:00Z",
            },
        ]

        findings = [
            "skip-non-dict",
            {
                "work_order_id": "WO-003",
                "stage": "Stage 1",
                "decision_question": "Confirm scaffold binding affinity",
                "state": "SCIENTIFICALLY_ACCEPTED",
                "requested_role": "chemist",
                "provenance": {
                    "accepted_at": "2026-04-01T09:05:00Z",
                    "work_order_path": "/workspace/onc/.dde/WO-003.json",
                    "run_record_path": "/workspace/onc/runs/WO-003.json",
                },
            },
        ]

        work_order_docs = [
            {
                "work_order_id": "WO-001",
                "decision_question": "Validate Series A potency gate",
                "stage": "Stage 1",
                "state": "gate_required",
                "updated_at": "2026-04-01T12:00:00Z",
            },
            {
                "work_order_id": "WO-002",
                "title": "Run ADMET permeability panel",
                "stage": "Stage 1",
                "state": "running",
                "updated_at": "2026-04-01T11:30:00Z",
            },
        ]

        liabilities_md = (
            "## L-001: hERG risk\n- **Status:** Open\n\n"
            "## L-002: Solubility\n- **Status:** Mitigated\n"
        )

        collab_bundle = {
            "peer_reviews": [{"id": "pr-1", "status": "approved"}],
            "cosign_gates": {"WO-001": {"required": 2, "signed": 1}},
            "cosign_records": [],
            "handoffs": [{"id": "h-1", "status": "open"}],
            "open_handoffs_count": 1,
            "notes": [],
            "wetlab_submissions": [],
            "audit_trail": [],
            "scientists": [{"email": "alice@example.org"}],
        }

        snap = build_mission_control_snapshot(
            projects=[
                "skip-non-dict",
                {"name": "no-id"},
                {"id": "proj-uuid-1", "slug": "onc", "name": "Oncology Campaign"},
            ],
            selected_project_id="proj-uuid-1",
            program_slug="onc",
            agents=agents,
            messages=messages,
            events_ndjson_lines=events_lines,
            findings=findings,
            rtt_ms=42.567,
            hub_url="https://hub.example.org",
            economics={"compute_usd": 120.5},
            staged_drafts=[{"receipt_id": "d-1", "status": "STAGED_AWAITING_SIGN_OFF"}],
            tri_card_summary={
                "results": {"headline": "IC50=11.0 nM"},
                "analysis_ai": {
                    "headline": "Lead potent",
                    "verbatim_raw": gate_raw,
                    "metrics": [{"key": "IC50", "value": "11.0 nM"}],
                },
                "decisions_needed": {
                    "headline": "Approve Stage 1",
                    "work_order_id": "WO-001",
                },
            },
            operating_plan={"stages": ["Stage 1", "Stage 2"]},
            agent_hierarchy=[
                {"id": "controller", "children": ["science-program-lead"]}
            ],
            team_pod=[{"role": "lead", "name": "Alice"}],
            wet_lab_gate={
                "wet_lab_gate_reached": True,
                "reason": "Awaiting wet-lab IC50",
            },
            bench_artifacts={"tables": []},
            artifacts=[{"path": "onc/reports/s1.md"}],
            experiment_sop={"version": 1},
            decision_log=[
                {
                    "decision_id": "DEC-001",
                    "title": "Advance Series A",
                    "outcome": "Pending",
                }
            ],
            work_order_docs=work_order_docs,
            collaboration=collab_bundle,
            scion_decisions_raw={
                "counts": {"waitingOnYou": 1, "waitingOnOthers": 0},
                "pending_prompts": [
                    {
                        "promptMessageId": "pm-1",
                        "decisions": [
                            {
                                "rowId": "r-1",
                                "question": "Sign off?",
                                "choices": [{"id": "ok", "label": "OK"}],
                            }
                        ],
                    }
                ],
            },
            liabilities_md=liabilities_md,
            liabilities_dav_path="onc/program-state/liability-tracker.md",
            auth_me_raw={"email": "alice@example.org", "role": "admin"},
            project_members_raw={
                "items": [
                    {"principalId": "alice@example.org", "roleName": "project-owner"}
                ]
            },
            admin_roles_raw=[
                {"id": "r1", "name": "project-owner", "scopeType": "project"}
            ],
        )

        assert snap["schema"] == OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA
        assert snap["selected_project_name"] == "Oncology Campaign"
        assert snap["rtt_ms"] == 42.57
        assert snap["hub_url"] == "https://hub.example.org"

        counts = snap["summary_counts"]
        assert counts["total_agents"] == 5
        assert counts["scion_signoffs_pending"] == 1
        assert counts["needs_you"] == 2  # 1 agent (lead) + 1 scion signoff
        assert counts["working"] == 1
        assert counts["waiting"] == 1
        assert counts["done"] == 1
        assert counts["alert"] == 1
        assert counts["liabilities"] == 2
        assert counts["liabilities_open"] == 1

        # Sanitize summary catches tampered envelope
        san = snap["sanitize_summary"]
        assert san["total_envelopes"] == 4
        assert san["unverified_envelopes"] >= 1

        # Attention queue contains Needs You / Alert envelopes with auto_expand_verbatim=True
        assert len(snap["attention_queue"]) == 2
        assert all(aq["auto_expand_verbatim"] is True for aq in snap["attention_queue"])

        # Roster truncation & work_order_title enrichment
        roster_by_name = {r["name"]: r for r in snap["roster"]}
        assert roster_by_name["chemist"]["task_summary"].endswith("...")
        assert len(roster_by_name["chemist"]["task_summary"]) == 200
        assert roster_by_name["chemist"]["assigned_task"].endswith("...")
        assert roster_by_name["chemist"]["work_order_id"] == "WO-003"
        assert (
            roster_by_name["science-program-lead"]["work_order_title"]
            == "Validate Series A potency gate"
        )
        assert roster_by_name["science-program-lead"]["work_order_stage"] == "Stage 1"
        assert (
            roster_by_name["admet-worker"]["waiting_reason"]
            == "Waiting on WO-002 assay CSV"
        )
        assert roster_by_name["docking-worker"]["error"] == "GPU OOM on WO-004"

        # Storyline sorted: Needs You first, Alert second, then non-urgent newest-first
        assert snap["storyline"][0]["status"] == "Needs You"
        assert snap["storyline"][1]["status"] == "Alert"
        assert (
            snap["tri_card_summary"]["analysis_ai"]["verification"]["status"]
            == "VERIFIED"
        )
        assert snap["collaboration"]["open_handoffs_count"] == 1
        assert snap["rbac"]["is_admin"] is True

    def test_build_mission_control_snapshot_minimal_and_explicit_overrides(self):
        snap = build_mission_control_snapshot(
            projects=[],
            selected_project_id="proj-fallback",
            program_slug=None,
            agents=[],
            messages=[],
            events_ndjson_lines=[],
            work_orders=[
                {"work_order_id": "WO-010", "title": "Explicit WO", "status": "Working"}
            ],
            liabilities=[{"id": "L-99", "title": "Explicit", "status": "Open"}],
        )
        assert snap["selected_project_name"] == "proj-fallback"
        assert snap["work_orders"] == [
            {"work_order_id": "WO-010", "title": "Explicit WO", "status": "Working"}
        ]
        assert snap["summary_counts"]["liabilities"] == 1
        assert snap["summary_counts"]["liabilities_open"] == 1
        assert snap["collaboration"]["peer_reviews"] == []
        assert snap["collaboration"]["open_handoffs_count"] == 0

        # Also exercise liabilities=None & liabilities_md=None and finding without agent
        snap_empty_liab = build_mission_control_snapshot(
            projects=[],
            selected_project_id=None,
            program_slug=None,
            agents=[],
            messages=[],
            events_ndjson_lines=[],
            findings=[{"work_order_id": "WO-011", "title": "Unattributed finding"}],
        )
        assert snap_empty_liab["liabilities"] == []
        assert snap_empty_liab["storyline"][0]["agents"] == []


# =============================================================================
# 3. scicore.mission_a2ui
# =============================================================================


class TestMissionA2UI:
    def test_build_a2ui_v09_type_error_and_empty_snapshot(self):
        with pytest.raises(TypeError, match="must be dict"):
            build_a2ui_v09_mission_control("invalid")  # type: ignore[arg-type]

        msgs = build_a2ui_v09_mission_control({})
        assert len(msgs) == 3
        assert [list(m.keys()) for m in msgs] == [
            ["version", "createSurface"],
            ["version", "updateComponents"],
            ["version", "updateDataModel"],
        ]
        assert all(m["version"] == "0.9" for m in msgs)
        assert (
            msgs[0]["createSurface"]["title"]
            == "oase Mission Control — Unselected Campaign"
        )
        assert msgs[0]["createSurface"]["skipSummarization"] is True
        comps = msgs[1]["updateComponents"]["components"]
        assert comps[0]["id"] == "root-canvas"
        assert comps[0]["children"] == ["summary-card"]
        data = msgs[2]["updateDataModel"]["data"]
        assert data["waiting_items"] == []
        assert data["alert_items"] == []
        # Full JSONL serialization succeeds
        jsonl = "\n".join(json.dumps(m) for m in msgs)
        assert len(jsonl.splitlines()) == 3

    def test_build_a2ui_v09_rich_snapshot_components_and_data_model(self):
        snapshot = {
            "selected_project_id": "proj-1",
            "selected_project_name": "Kinase Discovery",
            "program_slug": "kinase-prog",
            "summary_counts": {
                "needs_you": 1,
                "working": 2,
                "waiting": 1,
                "done": 1,
                "alert": 1,
            },
            "sanitize_summary": {"verified_envelopes": 3, "total_envelopes": 3},
            "wet_lab_gate": {
                "wet_lab_gate_reached": True,
                "reason": "Waiting for wet-lab assay",
            },
            "tri_card_summary": {
                "results": {"bullets": ["Hit A 10 nM", "Hit B 18 nM"]},
                "analysis_ai": {
                    "headline": "Series A prioritized",
                    "verification": {"status": "VERIFIED"},
                    "verbatim_raw": "Exact verbatim text",
                },
                "decisions_needed": {
                    "headline": "Approve Stage 1 -> Stage 2",
                    "stage_id": "stage1",
                    "work_order_id": "WO-001",
                },
            },
            "attention_queue": [
                "skip-non-dict",
                {
                    "agent": "science-program-lead",
                    "state": "Needs You",
                    "work_order_id": "WO-001",
                    "sha256_verbatim": "a" * 64,
                    "verbatim_raw": "GATE_REQUIRED WO-001",
                    "human_view": {
                        "gate_fields": [
                            {
                                "key": "IC50",
                                "label": "Cellular IC50",
                                "value": "10 nM",
                                "readonly": True,
                            }
                        ]
                    },
                },
                {
                    # No gate_fields -> synthesizes 3 readonly defaults
                    "agent": "controller",
                    "state": "Alert",
                    "work_order_id": None,
                    "sha256_verbatim": "b" * 64,
                    "verbatim_raw": "ALERT worker failed",
                },
            ],
            "staged_drafts": [
                "skip-non-dict",
                {"receipt_id": "rcpt-approved", "status": "APPROVED"},
                {
                    "receipt_id": "rcpt-1",
                    "status": "STAGED_AWAITING_SIGN_OFF",
                    "target_system": "eln-bench",
                    "draft_format": "json",
                    "payload_sha256": "c" * 64,
                    "receipt_path": "prog/drafts/rcpt-1.json",
                },
                {
                    "receipt_id": "rcpt-2",
                    "status": "STAGED_AWAITING_SIGN_OFF",
                    "target_system": "cro-order",
                    "draft_format": "csv",
                    "payload_sha256": "d" * 64,
                    "readonly_review_fields": [
                        {"key": "compound_count", "label": "Compounds", "value": 12}
                    ],
                },
            ],
            "storyline": [
                "skip-non-dict",
                {
                    "stage": "Stage 1",
                    "title": "Hit validation",
                    "status": "Done",
                    "agents": ["chemist"],
                },
            ],
            "work_orders": [
                {
                    "work_order_id": "WO-001",
                    "title": "Potency screen",
                    "status": "Needs You",
                    "stage": "Stage 1",
                    "agents": ["chemist"],
                },
                {
                    "work_order_id": "WO-002",
                    "title": "Selectivity",
                    "status": "Working",
                },
            ],
            "decision_log": [
                {
                    "decision_id": "DEC-001",
                    "title": "Advance Series A",
                    "outcome": "Approved",
                    "date": "2026-04-01",
                    "owner": "Dr. Lead",
                },
                {"id": "DEC-002", "title": "Park Series B"},
            ],
            "roster": [
                "skip-non-dict",
                {
                    "name": "admet-worker",
                    "state": "Waiting",
                    "work_order_id": "WO-002",
                    "work_order_title": "Selectivity",
                    "waiting_reason": "Awaiting CSV",
                    "last_task_summary": "Parsed 10 molecules",
                    "activity": "waiting",
                },
                {
                    "name": "docking-worker",
                    "state": "Alert",
                    "work_order_id": "WO-004",
                    "error": "CUDA OOM",
                    "activity": "failed",
                },
            ],
            "collaboration": {"open_handoffs_count": 2},
        }
        msgs = build_a2ui_v09_mission_control(snapshot, surface_id="custom-surface")
        assert msgs[0]["createSurface"]["surfaceId"] == "custom-surface"
        assert (
            msgs[0]["createSurface"]["title"]
            == "oase Mission Control — Kinase Discovery (kinase-prog)"
        )

        comps = msgs[1]["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        assert "wet-lab-gate-banner" in by_id
        assert "tri-card-results" in by_id
        assert "Hit A 10 nM" in by_id["tri-card-results"]["subtitle"]
        assert by_id["tri-card-analysis-ai"]["verbatimText"] == "Exact verbatim text"
        assert "[VERIFIED]" in by_id["tri-card-analysis-ai"]["subtitle"]
        assert (
            by_id["tri-dec-btn-approve-advance"]["action"]["context"]["stage_id"]
            == "stage1"
        )

        # Verify every MaterialInput enforces readonly=True
        inputs = [c for c in comps if c["component"] == "MaterialInput"]
        assert (
            len(inputs) == 1 + 3 + 5 + 1
        )  # gate0(1) + gate1(3) + draft2(5) + draft3(1)
        assert all(
            inp["readonly"] is True and inp["props"]["readonly"] is True
            for inp in inputs
        )

        # Verify draft cards skip non-STAGED_AWAITING_SIGN_OFF
        assert "draft-card-1" not in by_id
        assert "draft-card-2" in by_id
        assert "draft-card-3" in by_id

        # Verify storyline, work-order, decision-log cards
        assert "storyline-card-1" in by_id
        assert "Agents: chemist" in by_id["work-order-card-0"]["subtitle"]
        assert "Agents:" not in by_id["work-order-card-1"]["subtitle"]
        assert (
            "Date: 2026-04-01 | Owner: Dr. Lead"
            in by_id["decision-log-card-0"]["subtitle"]
        )

        # Verify every child referenced in Canvas and cards exists
        for c in comps:
            for ch in c.get("children") or []:
                assert ch in by_id, f"missing child component {ch}"

        data = msgs[2]["updateDataModel"]["data"]
        assert len(data["waiting_items"]) == 1
        assert data["waiting_items"][0]["agent"] == "admet-worker"
        assert len(data["alert_items"]) == 1
        assert data["alert_items"][0]["reason"] == "CUDA OOM"
        assert data["collaboration"] == {"open_handoffs_count": 2}

    def test_build_a2ui_v09_tri_card_scalar_and_list_variants(self):
        snap_list_dec = {
            "tri_card_summary": {
                "results": "Compact result summary",
                "analysis_ai": "Plain AI text",
                "decisions_needed": [{"title": "Gate 1"}, "Gate 2"],
            }
        }
        msgs1 = build_a2ui_v09_mission_control(snap_list_dec)
        by_id1 = {c["id"]: c for c in msgs1[1]["updateComponents"]["components"]}
        assert by_id1["tri-card-results"]["subtitle"] == "Compact result summary"
        assert (
            "[NOT_ASSESSED] Plain AI text" == by_id1["tri-card-analysis-ai"]["subtitle"]
        )
        assert "verbatimText" not in by_id1["tri-card-analysis-ai"]
        assert by_id1["tri-card-decisions-needed"]["subtitle"] == "Gate 1; Gate 2"

        snap_scalar_dec = {
            "tri_card_summary": {
                "results": None,
                "analysis_ai": None,
                "decisions_needed": "Sponsor sign-off required",
            }
        }
        msgs2 = build_a2ui_v09_mission_control(snap_scalar_dec)
        by_id2 = {c["id"]: c for c in msgs2[1]["updateComponents"]["components"]}
        assert (
            by_id2["tri-card-decisions-needed"]["subtitle"]
            == "Sponsor sign-off required"
        )

    def test_render_mission_control_mcp_app_html_and_cache(self, monkeypatch, tmp_path):
        html_a = render_mission_control_mcp_app_html()
        html_b = render_mission_control_mcp_app_html()
        assert html_a is html_b
        assert "<!DOCTYPE html>" in html_a
        assert "<title>oase Mission Control</title>" in html_a
        for cdn in (
            "unpkg.com",
            "jsdelivr.net",
            "cdnjs.cloudflare.com",
            "fonts.googleapis.com",
        ):
            assert cdn not in html_a

        custom_html = tmp_path / "custom_mission.html"
        custom_html.write_text(
            "<!DOCTYPE html><title>Custom MC</title>", encoding="utf-8"
        )
        try:
            monkeypatch.setattr(mission_a2ui, "_MISSION_CONTROL_HTML_PATH", custom_html)
            render_mission_control_mcp_app_html.cache_clear()
            assert (
                render_mission_control_mcp_app_html()
                == "<!DOCTYPE html><title>Custom MC</title>"
            )
        finally:
            render_mission_control_mcp_app_html.cache_clear()


# =============================================================================
# 4. scicore.a2ui
# =============================================================================


class TestA2UIPrimitivesAndEscaping:
    def test_json_for_script_escapes_script_tags_comments_and_separators(self):
        payload = {
            "xss": '</script><script>alert("x")</script>',
            "comment": "<!-- sneaky -->",
            "amp": "A & B 'single'",
            "sep": "line1\u2028line2\u2029line3",
        }
        encoded = _json_for_script(payload)
        assert "</script>" not in encoded
        assert "<!--" not in encoded
        assert "<" not in encoded
        assert ">" not in encoded
        assert "&" not in encoded
        assert "\u2028" not in encoded
        assert "\u2029" not in encoded
        assert "\\u003c/script\\u003e" in encoded
        assert "\\u003c!--" in encoded
        assert "\\u0026" in encoded
        assert json.loads(encoded) == payload

    def test_json_string_values_and_assert_relays_surfaced(self):
        vals = _json_string_values({"k1": ["v1", ("v2", 3)], "k2": {"nested": "v3"}})
        assert {"k1", "v1", "v2", "k2", "nested", "v3"}.issubset(set(vals))

        # Empty relays is a no-op
        assert_relays_surfaced("", [], "JSON", "c-1")

        # JSON surface handles escaped unicode, quotes, backslashes
        relay = 'Fallback — potency ≥ 10 "nM" \\path'
        json_doc = json.dumps({"banner": [relay]})
        assert_relays_surfaced(json_doc, [relay], "JSON", "c-1")

        with pytest.raises(UnsurfacedDegradationRelay, match="not parseable"):
            assert_relays_surfaced("{bad json", [relay], "JSON", "c-1")
        with pytest.raises(UnsurfacedDegradationRelay, match="omitted"):
            assert_relays_surfaced(json.dumps({"banner": []}), [relay], "JSON", "c-1")

        # HTML surface unescapes entities before checking
        html_relay = 'Fallback <heuristic> & "warn"'
        html_doc = "<div>Fallback &lt;heuristic&gt; &amp; &quot;warn&quot;</div>"
        assert_relays_surfaced(html_doc, [html_relay], "HTML", "c-2")
        with pytest.raises(UnsurfacedDegradationRelay, match="omitted"):
            assert_relays_surfaced("<div>clean</div>", [html_relay], "HTML", "c-2")

        # Markdown / plain surface
        assert_relays_surfaced(f"Note: {relay}", [relay], "Markdown", "c-3")
        with pytest.raises(UnsurfacedDegradationRelay, match="omitted"):
            assert_relays_surfaced("No warning", [relay], "Markdown", "c-3")

        # Invalid relay entries fail closed
        for bad_relay in ("", "   ", True, 123):
            with pytest.raises(UnsurfacedDegradationRelay, match="non-empty text"):
                assert_relays_surfaced("text", [bad_relay], "Markdown", "c-4")  # type: ignore[list-item]

    def test_card_spec_relay_validation_and_serialization(self):
        relay_msg = "Heuristic fallback — docking score uncalibrated"
        card = A2UICardSpec(
            card_id="card-1",
            card_type="report",
            title="Assessment",
            badges=[A2UIBadge("Verified", "green", tooltip="Passed")],
            metrics=[A2UIMetric("IC50", "10", unit="nM")],
            actions=[A2UIAction("act-1", "Inspect", "primary", "oase-bridge doctor")],
            active_relays=[relay_msg],
            _owed_relays=[relay_msg],
        )
        as_dict = card.to_dict()
        assert as_dict["badges"][0]["label"] == "Verified"
        assert as_dict["metrics"][0]["unit"] == "nM"
        assert as_dict["actions"][0]["action_id"] == "act-1"
        assert len(as_dict["components"]) == 1
        assert as_dict["components"][0]["type"] == "degradation_relay_banner"
        assert as_dict["components"][0]["collapsible"] is False
        as_json = card.to_json()
        assert json.loads(as_json)["active_relays"] == [relay_msg]

        # Non-sequence active_relays fails closed
        bad_type_card = A2UICardSpec(
            card_id="c-bad-type",
            card_type="report",
            title="Bad",
            active_relays="not-a-list",  # type: ignore[arg-type]
        )
        with pytest.raises(UnsurfacedDegradationRelay, match="sequence of strings"):
            bad_type_card.to_dict()

        # Blank/bool relay entry fails closed
        bad_entry_card = A2UICardSpec(
            card_id="c-bad-entry",
            card_type="report",
            title="Bad",
            active_relays=["   "],
        )
        with pytest.raises(UnsurfacedDegradationRelay, match="non-empty text"):
            bad_entry_card.to_dict()

        # Missing owed relay fails closed
        omitted_owed = A2UICardSpec(
            card_id="c-owed",
            card_type="report",
            title="Owed",
            active_relays=[],
            _owed_relays=["Mandatory warning"],
        )
        with pytest.raises(UnsurfacedDegradationRelay, match="omitted owed"):
            omitted_owed.to_dict()


class TestA2UIRendererAndCardFactory:
    def test_renderer_html_and_markdown_all_elements_and_xss(self):
        card = A2UICardSpec(
            card_id='card-"1"<x>',
            card_type="custom-->report",
            title='Title <script>alert("t")</script>',
            subtitle='Sub "quote" & <tag>',
            badges=[
                A2UIBadge("Green", "green", tooltip='Tip "1"'),
                A2UIBadge("Amber", "amber"),
                A2UIBadge("Red", "red"),
                A2UIBadge("Blue", "blue"),
                A2UIBadge("Neutral", "neutral"),
                A2UIBadge("Fallback<x>", "unknown-variant"),
            ],
            metrics=[
                A2UIMetric(
                    "IC50", "12.5", unit="nM", status="optimal", subtext="<15 nM target"
                ),
                A2UIMetric("LogP", "2.1", status="neutral"),
            ],
            table_headers=["Compound", "Notes<script>"],
            table_rows=[["CMP-1", 'Potent & "clean"']],
            content_markdown="Summary with <b>tags</b>",
            actions=[
                A2UIAction(
                    "open_https",
                    "Open Hub",
                    "primary",
                    "https://hub.example.org/p?a=1&b=2",
                ),
                A2UIAction(
                    "open_http", "Open Local", "outline", "http://127.0.0.1:8080/ui"
                ),
                A2UIAction(
                    "run_primary", "Run Assay", "primary", "oase-bridge doctor --json"
                ),
                A2UIAction(
                    "run_danger", "Stop Agent", "danger", "oase-bridge stop --name a"
                ),
                A2UIAction(
                    "run_outline", "Inspect", "outline", "oase-bridge logs --name a"
                ),
            ],
            active_relays=['Relay <warn> & "fallback"'],
        )
        html = A2UIRenderer.render_html(card, title_prefix='Workbench <"v1">')
        assert "<!-- A2UI CARD: custom--_report -->" in html
        assert "<script>alert" not in html
        assert "&lt;script&gt;alert(&quot;t&quot;)&lt;/script&gt;" in html
        assert 'class="a2ui-degradation-relay-banner"' in html
        assert "Ask your agent: Run Assay" in html
        assert "Ask your agent: Stop Agent" in html
        assert 'href="https://hub.example.org/p?a=1&amp;b=2"' in html
        assert 'href="http://127.0.0.1:8080/ui"' in html
        assert (
            "scion_cfg_" not in html
        )  # non-bootstrap card does not render configurator

        md = A2UIRenderer.render_markdown(card)
        assert "## Title <script>alert" in md
        assert "`[Green]`" in md
        assert "> [!WARNING]" in md
        assert "### Key Metrics" in md
        assert "- **IC50**: 12.5 nM (<15 nM target)" in md
        assert "- **LogP**: 2.1  (neutral)" in md

        # Empty subtitle branch in markdown
        minimal_card = A2UICardSpec(card_id="m1", card_type="note", title="Only Title")
        assert A2UIRenderer.render_markdown(minimal_card).startswith("## Only Title")

    def test_configurator_unknown_selections_seed_absent_and_script_xss(self):
        xss_str = "</script><script>alert(1)</script><!-- \"attr\" & 'q'"
        card_absent = A2UICardSpec(
            card_id="boot-xss",
            card_type="dde_campaign_bootstrap",
            title="Bootstrap",
            metadata={
                "program_slug": xss_str,
                "project_name": xss_str,
                "program_directive": xss_str,
                "target": xss_str,
                "indication": xss_str,
                "modality": xss_str,
                "hub_project_id": xss_str,
                "service_account_email": xss_str,
                "default_harness_config": "custom-harness",
                "default_model": "explicit-model-v9",
                "sponsor_gate_policy": "custom-policy",
                "seed_mode": "sciarchitect",
                "stage_entry_point": "stage0_verification",
                "campaign_seed": None,
                "campaign_seed_absent_reason": f"seed failed: {xss_str}",
                "members": "alice@example.org, bob@example.org",
                "missing_required_fields": [
                    {
                        "field": "target",
                        "label": "Target <HGNC>",
                        "parameter": "--target",
                        "description": 'Provide "HGNC" symbol',
                    }
                ],
            },
        )
        html = A2UIRenderer.render_html(card_absent)
        assert "custom-harness (not a known harness config)" in html
        assert "explicit-model-v9 (explicit model id, as supplied)" in html
        assert "custom-policy (unrecognised by oase_client)" in html
        assert f"{NOT_ASSESSED}: seed failed:" in html
        assert 'id="seed_panel_boot_xss" style="display:block;' in html
        assert 'id="req_banner_boot_xss" style="display:block;' in html
        assert "alice@example.org, bob@example.org" in html

        # Script block must have exactly one <script> ... </script> pair (no breakout!)
        script_parts = html.split("<script>")
        assert len(script_parts) == 2
        script_body, after_script = script_parts[1].split("</script>", 1)
        assert "</script>" not in after_script
        assert "<!--" not in script_body
        assert "\\u003c/script\\u003e" in script_body

        # Supplied campaign_seed dict renders "Checking seed..." and pretty JSON
        card_with_seed = A2UICardSpec(
            card_id="boot-seed",
            card_type="scion_project_creation",
            title="Bootstrap With Seed",
            metadata={
                "program_slug": "onc",
                "seed_mode": "bring_your_own",
                "campaign_seed": {"schema": "dde.campaign-seed.v1", "version": 1},
                "members": ["a@example.org", "b@example.org"],
            },
        )
        html_seed = A2UIRenderer.render_html(card_with_seed)
        assert "Checking seed..." in html_seed
        assert "&quot;schema&quot;: &quot;dde.campaign-seed.v1&quot;" in html_seed
        assert "a@example.org, b@example.org" in html_seed

    def test_card_factory_bootstrap_and_project_creation_variants(
        self, monkeypatch, tmp_path
    ):
        # Isolate from live env / home config
        for var in (
            "SCION_HUB_URL",
            "OASE_CONFIG",
            "SCION_SERVICE_ACCOUNT_EMAIL",
            "OASE_SERVICE_ACCOUNT_EMAIL",
            "SCION_GCP_PROJECT_ID",
            "OASE_GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "GCP_PROJECT",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("OASE_CONFIG", str(tmp_path / "missing_config.toml"))

        # 1. Unconfigured Hub URL & SA
        card_unconf = A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug="",
            program_directive="",
            seed_mode="hypex",
        )
        assert card_unconf.metadata["hub_url"] is None
        assert card_unconf.metadata["hub_url_unconfigured"] is not None
        assert any(b.label == "Hub URL: not configured" for b in card_unconf.badges)
        assert any(a.action_id == "configure_oase_hub_url" for a in card_unconf.actions)
        assert (
            "<service-account-unconfigured>"
            == card_unconf.metadata["service_account_email"]
        )
        assert "OASE Hub URL not configured:" in card_unconf.content_markdown

        # 2. Resolved from env vars
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org/")
        monkeypatch.setenv(
            "SCION_SERVICE_ACCOUNT_EMAIL",
            "oase-sa@example-proj.iam.gserviceaccount.com",
        )
        card_env = A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug="demo-prog",
            program_directive="Discover selective inhibitor",
            campaign_seed=None,
            campaign_seed_absent_reason="tournament <pending>",
            seed_mode="sciarchitect",
        )
        assert card_env.metadata["hub_url"] == "https://hub.example.org"
        assert card_env.metadata["stage_entry_point"] == "stage0_verification"
        assert (
            card_env.metadata["campaign_seed_absent_reason"] == "tournament <pending>"
        )
        assert (
            "Campaign seed not attached: tournament <pending>"
            in card_env.content_markdown
        )
        rendered_env_html = A2UIRenderer().render_html(card_env)
        assert "tournament &lt;pending&gt;" in rendered_env_html
        assert "&amp;lt;pending&amp;gt;" not in rendered_env_html
        assert any(
            a.action_id == "open_scion_hub_ui"
            and a.command_snippet == "https://hub.example.org/projects"
            for a in card_env.actions
        )

        # 3. create_scion_project_creation_card full options + inferred stage_entry_point
        card_proj = A2UICardFactory.create_scion_project_creation_card(
            program_slug="kinase-series",
            program_directive="Optimize CNS kinase lead",
            target="EGFR",
            indication="NSCLC",
            modality="small-molecule",
            sponsor_gate_policy="budget-gated",
            seed_mode="bring_your_own",
            campaign_seed={
                "schema": "dde.campaign-seed.v1",
                "stage_entry_point": "stage1_direct",
            },
            campaign_seed_absent_reason="ignored when seed supplied",
            default_harness_config="gemini-cli",
            default_model="medium",
            service_account_email="sa@example.iam.gserviceaccount.com",
            stage_budget={"compute_hours": 120, "wall_clock_weeks": 3},
            tpp_thresholds={"ic50_nm": 15},
            excluded_modalities=["PROTAC"],
            known_liabilities=["hERG"],
            labels=["oncology"],
            hub_project_id="11111111-2222-4333-8444-555555555555",
            hub_url="https://scion.example.com/",
            gcp_project_id="example-gcp-proj",
            project_name="Kinase Program",
            create_project=True,
            members=["lead@example.org"],
            missing_required_fields=[
                {
                    "field": "budget",
                    "label": "Stage Budget",
                    "parameter": "--budget",
                    "description": "Compute hours cap",
                }
            ],
        )
        assert card_proj.card_type == "scion_project_creation"
        assert card_proj.metadata["hub_url"] == "https://scion.example.com"
        assert card_proj.metadata["stage_entry_point"] == "stage1_direct"
        assert card_proj.metadata["campaign_seed_absent_reason"] is None
        assert card_proj.badges[0].label == "Input Required (1 missing)"
        assert card_proj.badges[0].variant == "red"
        assert (
            "120h compute / 3w wall-clock" in card_proj.metadata["canonical_directive"]
        )
        assert (
            "Excluded modalities: PROTAC" in card_proj.metadata["canonical_directive"]
        )
        assert "Known liabilities: hERG" in card_proj.metadata["canonical_directive"]
        assert "ACTION REQUIRED" in card_proj.content_markdown
        assert any(
            a.action_id == "open_scion_hub_ui"
            and a.command_snippet.endswith(
                "/projects/11111111-2222-4333-8444-555555555555"
            )
            for a in card_proj.actions
        )
        # Render both HTML and Markdown cleanly
        rendered_html = A2UIRenderer.render_html(card_proj)
        assert "Kinase Program" in rendered_html
        assert "gemini-cli" in rendered_html
        rendered_md = A2UIRenderer.render_markdown(card_proj)
        assert "Kinase Program" in rendered_md

        # 4. Invalid policy, seed_mode, and non-https hub_url fail closed
        with pytest.raises(ValueError, match="sponsor_gate_policy"):
            A2UICardFactory.create_dde_campaign_bootstrap_card(
                program_slug="p",
                program_directive="d",
                sponsor_gate_policy="strict",
                hub_url="https://hub.example.org",
            )
        with pytest.raises(ValueError, match="seed_mode"):
            A2UICardFactory.create_dde_campaign_bootstrap_card(
                program_slug="p",
                program_directive="d",
                seed_mode="unknown-mode",
                hub_url="https://hub.example.org",
            )
        with pytest.raises(platform_config.OaseHubConfigInvalid):
            A2UICardFactory.create_dde_campaign_bootstrap_card(
                program_slug="p",
                program_directive="d",
                hub_url="http://hub.example.org",
            )

        # Ensure module constants remain well-formed
        assert a2ui.SPONSOR_GATE_POLICIES == (
            "manual",
            "pre-authorized",
            "budget-gated",
        )
        assert surface_envelope.ROSTER_STATES == (
            "Needs You",
            "Working",
            "Waiting",
            "Done",
            "Alert",
        )
        assert (
            mission_snapshot.build_mission_control_snapshot
            is build_mission_control_snapshot
        )
