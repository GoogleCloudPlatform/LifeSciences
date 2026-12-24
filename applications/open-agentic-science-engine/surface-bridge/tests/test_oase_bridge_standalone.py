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
"""Standalone verification suite for OASE surface bridge across Antigravity, Gemini Agent, and Science Workbench."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_zero_hardcoded_hub_urls_homes_or_private_hosts():
    home_rx = re.compile(r"(?:/home|/Users)/[a-z][a-z0-9_-]*/")
    private_host_rx = re.compile(
        r"https?://[a-z0-9.-]+\.(?:corp|internal|intranet|local)\b",
        re.IGNORECASE,
    )
    hardcoded_hub_rx = re.compile(
        r"""(?:SCION_HUB_URL|hub_url)\s*=\s*["']https?://(?!"""
        r"""(?:[a-z0-9-]+\.)?example\.(?:org|com)\b|127\.0\.0\.1\b|localhost\b|<)""",
        re.IGNORECASE,
    )
    scanned = 0
    for fp in sorted(REPO_ROOT.rglob("*")):
        if (
            not fp.is_file()
            or fp.name == "uv.lock"
            or any(
                part in (".venv", "__pycache__", ".pytest_cache", ".ruff_cache")
                for part in fp.parts
            )
        ):
            continue
        scanned += 1
        text = fp.read_text(encoding="utf-8", errors="replace")
        rel = fp.relative_to(REPO_ROOT).as_posix()
        for idx, line in enumerate(text.splitlines(), 1):
            assert not private_host_rx.search(line), (
                f"disallowed private host URL in {rel}:{idx}: {line.strip()}"
            )
            assert not hardcoded_hub_rx.search(line), (
                f"hardcoded Hub URL in {rel}:{idx}: {line.strip()}"
            )
            if home_rx.search(line) and "/home/sandbox/" not in line:
                raise AssertionError(f"hardcoded user home in {rel}:{idx}: {line}")
    assert scanned >= 35


