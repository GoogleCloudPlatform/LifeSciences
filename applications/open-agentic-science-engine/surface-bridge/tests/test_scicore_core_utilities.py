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
"""Comprehensive offline pytest suite for core scicore utility modules."""

from __future__ import annotations

import email.message
import io
import json
import math
import os
import random
import stat
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scicore import (
    decision_record,
    economics_ledger,
    figure_waiver,
    hub_transport,
    numeric,
    oase_reads,
    platform_config,
    provenance,
    refusal,
    state_io,
    state_layout,
    timeouts,
    transient,
)

# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response for offline hub_transport tests."""

    def __init__(
        self,
        body: bytes | str,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self._buf = io.BytesIO(raw)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _make_http_error(
    url: str,
    code: int,
    body: bytes | str = b"",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    raw = body.encode("utf-8") if isinstance(body, str) else body
    return urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(raw))


def _sample_decision_entry(**overrides: Any) -> decision_record.DecisionEntry:
    defaults: dict[str, Any] = {
        "actor": decision_record.Actor(human="Dr. Ada", role="program_lead"),
        "subject": "CMPD-101",
        "decision": "Advance CMPD-101 to selectivity panel",
        "alternatives_rejected": (
            decision_record.RejectedAlternative(
                option="CMPD-102",
                because="Sub-micromolar hERG liability",
            ),
        ),
        "evidence": ("assay-run-42", {"assay": "IC50", "value_nm": 12.0}),
        "contingent_on": (
            decision_record.Contingency(
                capability="cryo_em_solver",
                tool="solver-v2",
                version="2.0",
            ),
        ),
        "system_recommended": "Advance CMPD-101",
        "human_overrode": False,
    }
    defaults.update(overrides)
    return decision_record.DecisionEntry(**defaults)


# ===========================================================================
# 1. scicore.state_io & scicore.state_layout
# ===========================================================================


class TestStateIO:
    def test_utc_now_is_iso_utc(self) -> None:
        stamp = state_io.utc_now()
        assert stamp.endswith("+00:00")
        assert "T" in stamp

    def test_check_write_scope_rules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "program-state" / "state.json"

        # Unset scope is unrestricted.
        monkeypatch.delenv(state_io.SCOPE_ENV, raising=False)
        state_io.check_write_scope(target)

        # Unknown scope fails closed.
        monkeypatch.setenv(state_io.SCOPE_ENV, "unknown_scope")
        with pytest.raises(state_io.WriteScopeViolation, match="not one of"):
            state_io.check_write_scope(target)

        # Task scope without SCICORE_TASK_SCRATCH may write nowhere.
        monkeypatch.setenv(state_io.SCOPE_ENV, "task")
        monkeypatch.delenv(state_io.SCRATCH_ENV, raising=False)
        with pytest.raises(
            state_io.WriteScopeViolation, match="no SCICORE_TASK_SCRATCH"
        ):
            state_io.check_write_scope(target)

        # Task scope with scratch may write inside scratch only.
        scratch = tmp_path / "scratch" / "task-1"
        scratch.mkdir(parents=True)
        monkeypatch.setenv(state_io.SCRATCH_ENV, str(scratch))
        state_io.check_write_scope(scratch / "out.json")
        with pytest.raises(state_io.WriteScopeViolation, match="only inside"):
            state_io.check_write_scope(target)

        # Campaign and stage scopes both block writes into another campaign's namespace.
        for scoped in ("campaign", "stage"):
            monkeypatch.setenv(state_io.SCOPE_ENV, scoped)
            monkeypatch.setenv(state_io.CAMPAIGN_ENV, "camp-a")
            monkeypatch.delenv("OASE_CAMPAIGN_ID", raising=False)
            own_path = tmp_path / "program-state" / "campaigns" / "camp-a" / "x.json"
            other_path = tmp_path / "program-state" / "campaigns" / "camp-b" / "x.json"
            state_io.check_write_scope(own_path)
            state_io.check_write_scope(target)
            with pytest.raises(state_io.WriteScopeViolation, match="camp-b"):
                state_io.check_write_scope(other_path)

            # Undeclared campaign ID still blocks campaign namespace writes.
            monkeypatch.delenv(state_io.CAMPAIGN_ENV, raising=False)
            with pytest.raises(state_io.WriteScopeViolation, match=r"\(undeclared\)"):
                state_io.check_write_scope(other_path)

        # Franchise scope spans all campaigns and allows cross-campaign writes.
        monkeypatch.setenv(state_io.SCOPE_ENV, "franchise")
        state_io.check_write_scope(other_path)

    def test_exclusive_lock_reentrant_and_cross_thread(self, tmp_path: Path) -> None:
        store = tmp_path / "dir" / "store.json"
        with state_io.exclusive_lock(store):
            with state_io.exclusive_lock(store):
                assert (tmp_path / "dir" / "store.json.lock").exists()

        events: list[str] = []
        entered = threading.Event()

        def worker() -> None:
            entered.wait(timeout=2.0)
            with state_io.exclusive_lock(store):
                events.append("worker_acquired")

        t = threading.Thread(target=worker)
        t.start()
        with state_io.exclusive_lock(store):
            events.append("main_acquired")
            entered.set()
            time.sleep(0.05)
            events.append("main_releasing")
        t.join(timeout=5.0)
        assert events == ["main_acquired", "main_releasing", "worker_acquired"]

    def test_holds_store_lock_decorator(self, tmp_path: Path) -> None:
        class _Store:
            def __init__(self, p: Path) -> None:
                self.path = p

            @state_io.holds_store_lock("path")
            def bump(self, delta: int) -> int:
                doc = state_io.read_state(self.path, default={"n": 0})
                val = doc.payload["n"] + delta
                state_io.write_state(
                    self.path,
                    {"n": val},
                    schema_version=1,
                    written_by="test.store",
                )
                return val

        s = _Store(tmp_path / "counter.json")
        assert s.bump(3) == 3
        assert s.bump(4) == 7

    def test_meta_and_state_document_properties(self, tmp_path: Path) -> None:
        m = state_io.Meta(
            schema_version=2,
            written_by="unit",
            written_at="2026-01-01T00:00:00+00:00",
            migrated_from="bare_object",
        )
        d = m.to_dict()
        assert d["migrated_from"] == "bare_object"
        assert state_io.Meta.from_dict(d) == m

        m_plain = state_io.Meta.from_dict({})
        assert m_plain.schema_version == state_io.UNVERSIONED
        assert m_plain.written_by == "unknown"
        assert "migrated_from" not in m_plain.to_dict()

        p = tmp_path / "x.json"
        doc_bare = state_io.StateDocument({"a": 1}, m_plain, "bare_object", p)
        assert doc_bare.was_migrated is True
        assert doc_bare.is_declared is False

        doc_ver = state_io.StateDocument({"a": 1}, m, "meta_object", p)
        assert doc_ver.was_migrated is False
        assert doc_ver.is_declared is True

    def test_read_write_all_four_shapes_and_peek_meta(self, tmp_path: Path) -> None:
        # Absent file returns default.
        absent = tmp_path / "missing.json"
        doc = state_io.read_state(absent, default={"ok": True})
        assert doc.payload == {"ok": True}
        assert doc.meta.written_by == "(absent)"
        assert state_io.is_versioned(absent) is False

        # Shape 2: meta_object via write_state(dict).
        obj_file = tmp_path / "obj.json"
        state_io.write_state(
            obj_file, {"k": "v"}, schema_version=1, written_by="test.writer"
        )
        doc_obj = state_io.read_state(obj_file)
        assert doc_obj.shape == "meta_object"
        assert doc_obj.payload == {"k": "v"}
        assert doc_obj.meta.schema_version == 1
        assert state_io.is_versioned(obj_file) is True
        assert state_io.peek_meta(obj_file) == doc_obj.meta

        # Shape 1: wrapped via write_state(list).
        arr_file = tmp_path / "arr.json"
        state_io.write_state(
            arr_file, [1, 2, 3], schema_version=2, written_by="test.writer"
        )
        doc_arr = state_io.read_state(arr_file)
        assert doc_arr.shape == "wrapped"
        assert doc_arr.payload == [1, 2, 3]
        assert doc_arr.was_migrated is False
        assert state_io.is_versioned(arr_file) is True

        # Shape 3: bare_object (pre-schema-contract).
        bare_obj = tmp_path / "bare_obj.json"
        bare_obj.write_text('{"legacy": 1}\n', encoding="utf-8")
        doc_bo = state_io.read_state(bare_obj)
        assert doc_bo.shape == "bare_object"
        assert doc_bo.was_migrated is True
        assert doc_bo.meta.migrated_from == "bare_object"
        assert state_io.is_versioned(bare_obj) is False

        # Shape 4: bare_array (pre-schema-contract).
        bare_arr = tmp_path / "bare_arr.json"
        bare_arr.write_text("[10, 20]\n", encoding="utf-8")
        doc_ba = state_io.read_state(bare_arr)
        assert doc_ba.shape == "bare_array"
        assert doc_ba.was_migrated is True
        assert doc_ba.meta.migrated_from == "bare_array"

    def test_read_state_corruption_and_quarantine(self, tmp_path: Path) -> None:
        bad = tmp_path / "corrupt.json"
        bad.write_text("{not valid json", encoding="utf-8")

        with pytest.raises(state_io.StateCorruptionError, match="not parseable JSON"):
            state_io.read_state(bad)
        assert list(tmp_path.glob("corrupt.json.corrupt-*")) == []
        assert state_io.peek_meta(bad) is None
        assert state_io.is_versioned(bad) is False

        with pytest.raises(state_io.StateCorruptionError, match="Bytes preserved at"):
            state_io.read_state(bad, on_corrupt="quarantine")
        quarantined = list(tmp_path.glob("corrupt.json.corrupt-*"))
        assert len(quarantined) == 1
        assert quarantined[0].read_text(encoding="utf-8") == "{not valid json"

        # Invalid UTF-8 bytes also raise StateCorruptionError.
        bad_utf8 = tmp_path / "utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        with pytest.raises(state_io.StateCorruptionError):
            state_io.read_state(bad_utf8)

        # Bare top-level scalar is refused.
        scalar = tmp_path / "scalar.json"
        scalar.write_text("42\n", encoding="utf-8")
        with pytest.raises(state_io.StateCorruptionError, match="bare int"):
            state_io.read_state(scalar)

    def test_write_state_validation_and_tmp_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p = tmp_path / "s.json"
        with pytest.raises(ValueError, match="written_by is required"):
            state_io.write_state(p, {}, schema_version=1, written_by="   ")
        with pytest.raises(TypeError, match="must be an int"):
            state_io.write_state(p, {}, schema_version=True, written_by="w")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="starts at 1"):
            state_io.write_state(p, {}, schema_version=0, written_by="w")
        with pytest.raises(ValueError, match="reserved key"):
            state_io.write_state(p, {"_meta": {}}, schema_version=1, written_by="w")
        with pytest.raises(TypeError, match="dict or a list"):
            state_io.write_state(p, "nope", schema_version=1, written_by="w")

        def fail_replace(_src: str, _dst: os.PathLike[str] | str) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            state_io.write_state(p, {"a": 1}, schema_version=1, written_by="w")
        assert list(tmp_path.glob(".*.tmp")) == []

    def test_update_state_migration_and_concurrency(self, tmp_path: Path) -> None:
        legacy = tmp_path / "legacy.json"
        legacy.write_text('{"count": 1}\n', encoding="utf-8")
        state_io.update_state(
            legacy,
            lambda d: {"count": d["count"] + 1},
            schema_version=1,
            written_by="migrator",
        )
        doc = state_io.read_state(legacy)
        assert doc.payload == {"count": 2}
        assert doc.meta.migrated_from == "bare_object"

        shared = tmp_path / "concurrent.json"
        errors: list[BaseException] = []

        def inc() -> None:
            try:
                for _ in range(10):
                    state_io.update_state(
                        shared,
                        lambda d: {"n": (d or {"n": 0})["n"] + 1},
                        schema_version=1,
                        written_by="worker",
                        default={"n": 0},
                    )
            except BaseException as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [threading.Thread(target=inc) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert not errors
        assert state_io.read_state(shared).payload == {"n": 40}

    def test_atomic_write_text_json_and_export(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        txt = tmp_path / "sub" / "hello.txt"
        state_io.atomic_write_text(txt, "hello world\n")
        assert txt.read_text(encoding="utf-8") == "hello world\n"

        exp = tmp_path / "ro-crate-metadata.json"
        state_io.write_export(exp, {"@context": "https://example.org/crate"})
        loaded = json.loads(exp.read_text(encoding="utf-8"))
        assert "_meta" not in loaded
        assert loaded["@context"] == "https://example.org/crate"

        monkeypatch.setattr(
            os, "replace", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("boom"))
        )
        with pytest.raises(OSError, match="boom"):
            state_io.atomic_write_json(tmp_path / "fail.json", {"x": 1})
        assert list(tmp_path.glob(".*.tmp")) == []

    def test_changed_keys_and_merge_keys(self, tmp_path: Path) -> None:
        changes, removed = state_io.changed_keys(None, {"a": 1, "b": 2})
        assert changes == {"a": 1, "b": 2}
        assert removed == []

        changes, removed = state_io.changed_keys(
            {"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 99, "d": 4}
        )
        assert changes == {"b": 99, "d": 4}
        assert removed == ["c"]

        p = tmp_path / "merged.json"
        with pytest.raises(TypeError, match="must be a dict"):
            state_io.merge_keys(p, ["bad"], schema_version=1, written_by="w")  # type: ignore[arg-type]

        res1 = state_io.merge_keys(
            p, {"a": 1, "b": 2}, schema_version=1, written_by="w1"
        )
        assert res1 == {"a": 1, "b": 2}
        res2 = state_io.merge_keys(
            p, {"c": 3}, removed=["a"], schema_version=1, written_by="w2"
        )
        assert res2 == {"b": 2, "c": 3}

        arr_p = tmp_path / "array_store.json"
        state_io.write_state(arr_p, [1, 2], schema_version=1, written_by="w")
        with pytest.raises(state_io.StateCorruptionError, match="needs an object"):
            state_io.merge_keys(arr_p, {"k": 1}, schema_version=1, written_by="w")

    def test_append_jsonl_and_read_jsonl(self, tmp_path: Path) -> None:
        log = tmp_path / "events.jsonl"
        assert state_io.read_jsonl(log) == []

        with pytest.raises(TypeError, match="dict record"):
            state_io.append_jsonl(log, ["bad"], schema_version=1, written_by="w")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="reserved key"):
            state_io.append_jsonl(log, {"_meta": {}}, schema_version=1, written_by="w")
        with pytest.raises(ValueError, match="written_by"):
            state_io.append_jsonl(log, {"e": 1}, schema_version=1, written_by="")
        with pytest.raises(ValueError, match="schema_version"):
            state_io.append_jsonl(log, {"e": 1}, schema_version=0, written_by="w")
        with pytest.raises(ValueError, match="schema_version"):
            state_io.append_jsonl(log, {"e": 1}, schema_version=True, written_by="w")  # type: ignore[arg-type]

        state_io.append_jsonl(log, {"seq": 1}, schema_version=1, written_by="w")
        state_io.append_jsonl(log, {"seq": 2}, schema_version=1, written_by="w")
        assert state_io.read_jsonl(log) == [{"seq": 1}, {"seq": 2}]

        # Torn final line without newline raises StateCorruptionError.
        torn = tmp_path / "torn.jsonl"
        torn.write_text('{"_meta":{},"a":1}', encoding="utf-8")
        with pytest.raises(state_io.StateCorruptionError, match="torn final line"):
            state_io.read_jsonl(torn)

        # Invalid JSON line raises StateCorruptionError.
        bad_json = tmp_path / "bad_json.jsonl"
        bad_json.write_text("{bad}\n", encoding="utf-8")
        with pytest.raises(state_io.StateCorruptionError, match="not JSON"):
            state_io.read_jsonl(bad_json)

        # Missing _meta raises StateCorruptionError.
        no_meta = tmp_path / "no_meta.jsonl"
        no_meta.write_text('{"a": 1}\n', encoding="utf-8")
        with pytest.raises(
            state_io.StateCorruptionError, match="not an append_jsonl record"
        ):
            state_io.read_jsonl(no_meta)


class TestStateLayout:
    def test_store_properties_and_layout_basics(self, tmp_path: Path) -> None:
        assert state_layout.STORES["decisions.jsonl"].dirname == "program-state"
        assert state_layout.STORES["task_routing_history.json"].dirname == "logs"
        assert state_layout.STORES["compendium_{key}"].dirname == "exports"
        assert state_layout.STORES["compendium_{key}"].is_template is True
        assert state_layout.STORES["decisions.jsonl"].is_template is False

        with pytest.raises(ValueError, match="requires a root"):
            state_layout.StateLayout("")
        with pytest.raises(ValueError, match="campaign id"):
            state_layout.StateLayout(tmp_path, campaign_id="../escape")

        lay = state_layout.StateLayout(tmp_path)
        assert lay.record_dir == tmp_path / "program-state"
        assert lay.exhaust_dir == tmp_path / "logs"
        assert lay.export_dir == tmp_path / "exports"
        assert lay.task_scratch_dir("task-01") == tmp_path / "scratch" / "task-01"
        lay_scoped = state_layout.StateLayout(tmp_path, campaign_id="  camp-01  ")
        assert lay_scoped.campaign_id == "camp-01"
        assert (
            lay_scoped.path("decisions.jsonl")
            == tmp_path / "program-state" / "campaigns" / "camp-01" / "decisions.jsonl"
        )
        with pytest.raises(ValueError, match="not a safe directory name"):
            lay.task_scratch_dir("../bad")

    def test_campaign_discovery_and_scope_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(state_layout.CAMPAIGN_ENV, raising=False)
        monkeypatch.delenv(state_layout.SCICORE_CAMPAIGN_ENV, raising=False)
        lay = state_layout.StateLayout(tmp_path)

        # No campaigns directory yet.
        assert lay.list_campaigns() == []
        assert lay.resolve_campaign_scope() is None
        with pytest.raises(state_layout.CampaignScopedStore):
            lay.resolve_campaign_scope(required=True)

        # One valid campaign + one ignored dot-dir + one regular file.
        croot = tmp_path / "program-state" / "campaigns"
        (croot / "camp-alpha").mkdir(parents=True)
        (croot / ".hidden").mkdir()
        (croot / "readme.txt").write_text("hi", encoding="utf-8")
        assert lay.list_campaigns() == ["camp-alpha"]
        assert lay.resolve_campaign_scope() == "camp-alpha"

        # Two campaigns -> ambiguous unless explicit or env supplied.
        (croot / "camp-beta").mkdir()
        assert lay.list_campaigns() == ["camp-alpha", "camp-beta"]
        with pytest.raises(state_layout.AmbiguousCampaignScopeError):
            lay.resolve_campaign_scope()
        assert lay.resolve_campaign_scope("camp-beta") == "camp-beta"

        monkeypatch.setenv(state_layout.SCICORE_CAMPAIGN_ENV, "camp-alpha")
        assert lay.resolve_campaign_scope() == "camp-alpha"
        monkeypatch.setenv(state_layout.CAMPAIGN_ENV, "camp-beta")
        assert lay.resolve_campaign_scope() == "camp-beta"

    def test_path_campaign_path_instance_path_and_resolve_store_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(state_layout.CAMPAIGN_ENV, raising=False)
        monkeypatch.delenv(state_layout.SCICORE_CAMPAIGN_ENV, raising=False)
        lay = state_layout.StateLayout(tmp_path)

        # Unknown and template errors on path().
        with pytest.raises(KeyError, match="not a declared store"):
            lay.path("nonexistent.json")
        with pytest.raises(KeyError, match="is a template"):
            lay.path("assay_scorecard_{key}.json")

        # Franchise and stage paths without campaigns.
        assert (
            lay.path("decisions.jsonl")
            == tmp_path / "program-state" / "decisions.jsonl"
        )
        assert (
            lay.path("active_session.json")
            == tmp_path / "program-state" / "active_session.json"
        )
        assert (
            lay.path("task_routing_history.json")
            == tmp_path / "logs" / "task_routing_history.json"
        )

        # Campaign-scoped store refuses project-level path().
        with pytest.raises(state_layout.CampaignScopedStore):
            lay.path("liability-tracker.json")
        assert (
            lay.path("liability-tracker.json", campaign_id="camp-1")
            == tmp_path
            / "program-state"
            / "campaigns"
            / "camp-1"
            / "liability-tracker.json"
        )
        assert (
            lay.path("task_routing_history.json", campaign_id="camp-1")
            == tmp_path
            / "program-state"
            / "campaigns"
            / "camp-1"
            / "logs"
            / "task_routing_history.json"
        )

        # campaign_path() checks.
        with pytest.raises(KeyError, match="not a declared store"):
            lay.campaign_path("unknown.json", "camp-1")
        with pytest.raises(KeyError, match="not campaign-scoped"):
            lay.campaign_path("decisions.jsonl", "camp-1")
        assert (
            lay.campaign_path("indication.json", "camp-1")
            == tmp_path / "program-state" / "campaigns" / "camp-1" / "indication.json"
        )

        # instance_path() checks.
        with pytest.raises(KeyError, match="not a declared templated store"):
            lay.instance_path("decisions.jsonl", "s1")
        with pytest.raises(ValueError, match="not a safe file-name part"):
            lay.instance_path("assay_scorecard_{key}.json", "../escape")
        assert (
            lay.instance_path("assay_scorecard_{key}.json", "stage1")
            == tmp_path / "program-state" / "assay_scorecard_stage1.json"
        )
        assert (
            lay.instance_path("compendium_{key}", "v1", campaign_id="camp-1")
            == tmp_path
            / "program-state"
            / "campaigns"
            / "camp-1"
            / "exports"
            / "compendium_v1"
        )

        # Multi-campaign ambiguity on stage non-exhaust stores, while exhaust still resolves.
        croot = tmp_path / "program-state" / "campaigns"
        (croot / "c1").mkdir(parents=True)
        (croot / "c2").mkdir(parents=True)
        with pytest.raises(state_layout.AmbiguousCampaignScopeError):
            lay.path("active_session.json")
        with pytest.raises(state_layout.AmbiguousCampaignScopeError):
            lay.instance_path("assay_scorecard_{key}.json", "s1")
        assert (
            lay.path("task_routing_history.json")
            == tmp_path / "logs" / "task_routing_history.json"
        )

        # resolve_store_path() checks.
        with pytest.raises(KeyError, match="not a declared store"):
            lay.resolve_store_path("nope.json")
        with pytest.raises(KeyError, match="is a template; pass key="):
            lay.resolve_store_path(
                "reproducibility_manifest_{key}.json", campaign_id="c1"
            )
        assert (
            lay.resolve_store_path("indication.json", campaign_id="c1")
            == tmp_path / "program-state" / "campaigns" / "c1" / "indication.json"
        )
        assert (
            lay.resolve_store_path(
                "reproducibility_manifest_{key}.json", campaign_id="c1", key="r1"
            )
            == tmp_path
            / "program-state"
            / "campaigns"
            / "c1"
            / "reproducibility_manifest_r1.json"
        )
        # Single-root layout with no campaigns resolves franchise store at root.
        lay_clean = state_layout.StateLayout(tmp_path / "clean")
        assert (
            lay_clean.resolve_store_path("decisions.jsonl")
            == tmp_path / "clean" / "program-state" / "decisions.jsonl"
        )

    def test_layout_for_store_path_retain_and_promote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(state_layout.CAMPAIGN_ENV, raising=False)
        monkeypatch.delenv(state_layout.SCICORE_CAMPAIGN_ENV, raising=False)
        monkeypatch.delenv(state_io.SCOPE_ENV, raising=False)

        override_root = tmp_path / "override"
        monkeypatch.setenv(state_layout.ROOT_ENV, str(override_root))
        assert state_layout.layout_for(tmp_path / "ignored").root == override_root
        assert state_layout.store_path(tmp_path / "ignored", "decisions.jsonl") == str(
            override_root / "program-state" / "decisions.jsonl"
        )

        # retain() checks.
        with pytest.raises(ValueError, match="only exhaust is pruned"):
            state_layout.retain([1, 2], "decisions.jsonl")
        entries_no_limit = list(range(10))
        assert (
            state_layout.retain(entries_no_limit, "dev_mock_audit_report.md")
            == entries_no_limit
        )
        entries_small = list(range(10))
        assert (
            state_layout.retain(entries_small, "task_routing_reassessment_log.json")
            == entries_small
        )
        entries_big = list(range(80))
        pruned = state_layout.retain(entries_big, "task_routing_reassessment_log.json")
        assert pruned == list(range(30, 80))

        # promote() checks.
        scratch = tmp_path / "scratch" / "t1" / "draft.json"
        dest = tmp_path / "program-state" / "promoted.json"
        state_io.write_state(scratch, {"val": 42}, schema_version=1, written_by="task1")

        monkeypatch.setenv(state_io.SCOPE_ENV, "task")
        with pytest.raises(state_io.WriteScopeViolation, match="cannot promote"):
            state_layout.promote(scratch, dest, promoted_by="t1", schema_version=1)

        monkeypatch.setenv(state_io.SCOPE_ENV, "bogus")
        with pytest.raises(state_io.WriteScopeViolation, match="unknown scope"):
            state_layout.promote(scratch, dest, promoted_by="lead", schema_version=1)

        monkeypatch.setenv(state_io.SCOPE_ENV, "stage")
        with pytest.raises(ValueError, match="requires promoted_by"):
            state_layout.promote(scratch, dest, promoted_by="  ", schema_version=1)
        with pytest.raises(FileNotFoundError, match="nothing to promote"):
            state_layout.promote(
                tmp_path / "absent.json", dest, promoted_by="lead", schema_version=1
            )

        out = state_layout.promote(
            scratch, dest, promoted_by="stage-mgr", schema_version=1
        )
        assert out == dest
        promoted_doc = state_io.read_state(dest)
        assert promoted_doc.payload == {"val": 42}
        assert promoted_doc.meta.written_by == "promoted by stage-mgr from draft.json"


# ===========================================================================
# 2. scicore.decision_record
# ===========================================================================


class TestDecisionRecord:
    def test_relays_in_and_assessment_duck_typing(self) -> None:
        class _FakeAssessment:
            def __init__(self, relay: str | None) -> None:
                self.provenance = provenance.Provenance(
                    method=provenance.Method.HEURISTIC,
                    tool="2d_sim",
                    approximation="Morgan fingerprint Tanimoto",
                    degraded_from="3d_docking" if relay else None,
                    mandatory_relay=relay,
                )

            def to_dict(self) -> dict[str, Any]:
                return {
                    "quantity": "binding_score",
                    "value": 0.72,
                    "provenance": self.provenance.to_dict(),
                }

        relay_a = "2D similarity stood in for 3D docking; treat rank as provisional."
        relay_b = "Regex screen stood in for judge model."
        items = [
            _FakeAssessment(relay_a),
            {"quantity": "q2", "provenance": {"mandatory_relay": None}},
            {"quantity": "q3", "provenance": {"mandatory_relay": relay_a}},
            {"quantity": "q4", "provenance": {"mandatory_relay": relay_b}},
        ]
        assert decision_record.relays_in(items) == [relay_a, relay_b]
        assert decision_record.collect_degradation_relays(items) == [relay_a, relay_b]

        with pytest.raises(TypeError, match="Assessment objects"):
            decision_record.relays_in([123])
        with pytest.raises(TypeError, match="readable provenance mapping"):
            decision_record.relays_in([{"quantity": "q", "provenance": "bad"}])
        with pytest.raises(ValueError, match="not non-empty text"):
            decision_record.relays_in(
                [{"quantity": "q", "provenance": {"mandatory_relay": True}}]
            )
        with pytest.raises(ValueError, match="not non-empty text"):
            decision_record.relays_in(
                [{"quantity": "q", "provenance": {"mandatory_relay": "  "}}]
            )

    def test_decision_entry_validation_and_degradation_relays(self) -> None:
        relay = "Fallback heuristic used instead of FEP."
        assessment = {
            "quantity": "ddG",
            "provenance": {
                "tool": "mmgbsa",
                "degraded_from": "fep",
                "mandatory_relay": relay,
            },
        }

        # Missing mandatory relay raises UnsurfacedDegradationRelay.
        with pytest.raises(decision_record.UnsurfacedDegradationRelay) as exc_info:
            _sample_decision_entry(supporting_assessments=(assessment,))
        assert exc_info.value.REASON == "UNSURFACED_DEGRADATION_RELAY"
        assert "UNSURFACED_DEGRADATION_RELAY" in str(exc_info.value)

        # Surfacing the exact relay succeeds and exposes active_relays.
        ok = _sample_decision_entry(
            supporting_assessments=(assessment,),
            degradation_relays=(relay,),
        )
        assert ok.active_relays == (relay,)

        # Asserting an unbacked relay fails.
        with pytest.raises(ValueError, match="no supporting assessment carries"):
            _sample_decision_entry(degradation_relays=("invented relay",))

        # Validation error branches on DecisionEntry fields.
        with pytest.raises(TypeError, match="must be an Actor"):
            _sample_decision_entry(actor="Dr. Ada")
        with pytest.raises(TypeError, match="human_overrode must be True or False"):
            _sample_decision_entry(human_overrode=1)
        with pytest.raises(TypeError, match="RejectedAlternative"):
            _sample_decision_entry(alternatives_rejected=("bad",))
        with pytest.raises(TypeError, match="Contingency"):
            _sample_decision_entry(contingent_on=("bad",))
        with pytest.raises(ValueError, match="empty mapping"):
            _sample_decision_entry(evidence=({},))
        with pytest.raises(TypeError, match="text or a mapping"):
            _sample_decision_entry(evidence=(123,))
        with pytest.raises(ValueError, match="nothing recorded that was overridden"):
            _sample_decision_entry(system_recommended=None, human_overrode=True)
        with pytest.raises(ValueError, match="override_rationale"):
            _sample_decision_entry(
                system_recommended="Hold",
                human_overrode=True,
                override_rationale=None,
            )
        overridden = _sample_decision_entry(
            system_recommended="Hold",
            human_overrode=True,
            override_rationale="Fresh PK data cleared liability",
        )
        roundtrip = decision_record.DecisionEntry.from_dict(overridden.to_dict())
        assert roundtrip == overridden

        with pytest.raises(ValueError, match="missing"):
            decision_record.DecisionEntry.from_dict({"subject": "X"})

    def test_decision_record_append_supersede_get_and_tamper_detection(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="requires a path"):
            decision_record.DecisionRecord("")

        rec_path = tmp_path / "program-state" / "decisions.jsonl"
        rec = decision_record.DecisionRecord(str(rec_path))
        assert rec.rows() == []
        assert rec.entries() == []
        assert rec.live_rows() == []

        with pytest.raises(TypeError, match="takes a DecisionEntry"):
            rec.append({"not": "entry"})  # type: ignore[arg-type]

        e1 = _sample_decision_entry(subject="CMPD-1")
        r1 = rec.append(e1)
        assert r1["seq"] == 1
        assert r1["prev_hash"] == decision_record.GENESIS_HASH
        assert rec.get(r1["entry_id"]) == r1

        with pytest.raises(KeyError, match="no decision"):
            rec.get("D-0000000000000000")

        with pytest.raises(KeyError, match="not in the record"):
            rec.append(_sample_decision_entry(supersedes=("D-doesnotexist",)))

        e2 = _sample_decision_entry(
            subject="CMPD-1",
            decision="Supersede with updated potency",
            supersedes=(r1["entry_id"],),
        )
        r2 = rec.append(e2)
        assert r2["seq"] == 2
        assert r2["prev_hash"] == r1["entry_hash"]
        assert rec.superseded_ids() == {r1["entry_id"]}
        assert [r["entry_id"] for r in rec.live_rows()] == [r2["entry_id"]]
        assert len(rec.entries()) == 2

        # Tamper case 1: edit entry content -> entry_hash mismatch.
        orig_lines = rec_path.read_text(encoding="utf-8").splitlines()
        tampered = json.loads(orig_lines[0])
        tampered["entry"]["decision"] = "Silently edited"
        rec_path.write_text(
            json.dumps(tampered) + "\n" + orig_lines[1] + "\n", encoding="utf-8"
        )
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="entry_hash"
        ):
            rec.rows()

        # Tamper case 2: broken prev_hash.
        tampered2 = json.loads(orig_lines[1])
        tampered2["prev_hash"] = "f" * 64
        rec_path.write_text(
            orig_lines[0] + "\n" + json.dumps(tampered2) + "\n", encoding="utf-8"
        )
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="chain broken"
        ):
            rec.rows()

        # Tamper case 3: wrong seq (even with recomputed hash).
        bad_seq = json.loads(orig_lines[0])
        bad_seq["seq"] = 99
        body = {k: bad_seq[k] for k in ("schema_version", "seq", "ts", "entry")}
        h = decision_record._chain_hash(decision_record.GENESIS_HASH, body)
        bad_seq["entry_hash"] = h
        bad_seq["entry_id"] = decision_record.entry_id_for(h)
        rec_path.write_text(json.dumps(bad_seq) + "\n", encoding="utf-8")
        with pytest.raises(decision_record.CorruptDecisionRecordError, match="seq 99"):
            rec.rows()

        # Tamper case 4: mismatched entry_id.
        bad_id = json.loads(orig_lines[0])
        bad_id["entry_id"] = "D-wrong"
        rec_path.write_text(json.dumps(bad_id) + "\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="entry_id"
        ):
            rec.rows()

        # Tamper case 5: entry fails schema/relay validation even with valid chain hash.
        bad_entry = json.loads(orig_lines[0])
        bad_entry["entry"]["subject"] = ""
        body_e = {k: bad_entry[k] for k in ("schema_version", "seq", "ts", "entry")}
        h_e = decision_record._chain_hash(decision_record.GENESIS_HASH, body_e)
        bad_entry["entry_hash"] = h_e
        bad_entry["entry_id"] = decision_record.entry_id_for(h_e)
        rec_path.write_text(json.dumps(bad_entry) + "\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="invalid entry"
        ):
            rec.rows()

        # Tamper case 6: blank line and malformed JSON.
        rec_path.write_text("\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="blank line"
        ):
            rec.rows()
        rec_path.write_text("{not-json\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CorruptDecisionRecordError, match="not JSON"
        ):
            rec.rows()

    def test_capability_registry_and_resurrection_candidates(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(decision_record.CapabilityRegistryError, match="required"):
            decision_record.load_capability_registry("")
        with pytest.raises(
            decision_record.CapabilityRegistryError, match="no capability"
        ):
            decision_record.load_capability_registry(str(tmp_path / "missing.toml"))

        bad_toml = tmp_path / "bad.toml"
        bad_toml.write_text("[[capability]\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CapabilityRegistryError, match="not valid TOML"
        ):
            decision_record.load_capability_registry(str(bad_toml))

        no_caps = tmp_path / "nocaps.toml"
        no_caps.write_text("[other]\nx = 1\n", encoding="utf-8")
        with pytest.raises(
            decision_record.CapabilityRegistryError, match="no \\[\\[capability"
        ):
            decision_record.load_capability_registry(str(no_caps))

        missing_fields = tmp_path / "missing_fields.toml"
        missing_fields.write_text('[[capability]]\nid = "only_id"\n', encoding="utf-8")
        with pytest.raises(
            decision_record.CapabilityRegistryError, match="without id or status"
        ):
            decision_record.load_capability_registry(str(missing_fields))

        dup_caps = tmp_path / "dup.toml"
        dup_caps.write_text(
            '[[capability]]\nid = "c1"\nstatus = "REAL"\n'
            '[[capability]]\nid = "c1"\nstatus = "REAL"\n',
            encoding="utf-8",
        )
        with pytest.raises(
            decision_record.CapabilityRegistryError, match="appears twice"
        ):
            decision_record.load_capability_registry(str(dup_caps))

        reg = tmp_path / "capabilities.toml"
        reg.write_text(
            '[[capability]]\nid = "cap_real"\nstatus = "REAL"\nmodule = "m1"\nreal_tool = "tool1"\n'
            '[[capability]]\nid = "cap_heur"\nstatus = "HEURISTIC"\nmodule = "m2"\n'
            '[[capability]]\nid = "cap_unavail"\nstatus = "UNAVAILABLE"\n',
            encoding="utf-8",
        )

        rec = decision_record.DecisionRecord(str(tmp_path / "decisions.jsonl"))
        # No contingencies -> skipped.
        rec.append(_sample_decision_entry(subject="NO-CONT", contingent_on=()))
        # Superseded contingent entry -> counted in superseded_skipped.
        sup = rec.append(
            _sample_decision_entry(
                subject="REV",
                contingent_on=(decision_record.Contingency("cap_real"),),
            )
        )
        # REVIVABLE (supersedes sup).
        rec.append(
            _sample_decision_entry(
                subject="REV",
                contingent_on=(decision_record.Contingency("cap_real"),),
                supersedes=(sup["entry_id"],),
            )
        )
        # PARTIALLY_UNBLOCKED.
        rec.append(
            _sample_decision_entry(
                subject="PARTIAL",
                contingent_on=(
                    decision_record.Contingency("cap_real"),
                    decision_record.Contingency("cap_heur"),
                ),
            )
        )
        # STILL_BLOCKED.
        rec.append(
            _sample_decision_entry(
                subject="BLOCKED",
                contingent_on=(decision_record.Contingency("cap_unavail"),),
            )
        )
        # UNRESOLVABLE (unknown id dominates even when another is REAL).
        rec.append(
            _sample_decision_entry(
                subject="UNKNOWN",
                contingent_on=(
                    decision_record.Contingency("cap_real"),
                    decision_record.Contingency("cap_missing"),
                ),
            )
        )

        report = decision_record.resurrection_candidates(rec, str(reg))
        assert report["requires_team_decision"] is True
        assert report["superseded_skipped"] == 1
        assert [c["subject"] for c in report["revivable"]] == ["REV"]
        assert [c["subject"] for c in report["partially_unblocked"]] == ["PARTIAL"]
        assert [c["subject"] for c in report["still_blocked"]] == ["BLOCKED"]
        assert [c["subject"] for c in report["unresolvable"]] == ["UNKNOWN"]

        filtered = decision_record.resurrection_candidates(
            rec, str(reg), subjects=["PARTIAL"]
        )
        assert [c["subject"] for c in filtered["partially_unblocked"]] == ["PARTIAL"]
        assert filtered["revivable"] == []
        assert filtered["superseded_skipped"] == 0


# ===========================================================================
# 3. scicore.transient
# ===========================================================================


class TestTransient:
    def test_retry_policy_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for var in (
            transient.ENV_BASE,
            transient.ENV_CAP,
            transient.ENV_ATTEMPTS,
            transient.ENV_PAUSE,
            transient.ENV_RESUME_BACKOFF,
            transient.ENV_CONTENT_BLOCK_REASKS,
        ):
            monkeypatch.delenv(var, raising=False)

        default_pol = transient.RetryPolicy.from_env()
        assert default_pol.base_s == transient.DEFAULT_BASE_S
        assert default_pol.attempts_per_model == transient.DEFAULT_ATTEMPTS_PER_MODEL
        assert (
            default_pol.content_block_reasks == transient.DEFAULT_CONTENT_BLOCK_REASKS
        )

        monkeypatch.setenv(transient.ENV_BASE, "0.5")
        monkeypatch.setenv(transient.ENV_CAP, "30")
        monkeypatch.setenv(transient.ENV_ATTEMPTS, "3")
        monkeypatch.setenv(transient.ENV_PAUSE, "0")
        monkeypatch.setenv(transient.ENV_RESUME_BACKOFF, "15")
        monkeypatch.setenv(transient.ENV_CONTENT_BLOCK_REASKS, "1")
        custom = transient.RetryPolicy.from_env()
        assert custom == transient.RetryPolicy(
            base_s=0.5,
            backoff_cap_s=30.0,
            attempts_per_model=3,
            no_progress_pause_s=0.0,
            resume_backoff_s=15.0,
            content_block_reasks=1,
        )

        monkeypatch.setenv(transient.ENV_BASE, "not-a-float")
        with pytest.raises(ValueError, match="not a number"):
            transient.RetryPolicy.from_env()

        monkeypatch.setenv(transient.ENV_BASE, "1.0")
        monkeypatch.setenv(transient.ENV_ATTEMPTS, "0")
        with pytest.raises(ValueError, match="must be >= 1"):
            transient.RetryPolicy.from_env()

    def test_http_classification_and_safety_blocks(self) -> None:
        assert transient.classify_http(200) == transient.OK
        for code in (None, 408, 429, 499, 500, 502, 503, 504):
            assert transient.classify_http(code) == transient.TRANSIENT
        assert transient.classify_http(409, "Operation ABORTED") == transient.TRANSIENT
        assert transient.classify_http(409, "already exists") == transient.PERMANENT
        assert transient.classify_http(404, "model not found") == transient.FAILOVER
        assert (
            transient.classify_http(403, "aiplatform.endpoints.predict denied")
            == transient.FAILOVER
        )
        assert (
            transient.classify_http(400, "invalid json payload") == transient.PERMANENT
        )

        # Safety HTTP detection and IAM / schema guards.
        assert transient.is_safety_block_http(500, "blocked by safety filter") is False
        assert transient.is_safety_block_http(400, "") is False
        assert (
            transient.is_safety_block_http(
                403, "Permission aiplatform.endpoints.predict denied: safety filter"
            )
            is False
        )
        assert (
            transient.is_safety_block_http(
                400, "invalid json payload: max_output_tokens exceeded content policy"
            )
            is False
        )
        assert (
            transient.is_safety_block_http(
                400,
                "max_output_tokens note: PROHIBITED_CONTENT HARM_CATEGORY_DANGEROUS",
            )
            is True
        )
        assert (
            transient.is_safety_block_http(400, "Request blocked by safety filter")
            is True
        )
        assert (
            transient.classify_http(400, "Request violates usage policy")
            == transient.FAILOVER
        )
        assert transient.safety_block_reason(
            400, "Model Armor blocked the prompt"
        ).startswith("http_400:")
        assert transient.safety_block_reason(400, "plain bad request") is None

    def test_payload_classification_safety_reason_detail_and_post_gen(self) -> None:
        # Non-mapping payload.
        assert transient.classify_payload("not-a-dict") == transient.TRANSIENT
        assert transient.is_safety_block_payload(None) is False
        assert transient.is_post_generation_block("bad") is False
        assert "not JSON" in transient.payload_detail(None, "raw-text")

        # Anthropic shapes.
        anth_ok = {
            "content": [{"type": "text", "text": "Answer"}],
            "stop_reason": "end_turn",
            "usage": {"output_tokens": 12},
        }
        assert transient.classify_payload(anth_ok) == transient.OK
        assert transient.is_safety_block_payload(anth_ok) is False
        assert transient.safety_block_reason(200, payload=anth_ok) is None

        anth_refusal = {
            "content": [{"type": "text", "text": ""}],
            "stop_reason": "refusal",
            "usage": {"output_tokens": 25},
        }
        assert transient.classify_payload(anth_refusal) == transient.FAILOVER
        assert (
            transient.safety_block_reason(200, payload=anth_refusal)
            == "anthropic.stop_reason=refusal"
        )
        assert transient.is_post_generation_block(anth_refusal) is True
        assert "output_tokens=25" in transient.payload_detail(anth_refusal)

        anth_max = {
            "content": [{"type": "text", "text": "cut"}],
            "stop_reason": "max_tokens",
        }
        assert transient.classify_payload(anth_max) == transient.TRUNCATED_MAX_TOKENS
        assert (
            transient.classify_payload(anth_max, refuse_max_tokens=True)
            == transient.PERMANENT
        )

        anth_empty = {"content": [], "stop_reason": "end_turn"}
        assert transient.classify_payload(anth_empty) == transient.TRANSIENT

        # Gemini promptFeedback blockReason & safetyRatings.
        gem_pf_reason = {
            "promptFeedback": {
                "blockReason": "SAFETY",
                "blockReasonMessage": "Blocked input",
                "safetyRatings": [{"category": "HARM_CAT_A", "blocked": True}],
            },
            "candidates": [],
            "usageMetadata": {"candidatesTokenCount": 0},
        }
        assert transient.classify_payload(gem_pf_reason) == transient.FAILOVER
        assert (
            transient.safety_block_reason(200, payload=gem_pf_reason)
            == "promptFeedback.blockReason=SAFETY"
        )
        assert transient.is_post_generation_block(gem_pf_reason) is False
        detail_pf = transient.payload_detail(gem_pf_reason)
        assert "promptFeedback.blockReason=SAFETY (Blocked input)" in detail_pf
        assert "no candidates" in detail_pf

        gem_pf_ratings = {
            "promptFeedback": {
                "safetyRatings": [{"category": "HARM_CAT_B", "blocked": True}],
            },
            "candidates": [],
        }
        assert (
            transient.safety_block_reason(200, payload=gem_pf_ratings)
            == "promptFeedback.safetyRatings.blocked=['HARM_CAT_B']"
        )

        # Empty candidates without block -> TRANSIENT.
        assert transient.classify_payload({"candidates": []}) == transient.TRANSIENT

        # Candidate finishReason cases.
        gem_malformed = {
            "candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL", "content": {}}]
        }
        assert transient.classify_payload(gem_malformed) == transient.TRANSIENT

        gem_post_gen = {
            "candidates": [
                {
                    "finishReason": "SAFETY",
                    "finishMessage": "Filtered output",
                    "safetyRatings": [{"category": "HARM_CAT_C", "blocked": True}],
                    "content": {"parts": [{"text": "partial"}]},
                }
            ],
            "usageMetadata": {"candidatesTokenCount": 410},
        }
        assert transient.classify_payload(gem_post_gen) == transient.FAILOVER
        assert transient.is_post_generation_block(gem_post_gen) is True
        assert (
            transient.safety_block_reason(200, payload=gem_post_gen)
            == "candidate.safetyRatings.blocked=['HARM_CAT_C']"
        )
        detail_cand = transient.payload_detail(gem_post_gen)
        assert "finishMessage=Filtered output" in detail_cand
        assert "blocked_categories=['HARM_CAT_C']" in detail_cand
        assert "candidatesTokenCount=410" in detail_cand

        # Bool token count is rejected by is_post_generation_block.
        gem_bool_tok = {
            "candidates": [{"finishReason": "PROHIBITED_CONTENT"}],
            "usageMetadata": {"candidatesTokenCount": True},
        }
        assert transient.is_post_generation_block(gem_bool_tok) is False
        assert (
            transient.safety_block_reason(200, payload=gem_bool_tok)
            == "candidate.finishReason=PROHIBITED_CONTENT"
        )

        # finishReason == OTHER: empty visible text -> block; with text or inline media -> not block.
        gem_other_empty = {
            "candidates": [
                {
                    "finishReason": "OTHER",
                    "content": {"parts": [{"text": "thinking", "thought": True}]},
                }
            ]
        }
        assert transient.is_safety_block_payload(gem_other_empty) is True

        gem_other_media = {
            "candidates": [
                {
                    "finishReason": "OTHER",
                    "content": {
                        "parts": [
                            "ignored-non-mapping",
                            {"inlineData": {"data": "AAAA"}},
                        ]
                    },
                }
            ]
        }
        assert transient.is_safety_block_payload(gem_other_media) is False
        assert transient._has_blocked_safety_rating("not-a-mapping") is False

        gem_max = {
            "candidates": [
                {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "hi"}]}}
            ]
        }
        assert transient.classify_payload(gem_max) == transient.TRUNCATED_MAX_TOKENS
        assert (
            transient.classify_payload(gem_max, refuse_max_tokens=True)
            == transient.PERMANENT
        )

        gem_ok = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"text": "hello"}]}}
            ]
        }
        assert transient.classify_payload(gem_ok) == transient.OK

        gem_cont = {
            "candidates": [
                {
                    "finishReason": "CONTINUATION",
                    "continuationToken": "tok-1",
                    "content": {"parts": []},
                }
            ]
        }
        assert transient.classify_payload(gem_cont) == transient.OK

        gem_empty_stop = {
            "candidates": [{"finishReason": "STOP", "content": {"parts": []}}]
        }
        assert transient.classify_payload(gem_empty_stop) == transient.TRANSIENT

    def test_retry_after_backoff_clock_scope_and_helpers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # retry_after_s: int, float, negative clamped, non-finite rejected, HTTP-date, invalid, body retryDelay.
        assert transient.retry_after_s("", "5") == 5.0
        assert transient.retry_after_s("", "2.75") == 2.75
        assert transient.retry_after_s("", "-4") == 0.0
        assert transient.retry_after_s("", "inf") is None
        assert transient.retry_after_s("", "-inf") is None
        assert transient.retry_after_s("", "nan") is None
        assert transient.retry_after_s('{"retryDelay": "9s"}', "inf") == 9.0
        # Past HTTP-date clamps to 0.0; future HTTP-date returns positive seconds.
        assert transient.retry_after_s("", "Wed, 21 Oct 2020 07:28:00 GMT") == 0.0
        import datetime as _dt
        import email.utils as _eu

        future_hdr = _eu.format_datetime(
            _dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=120), usegmt=True
        )
        future_wait = transient.retry_after_s("", future_hdr)
        assert future_wait is not None and 60.0 < future_wait <= 125.0
        # Naive HTTP-date (no explicit timezone) treated as UTC.
        assert transient.retry_after_s("", "Wed, 21 Oct 2020 07:28:00") == 0.0
        assert transient.retry_after_s('{"retryDelay": "12.5s"}', "invalid") == 12.5
        assert transient.retry_after_s("plain error", None) is None

        # backoff_wait deterministic with seeded RNG.
        pol = transient.RetryPolicy(base_s=2.0, backoff_cap_s=10.0)
        w1 = transient.backoff_wait(1, pol, random.Random(42))
        assert 0.0 <= w1 <= 2.0
        w_capped = transient.backoff_wait(10, pol, random.Random(42))
        assert 0.0 <= w_capped <= 10.0
        assert (
            transient.backoff_wait(1, pol, random.Random(42), server_hint=15.0) == 10.0
        )
        assert transient.backoff_wait(1, pol, random.Random(42), server_hint=7.0) == 7.0
        assert (
            transient.backoff_wait(
                1,
                transient.RetryPolicy(base_s=0.0, backoff_cap_s=0.0),
                random.Random(1),
            )
            == 0.0
        )

        # Progress clock (isolate global _LAST_SUCCESS).
        monkeypatch.setattr(transient, "_LAST_SUCCESS", [100.0])
        transient.note_success(clock=lambda: 150.0)
        assert transient.seconds_without_success(120.0, clock=lambda: 180.0) == 30.0
        assert transient.seconds_without_success(170.0, clock=lambda: 180.0) == 10.0

        # Deferrable scope & carry across threads.
        assert transient.in_deferrable_scope() is False
        with transient.deferrable(True):
            assert transient.in_deferrable_scope() is True
            captured_true = transient.carry(transient.in_deferrable_scope)
            with transient.deferrable(False):
                assert transient.in_deferrable_scope() is False
                captured_false = transient.carry(transient.in_deferrable_scope)
            assert transient.in_deferrable_scope() is True
        assert transient.in_deferrable_scope() is False

        results: dict[str, bool] = {}

        def _run_carried() -> None:
            results["t"] = captured_true()
            results["f"] = captured_false()

        th = threading.Thread(target=_run_carried)
        th.start()
        th.join(timeout=5.0)
        assert results == {"t": True, "f": False}

        # RunPausedTransient & is_transient.
        paused = transient.RunPausedTransient("no model replied")
        assert isinstance(paused, BaseException)
        assert not isinstance(paused, Exception)
        assert paused.reason == "no model replied"
        assert transient.is_transient(paused) is True

        outer = RuntimeError("wrapper")
        outer.__cause__ = paused
        assert transient.is_transient(outer) is True
        assert transient.is_transient(ValueError("normal")) is False

        # Candidate stubs & summarize_attempts.
        assert transient.failover_candidates("reasoning", ["m1"]) == []
        assert transient.safety_failover_candidates("reasoning", "m1", ["m1"]) == []
        summary = json.loads(
            transient.summarize_attempts([{"i": i} for i in range(20)], limit=3)
        )
        assert summary == [{"i": 17}, {"i": 18}, {"i": 19}]


