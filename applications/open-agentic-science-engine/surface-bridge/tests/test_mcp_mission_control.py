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

"""Comprehensive offline pytest suite for Mission Control snapshot & action handlers."""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
from pathlib import Path
from typing import Any

import pytest

from scicore import draft_staging, oase_collab
from tools.mcp_server import mission_actions, mission_snapshot, session_store

HUB_URL = "https://hub.example.org"
PROJECT_UUID = "11111111-2222-3333-4444-555555555555"
ALT_PROJECT_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
VALID_SHA256 = "a" * 64


def _write_test_signoff_config(tmp_path: Path, body: str) -> Path:
    cfg_file = tmp_path / "home" / ".config" / "oase" / "config.toml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.parent.chmod(0o700)
    cfg_file.write_text(body, encoding="utf-8")
    cfg_file.chmod(0o600)
    return cfg_file


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate HOME, Hub URL, session bindings, and caches for every test."""
    tmp_path.chmod(0o700)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    xdg = home / ".config"
    xdg.mkdir(parents=True, exist_ok=True)
    xdg.chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("SCION_HUB_URL", HUB_URL)
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "sessions"))
    for var in (
        "OASE_CONFIG",
        "SCION_USER_EMAIL",
        "DDE_HUB_PROJECT_ID",
        "OASE_PROJECT",
        "OASE_PROJECT_NAME",
        "DDE_PROGRAM_SLUG",
        "OASE_PROGRAM_SLUG",
        "OASE_MISSION_CONTROL_HTML",
        "OASE_MISSION_PANE_SNAPSHOT_PATH",
        "OASE_MISSION_EXPORT_DIR",
        "OASE_ALLOWED_LOCAL_ROOT",
        "OASE_DRAFT_STAGING_DIR",
        "OASE_SESSION_DB_PATH",
        "SCION_RAW_IO_DB",
        "SCION_SESSION_ID",
        "OASE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "GEMINI_AGENT_SESSION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    session_store.reset_session_bindings()
    yield tmp_path
    session_store.reset_session_bindings()


def _propfind_xml(entries: list[tuple[str, bool, int]]) -> str:
    """Build a minimal WebDAV PROPFIND multistatus XML payload."""
    parts = ['<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">']
    for href, is_dir, size in entries:
        rtype = "<D:collection/>" if is_dir else ""
        size_el = (
            f"<D:getcontentlength>{size}</D:getcontentlength>" if not is_dir else ""
        )
        parts.append(
            f"<D:response>"
            f"<D:href>{href}</D:href>"
            f"<D:propstat><D:prop>"
            f"<D:resourcetype>{rtype}</D:resourcetype>"
            f"{size_el}"
            f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
            f"</D:response>"
        )
    parts.append("</D:multistatus>")
    return "".join(parts)


# =============================================================================
# 1. mission_snapshot.py: HTML loading, MCP resource defs, email & slug probes
# =============================================================================


class TestSnapshotResourcesAndIdentity:
    def test_get_resource_definitions(self) -> None:
        defs = mission_snapshot.get_resource_definitions()
        assert len(defs) == 1
        res = defs[0]
        assert res["uri"] == session_store.MISSION_CONTROL_RESOURCE_URI
        assert res["mimeType"] == session_store.MISSION_CONTROL_MIME_TYPE
        assert res["_meta"]["ui"]["prefersBorder"] is False

    def test_load_mission_control_html_default_and_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        default_html = mission_snapshot._load_mission_control_html()
        assert "<html" in default_html.lower() or "<!doctype" in default_html.lower()

        custom_file = tmp_path / "custom_mc.html"
        custom_file.write_text("<html><body>custom-ui</body></html>", encoding="utf-8")
        monkeypatch.setenv("OASE_MISSION_CONTROL_HTML", str(custom_file))
        assert mission_snapshot._load_mission_control_html() == (
            "<html><body>custom-ui</body></html>"
        )

        empty_file = tmp_path / "empty.html"
        empty_file.write_text("   \n\t  ", encoding="utf-8")
        monkeypatch.setenv("OASE_MISSION_CONTROL_HTML", str(empty_file))
        with pytest.raises(ValueError, match="empty"):
            mission_snapshot._load_mission_control_html()

        monkeypatch.setenv("OASE_MISSION_CONTROL_HTML", str(tmp_path / "missing.html"))
        with pytest.raises(FileNotFoundError, match="does not exist"):
            mission_snapshot._load_mission_control_html()

    def test_resolve_authenticated_user_email_env_cache_and_live(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Explicit SCION_USER_EMAIL wins.
        monkeypatch.setenv("SCION_USER_EMAIL", "lead@example.org")
        assert (
            mission_snapshot._resolve_authenticated_user_email() == "lead@example.org"
        )
        monkeypatch.delenv("SCION_USER_EMAIL")

        # 2. Cached ~/.scion/credentials.json entry for hub.
        cred_path = tmp_path / "home" / ".scion" / "credentials.json"
        cred_path.parent.mkdir(parents=True, exist_ok=True)
        cred_path.write_text(
            json.dumps({"hubs": {HUB_URL: {"user": {"email": "cached@example.org"}}}}),
            encoding="utf-8",
        )
        assert (
            mission_snapshot._resolve_authenticated_user_email() == "cached@example.org"
        )

        # 3. Corrupt credentials falls through to GET /api/v1/auth/me (nested user).
        cred_path.write_text("{not-json", encoding="utf-8")
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http",
            lambda url, method="GET": json.dumps(
                {"user": {"email": "nested@example.org"}}
            ),
        )
        assert (
            mission_snapshot._resolve_authenticated_user_email() == "nested@example.org"
        )

        # 4. Flat /api/v1/auth/me response.
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http",
            lambda url, method="GET": json.dumps({"email": "flat@example.org"}),
        )
        assert (
            mission_snapshot._resolve_authenticated_user_email() == "flat@example.org"
        )

        # 5. Missing email fails closed.
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http",
            lambda url, method="GET": json.dumps({"user": {"name": "no-email"}}),
        )
        with pytest.raises(RuntimeError, match="GATE_DECISION_AUTH_UNVERIFIED"):
            mission_snapshot._resolve_authenticated_user_email()

    def test_probe_project_program_slug_optional(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Primary .oase-project-lock.json hit
        monkeypatch.setattr(
            mission_snapshot,
            "_dav_get",
            lambda url, *_a, **_k: (
                (
                    200,
                    {},
                    json.dumps({"bound_program_slug": "/kinase-lead/"}),
                )
                if ".oase-project-lock.json" in url
                else (404, {}, "")
            ),
        )
        assert (
            mission_snapshot._probe_project_program_slug_optional(PROJECT_UUID, "s1")
            == "kinase-lead"
        )

        # Corrupt .oase lock falls back to .dde lock with workspace/ prefix
        def fake_dav_fallback(url: str, *_a: Any, **_k: Any) -> tuple[int, dict, str]:
            if ".oase-project-lock.json" in url:
                return 200, {}, "{bad-json"
            return 200, {}, json.dumps({"bound_program_dir": "workspace/legacy-prog/"})

        monkeypatch.setattr(mission_snapshot, "_dav_get", fake_dav_fallback)
        assert (
            mission_snapshot._probe_project_program_slug_optional(PROJECT_UUID, "s1")
            == "legacy-prog"
        )

        # Exceptions return None softly
        def fake_dav_err(_url: str, *_a: Any, **_k: Any) -> tuple[int, dict, str]:
            raise FileNotFoundError("not found")

        monkeypatch.setattr(mission_snapshot, "_dav_get", fake_dav_err)
        assert (
            mission_snapshot._probe_project_program_slug_optional(PROJECT_UUID, "s1")
            is None
        )


# =============================================================================
# 2. mission_snapshot.py: Events tail, budget, persistence, text cap, status
# =============================================================================


class TestSnapshotEventsBudgetAndPersistence:
    def test_fetch_events_ndjson_tail_lines_paths(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert mission_snapshot._fetch_events_ndjson_tail_lines("", "prog") == []
        assert (
            mission_snapshot._fetch_events_ndjson_tail_lines(PROJECT_UUID, None) == []
        )

        # 206 Partial Content starting > 0 drops truncated leading fragment and caches flavor
        monkeypatch.setattr(
            mission_snapshot,
            "_dav_get",
            lambda url, hdrs=None: (
                206,
                {"content-range": "bytes 120-500/501"},
                'partial_cut"}\n{"seq":1}\n\n{"seq":2}\n',
            ),
        )
        lines = mission_snapshot._fetch_events_ndjson_tail_lines(
            PROJECT_UUID, "prog-a", max_lines=5
        )
        assert lines == ['{"seq":1}', '{"seq":2}']
        assert (
            mission_snapshot._PROJECT_CTRL_FLAVOR_CACHE[(PROJECT_UUID, "prog-a")]
            == ".oase/control"
        )

        # 206 starting at byte 0 keeps first line
        monkeypatch.setattr(
            mission_snapshot,
            "_dav_get",
            lambda url, hdrs=None: (
                206,
                {"content-range": "bytes 0-50/51"},
                '{"seq":0}\n{"seq":1}\n',
            ),
        )
        assert mission_snapshot._fetch_events_ndjson_tail_lines(
            PROJECT_UUID, "prog-a"
        ) == ['{"seq":0}', '{"seq":1}']

        # 404 on .oase/control falls back to .dde/control HTTP 200 & caches .dde/control
        calls: list[str] = []

        def fake_dav_fallback(url: str, hdrs: Any = None) -> tuple[int, dict, str]:
            calls.append(url)
            if ".oase/control" in url:
                return 404, {}, "404 page not found"
            return 200, {}, '{"seq":10}\n{"seq":11}\n{"seq":12}\n'

        monkeypatch.setattr(mission_snapshot, "_dav_get", fake_dav_fallback)
        out = mission_snapshot._fetch_events_ndjson_tail_lines(
            PROJECT_UUID, "prog-b", max_lines=2
        )
        assert out == ['{"seq":11}', '{"seq":12}']
        assert (
            mission_snapshot._PROJECT_CTRL_FLAVOR_CACHE[(PROJECT_UUID, "prog-b")]
            == ".dde/control"
        )

        # Next call checks cached .dde/control first
        calls.clear()
        mission_snapshot._fetch_events_ndjson_tail_lines(PROJECT_UUID, "prog-b")
        assert ".dde/control" in calls[0]

        # 416 returns []
        monkeypatch.setattr(
            mission_snapshot, "_dav_get", lambda url, hdrs=None: (416, {}, "")
        )
        assert (
            mission_snapshot._fetch_events_ndjson_tail_lines(PROJECT_UUID, "prog-b")
            == []
        )

        # FileNotFoundError on both dirs returns []
        def raise_fnf(_u: str, _h: Any = None) -> tuple[int, dict, str]:
            raise FileNotFoundError("missing")

        monkeypatch.setattr(mission_snapshot, "_dav_get", raise_fnf)
        assert (
            mission_snapshot._fetch_events_ndjson_tail_lines(PROJECT_UUID, "prog-c")
            == []
        )

        # 500 degrades softly to [] and logs a warning to stderr
        monkeypatch.setattr(
            mission_snapshot,
            "_dav_get",
            lambda url, hdrs=None: (500, {}, "internal server error"),
        )
        assert (
            mission_snapshot._fetch_events_ndjson_tail_lines(PROJECT_UUID, "prog-c")
            == []
        )
        assert "HTTP 500" in capsys.readouterr().err

    def test_persist_latest_snapshot_for_sidecar(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Disabled via "none"
        monkeypatch.setenv("OASE_MISSION_PANE_SNAPSHOT_PATH", "none")
        mission_snapshot._persist_latest_snapshot_for_sidecar({"a": 1})

        # Skipped automatically when PYTEST_CURRENT_TEST is set and no override
        monkeypatch.delenv("OASE_MISSION_PANE_SNAPSHOT_PATH")
        default_target = (
            tmp_path
            / "home"
            / ".local"
            / "share"
            / "oase-mission-pane"
            / "latest_snapshot.json"
        )
        mission_snapshot._persist_latest_snapshot_for_sidecar({"skip": True})
        assert not default_target.exists()

        # Explicit path writes atomically
        override_path = tmp_path / "sidecar" / "snap.json"
        monkeypatch.setenv("OASE_MISSION_PANE_SNAPSHOT_PATH", str(override_path))
        mission_snapshot._persist_latest_snapshot_for_sidecar({"hub_status": "OK"})
        assert json.loads(override_path.read_text(encoding="utf-8")) == {
            "hub_status": "OK"
        }

        # Default path writes when PYTEST_CURRENT_TEST is unset
        monkeypatch.delenv("OASE_MISSION_PANE_SNAPSHOT_PATH")
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        mission_snapshot._persist_latest_snapshot_for_sidecar({"default": 42})
        assert json.loads(default_target.read_text(encoding="utf-8")) == {"default": 42}

        # OSError during replace cleans up temp file and logs to stderr without raising
        bad_dir = tmp_path / "is_a_dir"
        bad_dir.mkdir()
        monkeypatch.setenv("OASE_MISSION_PANE_SNAPSHOT_PATH", str(bad_dir))
        mission_snapshot._persist_latest_snapshot_for_sidecar({"fail": True})
        err = capsys.readouterr().err
        assert "Could not persist sidecar snapshot" in err
        assert list(tmp_path.glob(".is_a_dir.tmp.*")) == []

    def test_enforce_snapshot_budget_and_cap_full_text(self) -> None:
        assert mission_snapshot._cap_full_text("short", max_chars=20) == "short"
        capped = mission_snapshot._cap_full_text("x" * 100, max_chars=30)
        assert capped.endswith("\n...[truncated]")
        assert len(capped) == 30

        # Under budget returns exact object without budget_trimmed
        small = {"verbatim_raw": "exact", "events_tail": ["e1"], "storyline": []}
        assert (
            mission_snapshot._enforce_snapshot_budget(small, max_bytes=10_000) is small
        )

        # Over budget trims events_tail to 20, drops non-urgent storyline items, keeps Needs You/Alert
        payload = {
            "verbatim_raw": "DO-NOT-MUTATE",
            "events_tail": [f"ev-{i}-" + ("z" * 40) for i in range(30)],
            "storyline": [
                {"id": "urgent-1", "status": "Needs You", "body": "keep-me"},
                {"id": "done-1", "status": "Done", "body": "x" * 500},
                {"id": "alert-1", "status": "Alert", "body": "keep-alert"},
                {"id": "working-1", "status": "Working", "body": "y" * 500},
            ],
        }
        trimmed = mission_snapshot._enforce_snapshot_budget(payload, max_bytes=600)
        assert trimmed["budget_trimmed"] is True
        assert trimmed["verbatim_raw"] == "DO-NOT-MUTATE"
        kept_ids = [s["id"] for s in trimmed["storyline"]]
        assert "urgent-1" in kept_ids
        assert "alert-1" in kept_ids
        assert "done-1" not in kept_ids
        assert "working-1" not in kept_ids
        assert len(trimmed["events_tail"]) < 20

        # Even if urgent items alone exceed max_bytes, exits loop cleanly
        urgent_only = {
            "events_tail": [],
            "storyline": [{"id": "u", "status": "Needs You", "body": "a" * 500}],
        }
        still_trimmed = mission_snapshot._enforce_snapshot_budget(
            urgent_only, max_bytes=50
        )
        assert still_trimmed["budget_trimmed"] is True
        assert len(still_trimmed["storyline"]) == 1

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", "Working"),
            ("gate_required", "Needs You"),
            ("awaiting-sign-off", "Needs You"),
            ("blocked", "Alert"),
            ("failed", "Alert"),
            ("rejected", "Alert"),
            ("scientifically_accepted", "Done"),
            ("completed", "Done"),
            ("pass", "Done"),
            ("pending", "Waiting"),
            ("queued", "Waiting"),
            ("in_progress", "Working"),
            ("executing", "Working"),
            ("custom_unknown_state", "Working"),
        ],
    )
    def test_normalize_wo_status(self, raw: str, expected: str) -> None:
        assert mission_snapshot._normalize_wo_status(raw) == expected


# =============================================================================
# 3. mission_snapshot.py: RBAC & admin helpers
# =============================================================================


class TestSnapshotRBACAndAdmin:
    def test_extract_auth_me_role(self) -> None:
        role, flat = mission_snapshot._extract_auth_me_role(
            {"user": {"role": "Admin", "email": "admin@example.org"}, "org": "bio"}
        )
        assert role == "admin"
        assert flat["email"] == "admin@example.org"
        assert flat["org"] == "bio"

        role2, flat2 = mission_snapshot._extract_auth_me_role({"role": "Member"})
        assert role2 == "member"
        assert flat2["role"] == "Member"

        role3, flat3 = mission_snapshot._extract_auth_me_role(None)
        assert role3 == "unknown"
        assert flat3 == {}

    def test_fetch_auth_me_project_members_and_admin_roles_optional(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert mission_snapshot._fetch_auth_me_optional("") is None
        assert (
            mission_snapshot._fetch_project_members_optional("", PROJECT_UUID) is None
        )
        assert mission_snapshot._fetch_project_members_optional(HUB_URL, "") is None
        assert mission_snapshot._fetch_admin_roles_optional("") == []

        # Success paths
        def fake_http_ok(url: str, method: str = "GET", **_k: Any) -> tuple[int, str]:
            if url.endswith("/auth/me"):
                return 200, json.dumps({"user": {"role": "admin"}})
            if "/members" in url:
                return 200, json.dumps({"items": [{"principalId": "u1"}]})
            if url.endswith("/admin/roles"):
                return 200, json.dumps(
                    {"roles": [{"id": "r1", "name": "project-member"}]}
                )
            return 404, ""

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", fake_http_ok)
        assert mission_snapshot._fetch_auth_me_optional(HUB_URL) == {
            "user": {"role": "admin"}
        }
        assert mission_snapshot._fetch_project_members_optional(
            HUB_URL, PROJECT_UUID
        ) == {"items": [{"principalId": "u1"}]}
        assert mission_snapshot._fetch_admin_roles_optional(HUB_URL) == [
            {"id": "r1", "name": "project-member"}
        ]

        # admin/roles alternative shapes: {"items": [...]} and raw list
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps({"items": [{"id": "r2"}]})),
        )
        assert mission_snapshot._fetch_admin_roles_optional(HUB_URL) == [{"id": "r2"}]

        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps([{"id": "r3"}, "ignore"])),
        )
        assert mission_snapshot._fetch_admin_roles_optional(HUB_URL) == [{"id": "r3"}]

        # Non-200 & exceptions fail soft
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (403, "denied")
        )
        assert mission_snapshot._fetch_auth_me_optional(HUB_URL) is None
        assert (
            mission_snapshot._fetch_project_members_optional(HUB_URL, PROJECT_UUID)
            is None
        )
        assert mission_snapshot._fetch_admin_roles_optional(HUB_URL) == []

        def boom(_u: str, **_k: Any) -> tuple[int, str]:
            raise RuntimeError("network down")

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", boom)
        assert mission_snapshot._fetch_auth_me_optional(HUB_URL) is None
        assert (
            mission_snapshot._fetch_project_members_optional(HUB_URL, PROJECT_UUID)
            is None
        )
        assert mission_snapshot._fetch_admin_roles_optional(HUB_URL) == []

    def test_require_oase_admin_authorized_and_denied(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps({"user": {"role": "admin"}})),
        )
        assert mission_snapshot._require_oase_admin(HUB_URL, "kickoff_campaign") is None

        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps({"user": {"role": "scientist"}})),
        )
        denied = mission_snapshot._require_oase_admin(HUB_URL, "kickoff_campaign")
        assert denied is not None
        assert denied["ok"] is False
        assert denied["error_code"] == "ADMIN_REQUIRED"
        assert denied["http_status"] == 403
        assert "scientist" in denied["message"]

        def boom(_u: str, **_k: Any) -> tuple[int, str]:
            raise RuntimeError("unreachable")

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", boom)
        denied_err = mission_snapshot._require_oase_admin(HUB_URL, "kickoff_campaign")
        assert denied_err is not None
        assert denied_err["error_code"] == "ADMIN_REQUIRED"
        assert "unknown" in denied_err["message"]

    def test_require_member_management_access_all_branches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Hub admin authorized directly
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps({"role": "admin"})),
        )
        assert (
            mission_snapshot._require_member_management_access(
                HUB_URL, PROJECT_UUID, "add_project_member"
            )
            is None
        )

        # 2. Non-admin with _capabilities.canManageMembers == True
        def cap_allow(url: str, **_k: Any) -> tuple[int, str]:
            if url.endswith("/auth/me"):
                return 200, json.dumps({"role": "member", "email": "alice@example.org"})
            return 200, json.dumps({"_capabilities": {"canManageMembers": True}})

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", cap_allow)
        assert (
            mission_snapshot._require_member_management_access(
                HUB_URL, PROJECT_UUID, "add_project_member"
            )
            is None
        )

        # 3. Non-admin listed as project-owner in members items
        def owner_allow(url: str, **_k: Any) -> tuple[int, str]:
            if url.endswith("/auth/me"):
                return 200, json.dumps(
                    {"user": {"role": "member", "email": "owner@example.org"}}
                )
            return (
                200,
                json.dumps(
                    {
                        "items": [
                            "skip-non-dict",
                            {
                                "principalId": "OWNER@example.org",
                                "roleName": "project-owner",
                            },
                        ]
                    }
                ),
            )

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", owner_allow)
        assert (
            mission_snapshot._require_member_management_access(
                HUB_URL, PROJECT_UUID, "remove_project_member"
            )
            is None
        )

        # 4. Non-admin regular project-member is denied (403)
        def member_deny(url: str, **_k: Any) -> tuple[int, str]:
            if url.endswith("/auth/me"):
                return 200, json.dumps(
                    {"user": {"role": "member", "email": "bob@example.org"}}
                )
            return (
                200,
                json.dumps(
                    {
                        "capabilities": {"can_manage_members": False},
                        "items": [
                            {
                                "principal_id": "bob@example.org",
                                "role_name": "project-member",
                            }
                        ],
                    }
                ),
            )

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", member_deny)
        denied = mission_snapshot._require_member_management_access(
            HUB_URL, PROJECT_UUID, "add_project_member"
        )
        assert denied is not None
        assert denied["error_code"] == "ADMIN_REQUIRED"
        assert denied["http_status"] == 403

        # 5. Exceptions on both auth/me and members fail closed
        def boom(_u: str, **_k: Any) -> tuple[int, str]:
            raise RuntimeError("timeout")

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", boom)
        denied2 = mission_snapshot._require_member_management_access(
            HUB_URL, PROJECT_UUID, "add_project_member"
        )
        assert denied2 is not None
        assert denied2["error_code"] == "ADMIN_REQUIRED"

    def test_resolve_project_role_uuid_all_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Explicit role_definition_id short-circuits without HTTP
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-admin", role_definition_id="role-uuid-1"
        )
        assert (rid, rname, err) == ("role-uuid-1", "project-admin", None)

        # Missing both returns 400 INVALID_ROLE
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(HUB_URL)
        assert rid is None
        assert err is not None
        assert err["error_code"] == "INVALID_ROLE"
        assert err["http_status"] == 400

        # Matching project-scoped role (ignores hub-scoped role with same name)
        roles_payload = {
            "roles": [
                "not-a-dict",
                {"id": "hub-1", "name": "project-admin", "scopeType": "hub"},
                {
                    "id": "proj-adm-uuid",
                    "name": "project-admin",
                    "scopeType": "project",
                },
            ]
        }
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (200, json.dumps(roles_payload)),
        )
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="PROJECT-ADMIN"
        )
        assert (rid, rname, err) == ("proj-adm-uuid", "project-admin", None)

        # Not found returns 404 PROJECT_ROLE_NOT_FOUND
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="nonexistent-role"
        )
        assert rid is None
        assert err is not None
        assert err["error_code"] == "PROJECT_ROLE_NOT_FOUND"
        assert err["http_status"] == 404

        # List payload shape and items payload shape
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (
                200,
                json.dumps(
                    [{"id": "pm-1", "name": "project-member", "scope_type": "project"}]
                ),
            ),
        )
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-member"
        )
        assert (rid, rname, err) == ("pm-1", "project-member", None)

        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "po-1",
                                "name": "project-owner",
                                "scopeType": "project",
                            }
                        ]
                    }
                ),
            ),
        )
        rid, rname, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-owner"
        )
        assert (rid, rname, err) == ("po-1", "project-owner", None)

        # Non-200 status -> ROLES_LOOKUP_FAILED
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (403, "forbidden")
        )
        _, _, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-member"
        )
        assert err is not None
        assert err["error_code"] == "ROLES_LOOKUP_FAILED"
        assert err["http_status"] == 403

        # Invalid JSON -> 502 ROLES_LOOKUP_FAILED
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (200, "{broken")
        )
        _, _, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-member"
        )
        assert err is not None
        assert err["error_code"] == "ROLES_LOOKUP_FAILED"
        assert err["http_status"] == 502

        # HTTP exception -> 502 ROLES_LOOKUP_FAILED
        def boom(_u: str, **_k: Any) -> tuple[int, str]:
            raise RuntimeError("socket reset")

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", boom)
        _, _, err = mission_snapshot._resolve_project_role_uuid(
            HUB_URL, role_name="project-member"
        )
        assert err is not None
        assert err["error_code"] == "ROLES_LOOKUP_FAILED"
        assert err["http_status"] == 502


# =============================================================================
# 4. mission_snapshot.py: Decision log, liabilities, work orders, DAV, decisions
# =============================================================================


class TestSnapshotDataFetchers:
    def test_fetch_decision_log_and_liability_tracker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert (
            mission_snapshot._fetch_decision_log_entries_optional(PROJECT_UUID, None)
            == []
        )
        assert mission_snapshot._fetch_liability_tracker_md_optional("", "prog") == (
            None,
            None,
        )

        dec_md = (
            "# Decision Log\n\n"
            "## DEC-001 — Advance Lead Series (2026-05-01)\n"
            "**State: `APPROVED`.** **Type:** Stage Gate **Decided by:** user:lead@example.org\n\n"
            "Proceed to wet-lab validation.\n"
        )
        liab_md = (
            "# Liability Tracker\n| Compound | hERG |\n|---|---|\n| C1 | >30 uM |\n"
        )

        def fake_dav_body(
            _pid: str, rel: str, use_cache: bool = True
        ) -> tuple[str, dict]:
            if "decision-log.md" in rel:
                return dec_md, {"etag": '"e1"'}
            if "liability-tracker.md" in rel:
                return liab_md, {"etag": '"e2"'}
            raise FileNotFoundError(rel)

        monkeypatch.setattr(mission_snapshot, "_fetch_dav_body_meta", fake_dav_body)
        entries = mission_snapshot._fetch_decision_log_entries_optional(
            PROJECT_UUID, "prog"
        )
        assert len(entries) == 1
        assert entries[0]["id"] == "DEC-001"
        assert entries[0]["source_path"] == "prog/program-state/decision-log.md"
        assert "Advance Lead Series" in entries[0]["full_text"]

        body, path = mission_snapshot._fetch_liability_tracker_md_optional(
            PROJECT_UUID, "prog"
        )
        assert body == liab_md
        assert path == "prog/program-state/liability-tracker.md"

        # FileNotFoundError & unexpected exceptions fail soft
        def raise_fnf(_pid: str, _rel: str, **_k: Any) -> tuple[str, dict]:
            raise FileNotFoundError("missing")

        monkeypatch.setattr(mission_snapshot, "_fetch_dav_body_meta", raise_fnf)
        assert (
            mission_snapshot._fetch_decision_log_entries_optional(PROJECT_UUID, "prog")
            == []
        )
        assert mission_snapshot._fetch_liability_tracker_md_optional(
            PROJECT_UUID, "prog"
        ) == (None, None)

        def raise_err(_pid: str, _rel: str, **_k: Any) -> tuple[str, dict]:
            raise RuntimeError("boom")

        monkeypatch.setattr(mission_snapshot, "_fetch_dav_body_meta", raise_err)
        assert (
            mission_snapshot._fetch_decision_log_entries_optional(PROJECT_UUID, "prog")
            == []
        )
        assert mission_snapshot._fetch_liability_tracker_md_optional(
            PROJECT_UUID, "prog"
        ) == (None, None)

    def test_fetch_work_order_docs_optional(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert mission_snapshot._fetch_work_order_docs_optional("", "prog") == []

        wo_base = f"/api/v1/projects/{PROJECT_UUID}/dav/prog/.dde/control/work-orders"
        xml_body = _propfind_xml(
            [
                (f"{wo_base}/", True, 0),
                (f"{wo_base}/README.txt", False, 10),
                (f"{wo_base}/WO-001-r1.json", False, 50),
                (f"{wo_base}/WO-001-r2.json", False, 80),
                (f"{wo_base}/WO-002-r1.json", False, 60),
                (f"{wo_base}/WO-003-r1.json", False, 60),
                (f"{wo_base}/WO-004-r1.json", False, 60),
            ]
        )

        def fake_propfind(url: str, **_k: Any) -> tuple[int, str]:
            if ".oase/control" in url:
                return 404, "<title>404 Not Found</title>"
            return 207, xml_body

        wo_docs_map = {
            "prog/.dde/control/work-orders/WO-001-r2.json": json.dumps(
                {
                    "work_order_id": "WO-001",
                    "revision": 2,
                    "decision_question": "Q" * 180,
                    "requested_role": "med-chem",
                    "assigned_agent": "chem-worker",
                    "stage": "Hit-to-Lead",
                    "cycle": 3,
                    "state": "gate_required",
                    "updated_at": "2026-05-01T12:00:00Z",
                    "context": {
                        "target": "EGFR",
                        "content": "Scope summary - Assay: SPR - Cutoff: 50 nM",
                        "artifact_links": ["findings/a.md"],
                        "snapshot": "snap.json",
                        "snapshot_sha256": VALID_SHA256,
                        "priority": "high",
                    },
                }
            ),
            "prog/.dde/control/work-orders/WO-002-r1.json": json.dumps(
                {
                    "title": "Work Order WO-002 Execution",
                    "revision": "not-an-int",
                    "state": "completed",
                    "context": "Plain string context",
                    "summary": "Done summary",
                }
            ),
            "prog/.dde/control/work-orders/WO-003-r1.json": json.dumps(["not-a-dict"]),
        }

        def fake_dav_body(
            _pid: str, rel: str, use_cache: bool = True
        ) -> tuple[str, dict]:
            if rel in wo_docs_map:
                return wo_docs_map[rel], {}
            raise RuntimeError("corrupt doc")

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", fake_propfind)
        monkeypatch.setattr(mission_snapshot, "_fetch_dav_body_meta", fake_dav_body)

        docs = mission_snapshot._fetch_work_order_docs_optional(PROJECT_UUID, "prog")
        # WO-003 (non-dict) and WO-004 (fetch error) skipped; WO-002 > WO-001 order
        assert [d["work_order_id"] for d in docs] == ["WO-002", "WO-001"]
        wo1 = docs[1]
        assert wo1["revision"] == 2
        assert wo1["status"] == "Needs You"
        assert wo1["title"].endswith("...")
        assert len(wo1["title"]) <= 160
        assert "med-chem" in wo1["agents"]
        assert "chem-worker" in wo1["agents"]
        assert "**Target:** EGFR" in wo1["full_text"]
        assert "**Artifact Links:** findings/a.md" in wo1["full_text"]
        assert "**Context Snapshot:** `snap.json`" in wo1["full_text"]
        assert "**priority:** high" in wo1["full_text"]

        wo2 = docs[0]
        assert wo2["revision"] == 1
        assert wo2["status"] == "Done"
        assert "Plain string context" in wo2["full_text"]

        # Error branches: 500, bad XML, exception all return []
        for bad_res in [
            lambda _u, **_k: (500, "err"),
            lambda _u, **_k: (207, "<unclosed"),
            lambda _u, **_k: (_ for _ in ()).throw(RuntimeError("net")),
        ]:
            monkeypatch.setattr(mission_snapshot, "_sso_http_status", bad_res)
            assert (
                mission_snapshot._fetch_work_order_docs_optional(PROJECT_UUID, "prog2")
                == []
            )

    def test_dav_propfind_artifacts_sop_and_materialize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert mission_snapshot._fetch_dav_artifacts_and_sop_optional("", "prog") == (
            [],
            None,
            None,
            None,
        )

        # Error handling in _dav_propfind_entries_optional
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (500, "err")
        )
        assert mission_snapshot._dav_propfind_entries_optional(PROJECT_UUID, "p") == []
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (207, "<bad-xml")
        )
        assert mission_snapshot._dav_propfind_entries_optional(PROJECT_UUID, "p") == []
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert mission_snapshot._dav_propfind_entries_optional(PROJECT_UUID, "p") == []

        prefix = f"/api/v1/projects/{PROJECT_UUID}/dav"
        dir_listings = {
            "prog": [
                (f"{prefix}/prog/", True, 0),
                (f"{prefix}/prog/validation_record.md", False, 100),
                (f"{prefix}/prog/notes.md", False, 50),  # root non-whitelisted ignored
                (f"{prefix}/prog/.hidden.md", False, 10),  # hidden ignored
            ],
            "prog/executive": [
                (f"{prefix}/prog/executive/", True, 0),
                (f"{prefix}/prog/executive/exec-brief.md", False, 90),
                (f"{prefix}/prog/executive/plot.png", False, 200),  # non-text ignored
                (
                    f"{prefix}/prog/executive/stream.ndjson",
                    False,
                    200,
                ),  # ndjson ignored
            ],
            "prog/program-state": [
                (f"{prefix}/prog/program-state/decision-log.md", False, 80),
            ],
            "prog/findings": [
                (f"{prefix}/prog/findings/hit_id/", True, 0),
            ],
            "prog/findings/hit_id": [
                (f"{prefix}/prog/findings/hit_id/sar.csv", False, 40),
                (f"{prefix}/prog/findings/hit_id/missing.md", False, 40),
            ],
            "prog/gates": [
                (f"{prefix}/prog/gates/g1/", True, 0),
            ],
            "prog/gates/g1": [
                (f"{prefix}/prog/gates/g1/experiment-sop.md", False, 150),
            ],
        }

        def fake_propfind(url: str, **_k: Any) -> tuple[int, str]:
            rel = url.split("/dav/", 1)[1].rstrip("/")
            if rel in dir_listings:
                return 207, _propfind_xml(dir_listings[rel])
            return 404, "<title>404 Not Found</title>"

        file_bodies = {
            "prog/validation_record.md": "# Validation Record\nAll checks passed.\n",
            "prog/executive/exec-brief.md": "# Executive Brief\nSummary.\n",
            "prog/program-state/decision-log.md": "# Decision Log\n",
            "prog/findings/hit_id/sar.csv": "id,ic50_nm\nC1,12.5\n",
            "prog/gates/g1/experiment-sop.md": (
                "# SPR Binding Assay SOP\n**Protocol ID:** SPR-2026-01\nStep 1: Coat chip.\n"
            ),
        }

        def fake_dav_body(
            _pid: str, rel: str, use_cache: bool = True
        ) -> tuple[str, dict]:
            if rel in file_bodies:
                return file_bodies[rel], {}
            raise FileNotFoundError(rel)

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", fake_propfind)
        monkeypatch.setattr(mission_snapshot, "_fetch_dav_body_meta", fake_dav_body)

        arts, bench, wlg, sop = mission_snapshot._fetch_dav_artifacts_and_sop_optional(
            PROJECT_UUID, "prog"
        )
        art_paths = {a["path"] for a in arts}
        assert "prog/gates/g1/experiment-sop.md" in art_paths
        assert "prog/validation_record.md" in art_paths
        assert "prog/findings/hit_id/sar.csv" in art_paths
        assert "prog/notes.md" not in art_paths
        assert "prog/executive/plot.png" not in art_paths
        assert sop is not None
        assert sop["title"] == "SPR Binding Assay SOP"
        assert sop["protocol_id"] == "SPR-2026-01"
        assert wlg is not None and wlg["wet_lab_gate_reached"] is True
        assert bench is not None and bench["sop_attached"] is True

        # Materialize DAV bench directory to OASE_MISSION_EXPORT_DIR
        export_dir = tmp_path / "exports"
        monkeypatch.setenv("OASE_MISSION_EXPORT_DIR", str(export_dir))
        root, written = mission_snapshot._materialize_dav_bench_dir(
            PROJECT_UUID, "prog"
        )
        assert root == (export_dir / "prog").resolve()
        assert len(written) == len(arts)
        assert (root / "gates" / "g1" / "experiment-sop.md").is_file()

        # Path traversal & empty-path entries in artifacts are skipped BEFORE fetching remote DAV body
        file_bodies["prog/../../escape.md"] = "should-not-write"
        fetched_paths: list[str] = []
        orig_fetch = mission_snapshot._fetch_dav_body_meta

        def _spy_fetch(pid: str, rel: str, **kw: Any) -> tuple[str, dict[str, Any]]:
            fetched_paths.append(rel)
            return orig_fetch(pid, rel, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(mission_snapshot, "_fetch_dav_body_meta", _spy_fetch)
            mp.setattr(
                mission_snapshot,
                "_fetch_dav_artifacts_and_sop_optional",
                lambda _pid, _slug: (
                    [
                        {"path": ""},
                        {"path": "prog/../../escape.md"},
                        {"path": "prog/validation_record.md"},
                    ],
                    None,
                    None,
                    None,
                ),
            )
            root2, written2 = mission_snapshot._materialize_dav_bench_dir(
                PROJECT_UUID, "prog"
            )
        assert root2 == (export_dir / "prog").resolve()
        assert len(written2) == 1
        assert fetched_paths == ["prog/validation_record.md"]
        assert not (export_dir.parent / "escape.md").exists()

        # Empty artifacts fails closed (via real _fetch_dav_artifacts_and_sop_optional -> 404)
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (404, "")
        )
        with pytest.raises(ValueError, match="No live WebDAV deliverable artifacts"):
            mission_snapshot._materialize_dav_bench_dir(PROJECT_UUID, "prog")

    def test_fetch_scion_decisions_and_error_builder(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert (
            mission_snapshot._fetch_scion_decisions_optional("", PROJECT_UUID)[
                "supported"
            ]
            is False
        )

        # 404 degrades silently to supported=False
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (404, "not found")
        )
        res404 = mission_snapshot._fetch_scion_decisions_optional(HUB_URL, PROJECT_UUID)
        assert res404["supported"] is False

        # 500 and exception degrade to supported=False
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (500, "err")
        )
        assert (
            mission_snapshot._fetch_scion_decisions_optional(HUB_URL, PROJECT_UUID)[
                "supported"
            ]
            is False
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda _u, **_k: (_ for _ in ()).throw(RuntimeError("net")),
        )
        assert (
            mission_snapshot._fetch_scion_decisions_optional(HUB_URL, PROJECT_UUID)[
                "supported"
            ]
            is False
        )

        # 200 success with pending + made entries
        def fake_decisions(url: str, **_k: Any) -> tuple[int, str]:
            if "tab=pending" in url:
                return (
                    200,
                    json.dumps(
                        {
                            "counts": {"waitingOnYou": 2, "waitingOnOthers": 1},
                            "prompts": [{"id": "p1", "question": "Proceed?"}],
                        }
                    ),
                )
            return 200, json.dumps({"entries": [{"id": "m1", "choice": "approve"}]})

        monkeypatch.setattr(mission_snapshot, "_sso_http_status", fake_decisions)
        ok_dec = mission_snapshot._fetch_scion_decisions_optional(HUB_URL, PROJECT_UUID)
        assert ok_dec["supported"] is True
        assert ok_dec["counts"] == {"waiting_on_you": 2, "waiting_on_others": 1}
        assert len(ok_dec["pending_prompts"]) == 1
        assert len(ok_dec["made_entries"]) == 1

        # Malformed JSON on both tabs still returns supported=True with empty lists
        monkeypatch.setattr(
            mission_snapshot, "_sso_http_status", lambda _u, **_k: (200, "{bad-json")
        )
        bad_json_dec = mission_snapshot._fetch_scion_decisions_optional(
            HUB_URL, PROJECT_UUID
        )
        assert bad_json_dec["supported"] is True
        assert bad_json_dec["pending_prompts"] == []
        assert bad_json_dec["made_entries"] == []

        # _build_scion_decision_error_response branches
        err_sess = mission_snapshot._build_scion_decision_error_response(
            403,
            json.dumps(
                {"error": {"code": "session_required", "message": "OIDC needed"}}
            ),
            "answer_scion_decision",
        )
        assert err_sess["isError"] is True
        assert err_sess["structuredContent"]["error_code"] == "SESSION_REQUIRED"
        assert err_sess["structuredContent"]["session_required"] is True

        err_409 = mission_snapshot._build_scion_decision_error_response(
            409,
            json.dumps({"code": "ALREADY_ANSWERED", "message": "Already resolved"}),
            "answer_scion_decision",
        )
        assert err_409["structuredContent"]["error_code"] == "ALREADY_ANSWERED"
        assert err_409["structuredContent"]["http_status"] == 409

        err_none = mission_snapshot._build_scion_decision_error_response(
            None, "plain failure", "dismiss_scion_decision"
        )
        assert err_none["structuredContent"]["error_code"] == "HUB_NO_STATUS"
        assert err_none["structuredContent"]["session_required"] is False


# =============================================================================
# 5. mission_snapshot.py: End-to-end _collect_mission_control_snapshot & tools
# =============================================================================


class TestCollectMissionControlSnapshotEndToEnd:
    def test_end_to_end_snapshot_and_summary_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Prepare a local staged draft to exercise staged_drafts summary formatting
        staging_dir = tmp_path / "home" / ".cache" / "oase" / "staged"
        src_file = tmp_path / "home" / ".cache" / "oase" / "sop.md"
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_text("# Draft SOP\nStep 1\n", encoding="utf-8")
        draft_staging.stage_draft(
            src_file,
            target_system="benchling-eln",
            staging_dir=str(staging_dir),
            actor="user:lead@example.org",
        )

        projects_payload = {
            "projects": [
                {"id": PROJECT_UUID, "slug": "egfr-prog", "name": "EGFR Discovery"}
            ]
        }
        agents_payload = {
            "agents": [
                {
                    "name": "science-program-lead",
                    "status": "running",
                    "activity": "waiting_for_input",
                }
            ]
        }
        messages_payload = {
            "items": [
                {
                    "id": "msg-1",
                    "projectId": PROJECT_UUID,
                    "sender": "agent:science-program-lead",
                    "recipient": "user:lead@example.org",
                    "msg": "Gate review requested for WO-001.",
                    "createdAt": "2026-05-01T10:00:00Z",
                },
                {
                    "id": "msg-other",
                    "projectId": ALT_PROJECT_UUID,
                    "sender": "agent:other",
                    "msg": "Should be filtered out",
                },
            ]
        }

        def fake_sso_http(url: str, method: str = "GET", **_k: Any) -> str:
            if url.endswith("/api/v1/projects"):
                return json.dumps(projects_payload)
            if url.endswith(f"/api/v1/projects/{PROJECT_UUID}/agents"):
                return json.dumps(agents_payload)
            if "/api/v1/messages?" in url:
                return json.dumps(messages_payload)
            raise AssertionError(f"Unexpected _sso_http URL: {url}")

        def fake_sso_http_status(
            url: str, method: str = "GET", **_k: Any
        ) -> tuple[int, str]:
            if url.endswith("/api/v1/auth/me"):
                return 200, json.dumps(
                    {"user": {"role": "admin", "email": "a@example.org"}}
                )
            if url.endswith(f"/api/v1/projects/{PROJECT_UUID}/members"):
                return 200, json.dumps(
                    {
                        "items": [
                            {
                                "principalId": "a@example.org",
                                "roleName": "project-owner",
                            }
                        ]
                    }
                )
            if url.endswith("/api/v1/admin/roles"):
                return 200, json.dumps(
                    {
                        "roles": [
                            {
                                "id": "r1",
                                "name": "project-member",
                                "scopeType": "project",
                            }
                        ]
                    }
                )
            if "decisions?tab=pending" in url:
                return 200, json.dumps(
                    {
                        "counts": {"waitingOnYou": 1, "waitingOnOthers": 0},
                        "prompts": [{"id": "dec-1"}],
                    }
                )
            if "decisions?tab=made" in url:
                return 200, json.dumps({"entries": []})
            if method == "PROPFIND":
                return 404, "<title>404 Not Found</title>"
            return 404, ""

        monkeypatch.setattr(mission_snapshot, "_use_scion_cli", lambda: False)
        monkeypatch.setattr(mission_snapshot, "_sso_http", fake_sso_http)
        monkeypatch.setattr(mission_snapshot, "_sso_http_status", fake_sso_http_status)
        monkeypatch.setattr(
            mission_snapshot,
            "_probe_project_program_slug_optional",
            lambda _pid, _sid: "egfr-prog",
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_events_ndjson_tail_lines",
            lambda _pid, _slug: [json.dumps({"event": "wo.created", "wo": "WO-001"})],
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_decision_log_entries_optional",
            lambda _pid, _slug, n=15: [
                {
                    "id": "DEC-001",
                    "title": "Wet-lab readiness checkpoint",
                    "summary": "Pause for wet-lab validation",
                    "decided_by": "user:lead@example.org",
                    "date": "2026-05-01",
                }
            ],
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_work_order_docs_optional",
            lambda _pid, _slug: [{"work_order_id": "WO-001", "status": "Needs You"}],
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_collaboration_bundle_optional",
            lambda _pid, _slug: oase_collab.build_collaboration_bundle(),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_dav_artifacts_and_sop_optional",
            lambda _pid, _slug: ([], None, None, None),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_liability_tracker_md_optional",
            lambda _pid, _slug: (
                "# Liabilities\nNone\n",
                "egfr-prog/program-state/liability-tracker.md",
            ),
        )

        res = mission_snapshot._tool_open_oase_mission_control(
            {"include_a2ui": True, "staging_dir": str(staging_dir)}
        )
        snap = res["structuredContent"]
        assert snap["hub_status"] == "OK"
        assert snap["selected_project_id"] == PROJECT_UUID
        assert snap["program_slug"] == "egfr-prog"
        assert "a2ui_v09" in snap
        # Wet-lab gate fallback triggered from decision_log even when DAV SOP is absent
        assert snap["wet_lab_gate"]["wet_lab_gate_reached"] is True
        # Collaboration audit trail enriched with decision log
        assert "user:lead@example.org" in snap["collaboration"]["scientists"]

        text = res["content"][0]["text"]
        assert "oase Mission Control" in text
        assert "Staged Drafts: 1 total" in text
        assert "Economics" in text

    def test_snapshot_cli_mode_empty_projects_and_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Unreachable Hub with allow_unreachable_empty_launch=True returns DEPENDENCY_UNAVAILABLE
        def fail_http(_url: str, **_k: Any) -> str:
            raise RuntimeError("connection refused")

        monkeypatch.setattr(mission_snapshot, "_sso_http", fail_http)
        res = mission_snapshot._tool_oase_mission_snapshot({})
        snap = res["structuredContent"]
        assert snap["hub_status"] == "UNREACHABLE"
        assert snap["capability_state"] == "DEPENDENCY_UNAVAILABLE"
        assert "Hub unreachable" in res["content"][0]["text"]

        # With explicit project_id, _tool_oase_mission_snapshot fails closed (re-raises)
        with pytest.raises(RuntimeError, match="connection refused"):
            mission_snapshot._tool_oase_mission_snapshot({"project_id": PROJECT_UUID})

        # 2. Empty projects list executes non-selected branch (still fetches auth/me + admin roles)
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http",
            lambda url, **_k: json.dumps({"projects": []}),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http_status",
            lambda url, **_k: (
                (200, json.dumps({"role": "admin"}))
                if url.endswith("/auth/me")
                else (200, json.dumps({"roles": [{"id": "r1"}]}))
            ),
        )
        empty_snap = mission_snapshot._collect_mission_control_snapshot({})
        assert empty_snap["selected_project_id"] is None
        assert empty_snap["hub_status"] == "OK"

        # 3. _use_scion_cli()=True mode + OASE_PROJECT env selection + slug_now is None branch
        monkeypatch.setenv("OASE_PROJECT", PROJECT_UUID)
        monkeypatch.setattr(mission_snapshot, "_use_scion_cli", lambda: True)
        monkeypatch.setattr(
            mission_snapshot,
            "_sso_http",
            lambda _u, **_k: json.dumps({"projects": [{"id": PROJECT_UUID}]}),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_run_scion",
            lambda cmd: json.dumps(
                [{"name": "controller"}]
                if cmd[0] == "list"
                else [{"id": "m1", "msg": "hi"}]
            ),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_probe_project_program_slug_optional",
            lambda _pid, _sid: None,
        )
        cli_snap = mission_snapshot._collect_mission_control_snapshot({})
        assert cli_snap["selected_project_id"] == PROJECT_UUID
        assert cli_snap["program_slug"] is None

        # 4. Explicit session_id with existing binding checks conflict & uses bound slug
        session_store.bind_session_project(
            "sess-1", PROJECT_UUID, program_slug="bound-slug"
        )
        monkeypatch.setattr(
            mission_snapshot, "_fetch_events_ndjson_tail_lines", lambda _p, _s: []
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_decision_log_entries_optional",
            lambda _p, _s, n=15: [],
        )
        monkeypatch.setattr(
            mission_snapshot, "_fetch_work_order_docs_optional", lambda _p, _s: []
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_collaboration_bundle_optional",
            lambda _p, _s: None,
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_dav_artifacts_and_sop_optional",
            lambda _p, _s: ([], None, None, None),
        )
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_liability_tracker_md_optional",
            lambda _p, _s: (None, None),
        )
        bound_snap = mission_snapshot._collect_mission_control_snapshot(
            {"session_id": "sess-1", "project_id": PROJECT_UUID}
        )
        assert bound_snap["program_slug"] == "bound-slug"

        # Implicit project selection from existing session binding when project_id is omitted
        bound_implicit = mission_snapshot._collect_mission_control_snapshot(
            {"session_id": "sess-1"}
        )
        assert bound_implicit["selected_project_id"] == PROJECT_UUID
        assert bound_implicit["program_slug"] == "bound-slug"

    def test_format_mission_control_summary_text_attention_queue(self) -> None:
        text = mission_snapshot._format_mission_control_summary_text(
            {
                "hub_status": "OK",
                "selected_project_id": PROJECT_UUID,
                "selected_project_name": "Alpha",
                "program_slug": "alpha-prog",
                "summary_counts": {"total_agents": 2, "needs_you": 1},
                "sanitize_summary": {"verified_envelopes": 1, "total_envelopes": 1},
                "rtt_ms": 12.34,
                "economics": {
                    "gate_policy": "LOGGED_NOT_GATED",
                    "total_api_calls": 5,
                    "cache_hits": 2,
                    "cache_hit_rate_pct": 40.0,
                    "total_bytes_avoided": 1024,
                },
                "attention_queue": [
                    {
                        "state": "Needs You",
                        "agent": "science-program-lead",
                        "human_view": {"headline": "Sign off Gate 1"},
                        "sha256_verbatim": VALID_SHA256,
                    }
                ],
            }
        )
        assert "RTT: 12.3 ms" in text
        assert "40.0%" in text
        assert "[Needs You] @science-program-lead: Sign off Gate 1" in text


# =============================================================================
# 6. mission_actions.py: Dispatch, aliases, project context, kickoff_campaign
# =============================================================================


class TestMissionActionsDispatchAndKickoff:
    def test_unknown_action_rejected(self) -> None:
        with pytest.raises(ValueError, match="Invalid `action` 'bogus_action'"):
            mission_actions._tool_oase_mission_action({"action": "bogus_action"})

    def test_resolve_action_project_context(self) -> None:
        # Unbound and missing project_id -> ValueError
        with pytest.raises(ValueError, match="`project_id` is required"):
            mission_actions._resolve_action_project_context({})

        # Explicit project_id without session_id -> mc-ui-<pid>
        pid, sid = mission_actions._resolve_action_project_context(
            {"project_id": PROJECT_UUID}
        )
        assert pid == PROJECT_UUID
        assert sid == f"mc-ui-{PROJECT_UUID}"

        # Session binding fallback when project_id omitted
        session_store.bind_session_project("stdio-pid-test", PROJECT_UUID)
        monkeypatch_sid = "stdio-pid-test"
        pid2, sid2 = mission_actions._resolve_action_project_context(
            {"session_id": monkeypatch_sid}
        )
        assert pid2 == PROJECT_UUID
        assert sid2 == monkeypatch_sid

        # Default binding lookup without explicit session_id
        default_sid = session_store._resolve_session_id()
        session_store.bind_session_project(default_sid, PROJECT_UUID)
        pid3, sid3 = mission_actions._resolve_action_project_context({})
        assert pid3 == PROJECT_UUID
        assert sid3 == f"mc-ui-{PROJECT_UUID}"

    def test_kickoff_campaign_rbac_validation_and_happy_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Non-admin denied
        monkeypatch.setattr(
            mission_actions,
            "_require_oase_admin",
            lambda _h, act: {
                "ok": False,
                "error_code": "ADMIN_REQUIRED",
                "http_status": 403,
                "message": f"denied {act}",
            },
        )
        denied = mission_actions._tool_oase_mission_action(
            {"action": "kickoff_campaign", "directive": "Find binders"}
        )
        assert denied["isError"] is True
        assert denied["structuredContent"]["error_code"] == "ADMIN_REQUIRED"

        # Authorized admin
        monkeypatch.setattr(mission_actions, "_require_oase_admin", lambda _h, _a: None)

        # Missing directive -> ValueError
        with pytest.raises(ValueError, match="`directive`"):
            mission_actions._tool_oase_mission_action({"action": "kickoff_campaign"})

        # Missing both project_id and project_name (and no binding) -> ValueError
        with pytest.raises(ValueError, match="`project_id` or `project_name`"):
            mission_actions._tool_oase_mission_action(
                {"action": "kickoff_campaign", "directive": "Screen library"}
            )

        # Create project + bootstrap + refreshed snapshot
        create_calls: list[dict[str, Any]] = []
        boot_calls: list[dict[str, Any]] = []

        def fake_create(c_args: dict[str, Any]) -> str:
            create_calls.append(c_args)
            return json.dumps({"project_id": PROJECT_UUID, "slug": "egfr-new"})

        def fake_boot(b_args: dict[str, Any]) -> str:
            boot_calls.append(b_args)
            return json.dumps(
                {"project_id": PROJECT_UUID, "program_slug": "egfr-prog", "ok": True}
            )

        monkeypatch.setattr(mission_actions, "_tool_create_project", fake_create)
        monkeypatch.setattr(mission_actions, "_tool_bootstrap_campaign", fake_boot)
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )

        res = mission_actions._tool_oase_mission_action(
            {
                "action": "kickoff_campaign",
                "project_name": "EGFR New",
                "directive": "Design selective inhibitors",
                "service_account_email": "sa@example.org",
                "gcp_project_id": "gcp-proj-1",
                "goal": "IC50 < 10 nM",
                "target": "EGFR",
                "modality": "small_molecule",
            }
        )
        assert res["isError"] is False
        sc = res["structuredContent"]
        assert sc["status"] == "CAMPAIGN_KICKOFF_STARTED"
        assert sc["project_id"] == PROJECT_UUID
        assert sc["program_slug"] == "egfr-prog"
        assert sc["snapshot"] == {"hub_status": "OK"}
        assert create_calls[0]["gcp_project_id"] == "gcp-proj-1"
        assert boot_calls[0]["target"] == "EGFR"

        # Existing bound session fallback + non-JSON responses + snapshot exception
        session_store.bind_session_project("kick-sid", PROJECT_UUID)
        monkeypatch.setattr(
            mission_actions, "_tool_create_project", lambda _a: "plain-created"
        )
        monkeypatch.setattr(
            mission_actions, "_tool_bootstrap_campaign", lambda _a: "non-json-raw"
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("snap fail")),
        )
        res2 = mission_actions._tool_oase_mission_action(
            {
                "action": "kickoff_campaign",
                "project_name": "Fallback Proj",
                "session_id": "kick-sid",
                "directive": "Continue campaign",
                "program_slug": "custom-slug",
            }
        )
        assert res2["structuredContent"]["created_project"] == {"raw": "plain-created"}
        assert res2["structuredContent"]["bootstrap"] == {"raw": "non-json-raw"}
        assert "snapshot" not in res2["structuredContent"]


# =============================================================================
# 7. mission_actions.py: Scion native decisions (answer & dismiss)
# =============================================================================


class TestMissionActionsScionDecisions:
    def test_answer_scion_decision(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Validation errors
        for bad_row in ("", "../etc", "a/b", "a\\b", "bad\x00id"):
            with pytest.raises(ValueError, match="`row_id`"):
                mission_actions._tool_oase_mission_action(
                    {
                        "action": "answer_scion_decision",
                        "row_id": bad_row,
                        "choice_id": "yes",
                    }
                )
        with pytest.raises(ValueError, match="`choice_id`"):
            mission_actions._tool_oase_mission_action(
                {"action": "answer_scion_decision", "row_id": "row-1"}
            )

        # Hub 403 session_required returns fail-closed error response
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (
                403,
                json.dumps({"error": {"code": "session_required"}}),
            ),
        )
        err = mission_actions._tool_oase_mission_action(
            {
                "action": "answer_scion_decision",
                "row_id": "row-1",
                "choice_id": "approve",
            }
        )
        assert err["isError"] is True
        assert err["structuredContent"]["error_code"] == "SESSION_REQUIRED"

        # Happy path with other_text + refreshed snapshot
        captured: dict[str, Any] = {}

        def fake_post(url: str, **kwargs: Any) -> tuple[int, str]:
            captured["url"] = url
            captured["body"] = json.loads(kwargs["data"])
            return (
                200,
                json.dumps(
                    {
                        "decision": {"id": "row-1", "status": "answered"},
                        "responseMessageId": "resp-9",
                        "replayed": False,
                    }
                ),
            )

        monkeypatch.setattr(mission_actions, "_sso_http_status", fake_post)
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )
        ok = mission_actions._tool_oase_mission_action(
            {
                "action": "answer_scion_decision",
                "row_id": "row-1",
                "choice_id": "other",
                "other_text": "Use 25 uM top dose",
                "idempotency_key": "idem-1",
                "project_id": PROJECT_UUID,
            }
        )
        assert ok["isError"] is False
        sc = ok["structuredContent"]
        assert sc["status"] == "SCION_DECISION_ANSWERED"
        assert sc["response_message_id"] == "resp-9"
        assert sc["snapshot"] == {"hub_status": "OK"}
        assert captured["body"]["other_text"] == "Use 25 uM top dose"

        # Non-JSON 200 body & snapshot refresh error handled softly
        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (200, "not-json")
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("err")),
        )
        ok2 = mission_actions._tool_oase_mission_action(
            {
                "action": "answer_scion_decision",
                "row_id": "row-2",
                "choice_id": "yes",
                "project_id": PROJECT_UUID,
            }
        )
        assert ok2["structuredContent"]["response"] == {}
        assert "snapshot" not in ok2["structuredContent"]

    def test_dismiss_scion_decision(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(ValueError, match="`message_id`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "dismiss_scion_decision",
                    "message_id": "../bad",
                    "decision_ids": ["d1"],
                }
            )
        with pytest.raises(ValueError, match="`decision_ids`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "dismiss_scion_decision",
                    "message_id": "m1",
                    "decision_ids": [],
                }
            )
        with pytest.raises(ValueError, match="`decision_ids`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "dismiss_scion_decision",
                    "message_id": "m1",
                    "decision_ids": 123,
                }
            )

        # Hub 409 conflict
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (409, json.dumps({"message": "already dismissed"})),
        )
        err = mission_actions._tool_oase_mission_action(
            {
                "action": "dismiss_scion_decision",
                "message_id": "m1",
                "decision_ids": "d1, d2",
            }
        )
        assert err["isError"] is True
        assert err["structuredContent"]["http_status"] == 409

        # Happy path with comma-separated decision_ids + snapshot refresh
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (
                200,
                json.dumps(
                    {
                        "dismissed": ["d1", "d2"],
                        "alreadyDismissed": [],
                        "responseMessageId": "rm-1",
                        "delivered": True,
                        "deliveryStatus": "DELIVERED",
                    }
                ),
            ),
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )
        ok = mission_actions._tool_oase_mission_action(
            {
                "action": "dismiss_scion_decision",
                "message_id": "m1",
                "decision_ids": "d1, d2",
                "reason": "superseded",
                "project_id": PROJECT_UUID,
            }
        )
        sc = ok["structuredContent"]
        assert sc["status"] == "SCION_DECISION_DISMISSED"
        assert sc["decision_ids"] == ["d1", "d2"]
        assert sc["delivered"] is True
        assert sc["snapshot"] == {"hub_status": "OK"}

        # List decision_ids + non-JSON body + snapshot exception
        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (200, "{bad")
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        ok2 = mission_actions._tool_oase_mission_action(
            {
                "action": "dismiss_scion_decision",
                "message_id": "m2",
                "decision_ids": ["d3"],
                "project_id": PROJECT_UUID,
            }
        )
        assert ok2["structuredContent"]["response"] == {}


# =============================================================================
# 8. mission_actions.py: Local artifacts, ELN staging, plan & draft sign-off
# =============================================================================


class TestMissionActionsLocalWorkflows:
    def test_export_bench_package(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(tmp_path))

        # Missing both campaign_dir and (project_id, program_slug)
        with pytest.raises(ValueError, match="`campaign_dir`"):
            mission_actions._tool_oase_mission_action(
                {"action": "export_bench_package"}
            )

        # campaign_dir is a file, not a directory -> FileNotFoundError
        not_a_dir = tmp_path / "file.txt"
        not_a_dir.write_text("hi", encoding="utf-8")
        with pytest.raises(FileNotFoundError, match="does not exist"):
            mission_actions._tool_oase_mission_action(
                {"action": "export_bench_package", "campaign_dir": str(not_a_dir)}
            )

        # Empty campaign_dir -> ValueError
        empty_dir = tmp_path / "empty_camp"
        empty_dir.mkdir()
        with pytest.raises(ValueError, match="empty campaign directory"):
            mission_actions._tool_oase_mission_action(
                {"action": "export_bench_package", "campaign_dir": str(empty_dir)}
            )

        # Populated campaign_dir with audit_dir & explicit out_path -> valid tar.gz
        cdir = tmp_path / "camp_a"
        cdir.mkdir()
        (cdir / "summary.md").write_text("# Campaign A\nResults.\n", encoding="utf-8")
        audit_dir = tmp_path / "audit_a"
        audit_dir.mkdir()
        (audit_dir / "trace.json").write_text('{"ok":true}\n', encoding="utf-8")
        out_tgz = tmp_path / "pkg.tar.gz"

        res = mission_actions._tool_oase_mission_action(
            {
                "action": "export_bench_package",
                "campaign_dir": str(cdir),
                "audit_dir": str(audit_dir),
                "out_path": str(out_tgz),
                "campaign_id": "CAMP-01",
            }
        )
        sc = res["structuredContent"]
        assert sc["status"] == "BENCH_PACKAGE_EXPORTED"
        assert Path(sc["archive_path"]).is_file()
        assert sc["manifest_summary"]["file_count"] >= 1
        with tarfile.open(out_tgz, "r:gz") as tf:
            assert len(tf.getnames()) >= 1

        # Materialized from WebDAV via project_id + program_slug with default out_path
        monkeypatch.setattr(
            mission_actions,
            "_materialize_dav_bench_dir",
            lambda _pid, _slug: (cdir, [str(cdir / "summary.md")]),
        )
        res2 = mission_actions._tool_oase_mission_action(
            {
                "action": "export_bench_package",
                "project_id": PROJECT_UUID,
                "program_slug": "camp-a",
            }
        )
        assert res2["structuredContent"]["status"] == "BENCH_PACKAGE_EXPORTED"
        assert Path(res2["structuredContent"]["archive_path"]).is_file()

    def test_sync_to_eln_draft_and_draft_sign_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(tmp_path))
        monkeypatch.setenv("SCION_USER_EMAIL", "reviewer@example.org")

        # 1. Missing all inputs -> ValueError
        with pytest.raises(
            ValueError, match="`input_path` or non-empty `sop_markdown`"
        ):
            mission_actions._tool_oase_mission_action({"action": "sync_to_eln_draft"})

        # 2. Via input_path + evidence_lock_path + staging_dir (using alias sync_to_lab_notebook)
        src_doc = tmp_path / "assay_dossier.md"
        src_doc.write_text("# Assay Dossier\nData.\n", encoding="utf-8")
        ev_lock = tmp_path / "evidence.lock"
        ev_lock.write_text('{"verified": true}\n', encoding="utf-8")
        staging_dir = tmp_path / "staged"

        res = mission_actions._tool_oase_mission_action(
            {
                "action": "sync_to_lab_notebook",
                "input_path": str(src_doc),
                "staging_dir": str(staging_dir),
                "evidence_lock_path": str(ev_lock),
                "target_system": "benchling-eln",
                "actor": "spoofed@evil.example",
            }
        )
        sc = res["structuredContent"]
        assert sc["status"] == "ELN_DRAFT_STAGED"
        assert sc["human_signoff_required"] is True
        assert sc["attributed_to"] == "user:reviewer@example.org"
        assert sc["receipt"]["audit_trail"][0]["actor"] == "user:reviewer@example.org"
        receipt_path = sc["receipt_path"]
        payload_sha = sc["payload_sha256"]

        # 3. Via inline sop_markdown + campaign_dir
        cdir = tmp_path / "camp_b"
        cdir.mkdir()
        res_md = mission_actions._tool_oase_mission_action(
            {
                "action": "sync_to_eln_draft",
                "sop_markdown": "# Wet-Lab SOP\nRun SPR.\n",
                "campaign_dir": str(cdir),
            }
        )
        assert res_md["structuredContent"]["draft_format"] == "markdown_dossier"

        # 4. Via WebDAV SOP lookup (no input_path, no sop_markdown)
        monkeypatch.setattr(
            mission_actions,
            "_fetch_dav_artifacts_and_sop_optional",
            lambda _pid, _slug: (
                [],
                None,
                None,
                {"markdown": "# Remote WebDAV SOP\nStep 1.\n"},
            ),
        )
        res_dav = mission_actions._tool_oase_mission_action(
            {
                "action": "sync_to_eln_draft",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
            }
        )
        assert res_dav["structuredContent"]["status"] == "ELN_DRAFT_STAGED"

        # 5. draft_sign_off validation errors
        with pytest.raises(ValueError, match="`receipt_path`"):
            mission_actions._tool_oase_mission_action({"action": "draft_sign_off"})
        with pytest.raises(ValueError, match="Invalid `decision`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "draft_sign_off",
                    "receipt_path": receipt_path,
                    "decision": "MAYBE",
                    "payload_sha256": payload_sha,
                    "rationale": "x",
                }
            )
        with pytest.raises(ValueError, match="`payload_sha256`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "draft_sign_off",
                    "receipt_path": receipt_path,
                    "decision": "APPROVE",
                    "payload_sha256": "short",
                    "rationale": "x",
                }
            )
        with pytest.raises(ValueError, match="`rationale`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "draft_sign_off",
                    "receipt_path": receipt_path,
                    "decision": "APPROVE",
                    "payload_sha256": payload_sha,
                }
            )

        # Mismatched payload_sha256 -> DraftIntegrityError
        wrong_sha = "0" * 64 if payload_sha != "0" * 64 else "1" * 64
        with pytest.raises(draft_staging.DraftIntegrityError, match="Fail-closed"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "draft_sign_off",
                    "receipt_path": receipt_path,
                    "decision": "APPROVE",
                    "payload_sha256": wrong_sha,
                    "rationale": "Checking integrity",
                }
            )

        # Happy path draft_sign_off
        signed = mission_actions._tool_oase_mission_action(
            {
                "action": "draft_sign_off",
                "receipt_path": receipt_path,
                "decision": "APPROVE",
                "payload_sha256": payload_sha,
                "rationale": "Verified controls and calibration curve.",
            }
        )
        ssc = signed["structuredContent"]
        assert ssc["status"] == "DRAFT_SIGN_OFF_RECORDED"
        assert ssc["attributed_to"] == "user:reviewer@example.org"
        assert ssc["decision"] == "APPROVED"

    def test_approve_advance_gate_plan_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(tmp_path))
        monkeypatch.setenv("SCION_USER_EMAIL", "sponsor@example.org")
        monkeypatch.setattr(
            mission_snapshot, "_fetch_auth_me_for_verification", lambda _h: None
        )
        _write_test_signoff_config(
            tmp_path, '[signoff_roles]\n"sponsor@example.org" = ["Sponsor"]\n'
        )

        # Directory as plan_path -> FileNotFoundError
        with pytest.raises(FileNotFoundError, match="does not exist"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "plan_path": str(tmp_path),
                    "stage_id": "G1",
                    "rationale": "ok",
                }
            )

        plan_file = tmp_path / "operating_plan.json"
        plan_file.write_text(json.dumps({"not_stages": []}), encoding="utf-8")

        # Missing stage_id, missing rationale, invalid stages list
        with pytest.raises(ValueError, match="`stage_id`"):
            mission_actions._tool_oase_mission_action(
                {"action": "approve_advance_gate", "plan_path": str(plan_file)}
            )
        with pytest.raises(ValueError, match="`rationale`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "plan_path": str(plan_file),
                    "stage_id": "G1",
                }
            )
        with pytest.raises(ValueError, match="missing `stages`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "plan_path": str(plan_file),
                    "stage_id": "G1",
                    "rationale": "go",
                }
            )

        plan_data = {
            "stages": [
                {
                    "stage_id": "G1",
                    "status": "PENDING",
                    "required_signoff_roles": ["VP Chemistry", "Sponsor"],
                }
            ]
        }
        plan_file.write_text(json.dumps(plan_data), encoding="utf-8")

        # Unknown stage_id -> ValueError
        with pytest.raises(ValueError, match="not found"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "plan_path": str(plan_file),
                    "stage_id": "G99",
                    "rationale": "go",
                    "role": "Sponsor",
                }
            )

        # Unauthorized role -> PermissionError without leaking required_signoff_roles
        with pytest.raises(
            PermissionError, match="UNAUTHORIZED_SIGNOFF_ROLE"
        ) as exc_info:
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "plan_path": str(plan_file),
                    "stage_id": "G1",
                    "rationale": "go",
                    "role": "Intern",
                }
            )
        assert "VP Chemistry" not in str(exc_info.value)
        assert "Sponsor" not in str(exc_info.value)

        # Atomic write failure cleans up temp file and re-raises
        with monkeypatch.context() as mp:
            mp.setattr(
                os,
                "replace",
                lambda _a, _b: (_ for _ in ()).throw(OSError("disk full")),
            )
            with pytest.raises(OSError, match="disk full"):
                mission_actions._tool_oase_mission_action(
                    {
                        "action": "approve_advance_gate",
                        "plan_path": str(plan_file),
                        "stage_id": "G1",
                        "rationale": "go",
                        "role": "Sponsor",
                    }
                )
        assert list(tmp_path.glob(".operating_plan.json.tmp.*")) == []

        # Happy path updates plan JSON on disk
        res = mission_actions._tool_oase_mission_action(
            {
                "action": "approve_advance_gate",
                "plan_path": str(plan_file),
                "stage_id": "G1",
                "rationale": "SAR milestone met.",
                "role": "Sponsor",
            }
        )
        sc = res["structuredContent"]
        assert sc["status"] == "GATE_STAGE_SIGNED_OFF"
        assert sc["attributed_to"] == "user:sponsor@example.org"
        updated = json.loads(plan_file.read_text(encoding="utf-8"))
        assert updated["stages"][0]["status"] == "SIGNED_OFF"
        assert updated["stages"][0]["sign_off"]["decision"] == "APPROVE"


# =============================================================================
# 9. mission_actions.py: Project member management (add / update / remove)
# =============================================================================


class TestMissionActionsProjectMembers:
    @pytest.mark.parametrize(
        "action_name",
        [
            "add_project_member",
            "update_project_member_role",
            "remove_project_member",
        ],
    )
    def test_member_management_rbac_denied_for_non_admin(
        self, action_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            mission_actions,
            "_require_member_management_access",
            lambda _h, _p, act: {
                "ok": False,
                "error_code": "ADMIN_REQUIRED",
                "http_status": 403,
                "message": f"denied {act}",
            },
        )
        res = mission_actions._tool_oase_mission_action(
            {
                "action": action_name,
                "project_id": PROJECT_UUID,
                "principal_id": "bob@example.org",
                "binding_id": "bind-1",
            }
        )
        assert res["isError"] is True
        assert res["structuredContent"]["error_code"] == "ADMIN_REQUIRED"
        assert res["structuredContent"]["http_status"] == 403

    def test_add_update_remove_project_member_full_flows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            mission_actions,
            "_require_member_management_access",
            lambda _h, _p, _a: None,
        )

        # --- add_project_member ---
        with pytest.raises(ValueError, match="`principal_id`"):
            mission_actions._tool_oase_mission_action(
                {"action": "add_project_member", "project_id": PROJECT_UUID}
            )

        # Role lookup error
        monkeypatch.setattr(
            mission_actions,
            "_resolve_project_role_uuid",
            lambda _h, **_k: (
                None,
                "bad-role",
                {
                    "ok": False,
                    "error_code": "PROJECT_ROLE_NOT_FOUND",
                    "http_status": 404,
                },
            ),
        )
        role_err = mission_actions._tool_oase_mission_action(
            {
                "action": "add_project_member",
                "project_id": PROJECT_UUID,
                "principal_id": "alice@example.org",
                "role_name": "bad-role",
            }
        )
        assert role_err["isError"] is True
        assert role_err["structuredContent"]["error_code"] == "PROJECT_ROLE_NOT_FOUND"

        # Role resolved, Hub POST fails
        monkeypatch.setattr(
            mission_actions,
            "_resolve_project_role_uuid",
            lambda _h, **_k: ("role-uuid-1", "project-member", None),
        )
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (409, "already member"),
        )
        post_err = mission_actions._tool_oase_mission_action(
            {
                "action": "add_project_member",
                "project_id": PROJECT_UUID,
                "principal_id": "alice@example.org",
            }
        )
        assert post_err["isError"] is True
        assert post_err["structuredContent"]["error_code"] == "HTTP_409"

        # Hub POST succeeds + refreshed snapshot
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (201, json.dumps({"bindingId": "bind-1"})),
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )
        added = mission_actions._tool_oase_mission_action(
            {
                "action": "add_project_member",
                "project_id": PROJECT_UUID,
                "principal_id": "alice@example.org",
            }
        )
        assert added["isError"] is False
        assert added["structuredContent"]["status"] == "PROJECT_MEMBER_ADDED"
        assert added["structuredContent"]["member"] == {"bindingId": "bind-1"}
        assert added["structuredContent"]["snapshot"] == {"hub_status": "OK"}

        # Non-JSON 200 & snapshot refresh failure
        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (200, "plain-ok")
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("snap fail")),
        )
        added2 = mission_actions._tool_oase_mission_action(
            {
                "action": "add_project_member",
                "project_id": PROJECT_UUID,
                "principal_id": "carol@example.org",
            }
        )
        assert added2["structuredContent"]["member"] == {"raw": "plain-ok"}
        assert "snapshot" not in added2["structuredContent"]

        # --- update_project_member_role ---
        for bad_bid in ("", "../x", "a/b", "a\\b", "x\x00y"):
            with pytest.raises(ValueError, match="`binding_id`"):
                mission_actions._tool_oase_mission_action(
                    {
                        "action": "update_project_member_role",
                        "project_id": PROJECT_UUID,
                        "binding_id": bad_bid,
                        "role_name": "project-admin",
                    }
                )

        # Role lookup error on update
        monkeypatch.setattr(
            mission_actions,
            "_resolve_project_role_uuid",
            lambda _h, **_k: (None, "", None),
        )
        upd_role_err = mission_actions._tool_oase_mission_action(
            {
                "action": "update_project_member_role",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
            }
        )
        assert upd_role_err["isError"] is True
        assert (
            upd_role_err["structuredContent"]["error_code"] == "PROJECT_ROLE_NOT_FOUND"
        )

        # PATCH failure
        monkeypatch.setattr(
            mission_actions,
            "_resolve_project_role_uuid",
            lambda _h, **_k: ("role-uuid-2", "project-admin", None),
        )
        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (None, "no status")
        )
        patch_err = mission_actions._tool_oase_mission_action(
            {
                "action": "update_project_member_role",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
                "role_name": "project-admin",
            }
        )
        assert patch_err["isError"] is True
        assert patch_err["structuredContent"]["error_code"] == "HUB_NO_STATUS"

        # PATCH success (JSON + snapshot, then non-JSON + snapshot error)
        monkeypatch.setattr(
            mission_actions,
            "_sso_http_status",
            lambda _u, **_k: (
                200,
                json.dumps({"bindingId": "bind-1", "role": "project-admin"}),
            ),
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )
        upd_ok = mission_actions._tool_oase_mission_action(
            {
                "action": "update_project_member_role",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
                "role_name": "project-admin",
            }
        )
        assert upd_ok["structuredContent"]["status"] == "PROJECT_MEMBER_ROLE_UPDATED"
        assert upd_ok["structuredContent"]["snapshot"] == {"hub_status": "OK"}

        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (200, "raw-patch")
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("fail")),
        )
        upd_ok2 = mission_actions._tool_oase_mission_action(
            {
                "action": "update_project_member_role",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
                "role_name": "project-admin",
            }
        )
        assert upd_ok2["structuredContent"]["member"] == {"raw": "raw-patch"}

        # --- remove_project_member ---
        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (404, "not found")
        )
        rem_err = mission_actions._tool_oase_mission_action(
            {
                "action": "remove_project_member",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
            }
        )
        assert rem_err["isError"] is True
        assert rem_err["structuredContent"]["error_code"] == "HTTP_404"

        monkeypatch.setattr(
            mission_actions, "_sso_http_status", lambda _u, **_k: (204, "")
        )
        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: {"hub_status": "OK"},
        )
        rem_ok = mission_actions._tool_oase_mission_action(
            {
                "action": "remove_project_member",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
            }
        )
        assert rem_ok["structuredContent"]["status"] == "PROJECT_MEMBER_REMOVED"
        assert rem_ok["structuredContent"]["snapshot"] == {"hub_status": "OK"}

        monkeypatch.setattr(
            mission_actions,
            "_collect_mission_control_snapshot",
            lambda _a, **_k: (_ for _ in ()).throw(RuntimeError("fail")),
        )
        rem_ok2 = mission_actions._tool_oase_mission_action(
            {
                "action": "remove_project_member",
                "project_id": PROJECT_UUID,
                "binding_id": "bind-1",
            }
        )
        assert "snapshot" not in rem_ok2["structuredContent"]


# =============================================================================
# 10. mission_actions.py: A2A messaging, logs, and artifact reads
# =============================================================================


class TestMissionActionsMessagingLogsAndArtifacts:
    def test_gate_decision_and_steer_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCION_USER_EMAIL", "lead@example.org")
        sent: list[dict[str, Any]] = []

        def fake_send(payload: dict[str, Any]) -> str:
            sent.append(payload)
            return json.dumps({"delivered": True, "recipient": payload["recipient"]})

        monkeypatch.setattr(mission_actions, "_tool_send_message", fake_send)

        # gate_decision validation
        with pytest.raises(ValueError, match="`agent`"):
            mission_actions._tool_oase_mission_action(
                {"action": "gate_decision", "project_id": PROJECT_UUID}
            )
        with pytest.raises(ValueError, match="`work_order_id`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "gate_decision",
                    "project_id": PROJECT_UUID,
                    "agent": "lead",
                }
            )
        with pytest.raises(ValueError, match="Invalid `decision`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "gate_decision",
                    "project_id": PROJECT_UUID,
                    "agent": "lead",
                    "work_order_id": "WO-001",
                    "decision": "CANCEL",
                }
            )
        with pytest.raises(ValueError, match="`sha256_verbatim`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "gate_decision",
                    "project_id": PROJECT_UUID,
                    "agent": "lead",
                    "work_order_id": "WO-001",
                    "decision": "APPROVE",
                    "sha256_verbatim": "not-a-sha",
                }
            )

        # gate_decision happy path (strips agent: and @ prefixes)
        res = mission_actions._tool_oase_mission_action(
            {
                "action": "gate_decision",
                "project_id": PROJECT_UUID,
                "agent": "agent:@science-program-lead",
                "work_order_id": "WO-001",
                "decision": "approve",
                "sha256_verbatim": VALID_SHA256,
                "program_slug": "egfr-prog",
                "rationale": "Criteria met.",
            }
        )
        sc = res["structuredContent"]
        assert sc["status"] == "GATE_DECISION_DISPATCHED"
        assert sc["agent"] == "science-program-lead"
        assert sc["attributed_to"] == "user:lead@example.org"
        assert "[OASE SIGNED GATE_DECISION]" in sent[-1]["message"]
        assert "Criteria met." in sent[-1]["message"]

        # steer_agent validation & happy path
        with pytest.raises(ValueError, match="`agent`"):
            mission_actions._tool_oase_mission_action(
                {"action": "steer_agent", "project_id": PROJECT_UUID, "message": "hi"}
            )
        with pytest.raises(ValueError, match="`message`"):
            mission_actions._tool_oase_mission_action(
                {"action": "steer_agent", "project_id": PROJECT_UUID, "agent": "chem"}
            )
        steer = mission_actions._tool_oase_mission_action(
            {
                "action": "steer_agent",
                "project_id": PROJECT_UUID,
                "agent": "agent:@chem-worker",
                "message": "Prioritize low-MW scaffolds.",
            }
        )
        assert steer["structuredContent"]["status"] == "STEER_DISPATCHED"
        assert steer["structuredContent"]["agent"] == "chem-worker"

    def test_approve_advance_gate_hub_revision_ask_waiting_alert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCION_USER_EMAIL", "lead@example.org")
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_auth_me_for_verification",
            lambda _h: {
                "user": {
                    "id": "u-lead",
                    "email": "lead@example.org",
                    "role": "member",
                }
            },
        )
        monkeypatch.setattr(
            mission_snapshot, "_fetch_project_members_optional", lambda _h, _p: None
        )
        _write_test_signoff_config(
            tmp_path, '[signoff_roles]\n"lead@example.org" = ["Sponsor"]\n'
        )
        sent: list[dict[str, Any]] = []
        monkeypatch.setattr(
            mission_actions,
            "_tool_send_message",
            lambda p: (sent.append(p), json.dumps({"ok": True}))[1],
        )

        # approve_advance_gate (Hub A2A mode, via alias approve_needs_you_item)
        with pytest.raises(ValueError, match="`stage_id`"):
            mission_actions._tool_oase_mission_action(
                {"action": "approve_needs_you_item", "project_id": PROJECT_UUID}
            )
        with pytest.raises(ValueError, match="`rationale`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "approve_advance_gate",
                    "project_id": PROJECT_UUID,
                    "stage_id": "G1",
                }
            )
        adv = mission_actions._tool_oase_mission_action(
            {
                "action": "approve_needs_you_item",
                "project_id": PROJECT_UUID,
                "stage_id": "G1",
                "rationale": "Strong selectivity profile.",
                "agent": "agent:@science-program-lead",
                "program_slug": "egfr-prog",
                "role": "Sponsor",
            }
        )
        assert adv["structuredContent"]["status"] == "GATE_ADVANCE_DISPATCHED"
        assert "[OASE APPROVE_ADVANCE_GATE]" in sent[-1]["message"]

        # request_revision (via alias request_revision_item)
        with pytest.raises(ValueError, match="`note`"):
            mission_actions._tool_oase_mission_action(
                {"action": "request_revision_item", "project_id": PROJECT_UUID}
            )
        rev = mission_actions._tool_oase_mission_action(
            {
                "action": "request_revision_item",
                "project_id": PROJECT_UUID,
                "agent": "agent:@",
                "stage_id": "WO-002",
                "note": "Add off-target selectivity panel.",
            }
        )
        assert rev["structuredContent"]["status"] == "REVISION_REQUESTED"
        assert rev["structuredContent"]["agent"] == "science-program-lead"

        # ask_science_lead
        with pytest.raises(ValueError, match="`question`"):
            mission_actions._tool_oase_mission_action(
                {"action": "ask_science_lead", "project_id": PROJECT_UUID}
            )
        ask = mission_actions._tool_oase_mission_action(
            {
                "action": "ask_science_lead",
                "project_id": PROJECT_UUID,
                "agent": "agent:@",
                "work_order_id": "WO-003",
                "question": "Why was series B deprioritized?",
            }
        )
        assert ask["structuredContent"]["status"] == "SCIENCE_LEAD_ASKED"
        assert ask["structuredContent"]["agent"] == "science-program-lead"

        # address_waiting_item
        with pytest.raises(ValueError, match="`recipient`"):
            mission_actions._tool_oase_mission_action(
                {"action": "address_waiting_item", "project_id": PROJECT_UUID}
            )
        with pytest.raises(ValueError, match="`note`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "address_waiting_item",
                    "project_id": PROJECT_UUID,
                    "recipient": "docking-worker",
                    "resolution": "respond",
                }
            )
        wait_auto = mission_actions._tool_oase_mission_action(
            {
                "action": "address_waiting_item",
                "project_id": PROJECT_UUID,
                "recipient": "agent:@docking-worker",
                "resolution": "approve_continue",
                "work_order_id": "WO-004",
            }
        )
        assert wait_auto["structuredContent"]["status"] == "WAITING_ITEM_ADDRESSED"
        assert "Sponsor approved continuation" in wait_auto["structuredContent"]["note"]

        # address_alert_item
        with pytest.raises(ValueError, match="`recipient`"):
            mission_actions._tool_oase_mission_action(
                {"action": "address_alert_item", "project_id": PROJECT_UUID}
            )
        with pytest.raises(ValueError, match="Invalid `resolution`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "address_alert_item",
                    "project_id": PROJECT_UUID,
                    "recipient": "admet-worker",
                    "resolution": "ignore",
                    "note": "x",
                }
            )
        with pytest.raises(ValueError, match="`note`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "address_alert_item",
                    "project_id": PROJECT_UUID,
                    "recipient": "admet-worker",
                    "resolution": "retry",
                }
            )
        alert_retry = mission_actions._tool_oase_mission_action(
            {
                "action": "address_alert_item",
                "project_id": PROJECT_UUID,
                "recipient": "agent:@admet-worker",
                "resolution": "retry",
                "note": "Re-run with clean SMILES.",
                "work_order_id": "WO-005",
            }
        )
        assert alert_retry["structuredContent"]["dispatched_to"] == "admet-worker"

        alert_esc = mission_actions._tool_oase_mission_action(
            {
                "action": "address_alert_item",
                "project_id": PROJECT_UUID,
                "recipient": "admet-worker",
                "resolution": "escalate",
                "note": "Model calibration failed repeatedly.",
            }
        )
        assert alert_esc["structuredContent"]["dispatched_to"] == "science-program-lead"

    def test_inspect_agent_logs_and_read_artifact(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # inspect_agent_logs validation
        with pytest.raises(ValueError, match="`agent`"):
            mission_actions._tool_oase_mission_action(
                {"action": "inspect_agent_logs", "project_id": PROJECT_UUID}
            )

        # Tail clamping & >24,000 char truncation
        big_log = "\n".join(f"line-{i:03d}-" + ("x" * 100) for i in range(300))
        monkeypatch.setattr(mission_actions, "_tool_agent_logs", lambda _a: big_log)
        res_big = mission_actions._tool_oase_mission_action(
            {
                "action": "inspect_agent_logs",
                "project_id": PROJECT_UUID,
                "agent": "agent:@controller",
                "tail": 999,
            }
        )
        sc = res_big["structuredContent"]
        assert sc["status"] == "AGENT_LOGS_FETCHED"
        assert sc["tail"] == 500
        assert sc["logs"].startswith("...[earlier lines truncated]\n")

        res_small = mission_actions._tool_oase_mission_action(
            {
                "action": "inspect_agent_logs",
                "project_id": PROJECT_UUID,
                "agent": "controller",
                "tail": 3,
            }
        )
        assert res_small["structuredContent"]["tail"] == 10
        assert res_small["structuredContent"]["returned_lines"] == 10

        # read_artifact validation
        with pytest.raises(ValueError, match="`path` is required"):
            mission_actions._tool_oase_mission_action(
                {"action": "read_artifact", "project_id": PROJECT_UUID}
            )
        with pytest.raises(ValueError, match="Invalid WebDAV artifact path"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "read_artifact",
                    "project_id": PROJECT_UUID,
                    "path": "/workspace/",
                }
            )

        # read_artifact with OASE_DAV_SLICE valid header & slice opts forwarding
        dav_calls: list[dict[str, Any]] = []

        def fake_dav_read(d_args: dict[str, Any]) -> str:
            dav_calls.append(d_args)
            meta = json.dumps({"sha256": VALID_SHA256, "start_line": 1, "end_line": 5})
            return f"<!-- OASE_DAV_SLICE {meta} -->\n# Report\nBody.\n"

        monkeypatch.setattr(mission_actions, "_tool_dav_read", fake_dav_read)
        art = mission_actions._tool_oase_mission_action(
            {
                "action": "read_artifact",
                "project_id": PROJECT_UUID,
                "path": "/workspace/egfr-prog/findings/report.md",
                "start_line": 1,
                "end_line": 5,
                "max_chars": 2000,
            }
        )
        asc = art["structuredContent"]
        assert asc["status"] == "ARTIFACT_READ"
        assert asc["path"] == "egfr-prog/findings/report.md"
        assert asc["sha256"] == VALID_SHA256
        assert asc["slice_meta"]["start_line"] == 1
        assert asc["body"] == "# Report\nBody.\n"
        assert dav_calls[-1]["max_chars"] == 2000

        # Malformed OASE_DAV_SLICE header falls back to hashing body_text
        monkeypatch.setattr(
            mission_actions,
            "_tool_dav_read",
            lambda _a: "<!-- OASE_DAV_SLICE {not-json} -->\nplain body",
        )
        art2 = mission_actions._tool_oase_mission_action(
            {
                "action": "read_artifact",
                "project_id": PROJECT_UUID,
                "path": "egfr-prog/findings/a.md",
            }
        )
        assert art2["structuredContent"]["slice_meta"] is None
        assert (
            art2["structuredContent"]["sha256"]
            == hashlib.sha256(b"plain body").hexdigest()
        )


# =============================================================================
# 11. mission_actions.py: Scientist-to-Scientist collaboration actions
# =============================================================================


class TestMissionActionsCollaboration:
    def test_peer_review_cosign_handoff_note_wetlab_and_audit_trail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SCION_USER_EMAIL", "alice@example.org")
        monkeypatch.setattr(
            mission_snapshot,
            "_fetch_auth_me_for_verification",
            lambda _h: {
                "user": {
                    "id": "u-alice",
                    "email": "alice@example.org",
                    "role": "member",
                }
            },
        )
        monkeypatch.setattr(
            mission_snapshot, "_fetch_project_members_optional", lambda _h, _p: None
        )
        _write_test_signoff_config(
            tmp_path,
            '[signoff_roles]\n"alice@example.org" = ["MedChem Lead", "DMPK Lead"]\n',
        )
        appended: list[tuple[str, str, str, dict[str, Any]]] = []
        sent: list[dict[str, Any]] = []
        puts: list[tuple[str, bytes]] = []
        mkcols: list[str] = []

        def fake_append(pid: str, slug: str, rel: str, rec: dict[str, Any]) -> str:
            appended.append((pid, slug, rel, rec))
            return f"{slug}/{rel}" if slug else rel

        def fake_read_ndjson(pid: str, slug: str, rel: str) -> list[dict[str, Any]]:
            return [
                rec
                for a_pid, a_slug, a_rel, rec in appended
                if a_pid == pid and a_slug == slug and a_rel == rel
            ]

        def fake_compare_and_append(
            pid: str, slug: str, rel: str, record_builder: Any
        ) -> tuple[str, dict[str, Any]]:
            existing = fake_read_ndjson(pid, slug, rel)
            rec = record_builder(existing)
            return fake_append(pid, slug, rel, rec), rec

        def fake_send(payload: dict[str, Any]) -> str:
            sent.append(payload)
            return json.dumps({"ok": True, "recipient": payload["recipient"]})

        monkeypatch.setattr(mission_actions, "_dav_append_ndjson", fake_append)
        monkeypatch.setattr(mission_actions, "_dav_read_ndjson", fake_read_ndjson)
        monkeypatch.setattr(
            mission_actions,
            "_dav_compare_and_append_ndjson",
            fake_compare_and_append,
        )
        monkeypatch.setattr(mission_actions, "_tool_send_message", fake_send)
        monkeypatch.setattr(
            mission_actions,
            "_dav_mkcol_recursive",
            lambda _pid, d: mkcols.append(d),
        )
        monkeypatch.setattr(
            mission_actions,
            "_dav_put",
            lambda url, raw, **_k: (puts.append((url, raw)), (201, "Created"))[1],
        )

        # 1. post_peer_review (no notify, then notify + send error fallback)
        pr1 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_peer_review",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "target_kind": "work_order",
                "target_id": "WO-001",
                "stance": "CONCUR",
                "body": "Looks solid @bob@example.org",
            }
        )
        assert pr1["structuredContent"]["status"] == "PEER_REVIEW_POSTED"
        assert pr1["structuredContent"]["dispatch"] is None

        pr2 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_peer_review",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "target_id": "WO-001",
                "stance": "REQUEST_CHANGES",
                "body": "Recompute lipophilicity.",
                "notify_agent": True,
            }
        )
        assert pr2["structuredContent"]["dispatch"]["ok"] is True

        monkeypatch.setattr(
            mission_actions,
            "_tool_send_message",
            lambda _p: (_ for _ in ()).throw(RuntimeError("agent offline")),
        )
        pr3 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_peer_review",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "target_id": "WO-001",
                "stance": "REQUEST_CHANGES",
                "body": "Need control compound.",
            }
        )
        assert "warning" in pr3["structuredContent"]["dispatch"]
        monkeypatch.setattr(mission_actions, "_tool_send_message", fake_send)

        # 2. cosign_stage_gate (quorum not met -> no dispatch; quorum met & dissent -> dispatch)
        monkeypatch.setattr(
            mission_actions,
            "_fetch_collaboration_bundle_optional",
            lambda _pid, _slug, **_k: {
                "cosign_gates": {
                    "G1": {"quorum_met": False, "signed_count": 1, "quorum_min": 2}
                }
            },
        )
        cs1 = mission_actions._tool_oase_mission_action(
            {
                "action": "cosign_stage_gate",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "stage_id": "G1",
                "stage_name": "Gate 1",
                "actor_role": "MedChem Lead",
                "required_roles": "MedChem Lead, DMPK Lead",
                "rationale": "Potency meets criteria.",
            }
        )
        assert cs1["structuredContent"]["status"] == "COSIGN_GATE_RECORDED"
        assert cs1["structuredContent"]["dispatch"] is None

        monkeypatch.setattr(
            mission_actions,
            "_fetch_collaboration_bundle_optional",
            lambda _pid, _slug, **_k: {
                "cosign_gates": {
                    "G1": {"quorum_met": True, "signed_count": 2, "quorum_min": 2}
                }
            },
        )
        cs2 = mission_actions._tool_oase_mission_action(
            {
                "action": "cosign_stage_gate",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "stage_id": "G1",
                "actor_role": "DMPK Lead",
                "rationale": "Clearance acceptable.",
            }
        )
        assert cs2["structuredContent"]["dispatch"]["ok"] is True

        # Dissent with send failure captures warning
        monkeypatch.setattr(
            mission_actions,
            "_tool_send_message",
            lambda _p: (_ for _ in ()).throw(RuntimeError("hub busy")),
        )
        cs3 = mission_actions._tool_oase_mission_action(
            {
                "action": "cosign_stage_gate",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "stage_id": "G1",
                "cosign_action": "DISSENT",
                "rationale": "hERG liability unresolved.",
            }
        )
        assert "warning" in cs3["structuredContent"]["dispatch"]
        monkeypatch.setattr(mission_actions, "_tool_send_message", fake_send)

        # 3. assign_scientist_handoff & resolve_scientist_handoff
        h_assign = mission_actions._tool_oase_mission_action(
            {
                "action": "assign_scientist_handoff",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "to_scientist": "bob@example.org",
                "question": "Please review SPR sensorgrams.",
                "work_order_id": "WO-002",
                "priority": "URGENT",
            }
        )
        hid = h_assign["structuredContent"]["record"]["handoff_id"]
        assert h_assign["structuredContent"]["status"] == "SCIENTIST_HANDOFF_ASSIGNED"

        with pytest.raises(ValueError, match="`handoff_id`"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "resolve_scientist_handoff",
                    "project_id": PROJECT_UUID,
                    "program_slug": "egfr-prog",
                }
            )

        h_res = mission_actions._tool_oase_mission_action(
            {
                "action": "resolve_scientist_handoff",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "handoff_id": hid,
                "resolution_note": "Sensorgrams verified; Kd = 8 nM.",
            }
        )
        assert h_res["structuredContent"]["status"] == "SCIENTIST_HANDOFF_UPDATED"
        assert h_res["structuredContent"]["record"]["status"] == "RESOLVED"

        # 4. post_scientist_note (plain, promoted, and promote send error)
        n1 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_scientist_note",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "topic": "Series Selection",
                "body": "Prefer series A over B.",
            }
        )
        assert n1["structuredContent"]["status"] == "SCIENTIST_NOTE_POSTED"
        assert n1["structuredContent"]["dispatch"] is None

        n2 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_scientist_note",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "topic": "Series Selection",
                "body": "Focus next cycle on series A.",
                "promote_to_agent": "science-program-lead",
            }
        )
        assert n2["structuredContent"]["dispatch"]["ok"] is True

        monkeypatch.setattr(
            mission_actions,
            "_tool_send_message",
            lambda _p: (_ for _ in ()).throw(RuntimeError("dispatch err")),
        )
        n3 = mission_actions._tool_oase_mission_action(
            {
                "action": "post_scientist_note",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "body": "Notify failure case.",
                "promote_to_agent": "controller",
            }
        )
        assert "warning" in n3["structuredContent"]["dispatch"]
        monkeypatch.setattr(mission_actions, "_tool_send_message", fake_send)

        # 5. submit_wetlab_result (resume_agents=True with partial dispatch failure, False, PUT error)
        def partial_send(payload: dict[str, Any]) -> str:
            if payload["recipient"] == "controller":
                raise RuntimeError("controller busy")
            return json.dumps({"ok": True})

        monkeypatch.setattr(mission_actions, "_tool_send_message", partial_send)
        wl1 = mission_actions._tool_oase_mission_action(
            {
                "action": "submit_wetlab_result",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "filename": "spr_kinetics.csv",
                "payload_text": "compound,kd_nm\nC1,8.2\n",
                "assay_name": "SPR Kinetics",
                "work_order_id": "WO-003",
                "summary": "Confirmed sub-10 nM binding.",
                "resume_agents": True,
            }
        )
        wsc = wl1["structuredContent"]
        assert wsc["status"] == "WETLAB_RESULT_SUBMITTED"
        assert wsc["dispatches"]["science-program-lead"] == {"ok": True}
        assert "warning" in wsc["dispatches"]["controller"]
        assert mkcols and "egfr-prog/wetlab-uploads" in mkcols[-1]
        assert puts and b"C1,8.2" in puts[-1][1]

        wl2 = mission_actions._tool_oase_mission_action(
            {
                "action": "submit_wetlab_result",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "filename": "ic50.csv",
                "payload_text": "compound,ic50\nC1,12\n",
                "resume_agents": False,
            }
        )
        assert wl2["structuredContent"]["dispatches"] == {}

        monkeypatch.setattr(
            mission_actions, "_dav_put", lambda _u, _b, **_k: (500, "disk error")
        )
        with pytest.raises(RuntimeError, match="WebDAV PUT failed"):
            mission_actions._tool_oase_mission_action(
                {
                    "action": "submit_wetlab_result",
                    "project_id": PROJECT_UUID,
                    "program_slug": "egfr-prog",
                    "filename": "fail.csv",
                    "payload_text": "a,b\n1,2\n",
                }
            )

        # 6. export_scientist_audit_trail (with filter and with empty program_slug)
        sample_bundle = oase_collab.build_collaboration_bundle(
            peer_reviews=[pr1["structuredContent"]["record"]],
            cosign_gates=[cs1["structuredContent"]["record"]],
            handoffs=[h_assign["structuredContent"]["record"]],
            notes=[n1["structuredContent"]["record"]],
            wetlab_submissions=[wl1["structuredContent"]["record"]],
        )
        monkeypatch.setattr(
            mission_actions,
            "_fetch_decision_log_entries_optional",
            lambda _p, _s, n=50: [
                {
                    "id": "DEC-009",
                    "title": "Select Lead",
                    "summary": "Selected C1",
                    "decided_by": "user:bob@example.org",
                    "date": "2026-05-02",
                }
            ],
        )
        monkeypatch.setattr(
            mission_actions,
            "_fetch_collaboration_bundle_optional",
            lambda _p, _s, **_k: sample_bundle,
        )
        trail_res = mission_actions._tool_oase_mission_action(
            {
                "action": "export_scientist_audit_trail",
                "project_id": PROJECT_UUID,
                "program_slug": "egfr-prog",
                "scientist": "alice@example.org",
            }
        )
        tsc = trail_res["structuredContent"]
        assert tsc["status"] == "SCIENTIST_AUDIT_TRAIL_READY"
        assert tsc["count"] == 5
        assert "user:alice@example.org" in tsc["scientists"]
        assert "user:bob@example.org" in tsc["scientists"]
        assert all(e["actor"] == "user:alice@example.org" for e in tsc["audit_trail"])
