#!/usr/bin/env python3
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
"""Executable reference walkthrough for starting projects and interacting with OASE
(Open Agentic Science Engine) from Gemini Agent, Antigravity, and MCP harnesses.

Runs using only the Python standard library.

Modes (explicitly stamped with their honesty/capability tier):
  1. `--mode dry-run` (`LOCAL_DETERMINISTIC`, default):
     Runs an end-to-end in-process JSON-RPC 2.0 MCP protocol walkthrough simulating both
     a **Gemini Agent** session (`session_gemini_agent_demo`) and an **Antigravity**
     session (`antigravity-conv-demo`) against a deterministic Hub REST/WebDAV harness:
       - Step 1: Missing initiation fields -> `A2UI_INPUT_REQUIRED` card generation
       - Step 2: Atomic 4-step `bootstrap_campaign(create_project=True)` from Gemini Agent
       - Step 3: Fail-closed `SESSION_PROJECT_LOCKED` cross-project guard check
       - Step 4: Antigravity session attaching via `list_agents` + `agent_logs`
       - Step 5: Structured `decision_log` (`DEC-001`, `DEC-002`) & sliced `dav_read`
       - Step 6: Work-order provenance validation via `dde_finding` (`WO-001`)
       - Step 7: Decision-grade `request_work_order` (`<10 KB` single-writer dispatch)
       - Step 8: Inbound `[OASE_INBOUND_MESSAGE]` verbatim wakeup poll + `send_message` gate sign-off

  2. `--mode preview-bootstrap` (`LOCAL_DETERMINISTIC`):
     Calls `bootstrap_campaign` with `dry_run=True` for caller-supplied `--program-slug`
     and `--directive` (plus optional `--target`, `--indication`, `--modality`,
     `--seed-mode`, `--gate-policy`, `--out-html`), rendering the real A2UI campaign
     bootstrap card and canonical `controller` directive without creating Hub resources.

  3. `--mode live-read` (`LIVE_OPERATIONAL`):
     Connects to the caller's configured `SCION_HUB_URL` (via `scicore.platform_config`)
     and executes real read-only `hub_status` and `list_projects` calls (plus `list_agents`,
     `dav_list`, and `decision_log` when `--project` is supplied). Fails closed with
     root-cause diagnostics and resolution steps if `SCION_HUB_URL` or auth is unconfigured.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if REPO_ROOT.is_dir() and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scicore import platform_config  # noqa: E402
from tools import scion_mcp_server as sms  # noqa: E402

CRITICAL_OASE_TEMPLATES: tuple[str, ...] = (
    "research-operations-controller",
    "science-program-lead",
    "bootstrapper",
    "head-of-discovery",
    "finding-validator",
    "hypex-supervisor",
)


def _mcp_call_tool(
    req_id: int, tool_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Dispatches an MCP `tools/call` invocation through `tools.scion_mcp_server.handle_tool_call`."""
    _ = req_id
    result = sms.handle_tool_call(tool_name, arguments)
    if not isinstance(result, dict):
        raise RuntimeError(f"MCP protocol error on {tool_name}: {result!r}")
    text_blocks = [
        c.get("text", "")
        for c in (result.get("content") or [])
        if isinstance(c, dict) and c.get("type") == "text"
    ]
    combined_text = "\n".join(text_blocks).strip()
    parsed: Any = combined_text
    if combined_text.startswith("{") or combined_text.startswith("["):
        try:
            parsed = json.loads(combined_text)
        except ValueError:
            parsed = combined_text
    return {
        "tool": tool_name,
        "isError": bool(result.get("isError")),
        "data": parsed,
        "raw_text": combined_text,
    }