# ===========================================================================
# 4. scicore.economics_ledger
# ===========================================================================


class TestEconomicsLedger:
    def test_extract_host_and_format_bytes_human(self) -> None:
        assert economics_ledger.extract_host("") == "unknown-host"
        assert (
            economics_ledger.extract_host("https://HUB.Example.ORG:8443/api/v1")
            == "hub.example.org"
        )
        assert (
            economics_ledger.extract_host("scion.example.com/dav")
            == "scion.example.com"
        )
        assert economics_ledger.extract_host("///") == "unknown-host"

        assert economics_ledger.format_bytes_human(-5) == "0 B"
        assert economics_ledger.format_bytes_human(512) == "512 B"
        assert economics_ledger.format_bytes_human(2048) == "2.0 KiB"
        assert economics_ledger.format_bytes_human(3 * 1024 * 1024) == "3.00 MiB"
        assert economics_ledger.format_bytes_human(2 * 1024 * 1024 * 1024) == "2.00 GiB"

    def test_ledger_recording_snapshot_and_markdown(self) -> None:
        ledger = economics_ledger.CampaignEconomicsLedger()
        empty = ledger.snapshot()
        assert empty["schema"] == economics_ledger.OASE_ECONOMICS_LEDGER_SCHEMA
        assert empty["cache_hit_rate_pct"] == economics_ledger.NOT_ASSESSED
        assert empty["mean_latency_ms"] == economics_ledger.NOT_ASSESSED
        assert empty["tokens"] == economics_ledger.NOT_ASSESSED
        md_empty = ledger.render_markdown_appendix()
        assert "No external API or Hub calls recorded" in md_empty
        assert "Token Usage**: `NOT_ASSESSED`" in md_empty

        assert ledger.host_call_count("https://hub.example.org") == 0

        ledger.record_http_call(
            "https://hub.example.org/dav/a.md",
            method="get",
            status_code=200,
            bytes_received=1000,
            latency_ms=20.0,
        )
        ledger.record_http_call(
            "https://hub.example.org/dav/a.md",
            method="GET",
            status_code=304,
            bytes_received=0,
            cache_hit=True,
            latency_ms=5.0,
        )
        ledger.record_http_call(
            "https://hub.example.org/dav/big.bin",
            method="GET",
            status_code=206,
            bytes_received=200,
            bytes_avoided=800,
            cache_hit=True,
            latency_ms=True,  # bool ignored
        )
        ledger.record_http_call(
            "https://scion.example.com/cached",
            method="GET",
            status_code=200,
            bytes_received=0,
            bytes_avoided=500,
            cache_hit=True,
        )
        ledger.record_http_call(
            "https://scion.example.com/custom",
            method="POST",
            status_code=None,
            cache_hit=True,
            cache_mode="Custom_Mode",
        )
        # add_bytes_avoided: updates existing host, ignores <=0 and unknown host.
        ledger.add_bytes_avoided("hub.example.org", 1000)
        ledger.add_bytes_avoided("hub.example.org", 0)
        ledger.add_bytes_avoided("absent.example.org", 999)
        assert ledger.host_call_count("hub.example.org") == 3
        assert ledger.host_call_count("absent.example.org") == 0

        # Token usage: one model fully priced, one missing cost.
        ledger.record_token_usage(
            "model-a", input_tokens=100, output_tokens=50, estimated_cost_usd=0.0025
        )
        ledger.record_token_usage(
            "model-b", input_tokens=200, output_tokens=100, estimated_cost_usd=None
        )
        ledger.record_token_usage(
            "",
            input_tokens=10,
            output_tokens=5,
            estimated_cost_usd=True,  # bool ignored
        )

        snap = ledger.snapshot()
        assert snap["total_api_calls"] == 5
        assert snap["cache_hits"] == 4
        assert snap["cache_hit_rate_pct"] == 80.0
        assert snap["total_bytes_received"] == 1200
        assert snap["total_bytes_avoided"] == 2300
        assert snap["mean_latency_ms"] == 12.5
        assert (
            snap["per_host"]["hub.example.org"]["cache_hits_by_mode"]["etag_304"] == 1
        )
        assert (
            snap["per_host"]["hub.example.org"]["cache_hits_by_mode"]["range_206"] == 1
        )
        assert (
            snap["per_host"]["scion.example.com"]["cache_hits_by_mode"]["local_cache"]
            == 1
        )
        assert (
            snap["per_host"]["scion.example.com"]["cache_hits_by_mode"]["custom_mode"]
            == 1
        )
        assert (
            snap["per_host"]["scion.example.com"]["mean_latency_ms"]
            == economics_ledger.NOT_ASSESSED
        )

        toks = snap["tokens"]
        assert toks["total_calls"] == 3
        assert toks["total_tokens"] == 465
        assert toks["per_model"]["model-a"]["estimated_cost_usd"] == 0.0025
        assert (
            toks["per_model"]["model-b"]["estimated_cost_usd"]
            == economics_ledger.NOT_ASSESSED
        )
        assert toks["per_model"]["unknown-model"]["calls_without_cost"] == 1
        assert toks["estimated_cost_usd"] == economics_ledger.NOT_ASSESSED

        md = ledger.render_markdown_appendix()
        assert "| `hub.example.org` | 3 |" in md
        assert "| `model-a` | 1 | 100 | 50 | 150 | $0.002500 |" in md
        assert "| `model-b` | 1 | 200 | 100 | 300 | NOT_ASSESSED |" in md

        # Non-mapping entries in a crafted snapshot are skipped gracefully.
        crafted = dict(snap)
        crafted["per_host"] = {"bad": "not-a-map", **snap["per_host"]}
        crafted["tokens"] = dict(toks, per_model={"bad": 123, **toks["per_model"]})
        md_crafted = economics_ledger.render_economics_markdown_appendix(crafted)
        assert "hub.example.org" in md_crafted

        # Singleton & reset.
        economics_ledger.reset_default_economics_ledger()
        singleton = economics_ledger.default_economics_ledger()
        assert singleton is economics_ledger.default_economics_ledger()
        singleton.record_http_call("https://hub.example.org", status_code=200)
        assert singleton.host_call_count("hub.example.org") == 1
        economics_ledger.reset_default_economics_ledger()
        assert singleton.host_call_count("hub.example.org") == 0


