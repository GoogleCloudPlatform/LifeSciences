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
"""Unit and integration tests for oase_cli, oase_inbound_relay, surface_install, and install_oase."""

from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

from scicore import platform_config
from scripts import install_oase
from scripts import surface_install as si
from tools import oase_cli, oase_inbound_relay, scion_mcp_server
from tools.mcp_server.tool_schemas import SCION_TOOL_NAMES

_ENV_KEYS_TO_CLEAR = (
    "SCION_HUB_URL",
    "SCION_BEARER_TOKEN",
    "OASE_CONFIG",
    "OASE_ANTIGRAVITY_HOME",
    "OASE_ANTIGRAVITY_COPY",
    "OASE_GEMINI_AGENT_WORKSPACE",
    "WORKSPACE_DIR",
    "OASE_WORKBENCH_SKILLS_DIR",
    "OASE_WORKBENCH_AGENTS_DIR",
    "OASE_WORKBENCH_ARTIFACTS_DIR",
    "OASE_WORKBENCH_MCP_CONFIG",
    "OASE_WORKBENCH_GCP_PROJECT",
    "OASE_AGENT_REGISTRY_ENDPOINT",
    "OASE_AGENT_REGISTRY_TOKEN",
    "SCION_GCP_PROJECT_ID",
    "OASE_GCP_PROJECT_ID",
    "GOOGLE_CLOUD_PROJECT",
    "GCP_PROJECT",
    "SCION_SERVICE_ACCOUNT_EMAIL",
    "OASE_SERVICE_ACCOUNT_EMAIL",
    "OASE_COST_GATES",
    "OASE_COST_GATES_ENABLED",
    "OASE_RELAY_POLL_SECONDS",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GCLOUD_BIN",
    "CI",
)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic fake HOME / XDG_CONFIG_HOME with host surface env vars cleared."""
    for key in _ENV_KEYS_TO_CLEAR:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "fake_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(si, "WORKBENCH_DEFAULT_DIRS", ())
    monkeypatch.setattr(si, "WORKBENCH_GCS_ARTIFACTS_DIR", tmp_path / "_no_gcs_art")
    return home


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """Minimal self-contained surface-bridge repository layout inside tmp_path."""
    repo = tmp_path / "repo"
    skill_dir = repo / "skills" / "scion"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: scion\n"
        'description: "OASE Scion Hub connector skill"\n'
        "---\n\n"
        "# Scion Skill\n",
        encoding="utf-8",
    )
    helper_sh = skill_dir / "helper.sh"
    helper_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(helper_sh, 0o755)
    pycache = skill_dir / "__pycache__"
    pycache.mkdir()
    (pycache / "ignored.pyc").write_bytes(b"pyc-bytes")

    (repo / "rules").mkdir()
    (repo / "rules" / "oase-surface-governance.md").write_text(
        "# Governance\nRelay verbatim.\n", encoding="utf-8"
    )

    tools_dir = repo / "tools"
    (tools_dir / "mcp_server").mkdir(parents=True)
    (tools_dir / "__init__.py").write_text("", encoding="utf-8")
    (tools_dir / "mcp_server" / "__init__.py").write_text("", encoding="utf-8")
    for fname in ("scion_mcp_server.py", "oase_cli.py", "oase_inbound_relay.py"):
        fpath = tools_dir / fname
        fpath.write_text("#!/usr/bin/env python3\nprint('stub')\n", encoding="utf-8")
        os.chmod(fpath, 0o755)

    scicore_dir = repo / "scicore"
    (scicore_dir / "assets").mkdir(parents=True)
    (scicore_dir / "__init__.py").write_text("# stub scicore\n", encoding="utf-8")
    (scicore_dir / "assets" / "card.html").write_text(
        "<html></html>\n", encoding="utf-8"
    )

    wb_dir = repo / "workbench"
    wb_dir.mkdir()
    (wb_dir / install_oase.WORKBENCH_WORKFLOW_FILENAME).write_text(
        "# Workflow\n", encoding="utf-8"
    )
    (wb_dir / install_oase.WORKBENCH_GUIDE_FILENAME).write_text(
        "# Onboarding\n", encoding="utf-8"
    )
    return repo


def _make_tar_gz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _snapshot_tree(root: Path) -> dict[str, bytes | str]:
    """Return relative-path -> bytes/symlink snapshot of a directory tree."""
    snap: dict[str, bytes | str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            snap[rel] = f"symlink:{os.readlink(p)}"
        elif p.is_dir():
            snap[rel] = "dir"
        else:
            snap[rel] = p.read_bytes()
    return snap


def _try_symlink(target: Path | str, link: Path) -> bool:
    try:
        os.symlink(target, link)
        return True
    except OSError as exc:
        if si._is_symlink_unavailable(exc):
            return False
        raise


# ===========================================================================
# 1. tools/oase_cli.py
# ===========================================================================


class TestOaseCliConfigAndHelpers:
    def test_format_toml_scalar_types_and_escaping(self):
        assert oase_cli._format_toml_scalar(True) == "true"
        assert oase_cli._format_toml_scalar(False) == "false"
        assert oase_cli._format_toml_scalar(42) == "42"
        assert oase_cli._format_toml_scalar(3.5) == "3.5"
        escaped = oase_cli._format_toml_scalar('line1 "q"\n\\tail')
        assert json.loads(escaped) == 'line1 "q"\n\\tail'

    def test_write_private_file_sets_0600_and_cleans_up_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        target = tmp_path / "sub" / "secret.toml"
        oase_cli._write_private_file(target, "[oase]\n")
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert target.read_text(encoding="utf-8") == "[oase]\n"

        def _fail_replace(_src: str, _dst: str) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", _fail_replace)
        with pytest.raises(OSError, match="disk full"):
            oase_cli._write_private_file(target, "[oase]\nupdated = true\n")
        leftovers = [p for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_upsert_oase_config_create_update_skip_force_and_preserve(
        self, isolated_env: Path
    ):
        cfg = isolated_env / ".config" / "oase" / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            '[other]\nkeep = "yes"\n\n'
            "[oase]\n"
            'tags = ["alpha", "beta"]\n'
            "flag = true\n"
            "ratio = 1.5\n\n"
            "[oase.nested]\n"
            'note = "keep-subtable"\n',
            encoding="utf-8",
        )

        res1 = oase_cli.upsert_oase_config(
            hub_url="https://hub.example.org/",
            gcp_project='proj-"quoted"',
            service_account="oase-sa@proj.iam.gserviceaccount.com",
            dav_inline_max_bytes=8192,
            decision_log_latest_n=10,
            config_file=cfg,
        )
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
        assert set(res1["updated_keys"]) == {
            "hub_url",
            "default_gcp_project",
            "default_service_account_email",
            "dav_inline_max_bytes",
            "decision_log_latest_n",
        }
        assert res1["skipped_existing_keys"] == []

        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["other"]["keep"] == "yes"
        assert parsed["oase"]["hub_url"] == "https://hub.example.org"
        assert parsed["oase"]["default_gcp_project"] == 'proj-"quoted"'
        assert (
            parsed["oase"]["default_service_account_email"]
            == "oase-sa@proj.iam.gserviceaccount.com"
        )
        assert parsed["oase"]["dav_inline_max_bytes"] == 8192
        assert parsed["oase"]["decision_log_latest_n"] == 10
        assert parsed["oase"]["tags"] == ["alpha", "beta"]
        assert parsed["oase"]["flag"] is True
        assert parsed["oase"]["nested"]["note"] == "keep-subtable"

        # Without force, differing existing keys are skipped and file is not overwritten.
        res2 = oase_cli.upsert_oase_config(
            hub_url="https://scion.example.com",
            gcp_project="other-proj",
            service_account="other@proj.iam.gserviceaccount.com",
            force=False,
            config_file=cfg,
        )
        assert res2["updated_keys"] == []
        assert set(res2["skipped_existing_keys"]) == {
            "hub_url",
            "default_gcp_project",
            "default_service_account_email",
        }

        # With force=True, differing existing keys are updated.
        res3 = oase_cli.upsert_oase_config(
            hub_url="https://scion.example.com",
            gcp_project="other-proj",
            service_account="other@proj.iam.gserviceaccount.com",
            force=True,
            config_file=cfg,
        )
        assert set(res3["updated_keys"]) == {
            "hub_url",
            "default_gcp_project",
            "default_service_account_email",
        }
        parsed3 = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed3["oase"]["hub_url"] == "https://scion.example.com"
        assert parsed3["oase"]["default_gcp_project"] == "other-proj"

    def test_upsert_oase_config_creates_brand_new_file_and_validates_inputs(
        self, isolated_env: Path
    ):
        cfg = isolated_env / ".config" / "oase" / "brand_new.toml"
        res = oase_cli.upsert_oase_config(
            hub_url="https://hub.example.org",
            config_file=cfg,
        )
        assert cfg.is_file()
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
        assert res["oase"]["hub_url"] == "https://hub.example.org"

        with pytest.raises(platform_config.OaseHubConfigInvalid):
            oase_cli.upsert_oase_config(
                hub_url="http://hub.example.org", config_file=cfg
            )
        with pytest.raises(ValueError, match="Invalid --service-account"):
            oase_cli.upsert_oase_config(service_account="not-an-email", config_file=cfg)
        with pytest.raises(ValueError, match="dav_inline_max_bytes"):
            oase_cli.upsert_oase_config(dav_inline_max_bytes=512, config_file=cfg)
        with pytest.raises(ValueError, match="decision_log_latest_n"):
            oase_cli.upsert_oase_config(decision_log_latest_n=0, config_file=cfg)

    def test_mcp_has_scion_variants(self, tmp_path: Path):
        missing = tmp_path / "missing.json"
        assert oase_cli._mcp_has_scion(missing) is False

        bad = tmp_path / "bad.json"
        bad.write_text("{not-json", encoding="utf-8")
        assert oase_cli._mcp_has_scion(bad) is False

        map_cfg = tmp_path / "map.json"
        map_cfg.write_text(
            json.dumps({"mcpServers": {"scion": {"command": "python3"}}}),
            encoding="utf-8",
        )
        assert oase_cli._mcp_has_scion(map_cfg) is True

        list_cfg = tmp_path / "list.json"
        list_cfg.write_text(
            json.dumps({"servers": [{"name": "other"}, {"name": "scion"}]}),
            encoding="utf-8",
        )
        assert oase_cli._mcp_has_scion(list_cfg) is True

        empty_cfg = tmp_path / "empty.json"
        empty_cfg.write_text(json.dumps({"servers": [{"name": "x"}]}), encoding="utf-8")
        assert oase_cli._mcp_has_scion(empty_cfg) is False

        other_cfg = tmp_path / "other.json"
        other_cfg.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
        assert oase_cli._mcp_has_scion(other_cfg) is False

    def test_gemini_agent_policy_allows_scion_variants(self, tmp_path: Path):
        missing = tmp_path / "missing.jsonl"
        assert oase_cli._gemini_agent_policy_allows_scion(missing) is False

        bad = tmp_path / "bad.jsonl"
        bad.write_text("{invalid\n", encoding="utf-8")
        assert oase_cli._gemini_agent_policy_allows_scion(bad) is False

        empty_tools = tmp_path / "empty_tools.jsonl"
        empty_tools.write_text(
            "\n"
            + json.dumps({"canonical_tool_name": "other_tool"})
            + "\n"
            + json.dumps(
                {
                    "canonical_tool_name": "call_mcp_tool",
                    "allowed_mcp_tools": {"scion": []},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        assert oase_cli._gemini_agent_policy_allows_scion(empty_tools) is False

        good = tmp_path / "good.jsonl"
        good.write_text(
            json.dumps(
                {
                    "canonical_tool_name": "call_mcp_tool",
                    "allowed_mcp_tools": {"scion": ["hub_status"]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        assert oase_cli._gemini_agent_policy_allows_scion(good) is True


class TestOaseDoctor:
    def test_doctor_healthy_with_all_surfaces_and_live_probe(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
        monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")
        monkeypatch.setenv("SCION_GCP_PROJECT_ID", "demo-proj")

        ag = isolated_env / ".gemini" / "config"
        (ag / "skills" / "scion").mkdir(parents=True)
        (ag / "skills" / "scion" / "SKILL.md").write_text("# s\n", encoding="utf-8")
        (ag / "rules").mkdir(parents=True)
        (ag / "rules" / "oase-surface-governance.md").write_text(
            "# r\n", encoding="utf-8"
        )
        (ag / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"scion": {"command": "python3"}}}),
            encoding="utf-8",
        )

        ga = isolated_env / "gemini-agent-workspace"
        (ga / ".gemini-agent" / "bin" / "scicore_pkg" / "scicore").mkdir(parents=True)
        (
            ga / ".gemini-agent" / "bin" / "scicore_pkg" / "scicore" / "__init__.py"
        ).write_text("", encoding="utf-8")
        (ga / "skills" / "scion").mkdir(parents=True)
        (ga / "skills" / "scion" / "SKILL.md").write_text("# s\n", encoding="utf-8")
        (ga / ".gemini-agent" / "mcp_servers.json").write_text(
            json.dumps({"servers": [{"name": "scion"}]}), encoding="utf-8"
        )
        (ga / ".gemini-agent" / "policies.jsonl").write_text(
            json.dumps(
                {
                    "canonical_tool_name": "call_mcp_tool",
                    "allowed_mcp_tools": {"scion": ["hub_status"]},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        wb = isolated_env / "workbench"
        (wb / "skills" / "scion").mkdir(parents=True)
        (wb / "skills" / "scion" / "SKILL.md").write_text("# s\n", encoding="utf-8")
        (wb / "bin").mkdir(parents=True)
        (wb / "bin" / "scion_mcp_server").write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setenv("OASE_WORKBENCH_SKILLS_DIR", str(wb / "skills"))

        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)
        monkeypatch.setattr(
            scion_mcp_server,
            "_tool_hub_status",
            lambda _a: json.dumps({"status": "ok"}),
        )
        monkeypatch.setattr(
            scion_mcp_server,
            "_tool_list_projects",
            lambda _a: json.dumps({"projects": [{"id": "p1"}, {"id": "p2"}]}),
        )

        rep = oase_cli.run_oase_doctor(live=True)
        assert rep["healthy"] is True
        assert rep["failed_checks"] == []
        assert (
            rep["capability_classification"]["hub_read_and_messaging"]
            == "LIVE_OPERATIONAL"
        )
        by_name = {c["check"]: c for c in rep["checks"]}
        assert by_name["oase_hub_url"]["ok"] is True
        assert by_name["oase_hub_url"]["hub_url"] == "https://hub.example.org"
        assert by_name["live_hub_connectivity"]["accessible_projects_count"] == 2
        assert by_name["live_hub_connectivity"]["hub_status"] == {"status": "ok"}

        surfaces = by_name["surfaces"]["surfaces"]
        assert surfaces["antigravity"]["detected"] is True
        assert surfaces["antigravity"]["config_dir"] == str(ag)
        assert surfaces["antigravity"]["mcp_configured"] is True
        assert surfaces["antigravity"]["governance_rule"] is True
        assert surfaces["gemini_agent"]["detected"] is True
        assert surfaces["gemini_agent"]["standalone_scicore_staged"] is True
        assert surfaces["gemini_agent"]["cold_cache_policy_allowlisted"] is True
        assert surfaces["workbench"]["detected"] is True
        assert surfaces["workbench"]["standalone_mcp_bin"] is True

    def test_doctor_missing_config_no_auth_and_live_skipped(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

        rep = oase_cli.run_oase_doctor(live=True)
        assert rep["healthy"] is False
        assert set(rep["failed_checks"]) == {
            "oase_hub_url",
            "hub_transport_and_auth_prereqs",
            "live_hub_connectivity",
        }
        assert len(rep["remediations"]) >= 2

    def test_doctor_antigravity_precedence_and_mcp_has_scion_edge_cases(
        self, isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # _mcp_has_scion returns False on 0-byte, whitespace, BOM-only, and non-dict JSON
        for idx, raw in enumerate(
            (b"", b"   \n\t ", b"\xef\xbb\xbf", b"\xef\xbb\xbf  \n", b"null", b"[]")
        ):
            p = tmp_path / f"empty_{idx}.json"
            p.write_bytes(raw)
            assert oase_cli._mcp_has_scion(p) is False

        # _mcp_has_scion returns True on non-empty UTF-8 BOM JSON containing scion
        bom_scion = tmp_path / "bom_scion.json"
        bom_scion.write_bytes(
            b'\xef\xbb\xbf{"mcpServers": {"scion": {"command": "python3"}}}'
        )
        assert oase_cli._mcp_has_scion(bom_scion) is True

        # Fallback to ~/.gemini/antigravity when ~/.gemini/config does not exist
        legacy_ag = isolated_env / ".gemini" / "antigravity"
        (legacy_ag / "skills" / "scion").mkdir(parents=True)
        (legacy_ag / "skills" / "scion" / "SKILL.md").write_text(
            "# s\n", encoding="utf-8"
        )
        (legacy_ag / "rules").mkdir(parents=True)
        (legacy_ag / "rules" / "oase-surface-governance.md").write_text(
            "# r\n", encoding="utf-8"
        )
        (legacy_ag / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"scion": {"command": "python3"}}}),
            encoding="utf-8",
        )

        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

        rep_legacy = oase_cli.run_oase_doctor(live=False)
        ag_legacy_rep = next(
            c for c in rep_legacy["checks"] if c["check"] == "surfaces"
        )["surfaces"]["antigravity"]
        assert ag_legacy_rep["detected"] is True
        assert ag_legacy_rep["config_dir"] == str(legacy_ag)
        assert ag_legacy_rep["scion_skill"] is True
        assert ag_legacy_rep["mcp_configured"] is True
        assert ag_legacy_rep["governance_rule"] is True

        # When ~/.gemini/config also exists, doctor prefers ~/.gemini/config
        cfg_ag = isolated_env / ".gemini" / "config"
        cfg_ag.mkdir(parents=True)
        (cfg_ag / "mcp_config.json").write_bytes(b"")
        rep_cfg = oase_cli.run_oase_doctor(live=False)
        ag_cfg_rep = next(c for c in rep_cfg["checks"] if c["check"] == "surfaces")[
            "surfaces"
        ]["antigravity"]
        assert ag_cfg_rep["detected"] is True
        assert ag_cfg_rep["config_dir"] == str(cfg_ag)
        assert ag_cfg_rep["scion_skill"] is False
        assert ag_cfg_rep["mcp_configured"] is False
        assert ag_cfg_rep["governance_rule"] is False

    def test_doctor_invalid_antigravity_home_and_corrupt_mcp_configs(
        self,
        isolated_env: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
        monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")
        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

        # 1. Invalid OASE_ANTIGRAVITY_HOME surfaces as unhealthy with remediation
        bad_file = tmp_path / "not_a_dir"
        bad_file.write_text("file", encoding="utf-8")
        for bad_val in (str(bad_file), "~oase_nonexistent_user_xyz/ag"):
            monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", bad_val)
            rep_bad = oase_cli.run_oase_doctor(live=False)
            assert rep_bad["healthy"] is False
            assert "surfaces" in rep_bad["failed_checks"]
            surf_chk = next(c for c in rep_bad["checks"] if c["check"] == "surfaces")
            assert surf_chk["ok"] is False
            assert "OASE_ANTIGRAVITY_HOME" in surf_chk["error"]
            assert surf_chk["errors"]
            ag_rep = surf_chk["surfaces"]["antigravity"]
            assert ag_rep["detected"] is False
            assert ag_rep["config_dir"] is None
            assert "OASE_ANTIGRAVITY_HOME" in ag_rep["error"]
            assert any("OASE_ANTIGRAVITY_HOME" in r for r in rep_bad["remediations"])

        # Human-readable `oase-bridge doctor` text output prints [FAIL] surfaces + error:
        rc_txt = oase_cli.main(["doctor"])
        assert rc_txt == 2
        doc_txt = capsys.readouterr().out
        assert "[FAIL] surfaces" in doc_txt
        assert "error:" in doc_txt
        assert "OASE_ANTIGRAVITY_HOME" in doc_txt

        # 2. Corrupt / non-object / broken-symlink MCP configs in detected surfaces
        monkeypatch.delenv("OASE_ANTIGRAVITY_HOME", raising=False)
        cfg_ag = isolated_env / ".gemini" / "config"
        cfg_ag.mkdir(parents=True)
        ga_agent_dir = isolated_env / "gemini-agent-workspace" / ".gemini-agent"
        ga_agent_dir.mkdir(parents=True)

        ag_mcp = cfg_ag / "mcp_config.json"
        ga_mcp = ga_agent_dir / "mcp_servers.json"

        for bad_payload in ("{bad", "[]", "null"):
            ag_mcp.write_text(bad_payload, encoding="utf-8")
            ga_mcp.write_text(bad_payload, encoding="utf-8")
            rep_corrupt = oase_cli.run_oase_doctor(live=False)
            assert rep_corrupt["healthy"] is False
            assert "surfaces" in rep_corrupt["failed_checks"]
            surf_chk = next(
                c for c in rep_corrupt["checks"] if c["check"] == "surfaces"
            )
            assert surf_chk["ok"] is False
            assert surf_chk["error"]
            assert surf_chk["surfaces"]["antigravity"]["mcp_configured"] is False
            assert surf_chk["surfaces"]["antigravity"]["mcp_config_error"]
            assert surf_chk["surfaces"]["gemini_agent"]["mcp_configured"] is False
            assert surf_chk["surfaces"]["gemini_agent"]["mcp_config_error"]
            assert any(str(ag_mcp) in r for r in rep_corrupt["remediations"])
            assert any(str(ga_mcp) in r for r in rep_corrupt["remediations"])

        # Broken symlink in Antigravity mcp_config.json also fails closed
        ag_mcp.unlink()
        ga_mcp.unlink()
        if _try_symlink(tmp_path / "missing_mcp_target.json", ag_mcp):
            rep_sym = oase_cli.run_oase_doctor(live=False)
            assert rep_sym["healthy"] is False
            surf_sym = next(c for c in rep_sym["checks"] if c["check"] == "surfaces")
            assert surf_sym["ok"] is False
            assert surf_sym["surfaces"]["antigravity"]["mcp_configured"] is False
            assert (
                "broken symlink"
                in surf_sym["surfaces"]["antigravity"]["mcp_config_error"]
            )
            assert any(str(ag_mcp) in r for r in rep_sym["remediations"])
            ag_mcp.unlink()

        # 3. PermissionError on lstat or symlink target stat surfaces cleanly
        perm_path = cfg_ag / "mcp_config.json"
        orig_lstat = os.lstat
        orig_stat = os.stat
        with monkeypatch.context() as perm_ctx:
            perm_ctx.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(p))
                    )
                    if Path(p) == perm_path
                    else orig_lstat(p, *a, **kw)
                ),
            )
            ok_perm, err_perm = oase_cli._inspect_mcp_config(perm_path)
            assert ok_perm is False
            assert err_perm is not None and "Permission denied" in err_perm

        fake_lnk = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with monkeypatch.context() as sym_perm_ctx:
            sym_perm_ctx.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    fake_lnk if Path(p) == perm_path else orig_lstat(p, *a, **kw)
                ),
            )
            sym_perm_ctx.setattr(
                os,
                "stat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(p))
                    )
                    if Path(p) == perm_path
                    else orig_stat(p, *a, **kw)
                ),
            )
            ok_sym_perm, err_sym_perm = oase_cli._inspect_mcp_config(perm_path)
            assert ok_sym_perm is False
            assert err_sym_perm is not None
            assert "Permission denied" in err_sym_perm
            assert "broken symlink" not in err_sym_perm

        # 4. Unreadable directories/files (PermissionError) in run_oase_doctor fail closed
        #    without misleading OASE_ANTIGRAVITY_HOME remediation when unset.
        monkeypatch.delenv("OASE_ANTIGRAVITY_HOME", raising=False)
        (cfg_ag / "skills" / "scion").mkdir(parents=True)
        ag_skill_md = cfg_ag / "skills" / "scion" / "SKILL.md"
        ag_skill_md.write_text("# s\n", encoding="utf-8")
        orig_is_dir = Path.is_dir
        orig_is_file = Path.is_file

        with monkeypatch.context() as dir_perm_ctx:
            dir_perm_ctx.setattr(
                Path,
                "is_dir",
                lambda self: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(self))
                    )
                    if self == cfg_ag
                    else orig_is_dir(self)
                ),
            )
            rep_dir_perm = oase_cli.run_oase_doctor(live=False)
            assert rep_dir_perm["healthy"] is False
            assert "surfaces" in rep_dir_perm["failed_checks"]
            surf_dir = next(
                c for c in rep_dir_perm["checks"] if c["check"] == "surfaces"
            )
            assert surf_dir["ok"] is False
            assert "Permission denied" in surf_dir["error"]
            assert surf_dir["errors"]
            assert "Permission denied" in surf_dir["surfaces"]["antigravity"]["error"]
            assert not any(
                "OASE_ANTIGRAVITY_HOME" in r for r in rep_dir_perm["remediations"]
            )
            assert any("Permission denied" in r for r in rep_dir_perm["remediations"])

        with monkeypatch.context() as file_perm_ctx:
            file_perm_ctx.setattr(
                Path,
                "is_file",
                lambda self: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(self))
                    )
                    if self == ag_skill_md
                    else orig_is_file(self)
                ),
            )
            rep_file_perm = oase_cli.run_oase_doctor(live=False)
            assert rep_file_perm["healthy"] is False
            surf_file = next(
                c for c in rep_file_perm["checks"] if c["check"] == "surfaces"
            )
            assert surf_file["ok"] is False
            assert "Permission denied" in surf_file["surfaces"]["antigravity"]["error"]
            assert not any(
                "OASE_ANTIGRAVITY_HOME" in r for r in rep_file_perm["remediations"]
            )

        # Unreadable policies.jsonl / 0o600 .gemini-agent directory fails closed without crashing
        ga_policy = ga_agent_dir / "policies.jsonl"
        with monkeypatch.context() as pol_perm_ctx:
            pol_perm_ctx.setattr(
                Path,
                "is_file",
                lambda self: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(self))
                    )
                    if self == ga_policy
                    else orig_is_file(self)
                ),
            )
            assert oase_cli._gemini_agent_policy_allows_scion(ga_policy) is False
            rep_pol_perm = oase_cli.run_oase_doctor(live=False)
            assert rep_pol_perm["healthy"] is False
            assert "surfaces" in rep_pol_perm["failed_checks"]
            surf_pol = next(
                c for c in rep_pol_perm["checks"] if c["check"] == "surfaces"
            )
            assert surf_pol["ok"] is False
            ga_pol_rep = surf_pol["surfaces"]["gemini_agent"]
            assert ga_pol_rep["detected"] is True
            assert ga_pol_rep["cold_cache_policy_allowlisted"] is False
            assert "Permission denied" in ga_pol_rep["error"]
            assert str(ga_policy) in ga_pol_rep["error"]
            assert any(str(ga_policy) in r for r in rep_pol_perm["remediations"])

        if os.name != "nt" and getattr(os, "geteuid", lambda: 0)() != 0:
            os.chmod(ga_agent_dir, 0o600)
            try:
                assert oase_cli._gemini_agent_policy_allows_scion(ga_policy) is False
                rep_ga_0600 = oase_cli.run_oase_doctor(live=False)
                assert rep_ga_0600["healthy"] is False
                assert "surfaces" in rep_ga_0600["failed_checks"]
                surf_ga_0600 = next(
                    c for c in rep_ga_0600["checks"] if c["check"] == "surfaces"
                )
                assert surf_ga_0600["ok"] is False
                ga_0600_rep = surf_ga_0600["surfaces"]["gemini_agent"]
                assert ga_0600_rep["detected"] is True
                assert ga_0600_rep["cold_cache_policy_allowlisted"] is False
                assert "Permission denied" in ga_0600_rep["error"]
                assert "Permission denied" in ga_0600_rep["mcp_config_error"]
            finally:
                os.chmod(ga_agent_dir, 0o755)

        # 5. OASE_WORKBENCH_MCP_CONFIG diagnostics in run_oase_doctor
        wb_skills = tmp_path / "wb_doc" / "skills"
        wb_skills.mkdir(parents=True)
        wb_mcp = tmp_path / "wb_doc" / "wb_mcp.json"
        monkeypatch.setenv("OASE_WORKBENCH_SKILLS_DIR", str(wb_skills))
        monkeypatch.setenv("OASE_WORKBENCH_MCP_CONFIG", str(wb_mcp))

        wb_mcp.write_text("{corrupt", encoding="utf-8")
        rep_wb_bad = oase_cli.run_oase_doctor(live=False)
        assert rep_wb_bad["healthy"] is False
        surf_wb_bad = next(c for c in rep_wb_bad["checks"] if c["check"] == "surfaces")
        assert surf_wb_bad["ok"] is False
        assert surf_wb_bad["surfaces"]["workbench"]["mcp_configured"] is False
        assert surf_wb_bad["surfaces"]["workbench"]["mcp_config_error"]
        assert any(str(wb_mcp) in r for r in rep_wb_bad["remediations"])

        wb_mcp.write_text(json.dumps(["not-a-dict"]), encoding="utf-8")
        rep_wb_list = oase_cli.run_oase_doctor(live=False)
        assert rep_wb_list["healthy"] is False
        surf_wb_list = next(
            c for c in rep_wb_list["checks"] if c["check"] == "surfaces"
        )
        assert surf_wb_list["surfaces"]["workbench"]["mcp_configured"] is False
        assert (
            "expected JSON object"
            in (surf_wb_list["surfaces"]["workbench"]["mcp_config_error"])
        )

        wb_mcp.write_text(
            json.dumps({"mcpServers": {"scion": {"command": "python3"}}}),
            encoding="utf-8",
        )
        rep_wb_ok = oase_cli.run_oase_doctor(live=False)
        surf_wb_ok = next(c for c in rep_wb_ok["checks"] if c["check"] == "surfaces")
        assert surf_wb_ok["ok"] is True
        assert surf_wb_ok["surfaces"]["workbench"]["mcp_configured"] is True
        assert "mcp_config_error" not in surf_wb_ok["surfaces"]["workbench"]

    def test_doctor_gcloud_bin_override_validation(
        self, isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        orig_which = oase_cli.shutil.which
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

        # 1. Nonexistent GCLOUD_BIN fails closed even when bare `gcloud` is on PATH.
        seen_doctor_paths: list[str | None] = []

        def _which_only_bare_gcloud(cmd: str, path: str | None = None) -> str | None:
            seen_doctor_paths.append(path)
            return "/usr/bin/gcloud" if cmd == "gcloud" else None

        monkeypatch.setattr(oase_cli.shutil, "which", _which_only_bare_gcloud)
        monkeypatch.setenv("GCLOUD_BIN", str(tmp_path / "does-not-exist-gcloud"))
        rep_bad = oase_cli.run_oase_doctor(live=False)
        by_name_bad = {c["check"]: c for c in rep_bad["checks"]}
        assert by_name_bad["hub_transport_and_auth_prereqs"]["gcloud_present"] is False
        assert by_name_bad["hub_transport_and_auth_prereqs"]["ok"] is False
        assert "hub_transport_and_auth_prereqs" in rep_bad["failed_checks"]
        assert any("GCLOUD_BIN" in r for r in rep_bad["remediations"])
        assert str(isolated_env / ".local" / "bin") in (seen_doctor_paths[-1] or "")

        # 2. Invalid GCLOUD_BIN still fails closed even when SCION_BEARER_TOKEN
        #    and cached ~/.scion/credentials.json exist.
        monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")
        cred_file = isolated_env / ".scion" / "credentials.json"
        cred_file.parent.mkdir(parents=True, exist_ok=True)
        cred_file.write_text('{"hubs": {}}\n', encoding="utf-8")
        rep_bypass = oase_cli.run_oase_doctor(live=False)
        by_name_bypass = {c["check"]: c for c in rep_bypass["checks"]}
        assert (
            by_name_bypass["hub_transport_and_auth_prereqs"]["gcloud_present"] is False
        )
        assert by_name_bypass["hub_transport_and_auth_prereqs"]["ok"] is False
        assert rep_bypass["healthy"] is False
        assert any("GCLOUD_BIN" in r for r in rep_bypass["remediations"])
        monkeypatch.delenv("SCION_BEARER_TOKEN")
        cred_file.unlink()

        # 3. Bare filename matching an executable in CWD (not on PATH) fails closed.
        cwd_exec = tmp_path / "cwd-gcloud"
        cwd_exec.write_text("#!/bin/sh\necho tok\n", encoding="utf-8")
        os.chmod(cwd_exec, 0o755)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        monkeypatch.setenv("GCLOUD_BIN", "cwd-gcloud")
        rep_cwd = oase_cli.run_oase_doctor(live=False)
        by_name_cwd = {c["check"]: c for c in rep_cwd["checks"]}
        assert by_name_cwd["hub_transport_and_auth_prereqs"]["gcloud_present"] is False
        assert by_name_cwd["hub_transport_and_auth_prereqs"]["ok"] is False

        # 4. Valid executable GCLOUD_BIN passes even when bare `gcloud` is absent
        #    from PATH (uses .cmd on Windows so shutil.which resolves it natively).
        is_win_host = sys.platform == "win32" or os.name == "nt"
        fake_gcloud = tmp_path / ("fake-gcloud.cmd" if is_win_host else "fake-gcloud")
        fake_gcloud.write_text(
            "@echo off\r\necho tok\r\n" if is_win_host else "#!/bin/sh\necho tok\n",
            encoding="utf-8",
            newline="",
        )
        os.chmod(fake_gcloud, 0o755)
        monkeypatch.setattr(
            oase_cli.shutil,
            "which",
            lambda cmd, **kw: None if cmd == "gcloud" else orig_which(cmd, **kw),
        )
        monkeypatch.setenv("GCLOUD_BIN", str(fake_gcloud))
        rep_good = oase_cli.run_oase_doctor(live=False)
        by_name_good = {c["check"]: c for c in rep_good["checks"]}
        assert by_name_good["hub_transport_and_auth_prereqs"]["gcloud_present"] is True
        assert by_name_good["hub_transport_and_auth_prereqs"]["ok"] is True
        assert rep_good["healthy"] is True

        # 5. Simulated Windows: doctor relies on shutil.which (ignores os.access
        #    on non-runnable files like .txt or extensionless POSIX scripts).
        monkeypatch.setattr(sys, "platform", "win32")
        plain_txt = tmp_path / "not-runnable.txt"
        plain_txt.write_text("hello\n", encoding="utf-8")
        # Set 0o755 so os.access(..., os.X_OK) is True even on Linux CI, proving
        # doctor relies on shutil.which rather than raw os.access.
        os.chmod(plain_txt, 0o755)
        monkeypatch.setattr(
            oase_cli.shutil,
            "which",
            lambda cmd, **_kw: (
                r"C:\CloudSDK\bin\gcloud.cmd"
                if cmd == r"C:\CloudSDK\bin\gcloud"
                else None
            ),
        )
        monkeypatch.setenv("GCLOUD_BIN", str(plain_txt))
        rep_win_txt = oase_cli.run_oase_doctor(live=False)
        by_win_txt = {c["check"]: c for c in rep_win_txt["checks"]}
        assert by_win_txt["hub_transport_and_auth_prereqs"]["gcloud_present"] is False
        assert by_win_txt["hub_transport_and_auth_prereqs"]["ok"] is False

        monkeypatch.setenv("GCLOUD_BIN", r"C:\CloudSDK\bin\gcloud")
        rep_win_ok = oase_cli.run_oase_doctor(live=False)
        by_win_ok = {c["check"]: c for c in rep_win_ok["checks"]}
        assert by_win_ok["hub_transport_and_auth_prereqs"]["gcloud_present"] is True
        assert by_win_ok["hub_transport_and_auth_prereqs"]["ok"] is True

    def test_doctor_malformed_toml_and_live_probe_error(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        cfg = isolated_env / ".config" / "oase" / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("[oase\nbroken = [1, 2\n", encoding="utf-8")
        monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: True)

        rep_bad_toml = oase_cli.run_oase_doctor(live=False)
        assert rep_bad_toml["healthy"] is False
        assert "oase_hub_url" in rep_bad_toml["failed_checks"]
        by_name = {c["check"]: c for c in rep_bad_toml["checks"]}
        assert by_name["oase_project_creation_identity"]["default_gcp_project"] is None
        assert by_name["hub_transport_and_auth_prereqs"]["transport_mode"].startswith(
            "scion_cli"
        )

        # Now configure valid URL and simulate live probe failure.
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")

        def _boom(_args: dict[str, Any]) -> str:
            raise RuntimeError("hub unreachable")

        monkeypatch.setattr(scion_mcp_server, "_tool_hub_status", _boom)
        rep_live_err = oase_cli.run_oase_doctor(live=True)
        assert rep_live_err["healthy"] is False
        assert "live_hub_connectivity" in rep_live_err["failed_checks"]
        assert any(
            "Live Scion Hub probe failed" in r for r in rep_live_err["remediations"]
        )


class TestOaseCliDispatchAndMain:
    def test_build_parser_and_include_admin_false(self):
        parser_full = oase_cli.build_parser()
        args = parser_full.parse_args(["doctor", "--json", "--live"])
        assert args.command == "doctor"
        assert args.json is True
        assert args.live is True

        p_no_admin = argparse.ArgumentParser()
        sub = p_no_admin.add_subparsers(dest="command", required=True)
        oase_cli._register_oase_commands(sub, include_admin=False)
        parsed = p_no_admin.parse_args(["status"])
        assert parsed.command == "status"
        with pytest.raises(SystemExit):
            p_no_admin.parse_args(["doctor"])

    def test_dispatch_mcp_tool_success_and_error(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        captured: list[tuple[str, dict[str, Any]]] = []

        def _fake_handle(name: str, args: dict[str, Any]) -> dict[str, Any]:
            captured.append((name, args))
            if name == "fail_tool":
                return {"content": [{"text": "boom"}], "isError": True}
            return {"content": [{"text": '{"ok": true}'}]}

        monkeypatch.setattr(scion_mcp_server, "handle_tool_call", _fake_handle)

        rc_ok = oase_cli._dispatch_mcp_tool("hub_status", {"a": 1, "b": None})
        assert rc_ok == 0
        assert captured[-1] == ("hub_status", {"a": 1})
        assert '{"ok": true}' in capsys.readouterr().out

        rc_err = oase_cli._dispatch_mcp_tool("fail_tool", {"x": "y"})
        assert rc_err == 2
        assert "boom" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "expected_tool", "expected_subset"),
        [
            (["status"], "hub_status", {}),
            (["projects"], "list_projects", {}),
            (
                [
                    "agents",
                    "--project",
                    "p1",
                    "--project-name",
                    "pn",
                    "--session-id",
                    "s1",
                ],
                "list_agents",
                {"project_id": "p1", "project_name": "pn", "session_id": "s1"},
            ),
            (
                ["logs", "--agent", "controller", "--tail", "40", "--project", "p1"],
                "agent_logs",
                {"agent_name": "controller", "tail": 40, "project_id": "p1"},
            ),
            (
                ["conversations", "--project", "p1"],
                "list_conversations",
                {"project_id": "p1"},
            ),
            (
                [
                    "messages",
                    "--conversation-id",
                    "c1",
                    "--agent",
                    "lead",
                    "--limit",
                    "10",
                ],
                "get_messages",
                {"conversation_id": "c1", "agent_name": "lead", "limit": 10},
            ),
            (
                ["dav-list", "--path", "prog/docs", "--project", "p1"],
                "dav_list",
                {"path": "prog/docs", "project_id": "p1"},
            ),
            (
                [
                    "dav-read",
                    "--path",
                    "prog/doc.md",
                    "--toc-only",
                    "--section",
                    "Intro",
                    "--start-line",
                    "1",
                    "--end-line",
                    "20",
                    "--tail-lines",
                    "5",
                    "--max-chars",
                    "1000",
                    "--save-to",
                    "auto",
                ],
                "dav_read",
                {
                    "path": "prog/doc.md",
                    "toc_only": True,
                    "section": "Intro",
                    "start_line": 1,
                    "end_line": 20,
                    "tail_lines": 5,
                    "max_chars": 1000,
                    "save_to": "auto",
                },
            ),
            (
                [
                    "decision-log",
                    "--n",
                    "3",
                    "--id",
                    "DEC-001",
                    "--id",
                    "DEC-002",
                    "--since",
                    "2026-01-01",
                    "--include-text",
                    "--format",
                    "markdown",
                    "--path",
                    "prog/DECISIONS.md",
                    "--program-slug",
                    "prog",
                ],
                "decision_log",
                {
                    "n": 3,
                    "ids": ["DEC-001", "DEC-002"],
                    "since": "2026-01-01",
                    "include_text": True,
                    "format": "markdown",
                    "path": "prog/DECISIONS.md",
                    "program_slug": "prog",
                },
            ),
            (
                ["finding", "--work-order-id", "WO-001", "--program-slug", "prog"],
                "dde_finding",
                {"work_order_id": "WO-001", "program_slug": "prog"},
            ),
            (
                [
                    "request-work-order",
                    "--decision-question",
                    "Is target druggable?",
                    "--requested-role",
                    "genetics",
                    "--subject",
                    "TP53",
                    "--why-decision-grade",
                    "Needs provenance",
                    "--recipient",
                    "science-program-lead",
                    "--program-slug",
                    "prog",
                ],
                "request_work_order",
                {
                    "decision_question": "Is target druggable?",
                    "requested_role": "genetics",
                    "subject": "TP53",
                    "why_decision_grade": "Needs provenance",
                    "recipient": "science-program-lead",
                    "program_slug": "prog",
                },
            ),
            (
                ["message", "--recipient", "controller", "--message", "status update"],
                "send_message",
                {"recipient": "controller", "message": "status update"},
            ),
            (
                [
                    "start-agent",
                    "--agent",
                    "controller",
                    "--template",
                    "dde-controller",
                    "--role",
                    "controller",
                    "--prompt",
                    "begin",
                ],
                "start_agent",
                {
                    "agent_name": "controller",
                    "template": "dde-controller",
                    "role": "controller",
                    "prompt": "begin",
                },
            ),
            (
                [
                    "create-project",
                    "--slug",
                    "proj-a",
                    "--name",
                    "Project A",
                    "--workspace-mode",
                    "hub-managed",
                    "--harness-config",
                    "gemini-cli",
                    "--model",
                    "medium",
                    "--member",
                    "scientist@example.org",
                    "--gcp-project",
                    "demo-gcp",
                    "--service-account",
                    "sa@demo-gcp.iam.gserviceaccount.com",
                ],
                "create_project",
                {
                    "slug": "proj-a",
                    "name": "Project A",
                    "workspace_mode": "hub-managed",
                    "default_harness_config": "gemini-cli",
                    "default_model": "medium",
                    "members": ["scientist@example.org"],
                    "gcp_project_id": "demo-gcp",
                    "service_account_email": "sa@demo-gcp.iam.gserviceaccount.com",
                },
            ),
            (
                [
                    "bootstrap-campaign",
                    "--program-slug",
                    "prog-1",
                    "--directive",
                    "Evaluate kinase",
                    "--gate-policy",
                    "strict",
                    "--seed-mode",
                    "bring_your_own",
                    "--stage-entry-point",
                    "stage1_direct",
                    "--target",
                    "EGFR",
                    "--indication",
                    "NSCLC",
                    "--modality",
                    "small_molecule",
                    "--create-project",
                    "--dry-run",
                ],
                "bootstrap_campaign",
                {
                    "program_slug": "prog-1",
                    "program_directive": "Evaluate kinase",
                    "sponsor_gate_policy": "strict",
                    "seed_mode": "bring_your_own",
                    "stage_entry_point": "stage1_direct",
                    "target": "EGFR",
                    "indication": "NSCLC",
                    "modality": "small_molecule",
                    "create_project": True,
                    "dry_run": True,
                },
            ),
        ],
    )
    def test_main_mcp_subcommands_dispatch(
        self,
        argv: list[str],
        expected_tool: str,
        expected_subset: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        calls: list[tuple[str, dict[str, Any]]] = []

        def _fake_handle(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool_name, tool_args))
            return {"content": [{"text": json.dumps({"tool": tool_name})}]}

        monkeypatch.setattr(scion_mcp_server, "handle_tool_call", _fake_handle)
        rc = oase_cli.main(argv)
        assert rc == 0
        assert len(calls) == 1
        assert calls[0][0] == expected_tool
        for k, v in expected_subset.items():
            assert calls[0][1][k] == v
        assert expected_tool in capsys.readouterr().out

    def test_main_poll_inbound_configure_doctor_relay_install_and_errors(
        self,
        isolated_env: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        # poll-inbound
        monkeypatch.setattr(
            scion_mcp_server,
            "poll_inbound_oase_messages",
            lambda session_id=None: [{"session_id": session_id, "text": "alert"}],
        )
        assert oase_cli.main(["poll-inbound", "--session-id", "sess-1"]) == 0
        poll_out = json.loads(capsys.readouterr().out)
        assert poll_out["relayed_count"] == 1
        assert poll_out["events"][0]["session_id"] == "sess-1"

        # configure --show when unconfigured
        assert oase_cli.main(["configure", "--show"]) == 0
        cfg_show = json.loads(capsys.readouterr().out)
        assert cfg_show["resolved"]["hub_url"] is None
        assert "unconfigured" in cfg_show["resolved"]["hub_url_source"]

        # configure with values + cost-gates on
        assert (
            oase_cli.main(
                [
                    "configure",
                    "--hub-url",
                    "https://hub.example.org",
                    "--gcp-project",
                    "demo-proj",
                    "--service-account",
                    "sa@demo-proj.iam.gserviceaccount.com",
                    "--cost-gates",
                    "on",
                    "--show",
                ]
            )
            == 0
        )
        cfg_set = json.loads(capsys.readouterr().out)
        assert cfg_set["cost_gates"]["enabled"] is True
        assert cfg_set["resolved"]["hub_url"] == "https://hub.example.org"

        # doctor (text healthy, text unhealthy, and --json)
        monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)
        assert oase_cli.main(["doctor"]) == 0
        doc_txt = capsys.readouterr().out
        assert "READY" in doc_txt
        assert "https://hub.example.org" in doc_txt

        assert oase_cli.main(["doctor", "--json"]) == 0
        doc_json = json.loads(capsys.readouterr().out)
        assert doc_json["healthy"] is True

        monkeypatch.delenv("SCION_BEARER_TOKEN")
        monkeypatch.setenv("SCION_HUB_URL", "http://hub.example.org")
        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        assert oase_cli.main(["doctor"]) == 2
        unhealthy_txt = capsys.readouterr().out
        assert "ACTION_REQUIRED" in unhealthy_txt
        assert "error:" in unhealthy_txt
        assert "FIX:" in unhealthy_txt
        monkeypatch.delenv("SCION_HUB_URL")

        # relay forwarding
        relay_calls: list[list[str]] = []

        def _fake_relay_main(argv: list[str]) -> int:
            relay_calls.append(list(argv))
            return 0

        monkeypatch.setattr(oase_inbound_relay, "main", _fake_relay_main)
        assert (
            oase_cli.main(
                ["relay", "check", "--poll-seconds", "5", "--session-id", "s9"]
            )
            == 0
        )
        assert relay_calls == [["check", "--poll-seconds", "5.0", "--session-id", "s9"]]

        # install forwarding through main() and _dispatch_oase_subcommand()
        fwd_captured: list[list[str]] = []
        monkeypatch.setattr(
            oase_cli,
            "_run_install_oase",
            lambda a: fwd_captured.append(list(a)) or 0,
        )
        assert oase_cli.main(["install", "--json", "--no-relay"]) == 0
        assert fwd_captured[-1] == ["--json", "--no-relay"]
        assert (
            oase_cli._dispatch_oase_subcommand(
                "install", argparse.Namespace(install_args=["--", "--json"])
            )
            == 0
        )
        assert fwd_captured[-1] == ["--", "--json"]

        # unknown command in _dispatch_oase_subcommand
        assert (
            oase_cli._dispatch_oase_subcommand("unknown-cmd", argparse.Namespace()) == 2
        )
        assert "unknown command" in capsys.readouterr().err

        # exception caught in main()
        assert oase_cli.main(["configure", "--service-account", "invalid"]) == 2
        assert "ERROR:" in capsys.readouterr().err

    def test_run_install_oase_script_and_fallback_import(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        # 1. Script file exists under _REPO_ROOT/scripts/install_oase.py
        fake_root = tmp_path / "inst_root"
        (fake_root / "scripts").mkdir(parents=True)
        (fake_root / "scripts" / "install_oase.py").write_text(
            "def main(argv):\n    print('FWD:' + ','.join(argv))\n    return 7\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(oase_cli, "_REPO_ROOT", str(fake_root))
        assert oase_cli._run_install_oase(["--", "--json", "--no-relay"]) == 7
        assert "FWD:--json,--no-relay" in capsys.readouterr().out

        # 2. Fallback to importlib.import_module("scripts.install_oase")
        empty_root = tmp_path / "empty_root"
        empty_root.mkdir()
        monkeypatch.setattr(oase_cli, "_REPO_ROOT", str(empty_root))
        fake_mod = argparse.Namespace(main=lambda argv: 0 if argv == ["--json"] else 1)
        monkeypatch.setattr(oase_cli.importlib, "import_module", lambda _name: fake_mod)
        assert oase_cli._run_install_oase(["--json"]) == 0

        # 3. Fallback import failure returns 2
        def _fail_import(_name: str) -> Any:
            raise ImportError("missing installer")

        monkeypatch.setattr(oase_cli.importlib, "import_module", _fail_import)
        assert oase_cli._run_install_oase([]) == 2
        assert "unable to load scripts.install_oase" in capsys.readouterr().err


# ===========================================================================
# 2. tools/oase_inbound_relay.py
# ===========================================================================


class TestOaseInboundRelay:
    def test_unit_dir_and_path_xdg_and_home(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        assert (
            oase_inbound_relay.unit_dir()
            == isolated_env / ".config" / "systemd" / "user"
        )
        assert (
            oase_inbound_relay.unit_path()
            == isolated_env
            / ".config"
            / "systemd"
            / "user"
            / oase_inbound_relay.UNIT_NAME
        )

        monkeypatch.delenv("XDG_CONFIG_HOME")
        assert (
            oase_inbound_relay.unit_dir()
            == isolated_env / ".config" / "systemd" / "user"
        )

    def test_safe_systemd_token_and_render_unit(self, fake_repo: Path):
        assert (
            oase_inbound_relay._safe_systemd_token("py", "/usr/bin/python3")
            == "/usr/bin/python3"
        )
        for bad in ("", "/tmp/has space/py", "/tmp/pct%h/py", '/tmp/quote"/py'):
            with pytest.raises(ValueError, match="UNIT_PATH_UNSAFE"):
                oase_inbound_relay._safe_systemd_token("py", bad)

        py = Path("/usr/bin/python3")
        unit = oase_inbound_relay.render_unit(py, fake_repo, poll_seconds=12.5)
        assert oase_inbound_relay.MANAGED_MARKER in unit
        assert f"Environment=PYTHONPATH={fake_repo.resolve()}" in unit
        assert "Environment=PYTHONUNBUFFERED=1" in unit
        assert (
            f"ExecStart={py} {fake_repo.resolve() / 'tools' / 'oase_inbound_relay.py'} run --poll-seconds 12.5"
            in unit
        )
        for directive in oase_inbound_relay.HARDENING_DIRECTIVES:
            assert directive in unit
        assert "WantedBy=default.target" in unit

    def test_default_runner_and_unit_status_for(self):
        proc = oase_inbound_relay._default_runner([sys.executable, "-c", "print('ok')"])
        assert proc.returncode == 0
        assert proc.stdout.strip() == "ok"

        def _ok_runner(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                _cmd,
                0,
                stdout="LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nSubState=running\n",
                stderr="",
            )

        st_ok = oase_inbound_relay._unit_status_for("u.service", runner=_ok_runner)
        assert st_ok["systemctl_exit"] == "0"
        assert st_ok["ActiveState"] == "active"
        assert st_ok["UnitFileState"] == "enabled"

        def _err_runner(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(_cmd, 1, stdout="", stderr="no bus")

        st_err = oase_inbound_relay._unit_status_for("u.service", runner=_err_runner)
        assert st_err["systemctl_exit"] == "1"
        assert "no bus" in st_err["error"]

        def _raise_runner(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError("systemctl not found")

        st_missing = oase_inbound_relay._unit_status_for(
            "u.service", runner=_raise_runner
        )
        assert st_missing["systemctl_exit"] == "127"
        assert "systemctl not found" in st_missing["error"]

    def test_preflight_checks(self, fake_repo: Path, tmp_path: Path):
        non_exec = tmp_path / "not_exec_py"
        non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(non_exec, 0o600)

        def _ok_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")

        errs_py = oase_inbound_relay._preflight(non_exec, fake_repo, _ok_runner)
        assert any("RELAY_PYTHON_MISSING" in e for e in errs_py)

        exec_py = tmp_path / "fake_py"
        exec_py.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(exec_py, 0o700)

        empty_repo = tmp_path / "no_script_repo"
        empty_repo.mkdir()
        errs_script = oase_inbound_relay._preflight(exec_py, empty_repo, _ok_runner)
        assert any("RELAY_SCRIPT_MISSING" in e for e in errs_script)

        def _fail_help(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="bad syntax")

        errs_help = oase_inbound_relay._preflight(exec_py, fake_repo, _fail_help)
        assert any("RELAY_HELP_FAILED" in e for e in errs_help)

        assert oase_inbound_relay._preflight(exec_py, fake_repo, _ok_runner) == []

    def test_check_service_and_install_service_lifecycle(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        fake_py = tmp_path / "py_bin"
        fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(fake_py, 0o700)

        # 1. check_service when unit missing & systemd unavailable
        def _systemd_down(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[0] == str(fake_py):
                return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no user bus")

        chk_missing = oase_inbound_relay.check_service(
            fake_py, fake_repo, runner=_systemd_down
        )
        assert chk_missing["relay_ready"] is False
        assert any("RELAY_UNIT_MISSING" in e for e in chk_missing["errors"])
        assert any("SYSTEMD_USER_UNAVAILABLE" in e for e in chk_missing["errors"])

        # 2. install_service refuses unmanaged unit file
        upath = oase_inbound_relay.unit_path()
        upath.parent.mkdir(parents=True, exist_ok=True)
        upath.write_text("[Unit]\nDescription=custom user service\n", encoding="utf-8")

        res_unmanaged = oase_inbound_relay.install_service(
            fake_py, fake_repo, runner=_systemd_down
        )
        assert res_unmanaged["relay_ready"] is False
        assert res_unmanaged["changed"] is False
        assert any("UNIT_NOT_MANAGED" in e for e in res_unmanaged["errors"])
        assert "custom user service" in upath.read_text(encoding="utf-8")

        # 3. check_service reports drift + disabled + inactive
        def _inactive_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[0] == str(fake_py):
                return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="UnitFileState=disabled\nActiveState=inactive\nSubState=dead\n",
                stderr="",
            )

        chk_drift = oase_inbound_relay.check_service(
            fake_py, fake_repo, runner=_inactive_runner
        )
        assert any("RELAY_UNIT_DRIFT" in e for e in chk_drift["errors"])
        assert any("RELAY_UNIT_NOT_ENABLED" in e for e in chk_drift["errors"])
        assert any("RELAY_UNIT_INACTIVE" in e for e in chk_drift["errors"])

        # 4. Clean install (remove custom file first) with settle retry activating -> active
        upath.unlink()
        seen_cmds: list[list[str]] = []
        show_calls = 0

        def _healthy_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            nonlocal show_calls
            seen_cmds.append(list(cmd))
            if cmd[0] == str(fake_py):
                return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")
            if "show" in cmd:
                show_calls += 1
                state = "activating" if show_calls == 1 else "active"
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=f"UnitFileState=enabled\nActiveState={state}\nSubState=running\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(time, "sleep", lambda _s: None)
        res_install = oase_inbound_relay.install_service(
            fake_py, fake_repo, poll_seconds=10.0, runner=_healthy_runner
        )
        assert res_install["relay_ready"] is True
        assert res_install["changed"] is True
        assert res_install["errors"] == []
        assert any("restart" in c for c in seen_cmds)
        assert show_calls == 2

        # 5. Idempotent second install -> changed=False and uses `start` instead of `restart`
        seen_cmds.clear()
        res_again = oase_inbound_relay.install_service(
            fake_py, fake_repo, poll_seconds=10.0, runner=_healthy_runner
        )
        assert res_again["relay_ready"] is True
        assert res_again["changed"] is False
        assert any("start" in c for c in seen_cmds)
        assert not any("restart" in c for c in seen_cmds)

        # 6. systemctl step failure during install
        def _fail_enable(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[0] == str(fake_py):
                return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")
            if "enable" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="enable failed"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        res_sys_fail = oase_inbound_relay.install_service(
            fake_py, fake_repo, poll_seconds=10.0, runner=_fail_enable
        )
        assert res_sys_fail["relay_ready"] is False
        assert any("SYSTEMCTL_FAILED" in e for e in res_sys_fail["errors"])

        # 7. preflight failure during install
        res_pf_fail = oase_inbound_relay.install_service(
            tmp_path / "missing_py", fake_repo, runner=_healthy_runner
        )
        assert res_pf_fail["relay_ready"] is False
        assert any("RELAY_PYTHON_MISSING" in e for e in res_pf_fail["errors"])

    def test_poll_once_run_loop_and_cli_main(
        self,
        isolated_env: Path,
        fake_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        # poll_once
        monkeypatch.setattr(
            scion_mcp_server,
            "poll_inbound_oase_messages",
            lambda session_id=None: [{"id": "m1", "session_id": session_id}],
        )
        out = oase_inbound_relay.poll_once(session_id="s1")
        assert out == {"events": [{"id": "m1", "session_id": "s1"}], "relayed_count": 1}

        # run_loop: 1st iteration emits event, 2nd raises exception, sleeps clamped to >=1.0
        call_n = 0
        sleeps: list[float] = []

        def _flaky_poll(session_id: str | None = None) -> list[dict[str, Any]]:
            nonlocal call_n
            call_n += 1
            if call_n == 1:
                return [{"id": "m1", "session_id": session_id}]
            raise RuntimeError("transient hub timeout")

        monkeypatch.setattr(scion_mcp_server, "poll_inbound_oase_messages", _flaky_poll)
        monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

        rc = oase_inbound_relay.run_loop(
            poll_seconds=0.1, max_iterations=2, session_id="s2"
        )
        assert rc == 0
        assert sleeps == [1.0]
        captured = capsys.readouterr()
        assert '"relayed_count": 1' in captured.out
        assert "transient hub timeout" in captured.err

        # run_loop stops cleanly on KeyboardInterrupt
        def _interrupt(_s: float) -> None:
            raise KeyboardInterrupt()

        monkeypatch.setattr(
            scion_mcp_server, "poll_inbound_oase_messages", lambda session_id=None: []
        )
        monkeypatch.setattr(time, "sleep", _interrupt)
        with pytest.raises(KeyboardInterrupt):
            oase_inbound_relay.run_loop(poll_seconds=5.0)

        # CLI main(): render, once, run, install (ok & fail), check (ok & fail)
        assert (
            oase_inbound_relay.main(
                [
                    "render",
                    "--root",
                    str(fake_repo),
                    "--python",
                    "/usr/bin/python3",
                    "--poll-seconds",
                    "7",
                ]
            )
            == 0
        )
        assert "--poll-seconds 7" in capsys.readouterr().out

        assert oase_inbound_relay.main(["once", "--session-id", "s3"]) == 0
        assert json.loads(capsys.readouterr().out)["relayed_count"] == 0

        assert (
            oase_inbound_relay.main(
                ["run", "--poll-seconds", "2", "--max-iterations", "1"]
            )
            == 0
        )

        monkeypatch.setattr(
            oase_inbound_relay,
            "install_service",
            lambda _py, _root, poll_seconds=15.0: {"relay_ready": True},
        )
        assert oase_inbound_relay.main(["install", "--root", str(fake_repo)]) == 0
        assert json.loads(capsys.readouterr().out)["relay_ready"] is True

        monkeypatch.setattr(
            oase_inbound_relay,
            "install_service",
            lambda _py, _root, poll_seconds=15.0: {"relay_ready": False},
        )
        assert oase_inbound_relay.main(["install", "--root", str(fake_repo)]) == 1
        capsys.readouterr()

        monkeypatch.setattr(
            oase_inbound_relay,
            "check_service",
            lambda _py, _root, poll_seconds=15.0: {"relay_ready": True},
        )
        assert oase_inbound_relay.main(["check", "--root", str(fake_repo)]) == 0
        capsys.readouterr()

        monkeypatch.setattr(
            oase_inbound_relay,
            "check_service",
            lambda _py, _root, poll_seconds=15.0: {"relay_ready": False},
        )
        assert oase_inbound_relay.main(["check", "--root", str(fake_repo)]) == 1
        capsys.readouterr()


# ===========================================================================
# 3. scripts/surface_install.py
# ===========================================================================


class TestSurfaceInstallTargetsAndFiles:
    def test_detect_surfaces_and_resolve_target(
        self, isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        assert si.detect_surfaces() == []
        assert si.workbench_artifacts_dir() is None

        # Antigravity via default ~/.gemini/config and copy mode override
        ag_dir = isolated_env / ".gemini" / "config"
        ag_dir.mkdir(parents=True)
        t_ag = si.resolve_target("antigravity")
        assert t_ag.mode == "symlink"
        assert t_ag.skills_dir == ag_dir / "skills"

        monkeypatch.setenv("OASE_ANTIGRAVITY_COPY", "1")
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", str(tmp_path / "custom_ag"))
        t_ag_copy = si.resolve_target("antigravity")
        assert t_ag_copy.mode == "copy"
        assert t_ag_copy.skills_dir == tmp_path / "custom_ag" / "skills"

        # Gemini Agent via OASE_GEMINI_AGENT_WORKSPACE
        ga_ws = tmp_path / "ga_ws"
        (ga_ws / ".gemini-agent").mkdir(parents=True)
        monkeypatch.setenv("OASE_GEMINI_AGENT_WORKSPACE", str(ga_ws))
        t_ga = si.resolve_target("gemini_agent")
        assert t_ga.mode == "copy"
        assert t_ga.skills_dir == ga_ws / "skills"
        assert t_ga.agents_dir is None

        # Workbench unconfigured vs explicit skills + agents + artifacts
        t_wb_none = si.resolve_target("workbench")
        assert t_wb_none.skills_dir is None
        assert "OASE_WORKBENCH_SKILLS_DIR" in t_wb_none.note

        wb_root = tmp_path / "wb"
        (wb_root / "skills").mkdir(parents=True)
        (wb_root / "agents").mkdir(parents=True)
        (wb_root / "gcs_art").mkdir(parents=True)
        monkeypatch.setenv("OASE_WORKBENCH_SKILLS_DIR", str(wb_root / "skills"))
        monkeypatch.setenv("OASE_WORKBENCH_ARTIFACTS_DIR", str(wb_root / "gcs_art"))
        assert si.workbench_artifacts_dir() == wb_root / "gcs_art"

        t_wb = si.resolve_target("workbench")
        assert t_wb.skills_dir == wb_root / "skills"
        assert t_wb.agents_dir == wb_root / "agents"

        assert si.detect_surfaces() == ["antigravity", "gemini_agent", "workbench"]

        # Workbench note branches for canonical mount points (without touching real host paths)
        orig_wb_skills_dir = si.workbench_skills_dir
        monkeypatch.setattr(
            si, "workbench_skills_dir", lambda: Path("/workspace/skills")
        )
        assert "/workspace/skills" in si.resolve_target("workbench").note
        sandbox_path = Path("/home") / "sandbox" / "skills"
        monkeypatch.setattr(si, "workbench_skills_dir", lambda: sandbox_path)
        assert "sandbox" in si.resolve_target("workbench").note

        # Default WORKBENCH_DEFAULT_DIRS and WORKBENCH_GCS_ARTIFACTS_DIR fallback
        monkeypatch.delenv("OASE_WORKBENCH_SKILLS_DIR")
        monkeypatch.delenv("OASE_WORKBENCH_ARTIFACTS_DIR")
        monkeypatch.setattr(si, "workbench_skills_dir", orig_wb_skills_dir)
        monkeypatch.setattr(si, "WORKBENCH_DEFAULT_DIRS", (wb_root / "skills",))
        monkeypatch.setattr(si, "WORKBENCH_GCS_ARTIFACTS_DIR", wb_root / "gcs_art")
        assert si.workbench_skills_dir() == wb_root / "skills"
        assert si.workbench_artifacts_dir() == wb_root / "gcs_art"

        with pytest.raises(ValueError, match="unknown surface"):
            si.resolve_target("nonexistent")

    def test_antigravity_home_and_detect_surfaces_precedence(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        cfg_dir = isolated_env / ".gemini" / "config"
        legacy_dir = isolated_env / ".gemini" / "antigravity"

        # 1. Neither directory exists -> defaults to ~/.gemini/config, not detected
        assert si.antigravity_home() == cfg_dir
        assert oase_cli._antigravity_home(isolated_env) == cfg_dir
        assert si.detect_surfaces() == []

        # 2. Legacy ~/.gemini/antigravity only -> falls back to legacy & detected
        legacy_dir.mkdir(parents=True)
        assert si.antigravity_home() == legacy_dir
        assert oase_cli._antigravity_home(isolated_env) == legacy_dir
        assert si.detect_surfaces() == ["antigravity"]

        # 3. Both ~/.gemini/config and ~/.gemini/antigravity exist -> prefers ~/.gemini/config
        cfg_dir.mkdir(parents=True)
        assert si.antigravity_home() == cfg_dir
        assert oase_cli._antigravity_home(isolated_env) == cfg_dir
        assert si.detect_surfaces() == ["antigravity"]

        # 4. ~/.gemini/config only -> resolves to ~/.gemini/config & detected
        legacy_dir.rmdir()
        assert si.antigravity_home() == cfg_dir
        assert oase_cli._antigravity_home(isolated_env) == cfg_dir
        assert si.detect_surfaces() == ["antigravity"]

        # 5. OASE_ANTIGRAVITY_HOME override: strips whitespace, expands ~, ignores blank
        cfg_dir.rmdir()
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", "   ")
        assert si.antigravity_home() == cfg_dir
        assert oase_cli._antigravity_home(isolated_env) == cfg_dir
        assert si.detect_surfaces() == []

        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", "  ~/custom-ag  ")
        expected_custom = isolated_env / "custom-ag"
        assert si.antigravity_home() == expected_custom
        assert oase_cli._antigravity_home(isolated_env) == expected_custom
        assert si.detect_surfaces() == ["antigravity"]

    def test_antigravity_home_windows_parity_and_validation(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # Custom home parameter expands ~, ~/, ~\ relative to passed home
        custom_home = tmp_path / "custom_user_home"
        custom_home.mkdir()
        for raw, expected in (
            ("~/custom-ag", custom_home / "custom-ag"),
            (r"~\custom-ag", custom_home / "custom-ag"),
            ("~", custom_home),
        ):
            monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", raw)
            assert si.antigravity_home(custom_home) == expected
            assert oase_cli._antigravity_home(custom_home) == expected

        # Drive-prefixed suffix after ~/ is rejected on all platforms
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", "~/C:/other")
        with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
            si.antigravity_home(custom_home)
        with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
            oase_cli._antigravity_home(custom_home)

        # Simulate Windows HOME != USERPROFILE where Path.home() uses USERPROFILE
        monkeypatch.delenv("OASE_ANTIGRAVITY_HOME", raising=False)
        git_bash_home = tmp_path / "git_bash_home"
        win_profile = tmp_path / "win_profile"
        git_bash_home.mkdir()
        win_profile.mkdir()
        monkeypatch.setenv("HOME", str(git_bash_home))
        monkeypatch.setenv("USERPROFILE", str(win_profile))
        monkeypatch.setenv("USERNAME", win_profile.name)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: win_profile))

        expected_win_ag = win_profile / ".gemini" / "config"
        assert si.antigravity_home() == expected_win_ag
        assert oase_cli._antigravity_home() == expected_win_ag
        rep = oase_cli.run_oase_doctor(live=False)
        ag_rep = next(c for c in rep["checks"] if c["check"] == "surfaces")["surfaces"][
            "antigravity"
        ]
        assert ag_rep["config_dir"] == str(expected_win_ag)

        # Windows ntpath.expanduser fallback when ~nosuchuser returns non-existent directory
        with monkeypatch.context() as nt_ctx:
            nt_ctx.setattr(si.os, "name", "nt")
            nt_ctx.setattr(oase_cli.os, "name", "nt")

            def _fake_nt_expanduser(p: Path) -> Path:
                posix = p.as_posix().replace("\\", "/")
                if posix == "~nosuchuser":
                    return tmp_path / "Users" / "nosuchuser"
                if posix.startswith("~nosuchuser/"):
                    return tmp_path / "Users" / "nosuchuser" / posix.split("/", 1)[1]
                return p

            nt_ctx.setattr(Path, "expanduser", _fake_nt_expanduser)
            nt_ctx.setenv("OASE_ANTIGRAVITY_HOME", "~nosuchuser/ag")
            with pytest.raises(
                ValueError, match="could not resolve home directory for '~nosuchuser'"
            ):
                si.antigravity_home()
            with pytest.raises(
                ValueError, match="could not resolve home directory for '~nosuchuser'"
            ):
                oase_cli._antigravity_home()

            # PermissionError on user_home.is_dir() under os.name == "nt" fails closed
            orig_is_dir = Path.is_dir
            nt_ctx.setattr(
                Path,
                "is_dir",
                lambda self: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(self))
                    )
                    if self == (tmp_path / "Users" / "nosuchuser")
                    else orig_is_dir(self)
                ),
            )
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                si.antigravity_home()
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                oase_cli._antigravity_home()

        # Lazy Path.home() and HOME fallback when Path.home() raises RuntimeError
        with monkeypatch.context() as nohome_ctx:
            nohome_ctx.setattr(
                Path,
                "home",
                classmethod(
                    lambda cls: (_ for _ in ()).throw(
                        RuntimeError("Could not determine home directory.")
                    )
                ),
            )
            nohome_ctx.setenv("SCION_HUB_URL", "https://hub.example.org")
            nohome_ctx.setenv("SCION_BEARER_TOKEN", "test-tok")
            nohome_ctx.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
            nohome_ctx.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

            # A. HOME set (simulates subprocess with HOME and no USERPROFILE):
            #    both helpers fall back cleanly to Path(HOME) / ".gemini" / "config".
            sub_home = tmp_path / "sub_home"
            sub_home.mkdir()
            nohome_ctx.setenv("HOME", str(sub_home))
            nohome_ctx.delenv("OASE_ANTIGRAVITY_HOME", raising=False)
            assert si.antigravity_home() == sub_home / ".gemini" / "config"
            assert oase_cli._antigravity_home() == sub_home / ".gemini" / "config"

            # B. HOME unset + OASE_ANTIGRAVITY_HOME unset:
            #    doctor reports antigravity undetected without error; detect_surfaces still finds workbench;
            #    explicit antigravity_home / sync_oase_surface fails closed.
            nohome_ctx.delenv("HOME", raising=False)
            wb_nohome = tmp_path / "wb_nohome_skills"
            wb_nohome.mkdir()
            nohome_ctx.setenv("OASE_WORKBENCH_SKILLS_DIR", str(wb_nohome))
            assert oase_cli._antigravity_home() is None
            assert si.detect_surfaces() == ["workbench"]
            rep_undetected = oase_cli.run_oase_doctor(live=False)
            surf_undet = next(
                c for c in rep_undetected["checks"] if c["check"] == "surfaces"
            )
            assert surf_undet["ok"] is True
            assert surf_undet["surfaces"]["antigravity"]["detected"] is False
            assert surf_undet["surfaces"]["antigravity"]["config_dir"] is None
            assert "error" not in surf_undet["surfaces"]["antigravity"]
            assert not any(
                "OASE_ANTIGRAVITY_HOME" in r for r in rep_undetected["remediations"]
            )
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                si.antigravity_home()
            res_unset_nohome = install_oase.sync_oase_surface("antigravity", fake_repo)
            assert res_unset_nohome.status == si.STATUS_FAILED
            assert any("OASE_ANTIGRAVITY_HOME" in e for e in res_unset_nohome.errors)
            nohome_ctx.delenv("OASE_WORKBENCH_SKILLS_DIR", raising=False)

            # C. Absolute OASE_ANTIGRAVITY_HOME succeeds even if Path.home() fails & HOME is unset
            abs_ag = tmp_path / "abs_ag"
            nohome_ctx.setenv("OASE_ANTIGRAVITY_HOME", str(abs_ag))
            assert si.antigravity_home() == abs_ag
            assert oase_cli._antigravity_home() == abs_ag

            # D. `~/...` when both Path.home() fails and HOME is unset -> fail-closed ValueError
            nohome_ctx.setenv("OASE_ANTIGRAVITY_HOME", "~/custom-ag")
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                si.antigravity_home()
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                oase_cli._antigravity_home()
            rep_nohome = oase_cli.run_oase_doctor(live=False)
            assert rep_nohome["healthy"] is False
            assert (
                "OASE_ANTIGRAVITY_HOME"
                in (
                    next(c for c in rep_nohome["checks"] if c["check"] == "surfaces")[
                        "surfaces"
                    ]["antigravity"]["error"]
                )
            )
            res_nohome = install_oase.sync_oase_surface("antigravity", fake_repo)
            assert res_nohome.status == si.STATUS_FAILED
            assert any("OASE_ANTIGRAVITY_HOME" in e for e in res_nohome.errors)

        # Invalid OASE_ANTIGRAVITY_HOME values fail closed in both helpers
        existing_file = tmp_path / "regular_file"
        existing_file.write_text("x", encoding="utf-8")
        bad_vals = ["~oase_nonexistent_user_xyz/ag", str(existing_file)]
        broken_link = tmp_path / "broken_ag_link"
        if _try_symlink(tmp_path / "missing_ag_dir", broken_link):
            bad_vals.append(str(broken_link))

        for bad_val in bad_vals:
            monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", bad_val)
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                si.antigravity_home()
            with pytest.raises(ValueError, match="OASE_ANTIGRAVITY_HOME"):
                oase_cli._antigravity_home()

    def test_kebab_frontmatter_place_owned_and_manifest(
        self, fake_repo: Path, tmp_path: Path
    ):
        assert si._kebab_skill_name("  My_Tool_Name ") == "my-tool-name"

        # _normalize_skill_frontmatter rewrites name to directory name
        dst_skill = tmp_path / "my-kebab-skill"
        dst_skill.mkdir()
        (dst_skill / "SKILL.md").write_text(
            "---\nname: old_name\ndescription: demo\n---\nbody\n", encoding="utf-8"
        )
        si._normalize_skill_frontmatter(dst_skill)
        assert "name: my-kebab-skill" in (dst_skill / "SKILL.md").read_text(
            encoding="utf-8"
        )

        # Missing/non-frontmatter/unclosed frontmatter are no-ops
        no_fm = tmp_path / "no-fm"
        no_fm.mkdir()
        (no_fm / "SKILL.md").write_text("# plain markdown\n", encoding="utf-8")
        si._normalize_skill_frontmatter(no_fm)
        assert (no_fm / "SKILL.md").read_text(encoding="utf-8") == "# plain markdown\n"

        unclosed = tmp_path / "unclosed-fm"
        unclosed.mkdir()
        (unclosed / "SKILL.md").write_text(
            "---\nname: x\nno closing\n", encoding="utf-8"
        )
        si._normalize_skill_frontmatter(unclosed)
        assert "name: x" in (unclosed / "SKILL.md").read_text(encoding="utf-8")

        # _place copy ignores __pycache__/*.pyc and handles read-only replacement
        src_skill = fake_repo / "skills" / "scion"
        copied = tmp_path / "scion"
        si._place(src_skill, copied, "copy")
        assert (copied / "SKILL.md").is_file()
        assert not (copied / "__pycache__").exists()

        # Make copied tree read-only, then verify _place replaces it cleanly
        os.chmod(copied / "SKILL.md", 0o444)
        os.chmod(copied, 0o555)
        si._place(src_skill, copied, "copy")
        assert (copied / "SKILL.md").is_file()

        # _place into a differently-named directory normalizes SKILL.md frontmatter `name:`
        renamed_copy = tmp_path / "renamed-scion"
        si._place(src_skill, renamed_copy, "copy")
        assert "name: renamed-scion" in (renamed_copy / "SKILL.md").read_text(
            encoding="utf-8"
        )

        # _place symlink & _owned checks
        link_dst = tmp_path / "link_scion"
        si._place(src_skill, link_dst, "symlink")
        assert link_dst.is_symlink()
        assert si._owned("scion", src_skill, link_dst, "symlink", set()) is True
        assert si._owned("scion", src_skill, link_dst, "copy", set()) is False

        # Byte-identical unmanaged copy is considered owned; modified unmanaged copy is NOT owned
        assert si._owned("scion", src_skill, copied, "copy", set()) is True
        (copied / "SKILL.md").write_text("# user customized\n", encoding="utf-8")
        assert si._owned("scion", src_skill, copied, "copy", set()) is False
        # But if listed in previous manifest, it IS owned
        assert si._owned("scion", src_skill, copied, "copy", {"scion"}) is True
        # Type mismatch (file vs dir) is NOT owned
        wrong_type = tmp_path / "wrong_type"
        wrong_type.write_text("file", encoding="utf-8")
        assert si._owned("scion", src_skill, wrong_type, "copy", set()) is False

        # Manifest read/write
        assert si._read_manifest(tmp_path) == {}
        si._write_manifest(tmp_path, ["b", "a"], fake_repo)
        assert si._read_manifest(tmp_path) == {"entries": ["a", "b"]}

        # Symlink inside copied tree digest
        sym_dir = tmp_path / "sym_dir"
        sym_dir.mkdir()
        (sym_dir / "real.txt").write_text("hi", encoding="utf-8")
        os.symlink("real.txt", sym_dir / "alias.txt")
        digest = si._tree_digest(sym_dir)
        assert digest["alias.txt"] == b"symlink:real.txt"
        assert si._tree_digest(sym_dir / "real.txt") == {"": b"hi"}

    def test_place_falls_back_to_copy_on_winerror_1314_and_propagates_other_oserrors(
        self, fake_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def _make_winerror_1314() -> OSError:
            err = PermissionError(
                errno.EACCES, "A required privilege is not held by the client"
            )
            err.winerror = 1314  # type: ignore[attr-defined]
            return err

        def _fail_winerror_1314(*_a: Any, **_kw: Any) -> None:
            raise _make_winerror_1314()

        monkeypatch.setattr(os, "symlink", _fail_winerror_1314)

        # Directory placement falls back cleanly to copy (and skips __pycache__)
        src_skill = fake_repo / "skills" / "scion"
        dst_skill = tmp_path / "fallback_scion"
        si._place(src_skill, dst_skill, "symlink")
        assert not dst_skill.is_symlink()
        assert (dst_skill / "SKILL.md").is_file()
        assert not (dst_skill / "__pycache__").exists()

        # Single-file placement falls back cleanly to copy
        src_rule = fake_repo / "rules" / "oase-surface-governance.md"
        dst_rule = tmp_path / "oase-surface-governance.md"
        si._place(src_rule, dst_rule, "symlink")
        assert not dst_rule.is_symlink()
        assert dst_rule.read_text(encoding="utf-8") == src_rule.read_text(
            encoding="utf-8"
        )

        # EPERM / ENOTSUP also fall back to copy
        def _fail_enotsup(*_a: Any, **_kw: Any) -> None:
            raise OSError(errno.ENOTSUP, "Operation not supported")

        monkeypatch.setattr(os, "symlink", _fail_enotsup)
        dst_rule2 = tmp_path / "oase-surface-governance-2.md"
        si._place(src_rule, dst_rule2, "symlink")
        assert not dst_rule2.is_symlink()
        assert dst_rule2.is_file()

        # Non-privilege OSErrors (e.g. EROFS, plain EACCES) still propagate
        def _fail_erofs(*_a: Any, **_kw: Any) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr(os, "symlink", _fail_erofs)
        with pytest.raises(OSError, match="Read-only file system"):
            si._place(src_rule, tmp_path / "ro_rule.md", "symlink")

        def _fail_eacces(*_a: Any, **_kw: Any) -> None:
            raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(os, "symlink", _fail_eacces)
        with pytest.raises(PermissionError, match="Permission denied"):
            si._place(src_rule, tmp_path / "denied_rule.md", "symlink")

    def test_stage_packages_mcp_configs_policy_parity_and_sync_mcp(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # 18-tool allowlist parity between surface_install and tool_schemas
        assert len(si.SCION_ALLOWED_MCP_TOOLS) == 18
        assert tuple(si.SCION_ALLOWED_MCP_TOOLS) == tuple(SCION_TOOL_NAMES)
        assert tuple(si._FALLBACK_SCION_ALLOWED_MCP_TOOLS) == tuple(SCION_TOOL_NAMES)

        # Fallback path in _derive_scion_allowed_mcp_tools when tool_schemas fails to import
        monkeypatch.setitem(sys.modules, "tools.mcp_server.tool_schemas", None)  # type: ignore[arg-type]
        assert (
            si._derive_scion_allowed_mcp_tools() == si._FALLBACK_SCION_ALLOWED_MCP_TOOLS
        )
        monkeypatch.undo()
        # Re-apply isolated env vars after undo
        monkeypatch.setenv("HOME", str(isolated_env))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated_env / ".config"))

        # _stage_scicore_pkg and _stage_tools_pkg
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        si._stage_scicore_pkg(fake_repo, bin_dir)
        si._stage_tools_pkg(fake_repo, bin_dir)
        assert (bin_dir / "scicore_pkg" / "scicore" / "assets" / "card.html").is_file()
        assert (bin_dir / "tools" / "mcp_server" / "__init__.py").is_file()

        empty_repo = tmp_path / "empty_repo"
        empty_repo.mkdir()
        with pytest.raises(ValueError, match="missing tools package directory"):
            si._stage_tools_pkg(empty_repo, bin_dir)

        # _stage_scicore_pkg falls back to imported scicore if repo_root/scicore missing
        bin_fallback = tmp_path / "bin_fb"
        bin_fallback.mkdir()
        si._stage_scicore_pkg(empty_repo, bin_fallback)
        assert (bin_fallback / "scicore_pkg" / "scicore" / "__init__.py").is_file()

        # _upsert_servers_list preserves other entries and deduplicates scion
        servers_cfg = tmp_path / "mcp_servers.json"
        servers_cfg.write_text(
            json.dumps(
                {
                    "servers": [
                        {"name": "other", "command": "/bin/other"},
                        {"name": "scion", "command": "/old/1"},
                        {"name": "scion", "command": "/old/2"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        si._upsert_servers_list(servers_cfg, "/new/scion_mcp_server")
        parsed_srv = json.loads(servers_cfg.read_text(encoding="utf-8"))
        assert len(parsed_srv["servers"]) == 2
        assert parsed_srv["servers"][0]["name"] == "other"
        assert parsed_srv["servers"][1]["command"] == "/new/scion_mcp_server"

        # Non-list servers replaced cleanly
        bad_srv = tmp_path / "bad_srv.json"
        bad_srv.write_text(json.dumps({"servers": "invalid"}), encoding="utf-8")
        si._upsert_servers_list(bad_srv, "/bin/scion")
        assert (
            json.loads(bad_srv.read_text(encoding="utf-8"))["servers"][0]["name"]
            == "scion"
        )

        # _upsert_mcp_servers_map preserves siblings and handles non-dict
        map_cfg = tmp_path / "mcp_config.json"
        map_cfg.write_text(
            json.dumps({"mcpServers": {"other": {"command": "node"}}}), encoding="utf-8"
        )
        si._upsert_mcp_servers_map(map_cfg, "python3", ["/path/to/scion_mcp_server.py"])
        parsed_map = json.loads(map_cfg.read_text(encoding="utf-8"))
        assert "other" in parsed_map["mcpServers"]
        assert parsed_map["mcpServers"]["scion"]["env"] == {"PYTHONUNBUFFERED": "1"}

        bad_map = tmp_path / "bad_map.json"
        bad_map.write_text(json.dumps({"mcpServers": []}), encoding="utf-8")
        si._upsert_mcp_servers_map(bad_map, "python3", [])
        assert "scion" in json.loads(bad_map.read_text(encoding="utf-8"))["mcpServers"]

        # Empty, whitespace-only, and UTF-8 BOM configs are treated as {}
        for idx, raw in enumerate(
            (b"", b"  \n\t ", b"\xef\xbb\xbf", b"\xef\xbb\xbf \n")
        ):
            empty_map = tmp_path / f"empty_map_{idx}.json"
            empty_map.write_bytes(raw)
            si._upsert_mcp_servers_map(empty_map, "python3", ["/path/to/scion.py"])
            parsed_empty = json.loads(empty_map.read_text(encoding="utf-8"))
            assert parsed_empty["mcpServers"]["scion"]["args"] == ["/path/to/scion.py"]

            empty_srv = tmp_path / f"empty_srv_{idx}.json"
            empty_srv.write_bytes(raw)
            si._upsert_servers_list(empty_srv, "/bin/scion")
            parsed_empty_srv = json.loads(empty_srv.read_text(encoding="utf-8"))
            assert parsed_empty_srv["servers"][0]["name"] == "scion"

        # Malformed or non-object JSON fails closed without overwriting original file
        for idx, corrupt in enumerate(("{bad json", "null", "[]", '"str"')):
            corrupt_map = tmp_path / f"corrupt_map_{idx}.json"
            corrupt_map.write_text(corrupt, encoding="utf-8")
            with pytest.raises(ValueError):
                si._upsert_mcp_servers_map(corrupt_map, "python3", [])
            assert corrupt_map.read_text(encoding="utf-8") == corrupt

            corrupt_srv = tmp_path / f"corrupt_srv_{idx}.json"
            corrupt_srv.write_text(corrupt, encoding="utf-8")
            with pytest.raises(ValueError):
                si._upsert_servers_list(corrupt_srv, "/bin/scion")
            assert corrupt_srv.read_text(encoding="utf-8") == corrupt

        # Non-empty UTF-8 BOM JSON strips BOM and preserves existing entries
        bom_map = tmp_path / "bom_map.json"
        bom_map.write_bytes(
            b'\xef\xbb\xbf{"mcpServers": {"other": {"command": "node"}}}'
        )
        si._upsert_mcp_servers_map(bom_map, "python3", ["/path/to/scion.py"])
        parsed_bom = json.loads(bom_map.read_text(encoding="utf-8"))
        assert parsed_bom["mcpServers"]["other"] == {"command": "node"}
        assert parsed_bom["mcpServers"]["scion"]["args"] == ["/path/to/scion.py"]

        # Broken symlink fails closed without unlinking or clobbering
        broken_cfg = tmp_path / "broken_mcp_config.json"
        if _try_symlink(tmp_path / "missing_target.json", broken_cfg):
            for fn, args in (
                (si._load_json_dict, (broken_cfg,)),
                (si._upsert_mcp_servers_map, (broken_cfg, "python3", [])),
                (si._upsert_servers_list, (broken_cfg, "/bin/scion")),
            ):
                with pytest.raises(ValueError, match="broken symlink"):
                    fn(*args)
                assert broken_cfg.is_symlink()

        # Existing directory fails closed without leaving an orphaned .tmp file
        dir_cfg = tmp_path / "dir_mcp_config.json"
        dir_cfg.mkdir()
        for fn, args in (
            (si._load_json_dict, (dir_cfg,)),
            (si._upsert_mcp_servers_map, (dir_cfg, "python3", [])),
            (si._upsert_servers_list, (dir_cfg, "/bin/scion")),
        ):
            with pytest.raises(ValueError, match="non-file"):
                fn(*args)
            assert dir_cfg.is_dir()
            assert not (tmp_path / "dir_mcp_config.json.tmp").exists()

        # PermissionError on lstat or symlink target stat propagates cleanly
        perm_cfg = tmp_path / "perm_mcp_config.json"
        orig_lstat = os.lstat
        orig_stat = os.stat
        with monkeypatch.context() as perm_ctx:
            perm_ctx.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(p))
                    )
                    if Path(p) == perm_cfg
                    else orig_lstat(p, *a, **kw)
                ),
            )
            with pytest.raises(PermissionError, match="Permission denied"):
                si._load_json_dict(perm_cfg)

        fake_lnk = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with monkeypatch.context() as sym_perm_ctx:
            sym_perm_ctx.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    fake_lnk if Path(p) == perm_cfg else orig_lstat(p, *a, **kw)
                ),
            )
            sym_perm_ctx.setattr(
                os,
                "stat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(p))
                    )
                    if Path(p) == perm_cfg
                    else orig_stat(p, *a, **kw)
                ),
            )
            with pytest.raises(PermissionError, match="Permission denied"):
                si._load_json_dict(perm_cfg)

        # _sync_mcp captures broken symlink, directory, and PermissionError errors cleanly
        broken_ag = tmp_path / "broken_ag_home"
        broken_ag.mkdir()
        if _try_symlink(
            tmp_path / "missing_ag_mcp.json", broken_ag / "mcp_config.json"
        ):
            monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", str(broken_ag))
            r_ag_broken = si.TargetResult(
                "antigravity", si.STATUS_OK, str(broken_ag / "skills")
            )
            si._sync_mcp("antigravity", fake_repo, r_ag_broken)
            assert any("broken symlink" in e for e in r_ag_broken.errors)
            assert (broken_ag / "mcp_config.json").is_symlink()

        perm_ag = tmp_path / "perm_ag_home"
        perm_ag.mkdir()
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", str(perm_ag))
        with monkeypatch.context() as ag_perm_ctx:
            ag_perm_ctx.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: (
                    (_ for _ in ()).throw(
                        PermissionError(errno.EACCES, "Permission denied", str(p))
                    )
                    if Path(p) == (perm_ag / "mcp_config.json")
                    else orig_lstat(p, *a, **kw)
                ),
            )
            r_ag_perm = si.TargetResult(
                "antigravity", si.STATUS_OK, str(perm_ag / "skills")
            )
            si._sync_mcp("antigravity", fake_repo, r_ag_perm)
            assert any("Permission denied" in e for e in r_ag_perm.errors)

        dir_ag = tmp_path / "dir_ag_home"
        dir_ag.mkdir()
        (dir_ag / "mcp_config.json").mkdir()
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", str(dir_ag))
        r_ag_dir = si.TargetResult("antigravity", si.STATUS_OK, str(dir_ag / "skills"))
        si._sync_mcp("antigravity", fake_repo, r_ag_dir)
        assert any("non-file" in e for e in r_ag_dir.errors)
        assert (dir_ag / "mcp_config.json").is_dir()
        assert not (dir_ag / "mcp_config.json.tmp").exists()
        monkeypatch.delenv("OASE_ANTIGRAVITY_HOME", raising=False)

        # upsert_gemini_agent_scion_policy preserves existing rules & stays idempotent
        ga_ws = tmp_path / "ga_policy_ws"
        (ga_ws / ".gemini-agent").mkdir(parents=True)
        pol = ga_ws / ".gemini-agent" / "policies.jsonl"
        pol.write_text(
            json.dumps({"canonical_tool_name": "read_file", "allow": True})
            + "\n"
            + json.dumps(
                {
                    "canonical_tool_name": "call_mcp_tool",
                    "destructive_mcp_tools": {"mail": ["send"]},
                    "allowed_mcp_tools": {"other": ["ping"]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        si.upsert_gemini_agent_scion_policy(ga_ws)
        lines1 = [json.loads(ln) for ln in pol.read_text(encoding="utf-8").splitlines()]
        assert len(lines1) == 2
        assert lines1[0]["canonical_tool_name"] == "read_file"
        assert lines1[1]["destructive_mcp_tools"] == {"mail": ["send"]}
        assert lines1[1]["allowed_mcp_tools"]["other"] == ["ping"]
        assert lines1[1]["allowed_mcp_tools"]["scion"] == list(SCION_TOOL_NAMES)

        mtime_before = pol.stat().st_mtime_ns
        si.upsert_gemini_agent_scion_policy(ga_ws)
        assert pol.stat().st_mtime_ns == mtime_before

        # Fresh workspace without existing policies.jsonl
        fresh_ws = tmp_path / "fresh_ws"
        pol_fresh = si.upsert_gemini_agent_scion_policy(fresh_ws)
        fresh_entries = [
            json.loads(ln) for ln in pol_fresh.read_text(encoding="utf-8").splitlines()
        ]
        assert len(fresh_entries) == 1
        assert fresh_entries[0]["allowed_mcp_tools"]["scion"] == list(SCION_TOOL_NAMES)

        # _sync_mcp across all 3 surfaces + error paths
        r_missing = si.TargetResult("antigravity", si.STATUS_OK)
        si._sync_mcp("antigravity", empty_repo, r_missing)
        assert any("missing Scion MCP server script" in e for e in r_missing.errors)

        ag_home = isolated_env / ".gemini" / "config"
        ag_home.mkdir(parents=True)
        (ag_home / "mcp_config.json").write_bytes(b"")
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", str(ag_home))
        r_ag = si.TargetResult("antigravity", si.STATUS_OK, str(ag_home / "skills"))
        si._sync_mcp("antigravity", fake_repo, r_ag)
        assert r_ag.errors == []
        assert (ag_home / "mcp_config.json").is_file()
        assert (
            "scion"
            in json.loads((ag_home / "mcp_config.json").read_text(encoding="utf-8"))[
                "mcpServers"
            ]
        )

        monkeypatch.setenv("OASE_GEMINI_AGENT_WORKSPACE", str(ga_ws))
        r_ga = si.TargetResult("gemini_agent", si.STATUS_OK, str(ga_ws / "skills"))
        si._sync_mcp("gemini_agent", fake_repo, r_ga)
        assert r_ga.errors == []
        assert stat.S_IMODE(Path(r_ga.mcp_server).stat().st_mode) == 0o700

        wb_skills = tmp_path / "wb_mcp" / "skills"
        wb_skills.mkdir(parents=True)
        wb_mcp_map = tmp_path / "wb_mcp" / "mcp_map.json"
        monkeypatch.setenv("OASE_WORKBENCH_MCP_CONFIG", str(wb_mcp_map))
        r_wb1 = si.TargetResult("workbench", si.STATUS_OK, str(wb_skills))
        si._sync_mcp("workbench", fake_repo, r_wb1)
        assert r_wb1.errors == []
        assert (
            "scion" in json.loads(wb_mcp_map.read_text(encoding="utf-8"))["mcpServers"]
        )

        wb_mcp_list = tmp_path / "wb_mcp" / "mcp_list.json"
        wb_mcp_list.write_text(json.dumps({"servers": []}), encoding="utf-8")
        monkeypatch.setenv("OASE_WORKBENCH_MCP_CONFIG", str(wb_mcp_list))
        r_wb2 = si.TargetResult("workbench", si.STATUS_OK, str(wb_skills))
        si._sync_mcp("workbench", fake_repo, r_wb2)
        assert r_wb2.errors == []
        assert (
            json.loads(wb_mcp_list.read_text(encoding="utf-8"))["servers"][0]["name"]
            == "scion"
        )

        # Workbench OASE_WORKBENCH_MCP_CONFIG handles 0-byte file cleanly
        wb_mcp_empty = tmp_path / "wb_mcp" / "mcp_empty.json"
        wb_mcp_empty.write_bytes(b"")
        monkeypatch.setenv("OASE_WORKBENCH_MCP_CONFIG", str(wb_mcp_empty))
        r_wb3 = si.TargetResult("workbench", si.STATUS_OK, str(wb_skills))
        si._sync_mcp("workbench", fake_repo, r_wb3)
        assert r_wb3.errors == []
        assert (
            "scion"
            in json.loads(wb_mcp_empty.read_text(encoding="utf-8"))["mcpServers"]
        )

        # Whitespace-only OASE_WORKBENCH_MCP_CONFIG is ignored (no file created in CWD)
        wb_cwd = tmp_path / "wb_cwd_check"
        wb_cwd.mkdir()
        with monkeypatch.context() as wb_ws_ctx:
            wb_ws_ctx.chdir(wb_cwd)
            wb_ws_ctx.setenv("OASE_WORKBENCH_MCP_CONFIG", "   ")
            r_wb_ws = si.TargetResult("workbench", si.STATUS_OK, str(wb_skills))
            si._sync_mcp("workbench", fake_repo, r_wb_ws)
            assert r_wb_ws.errors == []
            assert r_wb_ws.mcp_config is None
            assert list(wb_cwd.iterdir()) == []

        # _sync_mcp error capture when staging fails
        bad_repo = tmp_path / "bad_mcp_repo"
        (bad_repo / "tools").mkdir(parents=True)
        (bad_repo / "tools" / "scion_mcp_server.py").write_text(
            "# stub\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            si,
            "_stage_scicore_pkg",
            lambda _r, _b: (_ for _ in ()).throw(ValueError("no scicore")),
        )
        r_err = si.TargetResult("gemini_agent", si.STATUS_OK, str(ga_ws / "skills"))
        si._sync_mcp("gemini_agent", bad_repo, r_err)
        assert any("mcp (gemini_agent): no scicore" in e for e in r_err.errors)


class TestSurfaceInstallAgentRegistryAndDiagnostics:
    def test_registry_skill_id_endpoint_and_build_skill_zip(
        self, fake_repo: Path, tmp_path: Path
    ):
        assert si.registry_skill_id("scion") == "scion"
        assert si.registry_skill_id("fold_run_2") == "fold-run-two"
        for bad in ("ab", "a" * 65, "bad@name"):
            with pytest.raises(ValueError, match="AGENT_REGISTRY_SKILL_ID_INVALID"):
                si.registry_skill_id(bad)

        assert si._check_registry_endpoint(si.DEFAULT_AGENT_REGISTRY_ENDPOINT) is None
        assert (
            si._check_registry_endpoint("http://agentregistry.googleapis.com/v1alpha")
            is not None
        )
        assert (
            si._check_registry_endpoint("https://evil.example.com/v1alpha") is not None
        )
        assert (
            si._check_registry_endpoint("https://googleapis.com.example.com/v1alpha")
            is not None
        )

        # Frontmatter extraction edge cases
        text_block, desc_block = si._extract_and_normalize_frontmatter(
            "---\nname: old\ndescription: >-\n  folded\n---\nbody\n", "scion"
        )
        assert "name: scion" in text_block
        assert desc_block == "OASE skill scion"

        plain_text, plain_desc = si._extract_and_normalize_frontmatter(
            "# no fm\n", "scion"
        )
        assert plain_text == "# no fm\n"
        assert plain_desc == "OASE skill scion"

        # build_skill_zip determinism, normalization, perms, and exclusion
        src = fake_repo / "skills" / "scion"
        (src / ".DS_Store").write_text("junk", encoding="utf-8")
        z1, sha1, desc1 = si.build_skill_zip("my-skill", src)
        z2, sha2, desc2 = si.build_skill_zip("my-skill", src)
        assert z1 == z2
        assert sha1 == sha2
        assert desc1 == "OASE Scion Hub connector skill"
        assert desc2 == desc1

        with zipfile.ZipFile(io.BytesIO(z1), "r") as zf:
            names = zf.namelist()
            assert "SKILL.md" in names
            assert "helper.sh" in names
            assert ".DS_Store" not in names
            assert not any("pyc" in n for n in names)
            assert "name: my-skill" in zf.read("SKILL.md").decode("utf-8")
            helper_mode = (zf.getinfo("helper.sh").external_attr >> 16) & 0o777
            skill_mode = (zf.getinfo("SKILL.md").external_attr >> 16) & 0o777
            assert helper_mode == 0o755
            assert skill_mode == 0o644

        with pytest.raises(ValueError, match="AGENT_REGISTRY_SKILL_ID_INVALID"):
            si.build_skill_zip("x", src)
        empty_dir = tmp_path / "empty_skill"
        empty_dir.mkdir()
        with pytest.raises(ValueError, match=r"missing SKILL\.md"):
            si.build_skill_zip("valid-skill", empty_dir)

    def test_no_redirect_handler_default_http_and_adc_token(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # _NoRedirectHandler refuses redirects
        handler = si._NoRedirectHandler()
        req = urllib.request.Request(
            "https://agentregistry.googleapis.com/v1alpha/test"
        )
        assert (
            handler.redirect_request(
                req, None, 302, "Found", {}, "https://evil.example.com/steal"
            )
            is None
        )

        # _default_registry_http rejects non-googleapis URL before network call
        with pytest.raises(ValueError, match="AGENT_REGISTRY_ENDPOINT_REFUSED"):
            si._default_registry_http("GET", "https://evil.example.com/v1", {}, None)

        # Mock _NO_REDIRECT_OPENER.open for 200 JSON, 200 empty, HTTPError JSON/text, URLError
        class _FakeResp:
            def __init__(self, status: int, body: bytes):
                self.status = status
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        ep = "https://agentregistry.googleapis.com/v1alpha/projects/p/locations/global/skills/scion"
        monkeypatch.setattr(
            si._NO_REDIRECT_OPENER,
            "open",
            lambda _r, timeout=300: _FakeResp(200, b'{"ok":true}'),
        )
        assert si._default_registry_http("GET", ep, {}, None) == (200, {"ok": True})

        monkeypatch.setattr(
            si._NO_REDIRECT_OPENER, "open", lambda _r, timeout=300: _FakeResp(204, b"")
        )
        assert si._default_registry_http("GET", ep, {}, None) == (204, {})

        def _http_err_json(_r: Any, timeout: int = 300) -> Any:
            raise urllib.error.HTTPError(
                ep, 404, "Not Found", {}, io.BytesIO(b'{"error":{"message":"missing"}}')
            )

        monkeypatch.setattr(si._NO_REDIRECT_OPENER, "open", _http_err_json)
        code, data = si._default_registry_http("GET", ep, {}, None)
        assert code == 404
        assert data["error"]["message"] == "missing"

        def _http_err_plain(_r: Any, timeout: int = 300) -> Any:
            raise urllib.error.HTTPError(
                ep, 502, "Bad Gateway", {}, io.BytesIO(b"upstream text")
            )

        monkeypatch.setattr(si._NO_REDIRECT_OPENER, "open", _http_err_plain)
        code2, data2 = si._default_registry_http("GET", ep, {}, None)
        assert code2 == 502
        assert "upstream text" in data2["error"]["message"]

        def _url_err(_r: Any, timeout: int = 300) -> Any:
            raise urllib.error.URLError("dns failure")

        monkeypatch.setattr(si._NO_REDIRECT_OPENER, "open", _url_err)
        with pytest.raises(RuntimeError, match="AGENT_REGISTRY_NETWORK_ERROR"):
            si._default_registry_http("GET", ep, {}, None)

        # _get_adc_bearer_token via env and via mocked gcloud
        monkeypatch.setenv("OASE_AGENT_REGISTRY_TOKEN", "test-tok")
        assert si._get_adc_bearer_token() == "test-tok"
        monkeypatch.delenv("OASE_AGENT_REGISTRY_TOKEN")

        captured_gcloud_cmds: list[list[str]] = []

        def _fake_gcloud_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess:
            captured_gcloud_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="adc-tok\n", stderr="")

        seen_si_paths: list[str | None] = []

        def _fake_which_si(name: str, path: str | None = None) -> str | None:
            seen_si_paths.append(path)
            if name == "gcloud":
                return r"C:\CloudSDK\bin\gcloud.cmd"
            if name in (r"D:\Override\gcloud", "gcloud-alias"):
                return r"D:\Override\gcloud.cmd"
            return None

        monkeypatch.setattr(si.shutil, "which", _fake_which_si)
        monkeypatch.setattr(subprocess, "run", _fake_gcloud_run)
        assert si._get_adc_bearer_token() == "adc-tok"
        assert captured_gcloud_cmds[-1][0] == r"C:\CloudSDK\bin\gcloud.cmd"
        assert str(isolated_env / ".local" / "bin") in (seen_si_paths[-1] or "")

        # Extensionless path and alias GCLOUD_BIN resolve via shutil.which
        monkeypatch.setenv("GCLOUD_BIN", r"D:\Override\gcloud")
        assert si._get_adc_bearer_token() == "adc-tok"
        assert captured_gcloud_cmds[-1][0] == r"D:\Override\gcloud.cmd"

        monkeypatch.setenv("GCLOUD_BIN", "gcloud-alias")
        assert si._get_adc_bearer_token() == "adc-tok"
        assert captured_gcloud_cmds[-1][0] == r"D:\Override\gcloud.cmd"

        # Missing GCLOUD_BIN override stays fail-closed (does not fall back to bare gcloud)
        monkeypatch.setenv("GCLOUD_BIN", r"D:\Missing\gcloud")
        assert si._get_adc_bearer_token() == "adc-tok"
        assert captured_gcloud_cmds[-1][0] == r"D:\Missing\gcloud"

        def _no_gcloud(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("gcloud missing")

        monkeypatch.setattr(subprocess, "run", _no_gcloud)
        with pytest.raises(RuntimeError, match="GCLOUD_BIN"):
            si._get_adc_bearer_token()
        monkeypatch.delenv("GCLOUD_BIN")

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [], 1, stdout="", stderr="not logged in"
            ),
        )
        with pytest.raises(RuntimeError, match="AGENT_REGISTRY_AUTH_FAILED"):
            si._get_adc_bearer_token()

        monkeypatch.setattr(subprocess, "run", _no_gcloud)
        with pytest.raises(RuntimeError, match="AGENT_REGISTRY_AUTH_FAILED"):
            si._get_adc_bearer_token()

    def test_resolve_operation_endpoint_recheck_and_polling(self):
        ep = si.DEFAULT_AGENT_REGISTRY_ENDPOINT
        # Non-LRO passthrough
        assert si._resolve_operation(
            ep, {"name": "skills/scion"}, {}, lambda *_a: (200, {}), "op"
        ) == {"name": "skills/scion"}
        assert si._resolve_operation(
            ep,
            {"name": "skills/scion", "done": True, "response": {"ok": 1}},
            {},
            lambda *_a: (200, {}),
            "op",
        ) == {"ok": 1}

        # LRO pointing to disallowed external URL MUST be refused by endpoint re-check!
        with pytest.raises(si._RegistryError, match="AGENT_REGISTRY_ENDPOINT_REFUSED"):
            si._resolve_operation(
                ep,
                {"name": "https://evil.example.com/v1/operations/123", "done": False},
                {},
                lambda *_a: (200, {"done": True}),
                "op",
                poll_interval_s=0.0,
            )

        # LRO polling until done
        polls = 0

        def _poll_http(
            method: str, url: str, _h: dict[str, str], _b: bytes | None
        ) -> tuple[int, dict]:
            nonlocal polls
            polls += 1
            assert method == "GET"
            assert url == f"{ep}/projects/p/locations/global/operations/op-1"
            if polls < 2:
                return 200, {
                    "name": "projects/p/locations/global/operations/op-1",
                    "done": False,
                }
            return 200, {
                "name": "projects/p/locations/global/operations/op-1",
                "done": True,
                "response": {
                    "name": "projects/p/locations/global/skills/scion/revisions/r1"
                },
            }

        resp = si._resolve_operation(
            ep,
            {"name": "projects/p/locations/global/operations/op-1", "done": False},
            {},
            _poll_http,
            "create",
            max_polls=5,
            poll_interval_s=0.0,
        )
        assert resp["name"].endswith("/revisions/r1")
        assert polls == 2

        # LRO with error
        with pytest.raises(si._RegistryError, match="failed"):
            si._resolve_operation(
                ep,
                {
                    "name": "projects/p/locations/global/operations/op-err",
                    "done": True,
                    "error": {"code": 13},
                },
                {},
                lambda *_a: (200, {}),
                "op",
            )

        # LRO done without dict response
        with pytest.raises(si._RegistryError, match="completed without a response"):
            si._resolve_operation(
                ep,
                {
                    "name": "projects/p/locations/global/operations/op-empty",
                    "done": True,
                },
                {},
                lambda *_a: (200, {}),
                "op",
            )

        # LRO timeout
        with pytest.raises(si._RegistryError, match="AGENT_REGISTRY_LRO_TIMEOUT"):
            si._resolve_operation(
                ep,
                {
                    "name": "projects/p/locations/global/operations/op-slow",
                    "done": False,
                },
                {},
                lambda *_a: (
                    200,
                    {
                        "name": "projects/p/locations/global/operations/op-slow",
                        "done": False,
                    },
                ),
                "op",
                max_polls=1,
                poll_interval_s=0.0,
            )

    def test_publish_one_and_publish_agent_registry_end_to_end_and_dry_run_readonly_home(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        # 1. Validation failures in publish_agent_registry
        r_no_proj = si.publish_agent_registry("", fake_repo, dry_run=True)
        assert r_no_proj.status == si.STATUS_FAILED
        assert any("AGENT_REGISTRY_PROJECT_REQUIRED" in e for e in r_no_proj.errors)

        r_bad_ep = si.publish_agent_registry(
            "demo-proj", fake_repo, endpoint="https://evil.example.com/v1", dry_run=True
        )
        assert r_bad_ep.status == si.STATUS_FAILED
        assert any("AGENT_REGISTRY_ENDPOINT_REFUSED" in e for e in r_bad_ep.errors)

        r_no_skills_dir = si.publish_agent_registry(
            "demo-proj", tmp_path / "missing_stage", dry_run=True
        )
        assert r_no_skills_dir.status == si.STATUS_FAILED

        empty_stage = tmp_path / "empty_stage"
        (empty_stage / "skills").mkdir(parents=True)
        r_no_skills = si.publish_agent_registry("demo-proj", empty_stage, dry_run=True)
        assert r_no_skills.status == si.STATUS_FAILED

        # 2. dry_run=True MUST leave $HOME completely untouched (read-only $HOME guarantee)
        before_home = _snapshot_tree(isolated_env)
        r_dry = si.publish_agent_registry("demo-proj", fake_repo, dry_run=True)
        after_home = _snapshot_tree(isolated_env)
        assert r_dry.status == si.STATUS_DRY_RUN
        assert r_dry.would_publish == ["scion"]
        assert r_dry.published == []
        assert before_home == after_home
        si.print_registry_result(r_dry)
        assert "DRY-RUN" in capsys.readouterr().out

        # 3. Corrupted manifest fails closed
        manifest = tmp_path / "reg_manifest.json"
        manifest.write_text("{corrupt", encoding="utf-8")
        r_bad_manifest = si.publish_agent_registry(
            "demo-proj", fake_repo, manifest_path=manifest, dry_run=True
        )
        assert r_bad_manifest.status == si.STATUS_FAILED
        manifest.unlink()

        # 4. Full live publish via mocked http_fn (404 -> create -> revision CREATING->ACTIVE -> patch)
        calls: list[tuple[str, str]] = []
        rev_polls = 0
        rev_full = "projects/demo-proj/locations/global/skills/scion/revisions/rev-1"

        def _fake_http(
            method: str, url: str, headers: dict[str, str], _body: bytes | None
        ) -> tuple[int, dict]:
            nonlocal rev_polls
            assert headers["Authorization"] == "Bearer test-tok"
            calls.append((method, url))
            if method == "GET" and url.endswith("/skills/scion"):
                return 404, {"error": {"code": 404}}
            if method == "POST" and "/skills?skillId=scion" in url:
                return 200, {
                    "name": "projects/demo-proj/locations/global/operations/op-create",
                    "done": True,
                    "response": {
                        "name": "projects/demo-proj/locations/global/skills/scion"
                    },
                }
            if method == "POST" and url.endswith("/skills/scion/revisions"):
                return 200, {"name": rev_full, "state": "CREATING"}
            if method == "GET" and url.endswith("/revisions/rev-1"):
                rev_polls += 1
                return 200, {"name": rev_full, "state": "ACTIVE"}
            if method == "PATCH" and "/skills/scion?updateMask=" in url:
                return 200, {"name": "projects/demo-proj/locations/global/skills/scion"}
            return 500, {"error": "unexpected"}

        r_pub = si.publish_agent_registry(
            "demo-proj",
            fake_repo,
            manifest_path=manifest,
            http_fn=_fake_http,
            token_fn=lambda: "test-tok",
            poll_interval_s=0.0,
        )
        assert r_pub.status == si.STATUS_OK
        assert r_pub.published == ["scion"]
        assert r_pub.revisions == {"scion": "rev-1"}
        assert r_pub.workbench_skill_revisions_flag == "scion@rev-1"
        assert manifest.is_file()
        assert rev_polls == 1
        si.print_registry_result(r_pub)
        assert "scion@rev-1" in capsys.readouterr().out

        # 5. Second publish with identical content and force=False skips HTTP (unchanged)
        def _must_not_call(*_a: Any) -> tuple[int, dict]:
            raise AssertionError("HTTP should not be called for unchanged skill")

        r_unchanged = si.publish_agent_registry(
            "demo-proj",
            fake_repo,
            manifest_path=manifest,
            http_fn=_must_not_call,
            token_fn=lambda: "test-tok",
            poll_interval_s=0.0,
        )
        assert r_unchanged.status == si.STATUS_OK
        assert r_unchanged.unchanged == ["scion"]
        assert r_unchanged.published == []
        assert r_unchanged.revisions == {"scion": "rev-1"}

        # 6. Token failure -> STATUS_FAILED
        r_tok_err = si.publish_agent_registry(
            "demo-proj",
            fake_repo,
            manifest_path=manifest,
            force=True,
            token_fn=lambda: (_ for _ in ()).throw(RuntimeError("no adc")),
        )
        assert r_tok_err.status == si.STATUS_FAILED
        assert any("no adc" in e for e in r_tok_err.errors)

        # 7. _publish_one error branches
        ep = si.DEFAULT_AGENT_REGISTRY_ENDPOINT
        parent = "projects/demo-proj/locations/global"
        hdrs = {"Authorization": "Bearer test-tok"}

        # GET returns 500
        with pytest.raises(si._RegistryError, match=r"skills\.get scion HTTP 500"):
            si._publish_one(
                ep, parent, "scion", "desc", b"zip", hdrs, lambda *_a: (500, {}), 0.0
            )

        # POST create returns empty dict
        def _empty_create(
            m: str, _u: str, _h: dict, _b: bytes | None
        ) -> tuple[int, dict]:
            return (404, {}) if m == "GET" else (200, {})

        with pytest.raises(
            si._RegistryError, match="returned no operation or resource"
        ):
            si._publish_one(
                ep, parent, "scion", "desc", b"zip", hdrs, _empty_create, 0.0
            )

        # Unconfirmed revision name
        def _bad_rev_name(
            m: str, _u: str, _h: dict, _b: bytes | None
        ) -> tuple[int, dict]:
            return (200, {}) if m == "GET" else (200, {"name": "wrong/path"})

        with pytest.raises(
            si._RegistryError, match="AGENT_REGISTRY_REVISION_UNCONFIRMED"
        ):
            si._publish_one(
                ep, parent, "scion", "desc", b"zip", hdrs, _bad_rev_name, 0.0
            )

        # Failed revision state
        def _failed_rev(
            m: str, _u: str, _h: dict, _b: bytes | None
        ) -> tuple[int, dict]:
            return (
                (200, {})
                if m == "GET"
                else (200, {"name": rev_full, "state": "FAILED"})
            )

        with pytest.raises(si._RegistryError, match="AGENT_REGISTRY_REVISION_FAILED"):
            si._publish_one(ep, parent, "scion", "desc", b"zip", hdrs, _failed_rev, 0.0)

        # Revision never becomes ACTIVE
        monkeypatch.setattr(si, "_REVISION_POLLS", 2)

        def _stuck_rev(m: str, u: str, _h: dict, _b: bytes | None) -> tuple[int, dict]:
            if m == "GET" and u.endswith("/skills/scion"):
                return 200, {}
            return 200, {"name": rev_full, "state": "CREATING"}

        with pytest.raises(
            si._RegistryError, match="AGENT_REGISTRY_REVISION_NOT_ACTIVE"
        ):
            si._publish_one(ep, parent, "scion", "desc", b"zip", hdrs, _stuck_rev, 0.0)

        # publish_agent_registry captures _publish_one failure
        r_pub_fail = si.publish_agent_registry(
            "demo-proj",
            fake_repo,
            manifest_path=manifest,
            force=True,
            http_fn=_stuck_rev,
            token_fn=lambda: "test-tok",
            poll_interval_s=0.0,
        )
        assert r_pub_fail.status == si.STATUS_FAILED
        assert any("AGENT_REGISTRY_REVISION_NOT_ACTIVE" in e for e in r_pub_fail.errors)

        # _trusted_previous rejects dry_run=True manifests
        assert si._trusted_previous({"dry_run": True, "skills": {}}) == {}

    def test_needs_escalation_write_hint_and_print_results(
        self, capsys: pytest.CaptureFixture[str]
    ):
        assert si.needs_escalation(["[Errno 30] Read-only file system"]) is True
        assert si.needs_escalation(["[Errno 13] Permission denied"]) is False

        assert si.ESCALATION_REQUIRED in si.write_hint(["Read-only file system"])
        assert "permission denied" in si.write_hint(["Errno 13"])
        assert si.write_hint(["other failure"]) == "see the errors above"

        results = [
            si.TargetResult(
                surface="antigravity",
                status=si.STATUS_OK,
                skills_dir="/tmp/ag/skills",
                installed_skills=1,
                mcp_server="/tmp/scion_mcp_server.py",
                mcp_config="/tmp/mcp_config.json",
                note="ok note",
            ),
            si.TargetResult(
                surface="workbench",
                status=si.STATUS_FAILED,
                errors=["[Errno 13] Permission denied"],
            ),
        ]
        si.print_results(results)
        out = capsys.readouterr().out
        assert "[OK] antigravity" in out
        assert "scion MCP server:" in out
        assert "[FAILED] workbench" in out
        assert "FIX: permission denied" in out


# ===========================================================================
# 4. scripts/install_oase.py
# ===========================================================================


class TestInstallOaseReleaseAndChecksums:
    def test_parse_sha256sums_and_platform_asset_name(self):
        h1 = "A" * 64
        h2 = "b" * 64
        parsed = install_oase.parse_sha256sums(
            f"# comment\n\n{h1}  *scion-linux-amd64.tar.gz\n"
            f"{h2}  ./scion-darwin-arm64.tar.gz\n"
            "notahash  ignored.tar.gz\n"
        )
        assert parsed == {
            "scion-linux-amd64.tar.gz": h1.lower(),
            "scion-darwin-arm64.tar.gz": h2.lower(),
        }

        assert (
            install_oase._platform_scion_asset_name("Linux", "x86_64")
            == "scion-linux-amd64.tar.gz"
        )
        assert (
            install_oase._platform_scion_asset_name("Linux", "aarch64")
            == "scion-linux-arm64.tar.gz"
        )
        assert (
            install_oase._platform_scion_asset_name("Darwin", "amd64")
            == "scion-darwin-amd64.tar.gz"
        )
        assert (
            install_oase._platform_scion_asset_name("Darwin", "arm64")
            == "scion-darwin-arm64.tar.gz"
        )

        with pytest.raises(ValueError, match="SCION_PLATFORM_UNSUPPORTED"):
            install_oase._platform_scion_asset_name("Windows", "x86_64")
        with pytest.raises(ValueError, match="SCION_PLATFORM_UNSUPPORTED"):
            install_oase._platform_scion_asset_name("Linux", "ppc64le")

    def test_install_scion_cli_from_release_happy_and_error_paths(
        self, isolated_env: Path, tmp_path: Path
    ):
        asset = "scion-linux-amd64.tar.gz"
        bin_payload = b"#!/bin/sh\necho scion-test\n"
        archive = _make_tar_gz({"bin/scion": bin_payload})
        good_sha = hashlib.sha256(archive).hexdigest()

        rel_json = json.dumps(
            {
                "tag_name": "v0.9.0",
                "assets": [
                    {
                        "name": asset,
                        "browser_download_url": f"https://downloads.example.org/{asset}",
                    },
                    {
                        "name": "SHA256SUMS",
                        "browser_download_url": "https://downloads.example.org/SHA256SUMS",
                    },
                ],
            }
        ).encode("utf-8")
        sums_bytes = f"{good_sha}  {asset}\n".encode()

        fetched_urls: list[str] = []

        def _good_http(url: str) -> bytes:
            fetched_urls.append(url)
            if url.endswith("/releases/tags/v0.9.0"):
                return rel_json
            if url.endswith("/SHA256SUMS"):
                return sums_bytes
            if url.endswith(asset):
                return archive
            raise AssertionError(f"unexpected URL {url}")

        dest = tmp_path / "bin" / "scion"
        res = install_oase.install_scion_cli_from_release(
            dest, tag="v0.9.0", asset_name=asset, http_get=_good_http
        )
        assert res["installed"] is True
        assert res["tag"] == "v0.9.0"
        assert res["sha256"] == good_sha
        assert dest.read_bytes() == bin_payload
        assert stat.S_IMODE(dest.stat().st_mode) == 0o700

        # Invalid github_repo
        with pytest.raises(ValueError, match="SCION_INVALID_GITHUB_REPO"):
            install_oase.install_scion_cli_from_release(
                dest, github_repo="../bad/repo", asset_name=asset, http_get=_good_http
            )

        # Metadata fetch failure
        with pytest.raises(RuntimeError, match="SCION_RELEASE_METADATA_FAILED"):
            install_oase.install_scion_cli_from_release(
                dest,
                asset_name=asset,
                http_get=lambda _u: (_ for _ in ()).throw(OSError("offline")),
            )

        # Missing target asset
        with pytest.raises(RuntimeError, match="SCION_RELEASE_ASSET_MISSING"):
            install_oase.install_scion_cli_from_release(
                dest,
                asset_name="scion-darwin-arm64.tar.gz",
                http_get=lambda _u: rel_json,
            )

        # Missing SHA256SUMS asset
        no_sums_rel = json.dumps(
            {
                "tag_name": "v0.9.0",
                "assets": [
                    {
                        "name": asset,
                        "browser_download_url": f"https://downloads.example.org/{asset}",
                    }
                ],
            }
        ).encode("utf-8")
        with pytest.raises(RuntimeError, match="SCION_CHECKSUMS_MISSING"):
            install_oase.install_scion_cli_from_release(
                dest, asset_name=asset, http_get=lambda _u: no_sums_rel
            )

        # Non-HTTPS asset download URL rejected
        http_asset_rel = json.dumps(
            {
                "tag_name": "v0.9.0",
                "assets": [
                    {
                        "name": asset,
                        "browser_download_url": f"http://downloads.example.org/{asset}",
                    },
                    {
                        "name": "SHA256SUMS",
                        "browser_download_url": "https://downloads.example.org/SHA256SUMS",
                    },
                ],
            }
        ).encode("utf-8")
        with pytest.raises(ValueError, match="SCION_UNSAFE_DOWNLOAD_URL"):
            install_oase.install_scion_cli_from_release(
                dest, asset_name=asset, http_get=lambda _u: http_asset_rel
            )

        # Missing checksum entry in SHA256SUMS
        def _missing_entry_http(url: str) -> bytes:
            if url.endswith("/SHA256SUMS"):
                return f"{'0' * 64}  other.tar.gz\n".encode()
            return rel_json

        with pytest.raises(RuntimeError, match="SCION_CHECKSUM_ENTRY_MISSING"):
            install_oase.install_scion_cli_from_release(
                dest, asset_name=asset, http_get=_missing_entry_http
            )

        # SHA-256 mismatch rejected and destination not written
        dest_bad = tmp_path / "bin_bad" / "scion"

        def _mismatch_http(url: str) -> bytes:
            if url.endswith("/SHA256SUMS"):
                return f"{'f' * 64}  {asset}\n".encode()
            if url.endswith(asset):
                return archive
            return rel_json

        with pytest.raises(RuntimeError, match="SCION_CHECKSUM_MISMATCH"):
            install_oase.install_scion_cli_from_release(
                dest_bad, asset_name=asset, http_get=_mismatch_http
            )
        assert not dest_bad.exists()

        # Tarball missing `scion` member
        bad_tar = _make_tar_gz({"README.md": b"no binary"})
        bad_tar_sha = hashlib.sha256(bad_tar).hexdigest()

        def _no_bin_http(url: str) -> bytes:
            if url.endswith("/SHA256SUMS"):
                return f"{bad_tar_sha}  {asset}\n".encode()
            if url.endswith(asset):
                return bad_tar
            return rel_json

        with pytest.raises(RuntimeError, match="SCION_ARCHIVE_INVALID"):
            install_oase.install_scion_cli_from_release(
                dest_bad, asset_name=asset, http_get=_no_bin_http
            )

        # Oversized SHA256SUMS response rejected by max_meta_bytes ceiling
        def _oversized_sums_http(url: str) -> bytes:
            if url.endswith("/SHA256SUMS"):
                return b"x" * (2 * 1024 * 1024 + 5)
            return rel_json

        with pytest.raises(RuntimeError, match="SCION_DOWNLOAD_TOO_LARGE"):
            install_oase.install_scion_cli_from_release(
                dest_bad, asset_name=asset, http_get=_oversized_sums_http
            )

    def test_install_scion_cli_default_opener_auth_and_redirect_guard(
        self, isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Exercise _SafeReleaseRedirectHandler and _default_get without real network I/O."""
        monkeypatch.setenv("GH_TOKEN", "test-tok")
        asset = "scion-linux-amd64.tar.gz"
        archive = _make_tar_gz({"scion": b"#!/bin/sh\necho ok\n"})
        sha = hashlib.sha256(archive).hexdigest()
        rel_json = json.dumps(
            {
                "tag_name": "v1.0.0",
                "assets": [
                    {
                        "name": asset,
                        "browser_download_url": f"https://objects.example.org/{asset}",
                    },
                    {
                        "name": "SHA256SUMS",
                        "browser_download_url": "https://objects.example.org/SHA256SUMS",
                    },
                ],
            }
        ).encode("utf-8")

        captured_handlers: list[Any] = []
        seen_requests: list[urllib.request.Request] = []

        class _FakeResp:
            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self, n: int = -1) -> bytes:
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        class _FakeOpener:
            def open(
                self, req: urllib.request.Request, timeout: float = 60
            ) -> _FakeResp:
                seen_requests.append(req)
                url = req.full_url
                if "api.github.com" in url:
                    return _FakeResp(rel_json)
                if url.endswith("/SHA256SUMS"):
                    return _FakeResp(f"{sha}  {asset}\n".encode())
                return _FakeResp(archive)

        def _fake_build_opener(*handlers: Any) -> _FakeOpener:
            captured_handlers.extend(handlers)
            return _FakeOpener()

        monkeypatch.setattr(urllib.request, "build_opener", _fake_build_opener)

        dest = tmp_path / "default_opener_bin" / "scion"
        res = install_oase.install_scion_cli_from_release(
            dest, tag="latest", asset_name=asset
        )
        assert res["installed"] is True

        # Verify GH_TOKEN sent ONLY to api.github.com, never to objects.example.org
        api_reqs = [r for r in seen_requests if "api.github.com" in r.full_url]
        obj_reqs = [r for r in seen_requests if "objects.example.org" in r.full_url]
        assert len(api_reqs) == 1
        assert api_reqs[0].get_header("Authorization") == "Bearer test-tok"
        assert len(obj_reqs) == 2
        for r in obj_reqs:
            assert r.get_header("Authorization") is None

        # Directly verify _SafeReleaseRedirectHandler behavior
        redir_handler = captured_handlers[0]
        auth_req = urllib.request.Request(
            "https://api.github.com/repos/GoogleCloudPlatform/scion/releases/latest",
            headers={"Authorization": "Bearer test-tok"},
        )
        assert (
            redir_handler.redirect_request(
                auth_req, None, 302, "Found", {}, "https://evil.example.com/leak"
            )
            is None
        )

        pub_req = urllib.request.Request("https://objects.example.org/asset.tar.gz")
        with pytest.raises(ValueError, match="SCION_UNSAFE_DOWNLOAD_URL"):
            redir_handler.redirect_request(
                pub_req,
                None,
                302,
                "Found",
                {},
                "http://downgrade.example.org/asset.tar.gz",
            )

        ok_redir = redir_handler.redirect_request(
            pub_req, None, 302, "Found", {}, "https://cdn.example.org/asset.tar.gz"
        )
        assert ok_redir is not None
        assert ok_redir.full_url == "https://cdn.example.org/asset.tar.gz"
        assert ok_redir.get_header("Authorization") is None

    def test_ensure_scion_cli_binary(
        self, isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: True)
        monkeypatch.setattr(
            scion_mcp_server, "_scion_bin", lambda _h: "/usr/local/bin/scion"
        )
        res_present = install_oase.ensure_scion_cli_binary()
        assert res_present == {
            "installed": False,
            "already_present": True,
            "binary_path": "/usr/local/bin/scion",
        }

        called: list[tuple[Path, str]] = []
        monkeypatch.setattr(
            install_oase,
            "install_scion_cli_from_release",
            lambda dest, tag="latest", github_repo="": (
                called.append((dest, tag))
                or {"installed": True, "binary_path": str(dest)}
            ),
        )
        res_forced = install_oase.ensure_scion_cli_binary(
            tag="v1.0.0", local_bin=tmp_path / "lbin", force=True
        )
        assert res_forced["installed"] is True
        assert called == [(tmp_path / "lbin" / "scion", "v1.0.0")]