def _build_deterministic_hub_harness(
    *,
    hub_url: str,
    project_uuid: str,
    other_project_uuid: str,
    sa_email: str,
    gcp_project: str,
) -> tuple[
    Callable[..., str],
    Callable[..., tuple[int, str]],
    dict[str, Any],
]:
    """Builds an in-memory Scion Hub REST + WebDAV simulation harness for `--mode dry-run`."""
    _ = hub_url
    if not str(other_project_uuid or "").strip():
        raise ValueError(
            "other_project_uuid must be non-empty for dry-run Hub simulation"
        )
    state: dict[str, Any] = {
        "projects": [
            {
                "id": other_project_uuid,
                "slug": "archived-reference-grove",
                "name": "Archived Reference Grove",
            }
        ],
        "service_accounts": [],
        "settings": {},
        "shared_dirs": [],
        "templates": [],
        "members": [],
        "agents": [],
        "sent_messages": [],
        "inbound_messages": [],
        "program_slug": "alpha-selective-modulator",
    }

    decision_log_md = (
        "# Program Decision Log\n\n"
        "| ID | Date | Stage | Status | Summary |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| DEC-001 | 2026-11-12 | Stage 0 | ACCEPTED | Program charter initialized via controller |\n"
        "| DEC-002 | 2026-11-12 | Stage 0 | ACCEPTED | Minted WO-001 Stage 0 hypothesis tournament |\n\n"
        "## DEC-001 — Program Charter Initialized\n"
        "- **State**: ACCEPTED\n"
        "- **Rationale**: Dedicated 1:1 Scion Hub project provisioned with verified GCP identity, "
        "`tools` shared volume, and all 6 critical OASE templates.\n\n"
        "## DEC-002 — Stage 0 Tournament Dispatched (`WO-001`)\n"
        "- **State**: ACCEPTED\n"
        "- **Rationale**: `science-program-lead` dispatched `WO-001` to `hypex-supervisor` under "
        "manual sponsor stage-gate governance.\n"
    )
    run_record_json = json.dumps(
        {
            "schema": "oase.run-record.v1",
            "work_order_id": "WO-001",
            "revision": 1,
            "run_number": 1,
            "run_id": "WO-001-r1-run1",
            "role": "hypex-supervisor",
            "state": "scientifically_accepted",
            "validation_1_result": "PASS",
            "science_lead_decision": "ACCEPTED",
            "accepted_at": "2026-11-12T19:29:50Z",
            "context_sha256": hashlib.sha256(b"wo-001-ctx").hexdigest(),
            "output_paths": ["findings/WO-001-stage0-hypotheses.json"],
        }
    )
    work_order_json = json.dumps(
        {
            "schema": "oase.work-order.v1",
            "work_order_id": "WO-001",
            "revision": 1,
            "requested_role": "hypex-supervisor",
            "decision_question": "Which mechanistic target concepts rank highest on human genetic and pathway evidence?",
            "output_paths": ["findings/WO-001-stage0-hypotheses.json"],
        }
    )
    finding_json = json.dumps(
        {
            "schema": "oase.finding.v1",
            "work_order_id": "WO-001",
            "status": "scientifically_accepted",
            "summary": "Ranked Stage 0 mechanistic concepts IC-001 and IC-002 with verified provenance.",
        }
    )
    summary_md = (
        "# Executive Program Summary\n\n"
        "## Stage 0 Status\n"
        "- `WO-001` validated by `finding-validator`; awaiting Sponsor Stage 0 -> Stage 1 gate sign-off.\n"
    )

    dav_files: dict[str, str] = {}

    def _refresh_dav_tree(prog_slug: str) -> None:
        dav_files.clear()
        dav_files[f"{prog_slug}/program-state/decision-log.md"] = decision_log_md
        dav_files[f"{prog_slug}/.oase/control/runs/WO-001-r1-run1.json"] = (
            run_record_json
        )
        dav_files[f"{prog_slug}/.oase/control/work-orders/WO-001-r1.json"] = (
            work_order_json
        )
        dav_files[f"{prog_slug}/findings/WO-001-stage0-hypotheses.json"] = finding_json
        dav_files[f"{prog_slug}/executive/program-summary.md"] = summary_md

    _refresh_dav_tree(state["program_slug"])

    def _dav_propfind_xml(prefix: str) -> str:
        clean_prefix = prefix.strip("/")
        items = []
        seen = set()
        for rel_path, content in sorted(dav_files.items()):
            if (
                clean_prefix
                and not rel_path.startswith(clean_prefix + "/")
                and rel_path != clean_prefix
            ):
                continue
            rem = (
                rel_path[len(clean_prefix) :].lstrip("/") if clean_prefix else rel_path
            )
            if not rem:
                continue
            first_seg = rem.split("/", 1)[0]
            is_dir = "/" in rem
            if first_seg in seen:
                continue
            seen.add(first_seg)
            href = (
                f"/api/v1/projects/{project_uuid}/dav/{clean_prefix}/{first_seg}"
            ).replace("//", "/")
            if is_dir:
                href += "/"
                res_type = "<D:collection/>"
                length_tag = ""
            else:
                res_type = ""
                length_tag = f"<D:getcontentlength>{len(content.encode('utf-8'))}</D:getcontentlength>"
            items.append(
                f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>"
                f"<D:resourcetype>{res_type}</D:resourcetype>{length_tag}"
                f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            )
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<D:multistatus xmlns:D="DAV:">{"".join(items)}</D:multistatus>'
        )

    def fake_http_status(
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: str | None = None,
        timeout: float | None = None,
    ) -> tuple[int, str]:
        _ = (headers, timeout)
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        body = json.loads(data) if data and data.strip().startswith("{") else {}

        if path == "/api/v1/auth/me" and method == "GET":
            return 200, json.dumps(
                {"user": {"email": "scientist@example.org", "role": "member"}}
            )

        if path == "/api/v1/projects" and method == "GET":
            return 200, json.dumps({"projects": state["projects"]})

        if path == "/api/v1/projects" and method == "POST":
            new_proj = {
                "id": project_uuid,
                "slug": body.get("slug") or "demo-oase-project",
                "name": body.get("name") or body.get("slug") or "Demo OASE Project",
                "labels": body.get("labels") or {},
            }
            state["projects"].append(new_proj)
            return 201, json.dumps({"project": new_proj})

        if path == f"/api/v1/projects/{project_uuid}/gcp-service-accounts":
            if method == "POST":
                sa_obj = {
                    "id": "sa-binding-001",
                    "email": body.get("email") or sa_email,
                    "projectId": body.get("projectId") or gcp_project,
                    "verified": True,
                }
                state["service_accounts"] = [sa_obj]
                return 201, json.dumps(sa_obj)
            return 200, json.dumps({"items": state["service_accounts"]})

        if path == f"/api/v1/projects/{project_uuid}/settings":
            if method == "GET":
                return 200, json.dumps(state["settings"])
            if method == "PUT":
                state["settings"].update(body)
                return 200, json.dumps(state["settings"])

        if path == f"/api/v1/projects/{project_uuid}/shared-dirs":
            if method == "GET":
                return 200, json.dumps({"sharedDirs": state["shared_dirs"]})
            if method == "POST":
                sd = {
                    "name": body.get("name", "tools"),
                    "readOnly": bool(body.get("readOnly", False)),
                    "inWorkspace": bool(body.get("inWorkspace", False)),
                }
                state["shared_dirs"].append(sd)
                return 201, json.dumps(sd)

        if path == "/api/v1/templates" and method == "GET":
            return 200, json.dumps(
                {
                    "templates": state["templates"],
                    "totalCount": len(state["templates"]),
                }
            )

        if (
            path == f"/api/v1/projects/{project_uuid}/import-templates"
            and method == "POST"
        ):
            state["templates"] = [
                {"name": t, "slug": t} for t in CRITICAL_OASE_TEMPLATES
            ]
            return 200, json.dumps({"imported": state["templates"]})

        if path == "/api/v1/admin/roles" and method == "GET":
            return 200, json.dumps(
                {
                    "items": [
                        {
                            "id": "role-proj-member",
                            "scopeType": "project",
                            "name": "project-member",
                        }
                    ]
                }
            )

        if path == f"/api/v1/projects/{project_uuid}/members" and method in (
            "GET",
            "POST",
        ):
            if method == "POST":
                state["members"].append(body)
                return 201, json.dumps({"status": "added", **body})
            return 200, json.dumps({"members": state["members"]})

        if path == f"/api/v1/projects/{project_uuid}/agents":
            if method == "GET":
                return 200, json.dumps({"agents": state["agents"]})
            if method == "POST":
                agent_name = str(body.get("name") or "controller")
                tmpl = str(
                    body.get("template")
                    or body.get("type")
                    or "research-operations-controller"
                )
                prompt_str = str(body.get("prompt") or body.get("task") or "")
                for token in prompt_str.split():
                    if token.startswith("/workspace/") and token.strip(".").endswith(
                        "/"
                    ):
                        slug_part = (
                            token.strip(".").split("/workspace/", 1)[1].strip("/")
                        )
                        if slug_part:
                            state["program_slug"] = slug_part
                            _refresh_dav_tree(slug_part)
                created = {
                    "id": "agent-ctrl-001",
                    "name": agent_name,
                    "template": tmpl,
                    "status": "running",
                    "phase": "executing",
                }
                state["agents"] = [
                    created,
                    {
                        "id": "agent-spl-001",
                        "name": "science-program-lead",
                        "template": "science-program-lead",
                        "status": "blocked",
                        "phase": "awaiting_sponsor_gate",
                    },
                    {
                        "id": "agent-hod-001",
                        "name": f"{state['program_slug']}-head-of-discovery",
                        "template": "head-of-discovery",
                        "status": "running",
                        "phase": "reviewing_findings",
                    },
                ]
                state["inbound_messages"] = [
                    {
                        "id": "msg-inbound-gate-001",
                        "projectId": project_uuid,
                        "sender": "agent:science-program-lead",
                        "recipient": "user:scientist@example.org",
                        "createdAt": "2099-01-01T00:00:00Z",
                        "msg": (
                            f"[STAGE 0 GATE READY — {state['program_slug']}] WO-001 is "
                            "scientifically_accepted by finding-validator (DEC-002). "
                            "Awaiting Sponsor decision: PROMOTE IC-001 to Stage 1, LOOP, HOLD, or KILL."
                        ),
                    }
                ]
                return 201, json.dumps({"agent": created})

        if path.startswith(
            f"/api/v1/projects/{project_uuid}/agents/"
        ) and path.endswith("/logs"):
            return 200, json.dumps(
                {
                    "logs": (
                        "[2026-11-12T19:28:10Z] science-program-lead: recorded DEC-001 and DEC-002\n"
                        "[2026-11-12T19:29:55Z] science-program-lead: WO-001 validated; awaiting sponsor Stage 0 gate\n"
                    )
                }
            )

        if (
            path.startswith(f"/api/v1/projects/{project_uuid}/agents/")
            and path.endswith("/message")
            and method == "POST"
        ):
            rec_entry = {"url": path, "body": body}
            state["sent_messages"].append(rec_entry)
            return 200, json.dumps(
                {
                    "status": "delivered",
                    "message_id": f"msg-out-{len(state['sent_messages']):03d}",
                }
            )

        if path == "/api/v1/messages" and method == "GET":
            return 200, json.dumps({"items": state["inbound_messages"]})

        if (
            path.startswith("/api/v1/messages/")
            and path.endswith("/read")
            and method == "POST"
        ):
            return 200, json.dumps({"read": True})

        if path == f"/api/v1/projects/{project_uuid}/conversations" and method == "GET":
            return 200, json.dumps(
                {
                    "items": [
                        {
                            "id": "conv-spl-001",
                            "participants": [
                                "agent:science-program-lead",
                                "user:scientist@example.org",
                            ],
                        }
                    ]
                }
            )

        if (
            path.startswith("/api/v1/conversations/")
            and path.endswith("/messages")
            and method == "GET"
        ):
            return 200, json.dumps({"items": state["inbound_messages"]})

        dav_prefix = f"/api/v1/projects/{project_uuid}/dav"
        if path.startswith(dav_prefix):
            rel = urllib.parse.unquote(path[len(dav_prefix) :]).lstrip("/")
            if method == "PROPFIND":
                return 207, _dav_propfind_xml(rel)
            if method == "GET":
                if rel in dav_files:
                    return 200, dav_files[rel]
                return 404, "Not Found"

        return 404, json.dumps(
            {"error": f"unhandled route in dry-run harness: {method} {path}"}
        )

    def fake_http(
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: str | None = None,
        timeout: float | None = None,
    ) -> str:
        code, resp_body = fake_http_status(
            url, method=method, headers=headers, data=data, timeout=timeout
        )
        if code >= 400:
            raise RuntimeError(f"HTTP {code} for {method} {url}: {resp_body}")
        return resp_body

    return fake_http, fake_http_status, state