# ===========================================================================
# 5. scicore.oase_reads
# ===========================================================================


class TestOaseReads:
    def test_settings_env_config_and_validation(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            "[oase]\ndav_inline_max_bytes = 4096\ndecision_log_latest_n = 7\n",
            encoding="utf-8",
        )
        env_file = {"OASE_CONFIG": str(cfg)}
        cap, src = oase_reads.inline_cap_bytes(env_file)
        assert cap == 4096 and "dav_inline_max_bytes" in src
        n, nsrc = oase_reads.decision_log_latest_n(env_file)
        assert n == 7 and "decision_log_latest_n" in nsrc

        # Env overrides file.
        env_both = {**env_file, oase_reads.ENV_INLINE_MAX: "8192"}
        assert oase_reads.inline_cap_bytes(env_both) == (
            8192,
            f"env:{oase_reads.ENV_INLINE_MAX}",
        )

        # Default when missing.
        env_absent = {"OASE_CONFIG": str(tmp_path / "missing.toml")}
        assert oase_reads.inline_cap_bytes(env_absent) == (
            oase_reads.DEFAULT_INLINE_MAX_BYTES,
            "default",
        )

        # Invalid settings raise OaseSettingInvalid.
        with pytest.raises(oase_reads.OaseSettingInvalid, match="not an integer"):
            oase_reads.inline_cap_bytes({oase_reads.ENV_INLINE_MAX: "abc"})
        with pytest.raises(oase_reads.OaseSettingInvalid, match="must be >= 1"):
            oase_reads.decision_log_latest_n({oase_reads.ENV_LATEST_N: "0"})

    def test_markdown_toc_and_large_file_summary(self) -> None:
        md = "\n".join(
            [
                "# Title",
                "Intro line",
                "```python",
                "# not a heading inside fence",
                "```",
                "~~~",
                "## also inside tilde fence",
                "~~~",
                "## Section One",
                "Body one",
                "### Subsection 1.1",
                "Sub body",
                "## Section Two",
                "Body two",
            ]
        )
        toc = oase_reads.markdown_toc(md.splitlines())
        assert [h["title"] for h in toc] == [
            "Title",
            "Section One",
            "Subsection 1.1",
            "Section Two",
        ]
        assert toc[1]["line"] == 9 and toc[1]["end_line"] == 12
        assert toc[3]["line"] == 13 and toc[3]["end_line"] == 14

        # Large file summary with overflowing TOC and tail slicing.
        sections = []
        for idx in range(1, 45):
            sections.append(f"## Entry {idx:02d} " + ("x" * 60))
            sections.append(f"Detail line for entry {idx:02d} " + ("y" * 120))
            sections.append(f"### Deep note {idx:02d}")
            sections.append("sub-detail")
        big_body = "\n".join(sections)
        summary = oase_reads.large_file_summary(
            big_body,
            path="docs/big.md",
            cap=4096,
            project_id="proj-1",
            validators={
                "etag": '"e1"',
                "last_modified": "Mon",
                "fetched": "2026-01-01",
            },
            saved_to="/tmp/staged.md",
            cap_source="default",
        )
        assert summary["schema"] == oase_reads.SUMMARY_SCHEMA
        assert summary["status"] == "LARGE_FILE_SUMMARY"
        assert summary["saved_to"] == "/tmp/staged.md"
        assert summary["toc_omitted"]["top_level_headings_not_listed"] > 0
        assert summary["toc_omitted"]["deeper_headings_not_listed"] == 44
        assert summary["tail"]["text"].startswith("## Entry ")
        assert summary["omitted"]["lines"].startswith("1..")
        assert any("/tmp/staged.md" in tip for tip in summary["how_to_read_more"])

        # Small body that fits entirely inside tail budget -> whole body inline.
        small = "# Only Heading\nLine 2"
        small_sum = oase_reads.large_file_summary(small, path="small.md", cap=8192)
        assert small_sum["omitted"]["lines"] == ""
        assert small_sum["omitted"]["statement"] == "The whole body is inline."

    def test_decision_log_parsing_tables_guards_and_views(self, tmp_path: Path) -> None:
        log_md = "\n".join(
            [
                "# Campaign Decision Log",
                "",
                "## INDEX",
                "| ID | Date | Title | **Status** |",
                "| :--- | :--- | :--- | :--- |",
                "| DEC-001 | 2026-01-10 | Select lead | **APPROVED** |",
                "| DEC-002 | 2026-02-15 | Drop backup |  |",
                "",
                "Malformed table with no status header (must be ignored):",
                "| ID | Owner | Notes |",
                "| --- | --- | --- |",
                "| DEC-002 | Alice | Not a status |",
                "",
                "Headerless table starting with DEC row (must be ignored):",
                "| DEC-003 | 2026-03-01 | Should not be status |",
                "",
                "Table with short row and State header:",
                "| Entry | State |",
                "| :--- | :---: |",
                "| DEC-003 | SUPERSEDED |",
                "| DEC-004 |",
                "",
                "## DEC-001 — Select lead (2026-01-10)",
                "",
                "**Type:** Go/No-Go",
                "**Decided by:** Program Lead",
                "Selected lead based on [potency](https://example.org/p) and "
                + ("w" * 320),
                "",
                "**State: `DRAFT`.**",
                "",
                "### DEC-001 addendum A1 (2026-01-12): Confirmation",
                "Follow-up check completed.",
                "",
                "## DEC-002 — Drop backup (2026-02-15)",
                "### Subheading before summary",
                "Backup dropped after toxicity signal.",
                "### Immediate subheading after summary",
                "**State: `CLOSED`.**",
                "---",
                "",
                "## DEC-003 — Pivot assay (2026-03-01)",
                "Switched to biochemical readout.",
                "",
                "## DEC-004 — Undated note",
                "No status anywhere.",
            ]
        )
        parsed = oase_reads.parse_decision_log(log_md)
        by_id = {e["id"]: e for e in parsed["entries"]}
        # INDEX table overrides entry State: line for DEC-001.
        assert by_id["DEC-001"]["status"] == "APPROVED"
        assert by_id["DEC-001"]["status_source"] == "INDEX table"
        assert by_id["DEC-001"]["type"] == "Go/No-Go"
        assert by_id["DEC-001"]["decided_by"] == "Program Lead"
        assert by_id["DEC-001"]["summary"].endswith("…")
        assert by_id["DEC-001"]["summary_truncated_chars"] > 0
        assert len(by_id["DEC-001"]["addenda"]) == 1
        assert by_id["DEC-001"]["addenda"][0]["id"] == "DEC-001 A1"

        # Empty INDEX cell falls back to entry State: line (and ignores non-status table).
        assert by_id["DEC-002"]["status"] == "CLOSED"
        assert by_id["DEC-002"]["status_source"] == "entry State: line"

        # Second table with State header captured DEC-003; short row for DEC-004 ignored.
        assert by_id["DEC-003"]["status"] == "SUPERSEDED"
        assert by_id["DEC-004"]["status"] is None
        assert by_id["DEC-004"]["status_source"] is None

        # Guards: n < 1, bool, non-int, invalid since, unknown ids.
        env_clean = {"OASE_CONFIG": str(tmp_path / "none.toml")}
        for bad_n in (0, -2, True, False, "2"):
            with pytest.raises(ValueError, match="n must be >= 1"):
                oase_reads.decision_log_view(
                    log_md,
                    path="DECISION_LOG.md",
                    n=bad_n,
                    env=env_clean,  # type: ignore[arg-type]
                )
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            oase_reads.decision_log_view(
                log_md, path="DECISION_LOG.md", since="2026/01/01", env=env_clean
            )
        with pytest.raises(ValueError, match="not found"):
            oase_reads.decision_log_view(
                log_md, path="DECISION_LOG.md", ids=["DEC-999"], env=env_clean
            )

        # Latest 3 -> 1 older entry omitted (singular grammar check).
        v_latest = oase_reads.decision_log_view(
            log_md, path="DECISION_LOG.md", n=3, env=env_clean
        )
        assert [e["id"] for e in v_latest["entries"]] == [
            "DEC-004",
            "DEC-003",
            "DEC-002",
        ]
        assert "1 older entry not shown" in v_latest["markdown"]

        # Latest 1 -> plural omitted entries.
        v_one = oase_reads.decision_log_view(
            log_md, path="DECISION_LOG.md", n=1, env=env_clean
        )
        assert "3 older entries not shown" in v_one["markdown"]

        # since filter.
        v_since = oase_reads.decision_log_view(
            log_md, path="DECISION_LOG.md", since="2026-02-01", env=env_clean
        )
        assert [e["id"] for e in v_since["entries"]] == ["DEC-003", "DEC-002"]

        # ids filter forces include_text and respects text_cap overflow.
        v_ids = oase_reads.decision_log_view(
            log_md,
            path="DECISION_LOG.md",
            ids=["dec-001", "dec-002"],
            text_cap=200,
            env=env_clean,
        )
        entries_map = {e["id"]: e for e in v_ids["entries"]}
        assert entries_map["DEC-002"]["text"] is not None
        assert entries_map["DEC-001"]["text"] is None
        assert (
            "exceed the remaining inline budget"
            in entries_map["DEC-001"]["text_omitted"]
        )
        assert "Addenda:" in v_ids["markdown"]

        # Empty log -> NO_DEC_ENTRIES_FOUND.
        v_empty = oase_reads.decision_log_view(
            "# Empty\nNo decisions yet.", path="empty.md", env=env_clean
        )
        assert v_empty["status"] == "NO_DEC_ENTRIES_FOUND"
        assert v_empty["entries"] == []