class TestInstallOaseSurfacesPluginAndMain:
    def test_install_local_bin_links_and_errors(self, fake_repo: Path, tmp_path: Path):
        lbin = tmp_path / "local_bin"
        written, errs = install_oase.install_local_bin_links(fake_repo, local_bin=lbin)
        assert errs == []
        assert Path(written["oase-bridge"]).is_symlink()
        assert Path(written["scion-mcp-server"]).is_symlink()
        assert (
            Path(written["oase-bridge"]).resolve()
            == (fake_repo / "tools" / "oase_cli.py").resolve()
        )

        # Idempotent overwrite of existing symlinks
        written2, errs2 = install_oase.install_local_bin_links(
            fake_repo, local_bin=lbin
        )
        assert errs2 == []
        assert written2 == written

        # Error when local_bin parent is a regular file
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        _, errs_mkdir = install_oase.install_local_bin_links(
            fake_repo, local_bin=blocker / "bin"
        )
        assert len(errs_mkdir) == 1

    def test_windows_unprivileged_install_cmd_wrappers_and_antigravity_sync(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        def _raise_winerror_1314(*_a: Any, **_kw: Any) -> None:
            err = PermissionError(
                errno.EACCES, "A required privilege is not held by the client"
            )
            err.winerror = 1314  # type: ignore[attr-defined]
            raise err

        # 1. Windows wrapper formatting escapes % and rejects unsafe chars
        shim = install_oase._windows_cmd_wrapper(
            r"C:\Program Files\Python315\python.exe",
            Path(r"C:\Users\a%b\oase_cli.py"),
        )
        assert shim == (
            '@echo off\r\n"C:\\Program Files\\Python315\\python.exe" '
            '"C:\\Users\\a%%b\\oase_cli.py" %*\r\n'
        )
        with pytest.raises(ValueError, match="unsupported character"):
            install_oase._windows_cmd_wrapper('bad"py', Path("script.py"))
        with pytest.raises(ValueError, match="unsupported character"):
            install_oase._windows_cmd_wrapper("python.exe", Path("bad\nscript.py"))

        # 2. POSIX fallback to #!/bin/sh wrapper when os.symlink raises WinError 1314 / EPERM
        monkeypatch.setattr(si, "_is_windows", lambda: False)
        monkeypatch.setattr(os, "symlink", _raise_winerror_1314)
        posix_bin = tmp_path / "posix_fallback_bin"
        posix_written, posix_errs = install_oase.install_local_bin_links(
            fake_repo, local_bin=posix_bin
        )
        assert posix_errs == []
        ob_posix = Path(posix_written["oase-bridge"])
        assert not ob_posix.is_symlink()
        assert ob_posix.read_text(encoding="utf-8").startswith("#!/bin/sh\nexec ")

        # 3. Simulated Windows without Developer Mode / Admin rights
        monkeypatch.setattr(si, "_is_windows", lambda: True)
        monkeypatch.setattr(os, "symlink", _raise_winerror_1314)

        win_bin = tmp_path / "win_local_bin"
        win_written, win_errs = install_oase.install_local_bin_links(
            fake_repo, local_bin=win_bin
        )
        assert win_errs == []
        ob_cmd = Path(win_written["oase-bridge"])
        mcp_cmd = Path(win_written["scion-mcp-server"])
        assert ob_cmd.name == "oase-bridge.cmd"
        assert mcp_cmd.name == "scion-mcp-server.cmd"
        assert not ob_cmd.is_symlink()
        assert not mcp_cmd.is_symlink()
        raw_ob = ob_cmd.read_bytes()
        assert raw_ob.startswith(b"@echo off\r\n")
        assert b"\r\r\n" not in raw_ob
        assert str((fake_repo / "tools" / "oase_cli.py").resolve()).encode() in raw_ob
        assert raw_ob.endswith(b" %*\r\n")

        # Idempotent re-run on Windows
        win_written2, win_errs2 = install_oase.install_local_bin_links(
            fake_repo, local_bin=win_bin
        )
        assert win_errs2 == []
        assert win_written2 == win_written

        # 4. Antigravity sync + full run_oase_install succeed without WinError 1314
        ag_home = isolated_env / ".gemini" / "config"
        ag_home.mkdir(parents=True)
        monkeypatch.setattr(install_oase, "REPO_ROOT", fake_repo)
        monkeypatch.setattr(scion_mcp_server, "run_self_test", lambda: 0)
        monkeypatch.setattr(
            install_oase, "_auto_detect_hub_url_from_scion_cli", lambda: None
        )

        rc1 = install_oase.run_oase_install(
            surfaces=["antigravity"],
            hub_url="https://hub.example.org",
            gcp_project="demo-proj",
            install_relay=False,
            as_json=True,
        )
        assert rc1 == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["status"] == "OK"
        assert out1["errors"] == []
        assert out1["bin_links"]["oase-bridge"].endswith("oase-bridge.cmd")
        assert out1["bin_links"]["scion-mcp-server"].endswith("scion-mcp-server.cmd")
        assert not (ag_home / "skills" / "scion").is_symlink()
        assert (ag_home / "skills" / "scion" / "SKILL.md").is_file()
        assert not (ag_home / "rules" / install_oase.OASE_RULE_FILENAME).is_symlink()
        assert (ag_home / "rules" / install_oase.OASE_RULE_FILENAME).is_file()
        mcp_cfg = json.loads((ag_home / "mcp_config.json").read_text(encoding="utf-8"))
        assert mcp_cfg["mcpServers"]["scion"]["command"] == sys.executable

        # Second run upgrades manifest-owned copies cleanly without UNMANAGED_NAME_CONFLICT
        rc2 = install_oase.run_oase_install(
            surfaces=["antigravity"],
            install_relay=False,
            as_json=True,
        )
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["status"] == "OK"
        assert out2["errors"] == []

    def test_sync_additive_entry_and_sync_oase_surface_across_surfaces(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # 1. Additive sync preserves existing sibling skill & blocks unmanaged conflict
        skills_dir = tmp_path / "skills"
        (skills_dir / "user_existing_skill").mkdir(parents=True)
        (skills_dir / "user_existing_skill" / "SKILL.md").write_text(
            "# user\n", encoding="utf-8"
        )

        # Create unmanaged conflicting scion directory
        (skills_dir / "scion").mkdir(parents=True)
        (skills_dir / "scion" / "SKILL.md").write_text(
            "# user custom scion\n", encoding="utf-8"
        )

        ok, errs = install_oase._sync_additive_entry(
            skills_dir,
            "scion",
            fake_repo / "skills" / "scion",
            mode="copy",
            repo_root=fake_repo,
            embed_runtime=True,
        )
        assert ok is False
        assert any("UNMANAGED_NAME_CONFLICT" in e for e in errs)
        assert "user custom scion" in (skills_dir / "scion" / "SKILL.md").read_text(
            encoding="utf-8"
        )

        # If existing dir has runtime/oase_cli.py, embed_runtime recognizes ownership and upgrades it
        (skills_dir / "scion" / "runtime").mkdir(parents=True)
        (skills_dir / "scion" / "runtime" / "oase_cli.py").write_text(
            "# old\n", encoding="utf-8"
        )
        ok2, errs2 = install_oase._sync_additive_entry(
            skills_dir,
            "scion",
            fake_repo / "skills" / "scion",
            mode="copy",
            repo_root=fake_repo,
            embed_runtime=True,
        )
        assert ok2 is True
        assert errs2 == []
        assert (skills_dir / "user_existing_skill" / "SKILL.md").is_file()
        assert (
            skills_dir / "scion" / "runtime" / "scicore_pkg" / "scicore" / "__init__.py"
        ).is_file()

        # 2. sync_oase_surface: workbench unconfigured
        r_unconf = install_oase.sync_oase_surface("workbench", fake_repo)
        assert r_unconf.status == si.STATUS_UNCONFIGURED

        # 3. sync_oase_surface: missing SKILL.md in repo
        ag_home = isolated_env / ".gemini" / "config"
        ag_home.mkdir(parents=True)
        empty_repo = tmp_path / "empty_repo"
        empty_repo.mkdir()
        r_missing_skill = install_oase.sync_oase_surface("antigravity", empty_repo)
        assert r_missing_skill.status == si.STATUS_FAILED
        assert any("missing skills/scion/SKILL.md" in e for e in r_missing_skill.errors)

        # 4. sync_oase_surface: antigravity, gemini_agent, workbench full success
        ga_ws = isolated_env / "gemini-agent-workspace"
        (ga_ws / ".gemini-agent").mkdir(parents=True)
        wb_root = tmp_path / "wb_surface"
        (wb_root / "skills").mkdir(parents=True)
        (wb_root / "gcs_artifacts").mkdir(parents=True)
        monkeypatch.setenv("OASE_WORKBENCH_SKILLS_DIR", str(wb_root / "skills"))
        monkeypatch.setenv(
            "OASE_WORKBENCH_ARTIFACTS_DIR", str(wb_root / "gcs_artifacts")
        )

        r_ag = install_oase.sync_oase_surface("antigravity", fake_repo)
        assert r_ag.status == si.STATUS_OK
        assert r_ag.installed_skills == 1
        assert (ag_home / "skills" / "scion").is_symlink()
        assert (ag_home / "rules" / install_oase.OASE_RULE_FILENAME).is_symlink()
        assert (ag_home / "mcp_config.json").is_file()

        r_ga = install_oase.sync_oase_surface("gemini_agent", fake_repo)
        assert r_ga.status == si.STATUS_OK
        assert (ga_ws / "skills" / "scion" / "runtime" / "oase_cli.py").is_file()
        assert (ga_ws / "rules" / install_oase.OASE_RULE_FILENAME).is_file()
        assert (ga_ws / ".gemini-agent" / "mcp_servers.json").is_file()
        assert (ga_ws / ".gemini-agent" / "policies.jsonl").is_file()

        r_wb = install_oase.sync_oase_surface("workbench", fake_repo)
        assert r_wb.status == si.STATUS_OK
        assert (wb_root / "bin" / "oase-bridge").is_file()
        assert (wb_root / "bin" / "oase_inbound_relay").is_file()
        assert (wb_root / "bin" / "scion_mcp_server").is_file()
        assert (wb_root / "workflows" / "oase-drug-discovery.md").is_file()
        assert (wb_root / "workflows" / install_oase.WORKBENCH_GUIDE_FILENAME).is_file()
        assert (wb_root / "gcs_artifacts" / "oase_workspace").is_dir()

    def test_export_plugin_publish_registry_and_auto_detect_hub(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # export_scion_plugin_bundle
        plug_dir = tmp_path / "plugin_out"
        plug = install_oase.export_scion_plugin_bundle(fake_repo, plug_dir)
        assert Path(plug["plugin_toml"]).is_file()
        toml_data = tomllib.loads(Path(plug["plugin_toml"]).read_text(encoding="utf-8"))
        assert toml_data["plugin"]["schema_version"] == "1.0.0"
        assert toml_data["plugin"]["skills"] == ["skills/scion"]
        assert (Path(plug["skill_dir"]) / "runtime" / "oase_cli.py").is_file()

        # publish_oase_skill_registry (dry_run=True -> zero writes to fake HOME)
        before_home = _snapshot_tree(isolated_env)
        reg = install_oase.publish_oase_skill_registry(
            "demo-proj", fake_repo, dry_run=True
        )
        assert reg.status == si.STATUS_DRY_RUN
        assert reg.would_publish == ["scion"]
        assert _snapshot_tree(isolated_env) == before_home

        # _auto_detect_hub_url_from_scion_cli
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)
        assert install_oase._auto_detect_hub_url_from_scion_cli() is None

        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: True)
        monkeypatch.setattr(scion_mcp_server, "_scion_bin", lambda _h: "/usr/bin/scion")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [],
                0,
                stdout=json.dumps({"endpoint": "https://hub.example.org"}),
                stderr="",
            ),
        )
        assert (
            install_oase._auto_detect_hub_url_from_scion_cli()
            == "https://hub.example.org"
        )

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [], 0, stdout="not-json", stderr=""
            ),
        )
        assert install_oase._auto_detect_hub_url_from_scion_cli() is None

    def test_run_oase_install_and_main_all_branches(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        monkeypatch.setattr(install_oase, "REPO_ROOT", fake_repo)
        monkeypatch.setattr(scion_mcp_server, "run_self_test", lambda: 0)
        monkeypatch.setattr(
            install_oase, "_auto_detect_hub_url_from_scion_cli", lambda: None
        )

        # 1. No surfaces detected -> NO_SURFACE_FOUND, exit 2
        rc_none = install_oase.run_oase_install(install_relay=False, as_json=True)
        assert rc_none == 2
        payload_none = json.loads(capsys.readouterr().out)
        assert payload_none["status"] == "FAILED"
        assert any("NO_SURFACE_FOUND" in e for e in payload_none["errors"])

        # 2. Happy path via main() with auto-detected hub URL, antigravity + plugin + dry-run registry + json
        ag_home = isolated_env / ".gemini" / "config"
        ag_home.mkdir(parents=True)
        monkeypatch.setattr(
            install_oase,
            "_auto_detect_hub_url_from_scion_cli",
            lambda: "https://hub.example.org",
        )
        monkeypatch.setattr(
            install_oase,
            "ensure_scion_cli_binary",
            lambda tag="latest": {
                "installed": True,
                "binary_path": str(tmp_path / "scion"),
            },
        )
        monkeypatch.setattr(
            oase_inbound_relay,
            "install_service",
            lambda _py, _root: {
                "relay_ready": True,
                "mode": "STANDALONE_RELAY_SERVICE",
            },
        )

        plug_out = tmp_path / "exported_plugin"
        rc_ok = install_oase.main(
            [
                "--surface",
                "antigravity",
                "--gcp-project",
                "demo-proj",
                "--service-account",
                "sa@demo-proj.iam.gserviceaccount.com",
                "--ensure-scion-cli",
                "--install-relay",
                "--workbench-project",
                "demo-proj",
                "--dry-run-registry",
                "--export-scion-plugin",
                str(plug_out),
                "--json",
            ]
        )
        assert rc_ok == 0
        ok_data = json.loads(capsys.readouterr().out)
        assert ok_data["status"] == "OK"
        assert ok_data["surfaces"] == ["antigravity"]
        assert ok_data["config"]["oase"]["hub_url"] == "https://hub.example.org"
        assert ok_data["scion_cli"]["installed"] is True
        assert ok_data["agent_registry"]["status"] == si.STATUS_DRY_RUN
        assert ok_data["inbound_relay"]["relay_ready"] is True
        assert Path(ok_data["scion_plugin"]["plugin_toml"]).is_file()

        # 3. Non-JSON output with optional relay unavailable (install_relay=None -> INFO, still OK)
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            oase_inbound_relay,
            "install_service",
            lambda _py, _root: {
                "relay_ready": False,
                "errors": ["SYSTEMD_USER_UNAVAILABLE"],
            },
        )
        rc_text = install_oase.run_oase_install(
            surfaces=["antigravity"], install_relay=None, as_json=False
        )
        assert rc_text == 0
        txt_out = capsys.readouterr().out
        assert "OASE SURFACE BRIDGE READY" in txt_out
        assert "Host user-systemd unavailable" in txt_out

        # 4. Required relay failure (install_relay=True -> exit 2)
        rc_relay_req = install_oase.run_oase_install(
            surfaces=["antigravity"], install_relay=True, as_json=False
        )
        assert rc_relay_req == 2
        assert "OASE INSTALL INCOMPLETE" in capsys.readouterr().out

        # 5. Explicit unconfigured surface + invalid hub URL + scion CLI error + selftest failure
        monkeypatch.setattr(
            install_oase,
            "ensure_scion_cli_binary",
            lambda tag="latest": (_ for _ in ()).throw(RuntimeError("download failed")),
        )
        monkeypatch.setattr(scion_mcp_server, "run_self_test", lambda: 1)
        rc_multi_err = install_oase.run_oase_install(
            surfaces=["workbench"],
            hub_url="http://not-https.example.org",
            ensure_scion_cli=True,
            install_relay=False,
            as_json=True,
        )
        assert rc_multi_err == 2
        err_data = json.loads(capsys.readouterr().out)
        assert any("oase config:" in e for e in err_data["errors"])
        assert any("ensure_scion_cli:" in e for e in err_data["errors"])
        assert any("surface workbench: UNCONFIGURED" in e for e in err_data["errors"])
        assert any("self-test exited 1" in e for e in err_data["errors"])

        # 6. Registry publish failure + plugin export error in non-json mode
        monkeypatch.setattr(scion_mcp_server, "run_self_test", lambda: 0)
        monkeypatch.setattr(
            install_oase,
            "export_scion_plugin_bundle",
            lambda _r, _d: (_ for _ in ()).throw(OSError("cannot export plugin")),
        )
        rc_reg_plug_err = install_oase.run_oase_install(
            surfaces=["antigravity"],
            workbench_project="",
            publish_registry=True,
            export_scion_plugin_dir=tmp_path / "plug_fail",
            install_relay=False,
            as_json=False,
        )
        assert rc_reg_plug_err == 2
        reg_plug_out = capsys.readouterr().out
        assert "AGENT_REGISTRY_PROJECT_REQUIRED" in reg_plug_out
        assert "cannot export plugin" in reg_plug_out

        # 7. Escalation exit code (EXIT_ESCALATION = 3) when Read-only file system error occurs
        monkeypatch.setattr(
            install_oase,
            "sync_oase_surface",
            lambda _surf, _root: si.TargetResult(
                "antigravity",
                si.STATUS_FAILED,
                errors=["[Errno 30] Read-only file system"],
            ),
        )
        rc_esc = install_oase.run_oase_install(
            surfaces=["antigravity"], install_relay=False, as_json=False
        )
        assert rc_esc == si.EXIT_ESCALATION
        assert si.ESCALATION_REQUIRED in capsys.readouterr().out

    def test_issue_276_both_dirs_and_zero_byte_mcp_config_end_to_end(
        self,
        isolated_env: Path,
        fake_repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        cfg_dir = isolated_env / ".gemini" / "config"
        legacy_dir = isolated_env / ".gemini" / "antigravity"
        cfg_dir.mkdir(parents=True)
        legacy_dir.mkdir(parents=True)
        # Antigravity can create an empty 0-byte mcp_config.json
        (cfg_dir / "mcp_config.json").write_bytes(b"")

        monkeypatch.setattr(install_oase, "REPO_ROOT", fake_repo)
        monkeypatch.setattr(scion_mcp_server, "run_self_test", lambda: 0)
        monkeypatch.setattr(
            install_oase, "_auto_detect_hub_url_from_scion_cli", lambda: None
        )
        monkeypatch.setattr(oase_cli.shutil, "which", lambda _cmd, **_kw: None)
        monkeypatch.setattr(scion_mcp_server, "_has_scion_cli", lambda _h: False)

        # Auto-detect surfaces (surfaces=None) when both directories exist
        rc = install_oase.run_oase_install(
            surfaces=None,
            hub_url="https://hub.example.org",
            gcp_project="demo-proj",
            install_relay=False,
            as_json=True,
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "OK"
        assert payload["errors"] == []
        assert payload["surfaces"] == ["antigravity"]

        assert (cfg_dir / "skills" / "scion" / "SKILL.md").is_file()
        assert (cfg_dir / "rules" / install_oase.OASE_RULE_FILENAME).is_file()
        mcp_cfg = json.loads((cfg_dir / "mcp_config.json").read_text(encoding="utf-8"))
        assert "scion" in mcp_cfg["mcpServers"]

        # Legacy ~/.gemini/antigravity must remain completely untouched
        assert list(legacy_dir.iterdir()) == []

        # Doctor immediately reports Antigravity healthy at ~/.gemini/config
        rep = oase_cli.run_oase_doctor(live=False)
        ag_rep = next(c for c in rep["checks"] if c["check"] == "surfaces")["surfaces"][
            "antigravity"
        ]
        assert ag_rep["detected"] is True
        assert ag_rep["config_dir"] == str(cfg_dir)
        assert ag_rep["scion_skill"] is True
        assert ag_rep["mcp_configured"] is True
        assert ag_rep["governance_rule"] is True
        assert "mcp_config_error" not in ag_rep

        # Unresolvable ~user in OASE_ANTIGRAVITY_HOME fails closed without creating ./~user
        cwd_dir = tmp_path / "cwd_check"
        cwd_dir.mkdir()
        monkeypatch.chdir(cwd_dir)
        monkeypatch.setenv("OASE_ANTIGRAVITY_HOME", "~oase_nonexistent_user_xyz/ag")
        rc_bad = install_oase.run_oase_install(
            surfaces=None,
            install_relay=False,
            as_json=True,
        )
        assert rc_bad == 2
        bad_payload = json.loads(capsys.readouterr().out)
        assert bad_payload["status"] == "FAILED"
        assert any("OASE_ANTIGRAVITY_HOME" in e for e in bad_payload["errors"])
        assert not (cwd_dir / "~oase_nonexistent_user_xyz").exists()