def run_dry_run_walkthrough() -> dict[str, Any]:
    """Executes the 8-step offline MCP protocol walkthrough (`LOCAL_DETERMINISTIC`)."""
    with tempfile.TemporaryDirectory(prefix="oase_walkthrough_dryrun_") as tmpd:
        tmp_path = Path(tmpd)
        hub_url = "https://scion-hub.example.org"
        proj_uuid = "11111111-2222-4333-8444-555555555555"
        other_uuid = "99999999-8888-4777-8666-555555555555"
        sa_email = "oase-agent-sa@example-research-project.iam.gserviceaccount.com"
        gcp_proj = "example-research-project"

        fake_http, fake_http_status, hub_state = _build_deterministic_hub_harness(
            hub_url=hub_url,
            project_uuid=proj_uuid,
            other_project_uuid=other_uuid,
            sa_email=sa_email,
            gcp_project=gcp_proj,
        )

        prev_env = {
            k: os.environ.get(k)
            for k in (
                "SCION_HUB_URL",
                "SCION_FORCE_HUB_REST",
                "SCION_SESSION_STATE_DIR",
                "OASE_DAV_CACHE_DIR",
                "OASE_CONFIG",
            )
        }
        orig_sso_http = sms._sso_http
        orig_sso_status = sms._sso_http_status
        orig_fetch_dav_meta = sms._fetch_dav_body_meta

        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            f'[oase]\nhub_url = "{hub_url}"\n'
            f'default_gcp_project = "{gcp_proj}"\n'
            f'default_service_account_email = "{sa_email}"\n',
            encoding="utf-8",
        )

        def fake_fetch_dav_meta(
            project_id: str,
            rel_path: str,
            *,
            use_cache: bool = True,
        ) -> tuple[str, dict[str, Any]]:
            _ = use_cache
            clean = rel_path.lstrip("/")
            code, text = fake_http_status(
                f"{hub_url}/api/v1/projects/{project_id}/dav/{clean}",
                method="GET",
            )
            if code >= 400:
                raise FileNotFoundError(f"WebDAV HTTP {code} for {clean}")
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            return text, {
                "etag": f'"{sha[:16]}"',
                "sha256": sha,
                "size_bytes": len(text.encode("utf-8")),
                "fetched": "dry-run-webdav",
            }

        try:
            os.environ["SCION_HUB_URL"] = hub_url
            os.environ["SCION_FORCE_HUB_REST"] = "1"
            os.environ["SCION_SESSION_STATE_DIR"] = str(tmp_path / "oase_sessions")
            os.environ["OASE_DAV_CACHE_DIR"] = str(tmp_path / "dav_cache")
            os.environ["OASE_CONFIG"] = str(cfg_file)
            sms.reset_session_bindings()
            sms._sso_http = fake_http
            sms._sso_http_status = fake_http_status
            sms._fetch_dav_body_meta = fake_fetch_dav_meta

            steps: list[dict[str, Any]] = []
            gemini_agent_sid = "session_gemini_agent_demo"
            antigravity_sid = "antigravity-conv-demo"

            # Step 1: Incomplete bootstrap call -> surfaces A2UI_INPUT_REQUIRED card instead of shell errors
            s1 = _mcp_call_tool(
                1, "bootstrap_campaign", {"session_id": gemini_agent_sid}
            )
            assert s1["isError"] is True
            assert (
                isinstance(s1["data"], dict)
                and s1["data"].get("status") == "A2UI_INPUT_REQUIRED"
            )
            steps.append(
                {
                    "step": 1,
                    "surface": "Gemini Agent",
                    "action": "bootstrap_campaign (missing fields -> UI Initiation Card)",
                    "status": s1["data"]["status"],
                    "missing_fields": [
                        f["field"] for f in s1["data"]["missing_required_fields"]
                    ],
                }
            )

            # Step 2: Gemini Agent creates dedicated 1:1 Hub project + bootstraps controller (`seed_mode="hypex"`)
            s2 = _mcp_call_tool(
                2,
                "bootstrap_campaign",
                {
                    "session_id": gemini_agent_sid,
                    "create_project": True,
                    "project_name": "alpha-modulator-campaign",
                    "program_slug": "alpha-selective-modulator",
                    "program_directive": (
                        "Identify and validate selective allosteric modulators with human genetic support "
                        "and clean vital-organ expression selectivity."
                    ),
                    "target": "<TARGET_SYMBOL>",
                    "indication": "<INDICATION_NAME>",
                    "modality": "small_molecule",
                    "seed_mode": "hypex",
                    "stage_entry_point": "stage0_hypex",
                    "sponsor_gate_policy": "manual",
                    "default_harness_config": "claude",
                    "default_model": "large",
                    "members": ["collaborator@example.org"],
                },
            )
            assert s2["isError"] is False, f"Step 2 failed: {s2}"
            assert s2["data"]["project_id"] == proj_uuid
            assert len(hub_state["templates"]) == 6
            steps.append(
                {
                    "step": 2,
                    "surface": "Gemini Agent",
                    "action": "bootstrap_campaign(create_project=True, seed_mode='hypex')",
                    "status": s2["data"]["status"],
                    "project_id": s2["data"]["project_id"],
                    "verified_templates": len(hub_state["templates"]),
                }
            )

            # Step 3: Cross-project isolation check (`SESSION_PROJECT_LOCKED`)
            s3 = _mcp_call_tool(
                3,
                "list_agents",
                {
                    "session_id": gemini_agent_sid,
                    "project_id": "archived-reference-grove",
                },
            )
            assert s3["isError"] is True and "SESSION_PROJECT_LOCKED" in s3["raw_text"]
            steps.append(
                {
                    "step": 3,
                    "surface": "Gemini Agent",
                    "action": "cross-project guard check",
                    "status": "SESSION_PROJECT_LOCKED_ENFORCED",
                }
            )

            # Step 4: Separate Antigravity session attaches to the active campaign & inspects agents + logs
            s4_agents = _mcp_call_tool(
                4,
                "list_agents",
                {
                    "session_id": antigravity_sid,
                    "project_id": "alpha-modulator-campaign",
                },
            )
            assert s4_agents["isError"] is False
            s4_logs = _mcp_call_tool(
                5,
                "agent_logs",
                {
                    "session_id": antigravity_sid,
                    "agent_name": "science-program-lead",
                    "tail": 20,
                },
            )
            assert s4_logs["isError"] is False and "DEC-002" in s4_logs["raw_text"]
            steps.append(
                {
                    "step": 4,
                    "surface": "Antigravity",
                    "action": "list_agents + agent_logs (bound session reuse)",
                    "agent_names": [a["name"] for a in s4_agents["data"]["agents"]],
                }
            )

            # Step 5: Structured `decision_log` read + WebDAV `dav_read`
            s5_dec = _mcp_call_tool(
                6,
                "decision_log",
                {
                    "session_id": antigravity_sid,
                    "program_slug": "alpha-selective-modulator",
                    "n": 5,
                },
            )
            assert s5_dec["isError"] is False
            s5_summary = _mcp_call_tool(
                7,
                "dav_read",
                {
                    "session_id": antigravity_sid,
                    "path": "alpha-selective-modulator/executive/program-summary.md",
                },
            )
            assert s5_summary["isError"] is False and "WO-001" in s5_summary["raw_text"]
            steps.append(
                {
                    "step": 5,
                    "surface": "Antigravity",
                    "action": "decision_log + dav_read over WebDAV",
                    "decision_ids": [e["id"] for e in s5_dec["data"]["entries"]],
                }
            )

            # Step 6: Validate `WO-001` run record & finding provenance (`dde_finding`)
            s6 = _mcp_call_tool(
                8,
                "dde_finding",
                {
                    "session_id": antigravity_sid,
                    "program_slug": "alpha-selective-modulator",
                    "work_order_id": "WO-001",
                },
            )
            assert s6["isError"] is False, f"Step 6 failed: {s6}"
            steps.append(
                {
                    "step": 6,
                    "surface": "Antigravity",
                    "action": "dde_finding(work_order_id='WO-001')",
                    "run_id": s6["data"]["run_id"],
                    "validation_status": s6["data"]["state"],
                }
            )

            # Step 7: Submit a `<10 KB` decision-grade work order (`request_work_order`)
            s7 = _mcp_call_tool(
                9,
                "request_work_order",
                {
                    "session_id": gemini_agent_sid,
                    "program_slug": "alpha-selective-modulator",
                    "requested_role": "computational-biologist",
                    "subject": "Single-cell expression selectivity check",
                    "decision_question": (
                        "Is target expression enriched in disease-relevant cell states relative to "
                        "vital-organ parenchymal cell types across human single-cell atlases?"
                    ),
                    "why_decision_grade": "Required before Stage 1 Target Nomination Gate sign-off.",
                },
            )
            assert s7["isError"] is False and s7["data"]["status"] == "DISPATCHED"
            steps.append(
                {
                    "step": 7,
                    "surface": "Gemini Agent",
                    "action": "request_work_order (<10 KB single-writer dispatch)",
                    "status": s7["data"]["status"],
                    "recipient": s7["data"]["recipient"],
                }
            )

            # Step 8: Poll inbound OASE wakeup (`[OASE_INBOUND_MESSAGE ...]`) + send Stage-Gate decision
            captured_wakeups: list[tuple[str, dict[str, Any]]] = []

            def fake_gateway_poster(
                sid: str, payload: dict[str, Any]
            ) -> dict[str, Any]:
                captured_wakeups.append((sid, payload))
                return {"queued": True}

            inbound_events = sms.poll_inbound_oase_messages(
                session_id=gemini_agent_sid,
                gateway_poster=fake_gateway_poster,
                include_unread_since_bound=True,
            )
            assert len(inbound_events) == 1 and inbound_events[0]["delivered"] is True
            assert len(captured_wakeups) == 1
            verbatim_wakeup = json.dumps(captured_wakeups[0][1])
            assert "[OASE_INBOUND_MESSAGE" in verbatim_wakeup
            assert "STAGE 0 GATE READY" in verbatim_wakeup

            s8 = _mcp_call_tool(
                10,
                "send_message",
                {
                    "session_id": gemini_agent_sid,
                    "recipient": "science-program-lead",
                    "message": (
                        "SPONSOR GATE DECISION: PROMOTE IC-001 from Stage 0 to Stage 1 target validation "
                        "and record DEC-003 in program-state/decision-log.md."
                    ),
                },
            )
            assert s8["isError"] is False and s8["data"]["status"] == "DISPATCHED"
            steps.append(
                {
                    "step": 8,
                    "surface": "Gemini Agent & Antigravity",
                    "action": "poll_inbound_oase_messages (verbatim wakeup) + send_message (Stage 0 -> 1 PROMOTE)",
                    "inbound_relayed_count": len(inbound_events),
                    "outbound_status": s8["data"]["status"],
                }
            )

            return {
                "capability_state": "LOCAL_DETERMINISTIC",
                "mode": "dry-run",
                "status": "ALL_8_STEPS_VERIFIED",
                "steps": steps,
            }
        finally:
            sms._sso_http = orig_sso_http
            sms._sso_http_status = orig_sso_status
            sms._fetch_dav_body_meta = orig_fetch_dav_meta
            sms.reset_session_bindings()
            for k, v in prev_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def run_preview_bootstrap(args: argparse.Namespace) -> dict[str, Any]:
    """Generates a deterministic offline A2UI campaign bootstrap preview (`dry_run=True`)."""
    if not args.program_slug or not args.directive:
        raise ValueError(
            "PREVIEW_INPUT_REQUIRED: `--mode preview-bootstrap` requires both "
            '`--program-slug <slug>` and `--directive "<scientific objective>"`.'
        )
    mcp_args: dict[str, Any] = {
        "session_id": "preview-bootstrap-session",
        "program_slug": args.program_slug,
        "program_directive": args.directive,
        "seed_mode": args.seed_mode,
        "sponsor_gate_policy": args.gate_policy,
        "dry_run": True,
    }
    if args.target:
        mcp_args["target"] = args.target
    if args.indication:
        mcp_args["indication"] = args.indication
    if args.modality:
        mcp_args["modality"] = args.modality
    if args.seed_file:
        mcp_args["seed_file"] = args.seed_file

    res = _mcp_call_tool(1, "bootstrap_campaign", mcp_args)
    if res["isError"]:
        raise RuntimeError(f"preview-bootstrap failed closed: {res['raw_text']}")
    data = res["data"]
    if args.out_html and isinstance(data, dict) and data.get("a2ui_html"):
        out_p = Path(args.out_html).expanduser()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(str(data["a2ui_html"]), encoding="utf-8")
    return {
        "capability_state": "LOCAL_DETERMINISTIC",
        "mode": "preview-bootstrap",
        "bootstrap_preview": data,
    }