# ===========================================================================
# 6. scicore.hub_transport, scicore.platform_config, scicore.timeouts
# ===========================================================================


class TestHubTransport:
    def test_max_response_bytes_and_bounded_reads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text("[oase]\nhub_max_response_bytes = 256\n", encoding="utf-8")
        assert hub_transport.max_response_bytes({"OASE_CONFIG": str(cfg)}) == (
            256,
            f"file:{cfg} [oase] hub_max_response_bytes",
        )
        assert hub_transport.max_response_bytes(
            {hub_transport.ENV_MAX_RESPONSE_BYTES: "512"}
        ) == (512, f"env:{hub_transport.ENV_MAX_RESPONSE_BYTES}")
        assert hub_transport.max_response_bytes(
            {"OASE_CONFIG": str(tmp_path / "absent.toml")}
        ) == (hub_transport.DEFAULT_MAX_RESPONSE_BYTES, "default")

        with pytest.raises(ValueError, match="not an integer"):
            hub_transport.max_response_bytes(
                {hub_transport.ENV_MAX_RESPONSE_BYTES: "nope"}
            )
        with pytest.raises(ValueError, match="must be >= 1"):
            hub_transport.max_response_bytes(
                {hub_transport.ENV_MAX_RESPONSE_BYTES: "0"}
            )

        class _NoneStream:
            def read(self, _n: int = -1) -> None:
                return None

        assert hub_transport.read_bounded(_NoneStream(), limit=10) == b""
        assert hub_transport.read_bounded(io.BytesIO(b"12345"), limit=5) == b"12345"
        with pytest.raises(hub_transport.ResponseTooLarge) as exc_info:
            hub_transport.read_bounded(io.BytesIO(b"123456"), limit=5, what="body")
        assert exc_info.value.limit == 5

        monkeypatch.setenv(hub_transport.ENV_MAX_RESPONSE_BYTES, "4")
        assert hub_transport.check_text_size("abcd") == "abcd"
        with pytest.raises(hub_transport.ResponseTooLarge):
            hub_transport.check_text_size("abcde", what="doc")

    def test_no_redirect_handler_and_https_scheme_guard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handler = hub_transport._NoRedirectHandler()
        req = urllib.request.Request(
            "https://hub.example.org/api", headers={"Authorization": "Bearer test-tok"}
        )
        for code in (301, 302, 307, 308):
            assert (
                handler.redirect_request(
                    req,
                    io.BytesIO(b""),
                    code,
                    "Redirect",
                    {"Location": "https://other.example.com/"},
                    "https://other.example.com/",
                )
                is None
            )

        # _default_https_urlopen refuses non-HTTPS schemes and missing hosts.
        for bad_url in (
            "http://hub.example.org/api",
            "file:///etc/hosts",
            "https:///missing-host",
        ):
            with pytest.raises(ValueError, match="Refusing non-HTTPS Hub URL"):
                hub_transport._default_https_urlopen(urllib.request.Request(bad_url))

        called: list[tuple[str, float | None]] = []

        def fake_open(r: urllib.request.Request, timeout: float | None = None) -> Any:
            called.append((r.full_url, timeout))
            return _FakeHTTPResponse(b"ok")

        monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_open)
        resp = hub_transport._default_https_urlopen(req, timeout=5.0)
        assert resp.read() == b"ok"
        assert called == [("https://hub.example.org/api", 5.0)]

        # Login redirect & challenge detection.
        assert (
            hub_transport._is_login_redirect_or_challenge(
                302, {"location": "https://accounts.google.com/o/oauth2"}, ""
            )
            is True
        )
        assert (
            hub_transport._is_login_redirect_or_challenge(
                307, {"location": "https://hub.example.org/signin"}, ""
            )
            is True
        )
        assert (
            hub_transport._is_login_redirect_or_challenge(
                302, {"location": "https://hub.example.org/other"}, ""
            )
            is False
        )
        assert (
            hub_transport._is_login_redirect_or_challenge(
                200, {}, "<html><title>Sign in to Hub</title></html>"
            )
            is True
        )

    def test_direct_https_success_redirects_retries_and_errors(self) -> None:
        economics_ledger.reset_default_economics_ledger()
        pol = transient.RetryPolicy(
            base_s=0.01, backoff_cap_s=0.05, attempts_per_model=3
        )
        sleeps: list[float] = []

        # 200, 304, and 206 economics tracking.
        ans200 = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/a",
            urlopen=lambda _r, timeout=None: _FakeHTTPResponse(
                b"hello", status=200, headers={"ETag": '"v1"'}
            ),
            policy=pol,
        )
        assert ans200.status == 200 and ans200.body == "hello"

        ans304 = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/a",
            urlopen=lambda _r, timeout=None: _FakeHTTPResponse(
                b"", status=304, headers={"Content-Length": "500"}
            ),
            policy=pol,
        )
        assert ans304.status == 304

        ans206 = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/a",
            urlopen=lambda _r, timeout=None: _FakeHTTPResponse(
                b"0123456789",
                status=206,
                headers={"Content-Range": "bytes 0-9/100"},
            ),
            policy=pol,
        )
        assert ans206.status == 206
        snap = economics_ledger.default_economics_ledger().snapshot()
        assert (
            snap["per_host"]["hub.example.org"]["cache_hits_by_mode"]["etag_304"] == 1
        )
        assert (
            snap["per_host"]["hub.example.org"]["cache_hits_by_mode"]["range_206"] == 1
        )

        # 301/302/307/308 redirect HTTPError is returned directly (not retried/followed).
        for code in (301, 302, 307, 308):
            calls = 0

            def _redir(_r: Any, timeout: float | None = None, c: int = code) -> Any:
                nonlocal calls
                calls += 1
                raise _make_http_error(
                    "https://hub.example.org/r",
                    c,
                    b"moved",
                    {"Location": "https://other.example.com/"},
                )

            ans_r = hub_transport.direct_https(
                "GET", "https://hub.example.org/r", urlopen=_redir, policy=pol
            )
            assert ans_r.status == code and calls == 1

        # Transient 503 retries and succeeds on attempt 2.
        seq = [
            _make_http_error(
                "https://hub.example.org/flaky", 503, b"busy", {"Retry-After": "0.02"}
            ),
            _FakeHTTPResponse(b"recovered", status=200),
        ]

        def _flaky(_r: Any, timeout: float | None = None) -> Any:
            item = seq.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        ans_ok = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/flaky",
            urlopen=_flaky,
            policy=pol,
            sleep=sleeps.append,
            rng=random.Random(1),
        )
        assert ans_ok.status == 200 and ans_ok.attempts == 2
        assert ans_ok.retried == ["HTTP 503"]
        assert sleeps == [0.02]

        # Exhausted transient 429 returns the final HttpAnswer.
        ans_429 = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/rate",
            urlopen=lambda _r, timeout=None: (_ for _ in ()).throw(
                _make_http_error("https://hub.example.org/rate", 429, b"slow down")
            ),
            policy=pol,
            sleep=lambda _s: None,
            rng=random.Random(2),
        )
        assert ans_429.status == 429 and ans_429.attempts == 3

        # Non-idempotent POST does not retry by default, but retries when opted in.
        post_calls = 0

        def _post_503(_r: Any, timeout: float | None = None) -> Any:
            nonlocal post_calls
            post_calls += 1
            raise _make_http_error("https://hub.example.org/p", 503, b"err")

        ans_post = hub_transport.direct_https(
            "POST",
            "https://hub.example.org/p",
            data="payload-str",
            urlopen=_post_503,
            policy=pol,
            sleep=lambda _s: None,
        )
        assert ans_post.status == 503 and post_calls == 1

        post_calls = 0
        hub_transport.direct_https(
            "POST",
            "https://hub.example.org/p",
            data=b"payload-bytes",
            urlopen=_post_503,
            policy=pol,
            sleep=lambda _s: None,
            allow_non_idempotent_retry=True,
        )
        assert post_calls == 3

        # Persistent URLError raises HubNetworkError.
        with pytest.raises(hub_transport.HubNetworkError) as net_err:
            hub_transport.direct_https(
                "GET",
                "https://hub.example.org/down",
                urlopen=lambda _r, timeout=None: (_ for _ in ()).throw(
                    urllib.error.URLError("connection refused")
                ),
                policy=pol,
                sleep=lambda _s: None,
            )
        assert net_err.value.attempts == 3
        assert "HUB_NETWORK_ERROR" in str(net_err.value)

        # ResponseTooLarge on 200 and on HTTPError propagates immediately.
        with pytest.raises(hub_transport.ResponseTooLarge):
            hub_transport.direct_https(
                "GET",
                "https://hub.example.org/huge",
                urlopen=lambda _r, timeout=None: _FakeHTTPResponse(b"0123456789"),
                max_bytes=4,
                policy=pol,
            )
        with pytest.raises(hub_transport.ResponseTooLarge):
            hub_transport.direct_https(
                "GET",
                "https://hub.example.org/huge-err",
                urlopen=lambda _r, timeout=None: (_ for _ in ()).throw(
                    _make_http_error(
                        "https://hub.example.org/huge-err", 400, b"0123456789"
                    )
                ),
                max_bytes=4,
                policy=pol,
            )

        # Unreadable HTTPError body falls back to "".
        class _BadErr(urllib.error.HTTPError):
            def read(self, _n: int = -1) -> bytes:
                raise RuntimeError("stream closed")

        ans_bad_err = hub_transport.direct_https(
            "GET",
            "https://hub.example.org/bad-err",
            urlopen=lambda _r, timeout=None: (_ for _ in ()).throw(
                _BadErr(
                    "https://hub.example.org/bad-err",
                    400,
                    "Bad",
                    email.message.Message(),
                    None,
                )
            ),
            policy=pol,
        )
        assert ans_bad_err.status == 400 and ans_bad_err.body == ""
        economics_ledger.reset_default_economics_ledger()

    def test_dav_etag_cache_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = {"OASE_DAV_CACHE_DIR": str(tmp_path / "dav_cache")}
        assert hub_transport.dav_cache_dir(env) == str(tmp_path / "dav_cache")

        # Empty cache -> no validators, 304 returns None.
        vals, meta = hub_transport.dav_etag_validators("p1", "/notes.md", env)
        assert vals == {} and meta == {}
        assert (
            hub_transport.dav_etag_load_verified_304("p1", "/notes.md", {}, env) is None
        )

        # Storing without etag/last_modified updates LRU only (no disk write).
        hub_transport._SHARED_DAV_LRU.clear()
        hub_transport.dav_etag_store(
            "p1", "/no_val.md", "body", etag=None, last_modified=None, env=env
        )
        meta_f, _ = hub_transport.dav_cache_paths("p1", "/no_val.md", env)
        assert not os.path.exists(meta_f)

        # Storing with etag & last_modified persists to disk and verifies 304.
        hub_transport.dav_etag_store(
            "p1",
            "/notes.md",
            "cached content",
            etag='"etag-1"',
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
            env=env,
        )
        vals, meta = hub_transport.dav_etag_validators("p1", "notes.md", env)
        assert vals == {
            "If-None-Match": '"etag-1"',
            "If-Modified-Since": "Mon, 01 Jan 2026 00:00:00 GMT",
        }
        assert (
            hub_transport.dav_etag_load_verified_304("p1", "notes.md", meta, env)
            == "cached content"
        )

        # Tampered body fails SHA-256 check on 304.
        meta_file, body_file = hub_transport.dav_cache_paths("p1", "notes.md", env)
        Path(body_file).write_text("tampered", encoding="utf-8")
        assert (
            hub_transport.dav_etag_load_verified_304("p1", "notes.md", meta, env)
            is None
        )

        # Corrupt metadata JSON is ignored cleanly.
        Path(meta_file).write_text("{bad-json", encoding="utf-8")
        assert hub_transport.dav_etag_validators("p1", "notes.md", env) == ({}, {})

        # LRU eviction past SHARED_DAV_LRU_MAXSIZE.
        monkeypatch.setattr(hub_transport, "SHARED_DAV_LRU_MAXSIZE", 2)
        hub_transport._SHARED_DAV_LRU.clear()
        for i in range(4):
            hub_transport.dav_etag_store(
                "p1", f"f{i}.md", f"b{i}", etag=None, last_modified=None, env=env
            )
        assert len(hub_transport._SHARED_DAV_LRU) == 2

        # Unwritable cache path (regular file used as directory) does not crash dav_etag_store.
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        hub_transport.dav_etag_store(
            "p1",
            "fail.md",
            "body",
            etag='"e"',
            last_modified=None,
            env={"OASE_DAV_CACHE_DIR": str(blocker)},
        )
        hub_transport._SHARED_DAV_LRU.clear()