def test_scion_mcp_server_protocol_and_copied_binary(tmp_path):
    env = dict(os.environ)
    home = tmp_path / "home"
    (home / ".gemini" / "config").mkdir(parents=True)
    ga_ws = home / "gemini-agent-workspace"
    (ga_ws / ".gemini-agent").mkdir(parents=True)
    (ga_ws / ".gemini-agent" / "policies.jsonl").write_text(
        json.dumps(
            {
                "canonical_tool_name": "call_mcp_tool",
                "destructive_mcp_tools": {"gmail": ["send"]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    wb_skills = home / "workbench" / "skills"
    wb_skills.mkdir(parents=True)

    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "OASE_ANTIGRAVITY_HOME": str(home / ".gemini" / "config"),
            "OASE_GEMINI_AGENT_WORKSPACE": str(ga_ws),
            "OASE_WORKBENCH_SKILLS_DIR": str(wb_skills),
        }
    )

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "install_oase.py"),
            "--hub-url",
            "https://hub.example.org",
            "--gcp-project",
            "example-gcp-proj",
            "--no-relay",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(proc.stdout)
    assert summary["status"] == "OK"
    assert set(summary["surfaces"]) == {"antigravity", "gemini_agent", "workbench"}

    cfg_path = home / ".config" / "oase" / "config.toml"
    assert cfg_path.is_file()
    cfg_text = cfg_path.read_text(encoding="utf-8")
    assert "https://hub.example.org" in cfg_text
    assert "example-gcp-proj" in cfg_text

    pol_lines = [
        json.loads(x)
        for x in (ga_ws / ".gemini-agent" / "policies.jsonl").read_text().splitlines()
        if x.strip()
    ]
    mcp_pol = next(
        p for p in pol_lines if p.get("canonical_tool_name") == "call_mcp_tool"
    )
    assert mcp_pol["destructive_mcp_tools"]["gmail"] == ["send"]
    assert "bootstrap_campaign" in mcp_pol["allowed_mcp_tools"]["scion"]
    assert "open_oase_mission_control" in mcp_pol["allowed_mcp_tools"]["scion"]
    assert "oase_mission_snapshot" in mcp_pol["allowed_mcp_tools"]["scion"]
    assert "oase_mission_action" in mcp_pol["allowed_mcp_tools"]["scion"]
    assert len(mcp_pol["allowed_mcp_tools"]["scion"]) == 18

    copied_mcp = ga_ws / ".gemini-agent" / "bin" / "scion_mcp_server"
    assert copied_mcp.is_file()
    isolated_env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    st_proc = subprocess.run(
        [sys.executable, "-S", str(copied_mcp), "--self-test"],
        env=isolated_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "scion_mcp_server self-test: OK" in st_proc.stdout

    # Verify staged imports resolve strictly under tmp_path (not REPO_ROOT via editable .pth)
    imp_proc = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(copied_mcp.parent)!r}); "
                f"sys.path.insert(0, {str(copied_mcp.parent / 'scicore_pkg')!r}); "
                "import scicore.platform_config as pc, tools.mcp_server.transport as tr; "
                "print(pc.__file__); print(tr.__file__)"
            ),
        ],
        env=isolated_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    for mod_line in imp_proc.stdout.strip().splitlines():
        assert Path(mod_line).resolve().is_relative_to(tmp_path.resolve()), (
            f"Staged import escaped tmp_path: {mod_line}"
        )

    # Workbench staged bin/{oase-bridge, oase_inbound_relay, scion_mcp_server} must all work standalone under -S
    wb_bin_dir = wb_skills.parent / "bin"
    wb_cli = wb_bin_dir / "oase-bridge"
    wb_relay = wb_bin_dir / "oase_inbound_relay"
    wb_mcp = wb_bin_dir / "scion_mcp_server"
    assert wb_cli.is_file() and wb_relay.is_file() and wb_mcp.is_file()
    wb_cli_proc = subprocess.run(
        [sys.executable, "-S", str(wb_cli), "doctor", "--json"],
        env={**isolated_env, "SCION_BEARER_TOKEN": "test-tok"},
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(wb_cli_proc.stdout)["healthy"] is True
    wb_relay_proc = subprocess.run(
        [sys.executable, "-S", str(wb_relay), "--help"],
        env=isolated_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "oase" in wb_relay_proc.stdout.lower()
    wb_mcp_proc = subprocess.run(
        [sys.executable, "-S", str(wb_mcp), "--self-test"],
        env=isolated_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "scion_mcp_server self-test: OK" in wb_mcp_proc.stdout

    wb_skill_cli = wb_skills / "scion" / "runtime" / "oase_cli.py"
    wb_skill_mcp = wb_skills / "scion" / "runtime" / "scion_mcp_server.py"
    assert wb_skill_cli.is_file() and wb_skill_mcp.is_file()
    doc_proc = subprocess.run(
        [sys.executable, "-S", str(wb_skill_cli), "doctor", "--json"],
        env={**isolated_env, "SCION_BEARER_TOKEN": "test-tok"},
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    doc = json.loads(doc_proc.stdout)
    assert doc["healthy"] is True
    rt_mcp_proc = subprocess.run(
        [sys.executable, "-S", str(wb_skill_mcp), "--self-test"],
        env=isolated_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "scion_mcp_server self-test: OK" in rt_mcp_proc.stdout


def test_hub_rest_fallback_without_scion_binary(monkeypatch, tmp_path):
    from tools import scion_mcp_server as sms

    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.setenv("SCION_FORCE_HUB_REST", "1")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "sessions"))
    sms.reset_session_bindings()

    proj_uuid = "11111111-2222-4333-8444-555555555555"
    calls = []

    def fake_sso_http(url, method="GET", headers=None, data=None, timeout=None):
        _ = (headers, data, timeout)
        calls.append((method, url))
        if url.endswith("/api/v1/projects"):
            return json.dumps(
                {
                    "projects": [
                        {"id": proj_uuid, "slug": "alpha-proj", "name": "Alpha Project"}
                    ]
                }
            )
        if url.endswith("/api/v1/auth/me"):
            return json.dumps({"user": {"email": "researcher@example.org"}})
        if url.endswith(f"/api/v1/projects/{proj_uuid}/agents"):
            return json.dumps(
                {"agents": [{"name": "science-program-lead", "status": "running"}]}
            )
        if "/logs?" in url:
            return json.dumps({"logs": "line-1\nline-2"})
        raise AssertionError(f"unexpected GET {url}")

    def fake_sso_status(url, method="GET", headers=None, data=None, timeout=None):
        _ = (headers, timeout)
        calls.append((method, url, data))
        if url.endswith("/message") and method == "POST":
            return 200, json.dumps({"status": "sent", "message_id": "m-1"})
        raise AssertionError(f"unexpected status call {method} {url}")

    monkeypatch.setattr(sms, "_sso_http", fake_sso_http)
    monkeypatch.setattr(sms, "_sso_http_status", fake_sso_status)

    st = json.loads(sms._tool_hub_status({}))
    assert st["transport"] == "hub_rest"
    assert st["projectCount"] == 1

    agents = json.loads(
        sms._tool_list_agents({"project_id": "alpha-proj", "session_id": "s-rest"})
    )
    assert agents["agents"][0]["name"] == "science-program-lead"

    logs = sms._tool_agent_logs(
        {"agent_name": "science-program-lead", "tail": 10, "session_id": "s-rest"}
    )
    assert "line-2" in logs

    sent = json.loads(
        sms._tool_send_message(
            {
                "recipient": "science-program-lead",
                "message": "Check status",
                "session_id": "s-rest",
            }
        )
    )
    assert sent["status"] == "DISPATCHED"
    sms.reset_session_bindings()


def test_oase_interaction_examples_walkthrough_and_byo_template(tmp_path):
    from scicore.oase_client import validate_campaign_seed

    readme_path = REPO_ROOT / "examples" / "oase_interaction" / "README.md"
    walkthrough_py = (
        REPO_ROOT / "examples" / "oase_interaction" / "oase_surface_walkthrough.py"
    )
    byo_tmpl_path = (
        REPO_ROOT / "examples" / "oase_interaction" / "byo_campaign_seed_template.json"
    )
    assert readme_path.is_file()
    assert walkthrough_py.is_file()
    assert byo_tmpl_path.is_file()

    iso_home = tmp_path / "walkthrough_home"
    iso_home.mkdir()
    iso_env = {
        **os.environ,
        "HOME": str(iso_home),
        "XDG_CONFIG_HOME": str(iso_home / ".config"),
        "SCION_SESSION_STATE_DIR": str(tmp_path / "walkthrough_sessions"),
    }

    dry_proc = subprocess.run(
        [sys.executable, str(walkthrough_py), "--mode", "dry-run"],
        env=iso_env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    dry_out = json.loads(dry_proc.stdout)
    assert dry_out["capability_state"] == "LOCAL_DETERMINISTIC"
    assert dry_out["status"] == "ALL_8_STEPS_VERIFIED"
    assert len(dry_out["steps"]) == 8

    preview_html = tmp_path / "bootstrap_preview.html"
    prev_proc = subprocess.run(
        [
            sys.executable,
            str(walkthrough_py),
            "--mode",
            "preview-bootstrap",
            "--program-slug",
            "demo-modulator-prog",
            "--directive",
            "Evaluate selective allosteric modulator hypotheses",
            "--out-html",
            str(preview_html),
        ],
        env={**iso_env, "SCION_HUB_URL": "https://hub.example.org"},
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    prev_out = json.loads(prev_proc.stdout)
    assert prev_out["capability_state"] == "LOCAL_DETERMINISTIC"
    assert preview_html.is_file()

    raw_tmpl = json.loads(byo_tmpl_path.read_text(encoding="utf-8"))
    raw_tmpl.pop("_comment", None)
    raw_tmpl["program_context"]["indication"] = "Synthetic_Test_Condition"
    raw_tmpl["program_context"]["scientific_objective"] = "Validate pathway hypothesis"
    raw_tmpl["program_context"]["modality"] = "small_molecule"
    h0 = raw_tmpl["ranked_hypotheses"][0]
    h0["statement"] = "Selective inhibition modulates downstream signaling."
    h0["mechanism_of_action"]["target_gene"] = "SYNTH1"
    h0["mechanism_of_action"]["pathway_summary"] = "Downstream signaling axis"
    h0["falsifiable_predictions"] = [
        "Dose-dependent target engagement in primary human cells",
        "Selectivity >100-fold over off-target paralogs",
    ]
    h0["citations"]["cited_pmids"] = ["10000001", "10000002", "10000003"]
    raw_tmpl["concept_mapping"][0]["target_gene"] = "SYNTH1"
    validated = validate_campaign_seed(raw_tmpl, expected_seed_mode="bring_your_own")
    assert validated["provenance"]["checksum"].startswith("sha256:")
    assert len(validated["provenance"]["checksum"]) == 71


def _sample_validated_seed():
    from scicore.oase_client import validate_campaign_seed

    return validate_campaign_seed(
        {
            "schema": "oase.campaign-seed.v1",
            "version": 1,
            "seed_mode": "bring_your_own",
            "stage_entry_point": "stage0_verification",
            "program_context": {
                "indication": "Synthetic_Test_Condition",
                "scientific_objective": "Validate pathway hypothesis",
                "modality": "small_molecule",
            },
            "ranked_hypotheses": [
                {
                    "id": "H-001",
                    "rank": 1,
                    "statement": "Selective inhibition modulates downstream signaling.",
                    "mechanism_of_action": {
                        "target_gene": "SYNTH1",
                        "modulation_direction": "inhibition",
                        "pathway_summary": "Downstream signaling axis",
                    },
                    "falsifiable_predictions": [
                        "Dose-dependent target engagement in primary human cells",
                        "Selectivity >100-fold over paralogs",
                    ],
                    "citations": {
                        "cited_pmids": ["10000001", "10000002", "10000003"],
                    },
                    "verification_status": "UNVERIFIED",
                    "verification_justification": "",
                }
            ],
            "concept_mapping": [
                {
                    "concept_id": "IC-001",
                    "target_gene": "SYNTH1",
                    "source_hypotheses": ["H-001"],
                }
            ],
            "provenance": {"source_system": "user_authored"},
        },
        expected_seed_mode="bring_your_own",
    )


def test_distinct_project_and_program_slug_flows(monkeypatch, tmp_path):
    from examples.oase_interaction.oase_surface_walkthrough import (
        _build_deterministic_hub_harness,
    )
    from tools import scion_mcp_server as sms

    hub_url = "https://hub.example.org"
    proj_uuid = "11111111-2222-4333-8444-555555555555"
    other_uuid = "99999999-8888-4777-8666-555555555555"
    sa_email = "oase-agent-sa@example-proj.iam.gserviceaccount.com"
    fake_http, fake_status, state = _build_deterministic_hub_harness(
        hub_url=hub_url,
        project_uuid=proj_uuid,
        other_project_uuid=other_uuid,
        sa_email=sa_email,
        gcp_project="example-proj",
    )

    def admin_http(url, method="GET", headers=None, data=None, timeout=None):
        if url.endswith("/api/v1/auth/me") and method == "GET":
            return json.dumps(
                {"user": {"email": "scientist@example.org", "role": "admin"}}
            )
        return fake_http(
            url, method=method, headers=headers, data=data, timeout=timeout
        )

    def admin_status(url, method="GET", headers=None, data=None, timeout=None):
        if url.endswith("/api/v1/auth/me") and method == "GET":
            return 200, json.dumps(
                {"user": {"email": "scientist@example.org", "role": "admin"}}
            )
        return fake_status(
            url, method=method, headers=headers, data=data, timeout=timeout
        )

    monkeypatch.setenv("SCION_HUB_URL", hub_url)
    monkeypatch.setenv("SCION_BEARER_TOKEN", "synthetic-test-token")
    monkeypatch.setenv("SCION_FORCE_HUB_REST", "1")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("OASE_SERVICE_ACCOUNT_EMAIL", sa_email)
    monkeypatch.setenv("OASE_GCP_PROJECT_ID", "example-proj")
    monkeypatch.setattr(sms, "_sso_http", admin_http)
    monkeypatch.setattr(sms, "_sso_http_status", admin_status)
    monkeypatch.setattr(sms, "_dav_get", lambda url, headers=None: (404, {}, ""))
    sms.reset_session_bindings()

    # 1. Two-step create_project(slug='proj-a') -> bootstrap_campaign(program_slug='prog-b')
    c_res = json.loads(
        sms._tool_create_project(
            {"slug": "proj-a", "name": "Project A", "session_id": "s-two-step"}
        )
    )
    assert c_res["slug"] == "proj-a"
    b_res = json.loads(
        sms._tool_bootstrap_campaign(
            {
                "program_slug": "prog-b",
                "program_directive": "Evaluate SYNTH1 in Synthetic_Test_Condition",
                "session_id": "s-two-step",
            }
        )
    )
    assert b_res["project_id"] == proj_uuid
    assert b_res["program_slug"] == "prog-b"

    # 2. One-step bootstrap_campaign(create_project=True, project_name='proj-one', program_slug='prog-two')
    state["projects"] = []
    state["agents"] = []
    one_res = json.loads(
        sms._tool_bootstrap_campaign(
            {
                "create_project": True,
                "project_name": "proj-one",
                "program_slug": "prog-two",
                "program_directive": "Evaluate SYNTH1 in Synthetic_Test_Condition",
                "session_id": "s-one-step",
            }
        )
    )
    assert one_res["program_slug"] == "prog-two"
    assert state["projects"][-1]["slug"] == "proj-one"

    # 3. Mission action kickoff_campaign with distinct project_name != program_slug
    state["projects"] = []
    state["agents"] = []
    kick_res = sms._tool_oase_mission_action(
        {
            "action": "kickoff_campaign",
            "project_name": "proj-kick",
            "program_slug": "prog-kick",
            "directive": "Evaluate SYNTH1 in Synthetic_Test_Condition",
            "session_id": "s-kick",
        }
    )
    assert not kick_res.get("isError")
    assert kick_res["structuredContent"]["program_slug"] == "prog-kick"
    sms.reset_session_bindings()


def test_webdav_and_scratchpad_seed_staging_and_traversal_rejection(
    monkeypatch, tmp_path
):
    from scicore import oase_client
    from tools import scion_mcp_server as sms

    seed = _sample_validated_seed()
    dav_store: dict[str, str] = {}

    def fake_req(method, url, extra, body):
        _ = extra
        if method == "MKCOL":
            return 201, ""
        if method == "PUT":
            dav_store[url] = body or ""
            return 201, ""
        if method == "GET":
            if url in dav_store:
                return 200, dav_store[url]
            return 404, "Not Found"
        return 405, ""

    for bad_slug in ("../escape", "a/b", "a\\b", "%2e%2e", "slug\x00x", "-leading"):
        with pytest.raises(ValueError):
            oase_client.stage_seed_over_webdav(
                fake_req,
                hub_url="https://hub.example.org",
                project_id="proj-1",
                program_slug=bad_slug,
                validated_seed=seed,
            )

    for bad_rel in (
        "../evil.json",
        "sub/../../evil.json",
        "a\\b.json",
        "%2e%2e/a.json",
    ):
        with pytest.raises(ValueError):
            oase_client.stage_seed_bundle_over_webdav(
                fake_req,
                hub_url="https://hub.example.org",
                project_id="proj-1",
                program_slug="safe-prog",
                validated_seed=seed,
                companion_files={bad_rel: "bad"},
            )

    # Valid bundle staging via WebDAV succeeds
    staged = oase_client.stage_seed_bundle_over_webdav(
        fake_req,
        hub_url="https://hub.example.org",
        project_id="proj-1",
        program_slug="safe-prog",
        validated_seed=seed,
        companion_files={"notes/summary.md": "# Summary\n"},
    )
    assert (
        staged["checksums_container_path"]
        == "/workspace/.seed/safe-prog/CHECKSUMS.json"
    )
    assert any(u.endswith("/.seed/safe-prog/notes/summary.md") for u in dav_store)

    # _normalize_companion_files helper works and rejects traversal
    seed_json = json.dumps(seed) + "\n"
    norm = oase_client._normalize_companion_files({"notes/a.md": "hello"}, seed_json)
    assert "notes/a.md" in norm and "CHECKSUMS.json" in norm
    with pytest.raises(ValueError):
        oase_client._normalize_companion_files({"../escape.md": "no"}, seed_json)

    # Scratchpad staging path uses _normalize_companion_files safely
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    monkeypatch.setattr(
        os.path,
        "isdir",
        lambda p: True if p == "/scion-volumes/scratchpad" else Path(p).is_dir(),
    )
    monkeypatch.setattr(
        os,
        "access",
        lambda p, m: (
            True if p == "/scion-volumes/scratchpad" else os.stat(p) is not None
        ),
    )
    real_path_cls = sms.Path

    class _PatchedPath(type(Path())):
        def __new__(cls, *args, **kwargs):
            if args and str(args[0]) == "/scion-volumes/scratchpad":
                return real_path_cls(scratch_dir, *args[1:])
            return real_path_cls(*args, **kwargs)

    monkeypatch.setattr(sms, "Path", _PatchedPath)
    sp_res = sms._stage_campaign_seed_webdav(
        "proj-1",
        "safe-prog",
        seed,
        expected_seed_mode="bring_your_own",
        companion_files={"sub/info.json": {"ok": True}},
    )
    assert sp_res["transport"] == "scratchpad"
    assert (scratch_dir / "safe-prog" / "seed" / "CHECKSUMS.json").is_file()


def test_oase_client_http_token_refresh_uses_direct_https(monkeypatch, tmp_path):
    from scicore import hub_transport, oase_client

    creds_path = tmp_path / "credentials.json"
    creds_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    "https://hub.example.org": {
                        "accessToken": "aaa-old",
                        "refreshToken": "bbb-ref",
                        "expiresAt": "2020-01-01T00:00:00Z",
                        "user": {"email": "scientist@example.org"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    seen = []

    def fake_direct_https(method, url, headers=None, data=None, **kwargs):
        seen.append((method, url, data))
        return hub_transport.HttpAnswer(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps({"accessToken": "ccc-new", "expiresIn": 3600}),
            attempts=1,
            retried=[],
        )

    monkeypatch.setattr(hub_transport, "direct_https", fake_direct_https)
    cache = oase_client.HubToken(
        hub_url="https://hub.example.org",
        path=creds_path,
    )
    refreshed = cache._try_http_refresh("bbb-ref", {"email": "scientist@example.org"})
    assert refreshed == "ccc-new"
    assert len(seen) == 1 and seen[0][0] == "POST"
    stored = json.loads(creds_path.read_text(encoding="utf-8"))
    assert stored["hubs"]["https://hub.example.org"]["accessToken"] == "ccc-new"


def test_hub_transport_no_retry_on_non_idempotent_post():
    from scicore import hub_transport, transient

    pol = transient.RetryPolicy(
        base_s=0.0,
        backoff_cap_s=0.0,
        attempts_per_model=3,
    )
    post_calls = 0

    def fail_503_post(req, timeout=None):
        nonlocal post_calls
        _ = timeout
        post_calls += 1
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy")
        )

    ans = hub_transport.direct_https(
        "POST",
        "https://hub.example.org/api/v1/projects",
        data="{}",
        policy=pol,
        sleep=lambda _s: None,
        urlopen=fail_503_post,
    )
    assert ans.status == 503
    assert post_calls == 1

    # Idempotent GET still retries across 503s
    get_calls = 0

    class _FakeResp:
        def __init__(self):
            self.status = 200
            self.headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            _ = n
            return b'{"ok": true}'

    def flaky_get(req, timeout=None):
        nonlocal get_calls
        _ = timeout
        get_calls += 1
        if get_calls < 3:
            raise urllib.error.HTTPError(
                req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy")
            )
        return _FakeResp()

    ans_get = hub_transport.direct_https(
        "GET",
        "https://hub.example.org/api/v1/projects",
        policy=pol,
        sleep=lambda _s: None,
        urlopen=flaky_get,
    )
    assert ans_get.status == 200
    assert get_calls == 3


def test_oase_cli_upsert_config_toml_escaping_and_nested_tables(tmp_path):
    from tools import oase_cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[oase]\nhub_url = "https://old.example.org"\n\n'
        "[other]\nflag = true\n\n"
        '[other.nested]\nkey = "keep-me"\n',
        encoding="utf-8",
    )
    oase_cli.upsert_oase_config(
        hub_url="https://new.example.org",
        gcp_project='proj-"quote"\nline2',
        force=True,
        config_file=cfg,
    )
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert parsed["oase"]["hub_url"] == "https://new.example.org"
    assert parsed["oase"]["default_gcp_project"] == 'proj-"quote"\nline2'
    assert parsed["other"]["flag"] is True
    assert parsed["other"]["nested"]["key"] == "keep-me"


def test_a2ui_xss_escaping_and_pruned_unused_carryover():
    from scicore import a2ui
    from scicore.a2ui import (
        A2UICardFactory,
        A2UICardSpec,
        A2UIRenderer,
    )

    # Unused 3Dmol/legacy carryover is pruned to shrink XSS & maintenance surface
    assert not hasattr(a2ui, "MolViewerSpec")
    assert not hasattr(A2UIRenderer, "render_terminal")
    assert not hasattr(A2UIRenderer, "render_suite_html")
    assert not hasattr(A2UICardFactory, "create_alphafold3_viewer_card")

    evil = '</script><script>alert("xss")</script><!--'
    evil_attr = '"><img src=x onerror=alert(1)>'
    boot_card = A2UICardFactory.create_dde_campaign_bootstrap_card(
        program_slug=evil,
        program_directive=f"Test {evil}",
        project_name=evil,
        target=evil,
        indication=evil,
        modality=evil,
        default_harness_config=evil_attr,
        default_model=evil_attr,
        hub_url="https://hub.example.org",
    )
    boot_html = A2UIRenderer.render_html(boot_card)
    assert '<script>alert("xss")</script>' not in boot_html
    assert "<img src=x onerror=alert(1)>" not in boot_html
    assert "\\u003c/script\\u003e" in boot_html

    # Direct A2UICardSpec metadata (bypassing factory validators) must also be escaped
    raw_boot_card = A2UICardSpec(
        card_id="test_boot_meta_xss",
        card_type="dde_campaign_bootstrap",
        title="Bootstrap Metadata XSS Test",
        metadata={
            "program_slug": evil,
            "default_harness_config": evil_attr,
            "default_model": evil_attr,
            "sponsor_gate_policy": evil_attr,
            "seed_mode": evil_attr,
            "stage_entry_point": evil_attr,
        },
    )
    raw_boot_html = A2UIRenderer.render_html(raw_boot_card)
    assert "<img src=x onerror=alert(1)>" not in raw_boot_html
    assert "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" in raw_boot_html


def test_portable_archive_repo_root_and_safe_dir_overwrite(tmp_path):
    from scicore import portable_archive as pa
    from scicore import provenance

    assert Path(provenance.REPO_ROOT).resolve() == REPO_ROOT.resolve()

    cdir = tmp_path / "campaign"
    cdir.mkdir()
    (cdir / "summary.md").write_text("# Clean Summary\n", encoding="utf-8")

    # Default skills resolution finds surface-bridge/skills/scion
    tar_out = tmp_path / "bundle.tar.gz"
    res = pa.export_portable_archive(
        out_path=tar_out,
        campaign_dir=cdir,
        skills=["scion"],
        archive_format="tar.gz",
    )
    assert res["status"] == pa.STATUS_EXPORTED
    assert pa.verify_portable_archive(tar_out)["valid"] is True

    # Non-archive non-empty directory is NEVER wiped by archive_format='dir'
    precious = tmp_path / "precious_dir"
    precious.mkdir()
    (precious / "important.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(pa.PortableArchiveError, match="non-archive directory"):
        pa.export_portable_archive(
            out_path=precious,
            campaign_dir=cdir,
            archive_format="dir",
        )
    assert (precious / "important.txt").read_text(encoding="utf-8") == "do not delete"

    # Exporting to a fresh dir and re-exporting over that managed archive succeeds
    dir_out = tmp_path / "archive_dir"
    pa.export_portable_archive(
        out_path=dir_out, campaign_dir=cdir, archive_format="dir"
    )
    assert (dir_out / pa.MANIFEST_FILENAME).is_file()
    pa.export_portable_archive(
        out_path=dir_out, campaign_dir=cdir, archive_format="dir"
    )
    assert (dir_out / pa.MANIFEST_FILENAME).is_file()


def test_install_scion_cli_validates_repo_tag_https_and_size(tmp_path):
    from scripts import install_oase

    dest = tmp_path / "bin" / "scion"
    with pytest.raises(ValueError, match="SCION_INVALID_GITHUB_REPO"):
        install_oase.install_scion_cli_from_release(
            dest_bin=dest, github_repo="bad/repo/extra"
        )

    # Rejects non-https asset URL (e.g. file://)
    seen_urls: list[str] = []

    def bad_scheme_get(url: str) -> bytes:
        seen_urls.append(url)
        return json.dumps(
            {
                "tag_name": "v1.0.0",
                "assets": [
                    {
                        "name": "scion_linux_amd64.tar.gz",
                        "browser_download_url": "file:///etc/passwd",
                    },
                    {
                        "name": "SHA256SUMS",
                        "browser_download_url": "https://example.org/SHA256SUMS",
                    },
                ],
            }
        ).encode("utf-8")

    with pytest.raises(ValueError, match="SCION_UNSAFE_DOWNLOAD_URL"):
        install_oase.install_scion_cli_from_release(
            dest_bin=dest,
            tag="v1.0.0/../../other",
            asset_name="scion_linux_amd64.tar.gz",
            http_get=bad_scheme_get,
        )
    assert any("tags/v1.0.0%2F..%2F..%2Fother" in u for u in seen_urls)

    # Valid HTTPS tarball with SHA256SUMS installs with 0700 mode
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        payload = b"#!/bin/sh\necho ok\n"
        ti = tarfile.TarInfo(name="scion")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    tar_bytes = tar_buf.getvalue()
    sha = hashlib.sha256(tar_bytes).hexdigest()

    def good_get(url: str) -> bytes:
        if url.endswith("/latest"):
            return json.dumps(
                {
                    "tag_name": "v1.2.3",
                    "assets": [
                        {
                            "name": "scion_linux_amd64.tar.gz",
                            "browser_download_url": "https://example.org/scion.tar.gz",
                        },
                        {
                            "name": "SHA256SUMS",
                            "browser_download_url": "https://example.org/SHA256SUMS",
                        },
                    ],
                }
            ).encode("utf-8")
        if url.endswith("/SHA256SUMS"):
            return f"{sha}  scion_linux_amd64.tar.gz\n".encode()
        return tar_bytes

    res = install_oase.install_scion_cli_from_release(
        dest_bin=dest,
        asset_name="scion_linux_amd64.tar.gz",
        http_get=good_get,
    )
    assert res["installed"] is True
    assert (dest.stat().st_mode & 0o777) == 0o700


def test_mcp_security_xml_cli_gateway_dav_stage_and_ndjson_concurrency(
    monkeypatch, tmp_path
):
    from tools import scion_mcp_server as sms

    # 1. XML DTD/ENTITY rejection (Billion Laughs / XXE)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        sms._safe_parse_xml(
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><D:multistatus xmlns:D="DAV:"/>'
        )
    valid_root = sms._safe_parse_xml(
        '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:"/>'
    )
    assert valid_root.tag.endswith("multistatus")

    # 2. CLI argument injection and git_url validation
    with pytest.raises(ValueError):
        sms._validate_cli_identifier("--hub-endpoint=evil", what="recipient")
    with pytest.raises(ValueError):
        sms._validate_git_url("file:///etc/passwd")
    with pytest.raises(ValueError):
        sms._validate_git_url("--upload-pack=evil")
    assert sms._validate_git_url("https://github.com/org/repo.git").startswith(
        "https://"
    )

    # 3. Gateway URL validation & session_id URL-encoding
    seen_paths: list[str] = []
    res_enc = sms._deliver_inbound_to_surface(
        "session_../admin?x=1",
        {"surface": "gemini_agent"},
        "hello",
        gateway_poster=lambda path, _body: seen_paths.append(path),
    )
    assert res_enc["delivered"] is True
    assert seen_paths == ["/api/sessions/..%2Fadmin%3Fx%3D1/messages"]

    monkeypatch.delenv("OASE_GATEWAY_URL", raising=False)
    monkeypatch.delenv("GEMINI_AGENT_GATEWAY_URL", raising=False)
    res_unset = sms._deliver_inbound_to_surface(
        "session_abc", {"surface": "gemini_agent"}, "hello"
    )
    assert res_unset["delivered"] is False

    monkeypatch.setenv("OASE_GATEWAY_URL", "http://evil.example.com:8080")
    res_bad_gw = sms._deliver_inbound_to_surface(
        "session_abc", {"surface": "gemini_agent"}, "hello"
    )
    assert res_bad_gw["delivered"] is False and "loopback" in res_bad_gw["error"]

    # 4. dav_read safe staging (private 0700 cache only; rejects arbitrary paths)
    staged_root = tmp_path / "dav_staged"
    monkeypatch.setenv("OASE_DAV_STAGED_DIR", str(staged_root))
    auto_path = Path(
        sms._stage_dav_file_locally(
            "hello", "auto", project_id="proj-1", rel_path="prog/file.md"
        )
    )
    assert auto_path.is_relative_to(staged_root.resolve())
    assert (staged_root.stat().st_mode & 0o777) == 0o700
    with pytest.raises(ValueError, match="DAV_STAGE_PATH_OUTSIDE_CACHE"):
        sms._stage_dav_file_locally(
            "evil",
            str(tmp_path / "outside.txt"),
            project_id="proj-1",
            rel_path="prog/file.md",
        )

    # 5. Local path containment rejects paths outside allowed roots, ~/.scion credentials, and symlinks
    monkeypatch.delenv("OASE_ALLOWED_LOCAL_ROOT", raising=False)
    fake_home = tmp_path / "user_home"
    (fake_home / ".scion" / "mcp-projects" / "proj-1").mkdir(parents=True)
    (fake_home / ".scion" / "credentials.json").write_text("{}", encoding="utf-8")
    (fake_home / ".cache" / "oase" / "real_dir").mkdir(parents=True)
    (fake_home / ".cache" / "oase" / "real_dir" / "ok.txt").write_text(
        "ok", encoding="utf-8"
    )
    (fake_home / ".cache" / "oase" / "link_dir").symlink_to(
        fake_home / ".cache" / "oase" / "real_dir"
    )
    (fake_home / ".cache" / "oase" / "leaf_link.txt").symlink_to(
        fake_home / ".cache" / "oase" / "real_dir" / "ok.txt"
    )
    monkeypatch.setenv("HOME", str(fake_home))

    with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
        sms._resolve_allowed_local_path("/etc/passwd", what="plan_path")
    with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
        sms._resolve_allowed_local_path("~/.scion/credentials.json", what="input_path")
    with pytest.raises(ValueError, match="LOCAL_PATH_SYMLINK_FORBIDDEN"):
        sms._resolve_allowed_local_path(
            "~/.cache/oase/leaf_link.txt", what="input_path"
        )
    with pytest.raises(ValueError, match="LOCAL_PATH_SYMLINK_FORBIDDEN"):
        sms._resolve_allowed_local_path(
            "~/.cache/oase/link_dir/ok.txt", what="input_path"
        )
    allowed_mcp = sms._resolve_allowed_local_path(
        "~/.scion/mcp-projects/proj-1/plan.md", what="plan_path"
    )
    assert (
        allowed_mcp
        == (fake_home / ".scion" / "mcp-projects" / "proj-1" / "plan.md").resolve()
    )

    # 6. Recursive MKCOL + optimistic concurrency retry on HTTP 412 in _dav_append_ndjson
    from scicore import oase_collab

    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    mkcols: list[str] = []
    put_headers: list[dict[str, str]] = []
    n1 = oase_collab.build_scientist_note_record(
        author="alice@example.org",
        body="note 1",
        project_id="proj-1",
        program_slug="prog-a",
    )
    n2 = oase_collab.build_scientist_note_record(
        author="bob@example.org",
        body="note 2",
        project_id="proj-1",
        program_slug="prog-a",
    )
    n3 = oase_collab.build_scientist_note_record(
        author="carol@example.org",
        body="note 3",
        project_id="proj-1",
        program_slug="prog-a",
    )
    state = {"etag": '"v1"', "body": json.dumps(n1) + "\n", "conflicts_left": 1}

    monkeypatch.setattr(
        sms, "_dav_mkcol", lambda url, timeout=None: mkcols.append(url) or 201
    )
    monkeypatch.setattr(
        sms,
        "_dav_get",
        lambda url, extra_headers=None, timeout=None: (
            200,
            {"etag": state["etag"]},
            state["body"],
        ),
    )

    def fake_put(url, content_bytes, content_type="", timeout=None, extra_headers=None):
        _ = (url, content_type, timeout)
        put_headers.append(dict(extra_headers or {}))
        if state["conflicts_left"] > 0:
            state["conflicts_left"] -= 1
            state["etag"] = '"v2"'
            state["body"] = json.dumps(n1) + "\n" + json.dumps(n2) + "\n"
            return 412, "Precondition Failed"
        state["body"] = content_bytes.decode("utf-8")
        return 204, ""

    monkeypatch.setattr(sms, "_dav_put", fake_put)
    rel_written = sms._dav_append_ndjson(
        "proj-1", "prog-a", "program-state/scientist-notes.ndjson", n3
    )
    assert rel_written == "prog-a/program-state/scientist-notes.ndjson"
    assert len(mkcols) == 2
    assert put_headers == [{"If-Match": '"v1"'}, {"If-Match": '"v2"'}]
    assert len(state["body"].strip().splitlines()) == 3

    # 7. submit_wetlab_result validates program_slug BEFORE upload and uses recursive MKCOL
    wetlab_mkcols: list[str] = []
    wetlab_puts: list[str] = []
    monkeypatch.setenv("SCION_FORCE_HUB_REST", "1")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "wetlab_sessions"))
    sms.reset_session_bindings()
    proj_uuid = "11111111-2222-4333-8444-555555555555"

    def fake_wetlab_http(url, method="GET", headers=None, data=None, timeout=None):
        _ = (method, headers, data, timeout)
        if url.endswith("/api/v1/projects"):
            return json.dumps(
                {"projects": [{"id": proj_uuid, "slug": "wl-proj", "name": "WL"}]}
            )
        if url.endswith("/api/v1/auth/me"):
            return json.dumps({"user": {"email": "scientist@example.org"}})
        raise AssertionError(f"unexpected HTTP {url}")

    monkeypatch.setattr(sms, "_sso_http", fake_wetlab_http)
    monkeypatch.setattr(
        sms, "_dav_mkcol", lambda url, timeout=None: wetlab_mkcols.append(url) or 201
    )
    monkeypatch.setattr(
        sms,
        "_dav_get",
        lambda url, extra_headers=None, timeout=None: (404, {}, ""),
    )
    monkeypatch.setattr(
        sms,
        "_dav_put",
        lambda url, content_bytes, content_type="", timeout=None, extra_headers=None: (
            wetlab_puts.append(url) or (201, "")
        ),
    )

    with pytest.raises(ValueError, match="Invalid program_slug"):
        sms._tool_oase_mission_action(
            {
                "action": "submit_wetlab_result",
                "project_id": proj_uuid,
                "program_slug": "bad/multi-segment",
                "filename": "assay.csv",
                "payload_text": "id,ic50\n1,12.5\n",
                "resume_agents": False,
                "session_id": "s-wetlab",
            }
        )
    assert wetlab_mkcols == [] and wetlab_puts == []

    wl_res = sms._tool_oase_mission_action(
        {
            "action": "submit_wetlab_result",
            "project_id": proj_uuid,
            "program_slug": "fresh-prog",
            "filename": "assay.csv",
            "payload_text": "id,ic50\n1,12.5\n",
            "resume_agents": False,
            "session_id": "s-wetlab",
        }
    )
    assert wl_res["structuredContent"]["status"] == "WETLAB_RESULT_SUBMITTED"
    assert any(u.endswith("/dav/fresh-prog") for u in wetlab_mkcols)
    assert any(u.endswith("/dav/fresh-prog/wetlab-uploads") for u in wetlab_mkcols)
    assert any(u.endswith("/dav/fresh-prog/program-state") for u in wetlab_mkcols)
    assert any(
        u.endswith("/dav/fresh-prog/program-state/wetlab-submissions.ndjson")
        for u in wetlab_puts
    )
    sms.reset_session_bindings()


def test_streamable_http_auth_and_batch(monkeypatch, tmp_path):
    from tools import scion_mcp_server as sms

    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    token_file = tmp_path / "mcp_http.token"
    httpd, token, resolved = sms.create_mcp_http_server(
        host="127.0.0.1", port=0, token_file=str(token_file)
    )
    port = httpd.server_address[1]
    assert (Path(resolved).stat().st_mode & 0o777) == 0o600
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Missing auth -> 401
        req_unauth = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_unauth, timeout=5)
        assert exc_info.value.code == 401

        # Authenticated JSON-RPC batch -> 200 with both responses
        batch_payload = json.dumps(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]
        ).encode("utf-8")
        req_auth = urllib.request.Request(
            f"{base}/mcp",
            data=batch_payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_auth, timeout=5) as resp:
            assert resp.status == 200
            out = json.loads(resp.read().decode("utf-8"))
        assert isinstance(out, list) and len(out) == 2
        by_id = {item["id"]: item for item in out}
        assert by_id[1]["result"]["serverInfo"]["name"] == "scion"
        assert len(by_id[2]["result"]["tools"]) == 18
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_hub_transport_no_redirect_https_only_and_registry_guards():
    from scicore import hub_transport
    from scripts import surface_install

    # 1. hub_transport._default_https_urlopen rejects non-HTTPS & missing-host URLs
    for bad_url in (
        "file:///etc/passwd",
        "http://hub.example.org/api/v1/projects",
        "https:///no-host",
    ):
        with pytest.raises(ValueError, match="non-HTTPS"):
            hub_transport._default_https_urlopen(urllib.request.Request(bad_url))

    # 2. _NoRedirectHandler never forwards Authorization across redirects
    handler = hub_transport._NoRedirectHandler()
    req = urllib.request.Request(
        "https://hub.example.org/api/v1/projects",
        headers={"Authorization": "Bearer secret"},
    )
    assert (
        handler.redirect_request(
            req, None, 302, "Found", {}, "https://other.example.org/steal"
        )
        is None
    )

    # 3. surface_install._default_registry_http and _resolve_operation reject non-googleapis URLs
    with pytest.raises(ValueError, match="AGENT_REGISTRY_ENDPOINT_REFUSED"):
        surface_install._default_registry_http(
            "GET", "http://evil.example.org/v1/operations/1", {}, None
        )
    called: list[str] = []
    with pytest.raises(
        surface_install._RegistryError, match="AGENT_REGISTRY_ENDPOINT_REFUSED"
    ):
        surface_install._resolve_operation(
            "https://agentregistry.googleapis.com/v1alpha",
            {"name": "https://evil.example.org/v1/operations/123", "done": False},
            {"Authorization": "Bearer tok"},
            lambda m, u, h, b: called.append(u) or (200, {"done": True}),
            "test-op",
        )
    assert called == []


def test_oase_reads_canonical_table_n_bounds_config_finite_and_archive_cli(tmp_path):
    from scicore import oase_reads, platform_config
    from scicore import portable_archive as pa

    # 1. Canonical OASE decision-log table (| ID | Date | Summary |) preserves entry State line
    canonical_log = (
        "# Decision Log\n\n"
        "| ID | Date | Summary |\n"
        "| --- | --- | --- |\n"
        "| DEC-001 | 2026-11-01 | Nominated SYNTH1 for Stage 1 |\n\n"
        "## DEC-001: Target Nomination (2026-11-01)\n"
        "**State: APPROVED**\n\n"
        "Selected SYNTH1 based on genetic evidence.\n"
    )
    parsed = oase_reads.parse_decision_log(canonical_log)
    assert len(parsed["entries"]) == 1
    assert parsed["entries"][0]["status"] == "APPROVED"
    assert parsed["entries"][0]["status_source"] == "entry State: line"

    # Explicit Status column in INDEX table is respected
    status_log = (
        "| ID | Subject | Status |\n"
        "| --- | --- | --- |\n"
        "| DEC-002 | Gate Review | SUPERSEDED |\n\n"
        "## DEC-002: Gate Review (2026-11-02)\n"
        "**State: APPROVED**\n"
    )
    parsed2 = oase_reads.parse_decision_log(status_log)
    assert parsed2["entries"][0]["status"] == "SUPERSEDED"
    assert parsed2["entries"][0]["status_source"] == "INDEX table"

    # 2. decision_log_view rejects n <= 0 and bool
    for bad_n in (0, -1, False, True):
        with pytest.raises(ValueError, match="n must be >= 1"):
            oase_reads.decision_log_view(canonical_log, path="decision-log.md", n=bad_n)

    # 3. platform_config rejects NaN / Inf in cost_gate_thresholds
    for bad_float in ("nan", "inf", "-inf"):
        with pytest.raises(platform_config.PlatformConfigInvalid, match="finite"):
            platform_config.cost_gate_thresholds(
                {
                    "OASE_ENDPOINT_MAX_COST_USD": bad_float,
                    "OASE_CONFIG": str(tmp_path / "missing.toml"),
                }
            )

    # 4. python3 -m scicore.portable_archive --verify CLI works (exit 0 valid, exit 2 invalid/missing)
    cdir = tmp_path / "c_cli"
    cdir.mkdir()
    (cdir / "notes.md").write_text("# Clean\n", encoding="utf-8")
    tar_path = tmp_path / "cli_bundle.tar.gz"
    pa.export_portable_archive(
        out_path=tar_path, campaign_dir=cdir, archive_format="tar.gz"
    )
    ok_proc = subprocess.run(
        [sys.executable, "-m", "scicore.portable_archive", "--verify", str(tar_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == pa.EXIT_OK
    assert json.loads(ok_proc.stdout)["valid"] is True

    bad_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "scicore.portable_archive",
            "--verify",
            str(tmp_path / "nonexistent.tar.gz"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == pa.EXIT_FAILED
    assert json.loads(bad_proc.stdout)["valid"] is False


def test_readonly_home_doctor_malformed_toml_draft_confinement_and_edge_cases(
    monkeypatch, tmp_path
):
    from tools import oase_cli
    from tools import scion_mcp_server as sms

    # 1. Read-only $HOME / dry_run=True never creates session state directory
    ro_parent = tmp_path / "ro_parent"
    ro_parent.mkdir()
    missing_sessions = ro_parent / "sessions"
    ro_parent.chmod(0o500)
    try:
        monkeypatch.setenv("HOME", str(ro_parent))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(ro_parent / ".config"))
        monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(missing_sessions))
        monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
        sms.reset_session_bindings()
        assert sms.get_session_binding("s-readonly") is None
        dry_res = json.loads(
            sms._tool_bootstrap_campaign(
                {
                    "program_slug": "ro-prog",
                    "program_directive": "Evaluate SYNTH1",
                    "dry_run": True,
                    "session_id": "s-readonly",
                }
            )
        )
        assert dry_res["status"] == "DRY_RUN_READY"
        assert not missing_sessions.exists()
    finally:
        ro_parent.chmod(0o700)

    # 2. oase-bridge doctor handles malformed config.toml without crashing
    bad_cfg = tmp_path / "bad_config.toml"
    bad_cfg.write_text("[oase\nhub_url = not valid toml\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OASE_CONFIG", str(bad_cfg))
    monkeypatch.delenv("SCION_HUB_URL", raising=False)
    report = oase_cli.run_oase_doctor()
    assert report["healthy"] is False
    assert any(c["check"] == "oase_hub_url" and not c["ok"] for c in report["checks"])

    # 3. _collect_local_staged_drafts enforces _resolve_allowed_local_path
    monkeypatch.delenv("OASE_ALLOWED_LOCAL_ROOT", raising=False)
    with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
        sms._collect_local_staged_drafts({"staging_dir": "/etc"})
    with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
        sms._collect_local_staged_drafts({"campaign_dir": "/etc"})

    # 4. _tool_dav_list handles whitespace <getcontentlength> and None status
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "dav_sessions"))
    sms.reset_session_bindings()
    proj_uuid = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setattr(
        sms,
        "_sso_http_status",
        lambda url, method="GET", headers=None, data=None, timeout=None: (
            207,
            '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">'
            "<D:response><D:href>/dav/file.txt</D:href><D:propstat><D:prop>"
            "<D:getcontentlength>   </D:getcontentlength>"
            "</D:prop></D:propstat></D:response></D:multistatus>",
        ),
    )
    listed = json.loads(
        sms._tool_dav_list({"project_id": proj_uuid, "path": "", "session_id": "s-dav"})
    )
    assert listed["entries"][0]["size"] == 0

    monkeypatch.setattr(
        sms,
        "_sso_http_status",
        lambda url, method="GET", headers=None, data=None, timeout=None: (None, "err"),
    )
    with pytest.raises(RuntimeError, match="HTTP None"):
        sms._tool_dav_list({"project_id": proj_uuid, "path": "", "session_id": "s-dav"})

    # 5. _ensure_hub_token_locked handles naive ISO expiresAt without TypeError
    cred_home = tmp_path / "naive_cred_home"
    cred_file = cred_home / ".scion" / "credentials.json"
    cred_file.parent.mkdir(parents=True)
    cred_file.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    "https://hub.example.org": {
                        "accessToken": "tok-naive-valid",
                        "expiresAt": "2099-01-01T00:00:00",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(cred_home))
    monkeypatch.delenv("SCION_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("SCION_CREDENTIALS_PATH", str(cred_file))
    assert sms._ensure_hub_token_locked("https://hub.example.org") == "tok-naive-valid"
    sms.reset_session_bindings()


def test_inbound_relay_fractional_timestamp_comparison(monkeypatch, tmp_path):
    from tools import scion_mcp_server as sms

    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "relay_sessions"))
    sms.reset_session_bindings()
    proj_uuid = "11111111-2222-4333-8444-555555555555"
    sms.bind_session_project(
        "session_ts",
        proj_uuid,
        project_name="TS Project",
        program_slug="ts-prog",
        surface="gemini_agent",
    )
    # Set whole-second cursor; new alert has fractional seconds ('.' < 'Z' in ASCII)
    sms._SESSION_BINDINGS["session_ts"]["last_inbound_cursor_at"] = (
        "2026-11-30T10:00:00Z"
    )

    messages_payload = {
        "items": [
            {
                "id": "m-old",
                "projectId": proj_uuid,
                "sender": "agent:controller",
                "recipient": "user:scientist",
                "createdAt": "2026-11-30T09:59:59.999Z",
                "msg": "Old alert",
            },
            {
                "id": "m-frac-new",
                "projectId": proj_uuid,
                "sender": "agent:controller",
                "recipient": "user:scientist",
                "createdAt": "2026-11-30T10:00:00.500Z",
                "msg": "New fractional alert",
            },
        ]
    }

    def fake_http(url, method="GET", headers=None, data=None, timeout=None):
        _ = (method, headers, data, timeout)
        if "/api/v1/messages" in url:
            return json.dumps(messages_payload)
        if "/api/v1/conversations" in url:
            return json.dumps({"conversations": []})
        return json.dumps({})

    monkeypatch.setattr(sms, "_sso_http", fake_http)
    delivered: list[str] = []
    events = sms.poll_inbound_oase_messages(
        session_id="session_ts",
        gateway_poster=lambda path, body: delivered.append(body.get("message", "")),
        mark_read=False,
    )
    assert [e["message_id"] for e in events] == ["m-frac-new"]
    assert (
        sms._SESSION_BINDINGS["session_ts"]["last_inbound_cursor_at"]
        == "2026-11-30T10:00:00.500Z"
    )

    # Now an older whole-second alert (10:00:00Z) must NOT re-deliver when cursor is 10:00:00.500Z
    messages_payload["items"].append(
        {
            "id": "m-whole-older",
            "projectId": proj_uuid,
            "sender": "agent:controller",
            "recipient": "user:scientist",
            "createdAt": "2026-11-30T10:00:00Z",
            "msg": "Older whole-second alert",
        }
    )
    events2 = sms.poll_inbound_oase_messages(
        session_id="session_ts",
        gateway_poster=lambda path, body: delivered.append(body.get("message", "")),
        mark_read=False,
    )
    assert events2 == []
    sms.reset_session_bindings()