def run_live_read(args: argparse.Namespace) -> dict[str, Any]:
    """Executes real read-only `scion` MCP calls against the caller's configured `SCION_HUB_URL`."""
    try:
        configured_hub = platform_config.oase_hub_url()
    except Exception as exc:
        raise RuntimeError(
            f"OASE_HUB_UNCONFIGURED: {exc}\n"
            "Actionable Fix:\n"
            '  python3 scripts/install_oase.py --hub-url "https://<YOUR_SCION_HUB_HOST>" '
            '--gcp-project "<YOUR_GCP_PROJECT_ID>"'
        ) from exc

    status_res = _mcp_call_tool(1, "hub_status", {})
    if status_res["isError"]:
        raise RuntimeError(
            f"LIVE_HUB_STATUS_FAILED against {configured_hub}: {status_res['raw_text']}"
        )

    projects_res = _mcp_call_tool(2, "list_projects", {})
    if projects_res["isError"]:
        raise RuntimeError(
            f"LIVE_LIST_PROJECTS_FAILED against {configured_hub}: {projects_res['raw_text']}"
        )

    out: dict[str, Any] = {
        "capability_state": "LIVE_OPERATIONAL",
        "mode": "live-read",
        "hub_url": configured_hub,
        "hub_status": status_res["data"],
        "projects_summary": projects_res["data"],
    }
    if args.project:
        sid = "live-read-walkthrough-session"
        agents_res = _mcp_call_tool(
            3, "list_agents", {"project_id": args.project, "session_id": sid}
        )
        if agents_res["isError"]:
            raise RuntimeError(
                f"LIVE_LIST_AGENTS_FAILED for {args.project!r}: {agents_res['raw_text']}"
            )
        dav_res = _mcp_call_tool(4, "dav_list", {"path": "", "session_id": sid})
        out["project"] = args.project
        out["agents"] = agents_res["data"]
        out["workspace_root"] = dav_res["data"]
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--mode",
        choices=("dry-run", "preview-bootstrap", "live-read"),
        default="dry-run",
        help="Execution mode: offline 8-step simulation ('dry-run'), offline A2UI card preview ('preview-bootstrap'), or live read-only Hub inspection ('live-read').",
    )
    p.add_argument(
        "--project",
        default="",
        help="Optional project slug or UUID for --mode live-read",
    )
    p.add_argument(
        "--program-slug",
        default="",
        help="Program slug under /workspace/<slug> for --mode preview-bootstrap",
    )
    p.add_argument(
        "--directive",
        default="",
        help="Scientific objective for --mode preview-bootstrap",
    )
    p.add_argument(
        "--target",
        default="",
        help="Optional target symbol for --mode preview-bootstrap",
    )
    p.add_argument(
        "--indication",
        default="",
        help="Optional indication for --mode preview-bootstrap",
    )
    p.add_argument(
        "--modality",
        default="small_molecule",
        help="Optional modality for --mode preview-bootstrap",
    )
    p.add_argument(
        "--seed-mode",
        choices=("hypex", "sciarchitect", "bring_your_own"),
        default="hypex",
    )
    p.add_argument(
        "--seed-file",
        default="",
        help="Optional seed JSON path when --seed-mode is sciarchitect or bring_your_own",
    )
    p.add_argument(
        "--gate-policy",
        choices=("manual", "pre-authorized", "budget-gated"),
        default="manual",
    )
    p.add_argument(
        "--out-html",
        default="",
        help="Optional path to save rendered A2UI bootstrap preview HTML",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.mode == "dry-run":
            payload = run_dry_run_walkthrough()
        elif args.mode == "preview-bootstrap":
            payload = run_preview_bootstrap(args)
        else:
            payload = run_live_read(args)
    except Exception as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