class TestPlatformConfig:
    def test_config_path_and_hub_url_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert platform_config.config_path(
            {"OASE_CONFIG": str(tmp_path / "c.toml")}
        ) == (tmp_path / "c.toml")
        assert platform_config.config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == (
            tmp_path / "oase" / "config.toml"
        )
        assert "[oase]" in platform_config.config_snippet("https://hub.example.org")

        assert (
            platform_config.validate_hub_url(
                "https://hub.example.org/", source="test", path=tmp_path / "c.toml"
            )
            == "https://hub.example.org"
        )
        for bad in (
            "",
            123,
            "http://hub.example.org",
            "https:///no-host",
            "https://hub.example.org:99999",
            "https://user:pass@hub.example.org",
            "https://hub.example.org?q=1",
            "https://hub.example.org#frag",
            "https://hub.example.org/with space",
        ):
            with pytest.raises(platform_config.OaseHubConfigInvalid):
                platform_config.validate_hub_url(
                    bad, source="test", path=tmp_path / "c.toml"
                )

    def test_read_config_hub_url_gcp_project_and_sa(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = tmp_path / "config.toml"
        # Missing file -> OaseHubNotConfigured.
        with pytest.raises(platform_config.OaseHubNotConfigured):
            platform_config.oase_hub_url({"OASE_CONFIG": str(cfg)})

        # Directory at config path -> OaseHubConfigInvalid.
        dir_cfg = tmp_path / "a_dir"
        dir_cfg.mkdir()
        with pytest.raises(platform_config.OaseHubConfigInvalid, match="not a file"):
            platform_config.oase_hub_url({"OASE_CONFIG": str(dir_cfg)})

        # Malformed TOML -> OaseHubConfigInvalid.
        cfg.write_text("[oase\nhub_url = 'broken'\n", encoding="utf-8")
        with pytest.raises(
            platform_config.OaseHubConfigInvalid, match="malformed TOML"
        ):
            platform_config.oase_hub_url({"OASE_CONFIG": str(cfg)})

        # Unreadable file via read_config -> OaseHubConfigInvalid.
        with pytest.raises(platform_config.OaseHubConfigInvalid, match="cannot read"):
            platform_config.read_config(tmp_path / "missing.toml")

        # [oase] not a table.
        cfg.write_text('oase = "not-a-table"\n', encoding="utf-8")
        with pytest.raises(
            platform_config.OaseHubConfigInvalid, match="must be a table"
        ):
            platform_config.oase_hub_url({"OASE_CONFIG": str(cfg)})

        # File without hub_url -> OaseHubNotConfigured.
        cfg.write_text(
            "[oase]\ndefault_gcp_project = 'proj-from-file'\n", encoding="utf-8"
        )
        with pytest.raises(platform_config.OaseHubNotConfigured):
            platform_config.oase_hub_url({"OASE_CONFIG": str(cfg)})

        # Valid TOML hub_url, project, and synthesized service account.
        cfg.write_text(
            '[oase]\nhub_url = "https://hub.example.org/"\n'
            'gcp_project_id = "demo-proj"\n',
            encoding="utf-8",
        )
        env_file = {"OASE_CONFIG": str(cfg)}
        assert platform_config.oase_hub_url_with_source(env_file) == (
            "https://hub.example.org",
            f"file:{cfg}",
        )
        assert platform_config.oase_hub_url(env_file) == "https://hub.example.org"
        assert platform_config.oase_default_gcp_project(env_file) == "demo-proj"
        assert (
            platform_config.oase_default_service_account_email(env_file)
            == "oase-agent-sa@demo-proj.iam.gserviceaccount.com"
        )

        # Explicit TOML service account and env overrides.
        cfg.write_text(
            '[oase]\nservice_account_email = "sa-cfg@demo.iam.gserviceaccount.com"\n',
            encoding="utf-8",
        )
        assert (
            platform_config.oase_default_service_account_email(env_file)
            == "sa-cfg@demo.iam.gserviceaccount.com"
        )
        env_override = {
            **env_file,
            "SCION_HUB_URL": "https://scion.example.com/",
            "GOOGLE_CLOUD_PROJECT": "env-proj",
            "OASE_SERVICE_ACCOUNT_EMAIL": "sa-env@env-proj.iam.gserviceaccount.com",
        }
        assert platform_config.oase_hub_url_with_source(env_override) == (
            "https://scion.example.com",
            "env:SCION_HUB_URL",
        )
        assert platform_config.oase_default_gcp_project(env_override) == "env-proj"
        assert (
            platform_config.oase_default_service_account_email(env_override)
            == "sa-env@env-proj.iam.gserviceaccount.com"
        )
        # Empty when nothing configured.
        empty_env = {"OASE_CONFIG": str(tmp_path / "absent.toml")}
        assert platform_config.oase_default_gcp_project(empty_env) == ""
        assert platform_config.oase_default_service_account_email(empty_env) == ""

        # _toml is None fallback branch.
        monkeypatch.setattr(platform_config, "_toml", None)
        with pytest.raises(
            platform_config.OaseHubConfigInvalid, match="no TOML parser"
        ):
            platform_config.read_config(cfg)

    def test_cost_gates_thresholds_non_finite_and_persistence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = tmp_path / "config.toml"
        env_base = {"OASE_CONFIG": str(cfg)}

        # Default off + explicit arg + env toggles.
        assert platform_config.cost_gates_enabled_with_source(env_base) == (
            False,
            "default:off",
        )
        assert platform_config.cost_gates_enabled(env_base, explicit=True) is True
        assert platform_config.cost_gates_enabled_with_source(
            {**env_base, "OASE_COST_GATES": "on"}
        ) == (True, "env:OASE_COST_GATES")
        assert platform_config.cost_gates_enabled_with_source(
            {**env_base, "OASE_COST_GATES_ENABLED": "false"}
        ) == (False, "env:OASE_COST_GATES_ENABLED")
        with pytest.raises(platform_config.PlatformConfigInvalid, match="not a valid"):
            platform_config.cost_gates_enabled({**env_base, "OASE_COST_GATES": "maybe"})

        # Directory path and non-table [cost_gates] fail closed.
        dir_cfg = tmp_path / "cg_dir"
        dir_cfg.mkdir()
        with pytest.raises(platform_config.PlatformConfigInvalid, match="regular file"):
            platform_config.cost_gates_enabled({"OASE_CONFIG": str(dir_cfg)})

        cfg.write_text('cost_gates = "bad"\n', encoding="utf-8")
        with pytest.raises(platform_config.PlatformConfigInvalid, match="TOML table"):
            platform_config.cost_gates_enabled(env_base)

        # Invalid enabled / state values in TOML.
        cfg.write_text('[cost_gates]\nenabled = "weird"\n', encoding="utf-8")
        with pytest.raises(platform_config.PlatformConfigInvalid, match="enabled"):
            platform_config.cost_gates_enabled(env_base)

        cfg.write_text('[cost_gates]\nstate = "on"\n', encoding="utf-8")
        assert platform_config.cost_gates_enabled(env_base) is True
        cfg.write_text('[cost_gates]\nstate = "weird"\n', encoding="utf-8")
        with pytest.raises(platform_config.PlatformConfigInvalid, match="state"):
            platform_config.cost_gates_enabled(env_base)

        # Non-finite (nan / inf / -inf), negative, boolean, and malformed thresholds -> PlatformConfigInvalid.
        for bad_float in ("nan", "inf", "-inf", "-1.5", "abc"):
            with pytest.raises(
                platform_config.PlatformConfigInvalid, match="non-negative finite"
            ):
                platform_config.cost_gate_thresholds(
                    {
                        "OASE_CONFIG": str(tmp_path / "absent.toml"),
                        "OASE_ENDPOINT_MAX_COST_USD": bad_float,
                    }
                )

        for toml_bad in (
            "[cost_gates]\nendpoint_max_cost_usd = nan\n",
            "[cost_gates]\nendpoint_max_cost_usd = inf\n",
            "[cost_gates]\nendpoint_max_cost_usd = -inf\n",
            "[cost_gates]\nendpoint_max_cost_usd = true\n",
            "[cost_gates]\ngnomad_max_scan_bytes = true\n",
            "[cost_gates]\ngnomad_max_scan_bytes = 1.5\n",
            "[cost_gates]\ngnomad_max_scan_bytes = -10\n",
            '[cost_gates]\ngnomad_max_scan_bytes = "nope"\n',
        ):
            cfg.write_text(toml_bad, encoding="utf-8")
            with pytest.raises(platform_config.PlatformConfigInvalid):
                platform_config.cost_gate_thresholds(env_base)

        # Valid persistence: create new file, replace section preserving others, 0600 perms.
        fresh = tmp_path / "fresh" / "config.toml"
        fresh_env = {"OASE_CONFIG": str(fresh)}
        st1 = platform_config.set_cost_gates_enabled(
            True,
            fresh_env,
            gnomad_max_scan_bytes=1024,
            patent_max_scan_bytes=2048,
            endpoint_max_cost_usd=12.5,
            af3_max_predictions_per_run=5,
        )
        assert st1["enabled"] is True
        assert st1["policy"] == "ENFORCED_WHEN_THRESHOLD_SET"
        assert st1["thresholds"]["endpoint_max_cost_usd"] == 12.5
        assert stat.S_IMODE(fresh.stat().st_mode) == 0o600

        # Append/replace in a multi-section config with extra bool/str keys.
        multi = tmp_path / "multi.toml"
        multi.write_text(
            '[oase]\nhub_url = "https://hub.example.org"\n'
            '[cost_gates]\nenabled = true\nstrict = true\nnote = "keep"\n'
            "[timeouts]\nprobe_s = 30\n",
            encoding="utf-8",
        )
        st2 = platform_config.set_cost_gates_enabled(False, {"OASE_CONFIG": str(multi)})
        assert st2["enabled"] is False
        assert st2["policy"] == "LOGGED_NOT_GATED"
        parsed_multi = tomllib.loads(multi.read_text(encoding="utf-8"))
        assert parsed_multi["oase"]["hub_url"] == "https://hub.example.org"
        assert parsed_multi["cost_gates"]["strict"] is True
        assert parsed_multi["cost_gates"]["note"] == "keep"
        assert parsed_multi["timeouts"]["probe_s"] == 30

        # Append [cost_gates] to a file without trailing newline.
        no_nl = tmp_path / "no_nl.toml"
        no_nl.write_text(
            '[oase]\nhub_url = "https://hub.example.org"', encoding="utf-8"
        )
        platform_config.set_cost_gates_enabled(True, {"OASE_CONFIG": str(no_nl)})
        assert (
            tomllib.loads(no_nl.read_text(encoding="utf-8"))["cost_gates"]["enabled"]
            is True
        )

        # Pre-write validation rejects invalid thresholds without writing corrupt TOML to disk.
        unwritten = tmp_path / "unwritten.toml"
        unwritten_env = {"OASE_CONFIG": str(unwritten)}
        for bad_kwargs in (
            {"endpoint_max_cost_usd": float("nan")},
            {"endpoint_max_cost_usd": float("inf")},
            {"endpoint_max_cost_usd": -1.0},
            {"endpoint_max_cost_usd": True},
            {"gnomad_max_scan_bytes": -5},
            {"gnomad_max_scan_bytes": True},
            {"af3_max_predictions_per_run": 1.5},
        ):
            with pytest.raises(platform_config.PlatformConfigInvalid):
                platform_config.set_cost_gates_enabled(
                    True, unwritten_env, **bad_kwargs
                )
            assert not unwritten.exists()

        # Atomic write cleanup on error.
        monkeypatch.setattr(
            os, "replace", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("io-err"))
        )
        with pytest.raises(OSError, match="io-err"):
            platform_config._atomic_write_private_text(tmp_path / "err.toml", "x = 1\n")

    @staticmethod
    def _private_cfg_dir(tmp_path: Path, name: str = "private_cfg") -> Path:
        tmp_path.chmod(0o700)
        cfg_dir = tmp_path / name
        cfg_dir.mkdir(mode=0o700)
        cfg_dir.chmod(0o700)
        return cfg_dir

    def test_signoff_roles_for_principal_valid_and_hub_only_legacy_dir(
        self, tmp_path: Path
    ) -> None:
        cfg_dir = self._private_cfg_dir(tmp_path)
        missing_env = {"OASE_CONFIG": str(cfg_dir / "missing.toml")}
        assert (
            platform_config.signoff_roles_for_principal(
                "alice@example.org", missing_env
            )
            == ()
        )
        assert platform_config.signoff_roles_for_principal("   ", missing_env) == ()

        # Config without [signoff_roles] returns empty tuple — even inside a legacy 0775 parent dir.
        legacy_dir = tmp_path / "legacy_oase"
        legacy_dir.mkdir(mode=0o775)
        legacy_dir.chmod(0o775)
        hub_only_cfg = legacy_dir / "config.toml"
        hub_only_cfg.write_text(
            '[oase]\nhub_url = "https://hub.example.org"\n', encoding="utf-8"
        )
        hub_only_cfg.chmod(0o600)
        assert (
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(hub_only_cfg)}
            )
            == ()
        )

        # Valid single-string and list entries, case-insensitive keys, user: prefix, dedup.
        cfg = cfg_dir / "config.toml"
        cfg.write_text(
            "[signoff_roles]\n"
            '"Alice@Example.org" = ["MedChem Lead", "Sponsor", "sponsor"]\n'
            '"user:alice@example.org" = ["VP Chemistry"]\n'
            '"bob@example.org" = "DMPK Lead"\n',
            encoding="utf-8",
        )
        cfg.chmod(0o600)
        env = {"OASE_CONFIG": str(cfg)}
        assert platform_config.signoff_roles_for_principal(
            "alice@example.org", env
        ) == (
            "MedChem Lead",
            "Sponsor",
            "VP Chemistry",
        )
        assert platform_config.signoff_roles_for_principal(
            "user:BOB@example.org", env
        ) == ("DMPK Lead",)
        assert (
            platform_config.signoff_roles_for_principal("carol@example.org", env) == ()
        )

    def test_signoff_roles_for_principal_rejects_malformed_and_bad_utf8(
        self, tmp_path: Path
    ) -> None:
        cfg_dir = self._private_cfg_dir(tmp_path)
        cfg = cfg_dir / "config.toml"
        env = {"OASE_CONFIG": str(cfg)}

        # Malformed [signoff_roles] table and non-string entries fail closed without leaking PII keys.
        for bad_toml in (
            'signoff_roles = "Sponsor"\n',
            '[signoff_roles]\n"other-secret-user@example.org" = 123\n',
            '[signoff_roles]\n"other-secret-user@example.org" = ["Sponsor", true]\n',
        ):
            cfg.write_text(bad_toml, encoding="utf-8")
            cfg.chmod(0o600)
            with pytest.raises(platform_config.PlatformConfigInvalid) as exc_info:
                platform_config.signoff_roles_for_principal("alice@example.org", env)
            err_text = str(exc_info.value)
            assert "other-secret-user@example.org" not in err_text
            assert "OASE_COST_GATES" not in err_text
            assert "signoff_roles" in err_text
            assert "chmod 700" in exc_info.value.recommended_remedy

        bad_utf8_cfg = cfg_dir / "bad_utf8.toml"
        bad_utf8_cfg.write_bytes(b"\xff\xfe[signoff_roles]\n")
        bad_utf8_cfg.chmod(0o600)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_utf8:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(bad_utf8_cfg)}
            )
        assert "malformed TOML" in exc_utf8.value.blocked_by

    def test_signoff_roles_for_principal_rejects_symlinks_permissions_and_oversized(
        self, tmp_path: Path
    ) -> None:
        cfg_dir = self._private_cfg_dir(tmp_path)
        real_cfg = cfg_dir / "real_roles.toml"
        real_cfg.write_text(
            '[signoff_roles]\n"alice@example.org" = ["Sponsor"]\n', encoding="utf-8"
        )
        real_cfg.chmod(0o600)

        sym_cfg = cfg_dir / "sym_roles.toml"
        sym_cfg.symlink_to(real_cfg)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_sym:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(sym_cfg)}
            )
        assert "must not be a symlink" in exc_sym.value.blocked_by

        dangling_cfg = cfg_dir / "dangling_roles.toml"
        dangling_cfg.symlink_to(cfg_dir / "nonexistent_target.toml")
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_dangling:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(dangling_cfg)}
            )
        assert "must not be a symlink" in exc_dangling.value.blocked_by

        real_cfg.chmod(0o664)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_mode:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(real_cfg)}
            )
        assert (
            "config file" in exc_mode.value.blocked_by
            and "must not be group- or world-writable" in exc_mode.value.blocked_by
        )
        real_cfg.chmod(0o600)

        sym_parent = tmp_path / "sym_parent"
        sym_parent.symlink_to(cfg_dir)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_sym_parent:
            platform_config.signoff_roles_for_principal(
                "alice@example.org",
                {"OASE_CONFIG": str(sym_parent / "real_roles.toml")},
            )
        assert (
            "must be a real directory (not a symlink)"
            in exc_sym_parent.value.blocked_by
        )

        writable_parent = tmp_path / "writable_parent"
        writable_parent.mkdir(mode=0o775)
        writable_parent.chmod(0o775)
        wp_cfg = writable_parent / "roles.toml"
        wp_cfg.write_text(
            '[signoff_roles]\n"alice@example.org" = ["Sponsor"]\n', encoding="utf-8"
        )
        wp_cfg.chmod(0o600)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_wp:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(wp_cfg)}
            )
        assert (
            "config directory" in exc_wp.value.blocked_by
            and "must not be group- or world-writable" in exc_wp.value.blocked_by
        )

        # Group-writable ancestor directory above a 0700 parent directory also fails closed.
        writable_anc = tmp_path / "writable_ancestor"
        writable_anc.mkdir(mode=0o775)
        writable_anc.chmod(0o775)
        nested_dir = writable_anc / "oase"
        nested_dir.mkdir(mode=0o700)
        nested_dir.chmod(0o700)
        nested_cfg = nested_dir / "config.toml"
        nested_cfg.write_text(
            '[signoff_roles]\n"alice@example.org" = ["Sponsor"]\n', encoding="utf-8"
        )
        nested_cfg.chmod(0o600)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_anc:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(nested_cfg)}
            )
        assert (
            "ancestor directory" in exc_anc.value.blocked_by
            and "must not be group- or world-writable" in exc_anc.value.blocked_by
        )

        oversized_cfg = cfg_dir / "oversized.toml"
        oversized_cfg.write_text(
            "# " + ("x" * (platform_config._MAX_SIGNOFF_CONFIG_BYTES + 32)) + "\n",
            encoding="utf-8",
        )
        oversized_cfg.chmod(0o600)
        with pytest.raises(platform_config.PlatformConfigInvalid) as exc_size:
            platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(oversized_cfg)}
            )
        assert "exceeds maximum size" in exc_size.value.blocked_by

        assert platform_config.signoff_roles_for_principal(
            "alice@example.org", {"OASE_CONFIG": str(real_cfg)}
        ) == ("Sponsor",)

    def test_ensure_private_dir_tightens_missing_ancestors_under_umask_0002(
        self, tmp_path: Path
    ) -> None:
        tmp_path.chmod(0o700)
        fresh_home = tmp_path / "fresh_home"
        fresh_home.mkdir(mode=0o700)
        fresh_home.chmod(0o700)

        prev_umask = os.umask(0o002)
        try:
            oase_dir = fresh_home / ".config" / "oase"
            platform_config.ensure_private_dir(oase_dir)
            assert stat.S_IMODE(oase_dir.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(oase_dir.stat().st_mode) == 0o700

            cfg = oase_dir / "config.toml"
            cfg.write_text(
                '[signoff_roles]\n"alice@example.org" = ["Sponsor"]\n',
                encoding="utf-8",
            )
            cfg.chmod(0o600)
            assert platform_config.signoff_roles_for_principal(
                "alice@example.org", {"OASE_CONFIG": str(cfg)}
            ) == ("Sponsor",)

            # Existing non-oase ancestor keeps its permissions when only a child dir is created.
            existing_anc = tmp_path / "existing_anc"
            existing_anc.mkdir(mode=0o755)
            existing_anc.chmod(0o755)
            child_dir = existing_anc / "oase"
            platform_config.ensure_private_dir(child_dir)
            assert stat.S_IMODE(existing_anc.stat().st_mode) == 0o755
            assert stat.S_IMODE(child_dir.stat().st_mode) == 0o700
        finally:
            os.umask(prev_umask)


class TestTimeouts:
    def test_parse_seconds_resolve_table_and_snippet(self, tmp_path: Path) -> None:
        # parse_seconds edge cases.
        assert timeouts.parse_seconds(None, source="t") is None
        assert timeouts.parse_seconds(0, source="t") is None
        assert timeouts.parse_seconds(float("inf"), source="t") is None
        for token in ("0", "none", "unlimited", "inf", "infinite", "forever"):
            assert timeouts.parse_seconds(token, source="t") is None
        assert timeouts.parse_seconds(45, source="t") == 45.0
        assert timeouts.parse_seconds("12.5", source="t") == 12.5

        for bad in (True, False, -1, float("nan"), "nan", "-5", "abc"):
            with pytest.raises(ValueError):
                timeouts.parse_seconds(bad, source="t")

        # Unknown kind -> KeyError.
        with pytest.raises(KeyError, match="unknown time-limit kind"):
            timeouts.resolve("does_not_exist", env={})

        # Config path variants & resolution precedence (env > TOML > default).
        assert timeouts.config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == (
            tmp_path / "oase" / "config.toml"
        )
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            "[timeouts]\nprobe_s = 15\nservice_call_s = 0\n", encoding="utf-8"
        )

        assert timeouts.resolve("probe_s", {"OASE_CONFIG": str(cfg)}) == (
            15.0,
            f"{cfg} [timeouts] probe_s",
        )
        assert timeouts.get("service_call_s", {"OASE_CONFIG": str(cfg)}) is None
        assert timeouts.resolve(
            "probe_s", {"OASE_CONFIG": str(cfg), "OASE_TIMEOUT_PROBE_S": "90"}
        ) == (90.0, "env OASE_TIMEOUT_PROBE_S")
        assert timeouts.resolve("connect_s", {"OASE_CONFIG": str(cfg)}) == (
            timeouts.DEFAULTS["connect_s"],
            "default",
        )
        assert (
            timeouts.get("probe_s", {"OASE_CONFIG": str(tmp_path / "absent.toml")})
            == timeouts.DEFAULTS["probe_s"]
        )

        # Non-table [timeouts] raises ValueError.
        bad_cfg = tmp_path / "bad_timeouts.toml"
        bad_cfg.write_text("timeouts = 10\n", encoding="utf-8")
        with pytest.raises(ValueError, match="must be a table"):
            timeouts.get("probe_s", {"OASE_CONFIG": str(bad_cfg)})

        # table() covers all DEFAULTS and config_snippet() emits valid TOML.
        tbl = timeouts.table({"OASE_CONFIG": str(cfg)})
        assert set(tbl.keys()) == set(timeouts.DEFAULTS.keys())
        assert tbl["probe_s"]["seconds"] == 15.0

        snippet = timeouts.config_snippet()
        parsed_snip = tomllib.loads(snippet)
        assert parsed_snip["timeouts"]["operation_s"] == 0
        assert parsed_snip["timeouts"]["probe_s"] == 60