def test_mcp_startup_without_hub_url_and_jsonrpc_error_isolation(monkeypatch, tmp_path):
    from tools import scion_mcp_server as sms

    monkeypatch.delenv("SCION_HUB_URL", raising=False)
    monkeypatch.delenv("SCION_HUB_ENDPOINT", raising=False)
    monkeypatch.setenv("OASE_CONFIG", str(tmp_path / "missing_config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))

    # 1. stdio server starts cleanly with unconfigured Hub URL and serves discovery + validation
    in_lines = (
        "\n".join(
            [
                json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
                ),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
                ),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}),
                json.dumps(
                    {"jsonrpc": "2.0", "id": 5, "method": "ping", "params": [1, 2]}
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "hub_status", "arguments": "not-a-dict"},
                    }
                ),
            ]
        )
        + "\n"
    )
    out_buf = io.StringIO()
    sms.run_stdio_server(in_stream=io.StringIO(in_lines), out_stream=out_buf)
    resps = {
        r["id"]: r for r in (json.loads(ln) for ln in out_buf.getvalue().splitlines())
    }
    assert resps[1]["result"]["serverInfo"]["name"] == "scion"
    assert resps[2]["result"] == {}
    assert len(resps[3]["result"]["tools"]) == 18
    assert len(resps[4]["result"]["resources"]) == 1
    assert resps[5]["error"]["code"] == -32602
    assert resps[6]["error"]["code"] == -32602

    # 2. HTTP server starts cleanly with unconfigured Hub URL and handles non-dict batch items
    token_file = tmp_path / "unconf_http.token"
    httpd, token, _ = sms.create_mcp_http_server(
        host="127.0.0.1", port=0, token_file=str(token_file)
    )
    port = httpd.server_address[1]
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps(
                [123, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}]
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            out = json.loads(resp.read().decode("utf-8"))
        assert len(out) == 2
        codes = [item.get("error", {}).get("code") for item in out]
        assert -32600 in codes
        assert any(item.get("id") == 1 and item.get("result") == {} for item in out)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_static_mission_control_html_asset_and_modular_layout():
    from scicore import oase_client, oase_surface_envelope

    assert not (REPO_ROOT / "scicore" / "dde_client.py").exists()
    assert hasattr(oase_client, "HubToken")
    assert hasattr(oase_client, "validate_campaign_seed")
    assert hasattr(oase_client, "build_seed_bundle_from_sciarchitect_run")
    assert hasattr(oase_client, "stage_seed_bundle_over_webdav")

    html_asset = REPO_ROOT / "scicore" / "assets" / "mission_control.html"
    assert html_asset.is_file()
    rendered = oase_surface_envelope.render_mission_control_mcp_app_html()
    assert rendered.startswith("<!DOCTYPE html>")
    assert "oase-mission-control" in rendered
    assert len(rendered.encode("utf-8")) < 100_000