# ===========================================================================
# 7. scicore.figure_waiver, scicore.provenance, scicore.numeric, scicore.refusal
# ===========================================================================


class TestSmallUtilities:
    def test_figure_waiver_json_helpers(self, tmp_path: Path) -> None:
        assert (
            figure_waiver.canonical_json({"b": 1, "a": "\u03b1"})
            == '{"a":"\u03b1","b":1}'
        )
        with pytest.raises(ValueError):
            figure_waiver.canonical_json({"x": float("nan")})

        target = tmp_path / "priv" / "waiver.json"
        assert figure_waiver.read_json(target) is None
        figure_waiver.write_private_json(target, {"waived": True, "count": 2})
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert figure_waiver.read_json(target) == {"waived": True, "count": 2}

        # Non-object JSON raises ValueError.
        arr = tmp_path / "arr.json"
        arr.write_text("[1, 2, 3]\n", encoding="utf-8")
        with pytest.raises(ValueError, match="not a JSON object"):
            figure_waiver.read_json(arr)

        # Unserializable payload cleans up temp file and re-raises.
        with pytest.raises(TypeError):
            figure_waiver.write_private_json(
                tmp_path / "priv" / "bad.json", {"bad": object()}
            )
        assert list((tmp_path / "priv").glob("*.tmp")) == []

    def test_provenance_evidence_and_capability_unavailable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # _default_repo_root site-packages branch.
        monkeypatch.setattr(
            provenance,
            "__file__",
            "/opt/venv/lib/python3.13/site-packages/scicore/provenance.py",
        )
        assert provenance._default_repo_root() == os.path.abspath(os.getcwd())

        # Provenance validation & properties.
        p_real = provenance.Provenance(
            method=provenance.Method.REAL, tool="af3", tool_version="3.0"
        )
        assert p_real.is_real is True
        assert p_real.is_degraded is False
        assert p_real.to_dict()["method"] == "REAL"

        p_unavail = provenance.Provenance.unavailable("fep_solver", notes="no GPU")
        assert p_unavail.method is provenance.Method.UNAVAILABLE
        assert p_unavail.is_real is False

        p_heur = provenance.Provenance(
            method=provenance.Method.HEURISTIC,
            tool="tanimoto",
            approximation="2D Morgan similarity",
            degraded_from="3D docking",
            mandatory_relay="2D proxy used instead of 3D docking.",
        )
        assert p_heur.is_degraded is True

        with pytest.raises(ValueError, match="must name the tool"):
            provenance.Provenance(method=provenance.Method.REAL, tool=" ")
        with pytest.raises(ValueError, match="must describe the approximation"):
            provenance.Provenance(method=provenance.Method.HEURISTIC, tool="approx")
        with pytest.raises(ValueError, match="must not carry an approximation"):
            provenance.Provenance(
                method=provenance.Method.REAL, tool="af3", approximation="guess"
            )
        with pytest.raises(ValueError, match="set together or not at all"):
            provenance.Provenance(
                method=provenance.Method.HEURISTIC,
                tool="t",
                approximation="a",
                degraded_from="primary",
            )
        with pytest.raises(TypeError, match="must be text"):
            provenance.Provenance(
                method=provenance.Method.HEURISTIC,
                tool="t",
                approximation="a",
                degraded_from="primary",
                mandatory_relay=True,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="must not be empty"):
            provenance.Provenance(
                method=provenance.Method.HEURISTIC,
                tool="t",
                approximation="a",
                degraded_from="primary",
                mandatory_relay="   ",
            )
        with pytest.raises(ValueError, match="REAL provenance cannot be degraded_from"):
            provenance.Provenance(
                method=provenance.Method.REAL,
                tool="af3",
                degraded_from="other",
                mandatory_relay="relay",
            )

        # EvidenceRef validation & properties.
        ev = provenance.EvidenceRef(
            kind=provenance.EvidenceKind.PMID,
            identifier="12345678",
            supports="Target validation",
            verified_by="europepmc 2026-01-01",
        )
        assert ev.is_verified is True
        assert ev.to_dict()["kind"] == "PMID"
        assert (
            provenance.EvidenceRef(
                kind=provenance.EvidenceKind.DOI,
                identifier="10.1000/test",
                supports="Claim",
            ).is_verified
            is False
        )
        with pytest.raises(ValueError, match="identifier"):
            provenance.EvidenceRef(
                kind=provenance.EvidenceKind.DOI, identifier=" ", supports="Claim"
            )
        with pytest.raises(ValueError, match="supports"):
            provenance.EvidenceRef(
                kind=provenance.EvidenceKind.DOI, identifier="10.1/x", supports=""
            )

        # _gap_tag helper.
        assert provenance._gap_tag("mdr1_p-gp_efflux") == "MDR1PGPE"
        assert provenance._gap_tag("!!!") == "GAP"

        # CapabilityUnavailable validation, registration, idempotency, legacy list migration & error handling.
        with pytest.raises(ValueError, match="is required"):
            provenance.CapabilityUnavailable(
                "cap",
                blocked_by="",
                what_could_not_be_computed="x",
                recommended_remedy="y",
                register=False,
            )

        gaps_file = tmp_path / "program-state" / "capability_gaps.json"
        monkeypatch.setattr(provenance, "CAPABILITY_GAPS_PATH", str(gaps_file))
        monkeypatch.delenv(state_io.SCOPE_ENV, raising=False)

        exc1 = provenance.CapabilityUnavailable(
            "fep_binding",
            blocked_by="no GPU quota",
            what_could_not_be_computed="ddG estimate",
            recommended_remedy="Provision GPU pool",
            affected_stage="lead_opt",
            verified=["input_smiles"],
            unverified=["ddG"],
            register=True,
        )
        assert exc1.gap_id is not None and exc1.gap_id.endswith("-FEPBINDI-001")
        assert refusal.is_refusal(exc1) is True

        # Idempotent registration returns same gap_id (also via default path=None).
        exc_dup = provenance.CapabilityUnavailable(
            "fep_binding",
            blocked_by="no GPU quota",
            what_could_not_be_computed="ddG estimate",
            recommended_remedy="Provision GPU pool",
            affected_stage="lead_opt",
            register=False,
        )
        assert exc_dup.register() == exc1.gap_id

        # Distinct computation increments sequence to -002.
        exc2 = provenance.CapabilityUnavailable(
            "fep_binding",
            blocked_by="no GPU quota",
            what_could_not_be_computed="solvation energy",
            recommended_remedy="Provision GPU pool",
            affected_stage="lead_opt",
            register=True,
        )
        assert exc2.gap_id is not None and exc2.gap_id.endswith("-FEPBINDI-002")

        # Pre-state_io bare list file migrates cleanly.
        legacy_gaps = tmp_path / "legacy_gaps.json"
        legacy_gaps.write_text("[]\n", encoding="utf-8")
        exc_leg = provenance.CapabilityUnavailable(
            "docking_3d",
            blocked_by="missing binary",
            what_could_not_be_computed="pose",
            recommended_remedy="Install binary",
            register=True,
            gaps_path=str(legacy_gaps),
        )
        assert exc_leg.gap_id is not None
        assert state_io.read_state(legacy_gaps).meta.migrated_from == "bare_array"

        # Corrupt gaps file logs to stderr and returns None without masking exception.
        corrupt_gaps = tmp_path / "corrupt_gaps.json"
        corrupt_gaps.write_text("{corrupt", encoding="utf-8")
        exc_err = provenance.CapabilityUnavailable(
            "broken_reg",
            blocked_by="missing",
            what_could_not_be_computed="score",
            recommended_remedy="fix",
            register=True,
            gaps_path=str(corrupt_gaps),
        )
        assert exc_err.gap_id is None
        assert (
            "[capability-gap] could not register broken_reg" in capsys.readouterr().err
        )

        # Non-dict/list payload in gaps file triggers TypeError handler cleanly.
        monkeypatch.setattr(
            provenance,
            "read_state",
            lambda *_a, **_kw: state_io.StateDocument(
                payload="unexpected",
                meta=state_io.Meta(1, "t", ""),
                shape="bare_object",
                path=corrupt_gaps,
            ),
        )
        assert exc_err.register(str(corrupt_gaps)) is None
        assert "TypeError" in capsys.readouterr().err

    def test_numeric_and_refusal(self) -> None:
        class _MyInt(int):
            pass

        class _MyFloat(float):
            pass

        for val in (0, 42, -7, _MyInt(3)):
            assert numeric.is_integer(val) is True
            assert numeric.is_real_number(val) is True

        for val in (3.14, -0.0, float("nan"), float("inf"), _MyFloat(1.5)):
            assert numeric.is_integer(val) is False
            assert numeric.is_real_number(val) is True

        for val in (True, False, "1", None, 1 + 2j, [1]):
            assert numeric.is_integer(val) is False
            assert numeric.is_real_number(val) is False

        assert math.isnan(float("nan"))
        assert refusal.is_refusal(refusal.FailClosedRefusal("no")) is True
        assert refusal.is_refusal(ValueError("nope")) is False
        assert refusal.FailClosedRefusal in refusal.NON_RETRYABLE
