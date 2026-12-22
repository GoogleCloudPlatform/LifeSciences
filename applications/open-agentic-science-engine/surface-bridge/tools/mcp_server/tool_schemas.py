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

"""MCP JSON Schema tool definitions for the `scion` server (single source of truth for allowlists)."""

from __future__ import annotations

from typing import Any

from tools.mcp_server.session_store import MISSION_CONTROL_RESOURCE_URI


def _session_id_schema() -> dict[str, Any]:
    return {
        "type": "string",
        "description": (
            "Optional chat session identifier for multi-session multiplexing. "
            "Each chat session is locked to at most one Scion Hub project "
            "(ONE_PROJECT_PER_CHAT_SESSION)."
        ),
    }


def _project_id_schema(required_note: str = "") -> dict[str, Any]:
    base = (
        "Scion Hub project UUID or name/slug (resolved via live GET /api/v1/projects). "
        "Required on the first project-scoped call in a chat session (unless created via "
        "`create_project` / `bootstrap_campaign`); binds the chat session to that project "
        "and defaults to the bound project on subsequent calls in the same chat session."
    )
    if required_note:
        base = f"{base} {required_note}"
    return {"type": "string", "description": base}


def get_tool_definitions() -> list[dict[str, Any]]:
    """Returns the list of exposed Scion/DDE MCP tool specifications."""
    return [
        {
            "name": "hub_status",
            "description": (
                "Verify live connectivity, authentication, and broker status "
                "against the configured OASE Scion Hub (SCION_HUB_URL or [oase] hub_url)."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "list_projects",
            "description": ("List all accessible projects (groves) on OASE Scion Hub."),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "list_agents",
            "description": (
                "List all agents and their live runtime status/activity in a OASE Scion project."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
            },
        },
        {
            "name": "agent_logs",
            "description": (
                "Fetch the recent agent.log output from a Scion agent in a project."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_name": {
                        "type": "string",
                        "description": (
                            "Agent name/slug (e.g. 'science-program-lead', 'controller', 'computational-biologist')."
                        ),
                    },
                    "project_id": _project_id_schema(),
                    "tail": {
                        "type": "integer",
                        "description": (
                            "Number of log lines to fetch from the end (default: 80)."
                        ),
                    },
                    "session_id": _session_id_schema(),
                },
                "required": ["agent_name"],
            },
        },
        {
            "name": "list_conversations",
            "description": "List Scion Hub conversations the user participates in.",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Optional project UUID or name/slug filter (defaults to bound session project if set).",
                    },
                    "session_id": _session_id_schema(),
                },
            },
        },
        {
            "name": "get_messages",
            "description": (
                "Read messages received from Scion agents (or within a specific conversation_id)."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {
                        "type": "string",
                        "description": (
                            "Optional conversation ID or ref (if omitted, lists inbox messages)."
                        ),
                    },
                    "agent_name": {
                        "type": "string",
                        "description": (
                            "Optional agent name filter when reading inbox messages."
                        ),
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional project UUID or name/slug filter (defaults to bound session project if set).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Maximum number of messages to return (default: 25)."
                        ),
                    },
                    "session_id": _session_id_schema(),
                },
            },
        },
        {
            "name": "dav_list",
            "description": (
                "List files and subdirectories at a relative path inside a Scion project's "
                "shared /workspace over WebDAV."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Relative path inside project /workspace (e.g. '', "
                            "'<program-slug>', '<program-slug>/.oase/control/runs')."
                        ),
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
            },
        },
        {
            "name": "dav_read",
            "description": (
                "Read the contents (or a table-of-contents / heading section / line range / tail slice) "
                "of any file in a Scion project's /workspace over WebDAV "
                "(e.g. '<program-slug>/program-state/decision-log.md', "
                "'<program-slug>/.oase/control/events.ndjson'). With no slice option a file over the "
                "inline cap (config `[oase] dav_inline_max_bytes`, default 20 KB) is NOT returned whole: "
                "you get its size/sha256/ETag, TOC with line ranges, the latest entries, the local path of "
                "the staged verbatim copy, and exactly what was omitted. Then read only what you need with "
                "`section='DEC-012'`, `start_line`/`end_line`, `tail_lines`, or `toc_only=true`. For a "
                "decision log use the `decision_log` tool instead."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Relative file path inside the project's /workspace."
                        ),
                    },
                    "toc_only": {
                        "type": "boolean",
                        "description": (
                            "If true, returns only the Markdown headings Table of Contents with 1-based "
                            "`[line..end_line]` section ranges, byte size, and SHA-256 digest."
                        ),
                    },
                    "section": {
                        "type": "string",
                        "description": (
                            "Optional Markdown heading title/ID (e.g. 'DEC-002', 'Stage 1') or search "
                            "substring to extract only that section (or matching lines in `.ndjson`)."
                        ),
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "Optional 1-based inclusive start line to read.",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Optional 1-based inclusive end line to read.",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": "Optional number of lines from the end of the file to read.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": (
                            "Optional character budget cap (>=64); truncates cleanly at a line boundary "
                            "and reports `next_start_line` for pagination."
                        ),
                    },
                    "save_to": {
                        "type": "string",
                        "description": (
                            "Optional 'auto' (or relative filename inside the private `0700` "
                            "`~/.cache/oase/dav_staged` cache directory) to stage the verbatim "
                            "file on disk and return its metadata + TOC."
                        ),
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
                "required": ["path"],
            },
        },
        {
            "name": "decision_log",
            "description": (
                "The latest entries of a program's decision log (`<program-slug>/program-state/"
                "decision-log.md`) as compact structured records -- id, date, title, type, status (from the "
                "log's INDEX table or the entry's State: line, else null), first-paragraph summary, addenda, "
                "line range -- plus Markdown. One call, a few KB. Use this to answer 'show the decision log' "
                "or 'what was decided'; pass `id` for one entry verbatim or `since` for a date range. "
                "Do not fetch other files to answer a decision-log request."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "n": {
                        "type": "integer",
                        "description": "How many of the latest entries (default from config `[oase] decision_log_latest_n`, 5).",
                    },
                    "id": {
                        "type": "string",
                        "description": "One entry id, e.g. 'DEC-012'; returned with its full text.",
                    },
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Several entry ids.",
                    },
                    "since": {
                        "type": "string",
                        "description": "Only entries dated on or after YYYY-MM-DD.",
                    },
                    "include_text": {
                        "type": "boolean",
                        "description": "Also return each selected entry's verbatim text (within the inline cap).",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["json", "markdown"],
                        "description": "json (default) or markdown only.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Override the log path (default <program-slug>/program-state/decision-log.md).",
                    },
                    "program_slug": {
                        "type": "string",
                        "description": "Program directory under /workspace (default: the session's program).",
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
            },
        },
        {
            "name": "dde_finding",
            "description": (
                "Fetch and validate the latest DDE run record and structured finding JSON "
                "for a work order (e.g. 'WO-001', 'WO-002', 'WO-003') from a Scion project."
            ),
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "work_order_id": {
                        "type": "string",
                        "description": (
                            "Work order ID (e.g. 'WO-001', 'WO-002', 'WO-003')."
                        ),
                    },
                    "program_slug": {
                        "type": "string",
                        "description": (
                            "Program directory slug under `/workspace/` (defaults to the chat session's bound program_slug or `.dde-project-lock.json`)."
                        ),
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
                "required": ["work_order_id"],
            },
        },
        {
            "name": "send_message",
            "description": (
                "Send an A2A message or instruction to an agent in a OASE Scion project "
                "(e.g. 'science-program-lead', 'controller', 'hypex'). Payload must be <10 KB."
            ),
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "recipient": {
                        "type": "string",
                        "description": (
                            "Target agent name/slug (e.g. 'science-program-lead', 'controller')."
                        ),
                    },
                    "message": {
                        "type": "string",
                        "description": "Message text to send (<10 KB).",
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
                "required": ["recipient", "message"],
            },
        },
        {
            "name": "request_work_order",
            "description": (
                "Submit a structured decision-grade work-order request from any connected surface to the "
                "OASE Science Program Lead ('science-program-lead') on Scion."
            ),
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "decision_question": {
                        "type": "string",
                        "description": (
                            "Concrete scientific or program decision question."
                        ),
                    },
                    "requested_role": {
                        "type": "string",
                        "description": (
                            "Specialist OASE role (e.g. 'computational-biologist', 'structural-biologist', 'preclinical-toxicologist')."
                        ),
                    },
                    "subject": {
                        "type": "string",
                        "description": (
                            "Target gene, pathway, or asset (e.g. 'STK11/KEAP1 in NSCLC')."
                        ),
                    },
                    "why_decision_grade": {
                        "type": "string",
                        "description": (
                            "Why this requires provenance-tracked DDE execution."
                        ),
                    },
                    "recipient": {
                        "type": "string",
                        "description": (
                            "Coordinator agent slug (default: 'science-program-lead')."
                        ),
                    },
                    "program_slug": {
                        "type": "string",
                        "description": (
                            "Optional target program slug included in the routing envelope."
                        ),
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
                "required": [
                    "decision_question",
                    "requested_role",
                    "subject",
                    "why_decision_grade",
                ],
            },
        },
        {
            "name": "start_agent",
            "description": "Start or resume a Scion agent in a project.",
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_name": {
                        "type": "string",
                        "description": "Agent name/slug to start or resume.",
                    },
                    "template": {
                        "type": "string",
                        "description": (
                            "Optional template name (`--type <template>`) when creating/starting."
                        ),
                    },
                    "role": {
                        "type": "string",
                        "description": (
                            "Optional role name (`--role <role>`); omit for `controller` so it retains agent-spawning permissions."
                        ),
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Optional initial task prompt.",
                    },
                    "project_id": _project_id_schema(),
                    "session_id": _session_id_schema(),
                },
                "required": ["agent_name"],
            },
        },
        {
            "name": "create_project",
            "description": (
                "Create a new dedicated OASE Scion Hub Project (1 Hub Project : 1 DDE Campaign : 1 Chat Session) "
                "via Hub REST API (`POST /api/v1/projects`), automatically register and verify the "
                "GCP service account (`POST /api/v1/projects/{id}/gcp-service-accounts`) and bind it "
                "plus `defaultHarnessConfig` and `defaultModel` via `PUT /api/v1/projects/{id}/settings` "
                "(`defaultGCPIdentityMode='assign'`), bind the active chat session to the created project, "
                "and optionally write `.scion/settings.yaml`."
            ),
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": "Filesystem-safe project/campaign slug. If omitted along with `project_name`, surfaces an interactive A2UI card to request it.",
                    },
                    "project_name": {
                        "type": "string",
                        "description": "Dedicated OASE/Scion Hub project name or slug (persisted for the session to ensure all subsequent calls route to the bound project).",
                    },
                    "name": {
                        "type": "string",
                        "description": "Human-readable project name (defaults to `project_name` or `slug`).",
                    },
                    "workspace_mode": {
                        "type": "string",
                        "enum": ["shared-plain", "hub-managed"],
                        "description": (
                            "Accepted values only; nothing is sent to the Hub (default: 'shared-plain'). "
                            "The Hub reads workspaceMode only with a gitRemote, and `scion hub projects "
                            "create <git-url>` takes no workspace-mode flag, so a git-backed project gets "
                            "the Hub default (per-agent)."
                        ),
                    },
                    "git_url": {
                        "type": "string",
                        "description": "Optional Git repository URL if linking to a git remote.",
                    },
                    "local_shadow_dir": {
                        "type": "string",
                        "description": "Optional local directory where `.scion/settings.yaml` will be written.",
                    },
                    "service_account_email": {
                        "type": "string",
                        "description": (
                            "GCP service account email to register and assign as the project's default "
                            "agent identity (resolved from [oase] default_service_account_email in config.toml if omitted)."
                        ),
                    },
                    "gcp_project_id": {
                        "type": "string",
                        "description": "GCP project ID for the service account (inferred from email if omitted).",
                    },
                    "default_harness_config": {
                        "type": "string",
                        "description": "Default harness config for agents in the project ('claude', 'gemini-cli', 'antigravity', 'codex'; default: 'claude').",
                    },
                    "default_model": {
                        "type": "string",
                        "description": "Default model for project agents: a scion-cli size alias (small, medium, large, extra-large; s/m/l/xl also accepted), resolved per harness via harnesses/<harness>/config.yaml model_aliases. Any other string is passed to the harness unchanged as a concrete model name (default: large).",
                    },
                    "configure_service_account": {
                        "type": "boolean",
                        "description": "Whether to register and assign the default GCP service account (default: true).",
                    },
                    "template_source_url": {
                        "type": "string",
                        "description": (
                            "Optional HTTPS URL of a trusted OASE templates directory to import before falling back "
                            "to the default repository (must match https://github.com/GoogleCloudPlatform/LifeSciences/ "
                            "or an HTTPS prefix listed in OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES)."
                        ),
                    },
                    "members": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional user emails or principal IDs to add as project members (`POST /api/v1/projects/{id}/members`).",
                    },
                    "out_html": {
                        "type": "string",
                        "description": "Optional file path where the interactive A2UI HTML card should be written when required objects are missing.",
                    },
                    "session_id": _session_id_schema(),
                },
                "required": [],
            },
        },
        {
            "name": "bootstrap_campaign",
            "description": (
                "Bootstrap a new Open Agentic Science Engine (OASE, formerly GCP-DDE) drug discovery campaign from any surface per `controller`'s "
                "negotiated 3-mode protocol: (1) create or attach a dedicated Hub Project and automatically register + "
                "assign its default GCP service account, harness (`claude`), and model (`large`), "
                "(2) bind `.scion/settings.yaml` and lock the active chat session to `(project_id, project_name, program_slug)`, "
                "(3) if `seed_mode` is `'sciarchitect'` or `'bring_your_own'`, "
                "validate `dde.campaign-seed.v1` and stage it to `/workspace/.seed/<slug>/campaign-seed.json` via WebDAV, "
                "and (4) start `controller` (`--type research-operations-controller`) with the "
                "canonical directive so `bootstrapper` and `science-program-lead` launch autonomously. "
                "If any required initiation object (`project_name`/`project_id`, `program_slug`, `program_directive`, or `campaign_seed`) "
                "has not been provided, surfaces an interactive A2UI card (`status: 'A2UI_INPUT_REQUIRED'`, `a2ui_card`, `a2ui_html`) to request it."
            ),
            "annotations": {"readOnlyHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "program_slug": {
                        "type": "string",
                        "description": "Campaign directory slug under `/workspace/`.",
                    },
                    "program_directive": {
                        "type": "string",
                        "description": "Scientific objective / research directive for the campaign.",
                    },
                    "project_name": {
                        "type": "string",
                        "description": "OASE/Scion Hub project name or slug to create or attach to (persisted for the session so all research calls communicate with the correct project).",
                    },
                    "sponsor_gate_policy": {
                        "type": "string",
                        "enum": ["manual", "pre-authorized", "budget-gated"],
                        "description": "Sponsor stage-gate approval policy (default: 'manual').",
                    },
                    "seed_mode": {
                        "type": "string",
                        "enum": ["hypex", "sciarchitect", "bring_your_own"],
                        "description": (
                            "How to initiate hypothesis generation & Stage 0/1: "
                            "'hypex' (in-container DDE WO-001 tournament, default), "
                            "'sciarchitect' (seed from surface SciArchitect tournament output), or "
                            "'bring_your_own' (user-supplied hypothesis & experimental campaign plan)."
                        ),
                    },
                    "stage_entry_point": {
                        "type": "string",
                        "enum": [
                            "stage0_hypex",
                            "stage0_verification",
                            "stage1_direct",
                        ],
                        "description": (
                            "Entry point for `science-program-lead`: 'stage0_hypex' (Mode 1), "
                            "'stage0_verification' (rationale verification, default for Mode 2/3), or "
                            "'stage1_direct' (skip Stage 0; requires SUPPORTED verification status)."
                        ),
                    },
                    "campaign_seed": {
                        "type": "object",
                        "description": "Optional `dde.campaign-seed.v1` JSON object to validate and stage via WebDAV when `seed_mode` is 'sciarchitect' or 'bring_your_own'.",
                    },
                    "seed_file": {
                        "type": "string",
                        "description": "Optional path to a local `dde.campaign-seed.v1` JSON file to validate and stage via WebDAV.",
                    },
                    "sciarchitect_run_dir": {
                        "type": "string",
                        "description": "Optional local SciArchitect tournament run directory to package into a sharded seed bundle and stage via WebDAV.",
                    },
                    "companion_files": {
                        "type": "object",
                        "description": "Optional mapping of relative paths to companion artifact contents staged alongside campaign-seed.json.",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional target gene/protein symbol.",
                    },
                    "indication": {
                        "type": "string",
                        "description": "Optional disease/indication.",
                    },
                    "modality": {
                        "type": "string",
                        "description": "Optional therapeutic modality.",
                    },
                    "project_id": _project_id_schema(),
                    "create_project": {
                        "type": "boolean",
                        "description": "If true, creates a dedicated Hub Project first and binds this chat session to it.",
                    },
                    "configure_service_account": {
                        "type": "boolean",
                        "description": "When attaching to an existing project, whether to also register and assign the default GCP service account (default: false when attaching, true when creating).",
                    },
                    "members": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional user emails or principal IDs to add as project members (`POST /api/v1/projects/{id}/members`).",
                    },
                    "local_shadow_dir": {
                        "type": "string",
                        "description": "Optional local shadow workspace directory to bind `.scion/settings.yaml`.",
                    },
                    "service_account_email": {
                        "type": "string",
                        "description": (
                            "GCP service account email to register and assign as the project's default "
                            "agent identity (resolved from [oase] default_service_account_email in config.toml if omitted)."
                        ),
                    },
                    "gcp_project_id": {
                        "type": "string",
                        "description": "GCP project ID for the service account (inferred from email if omitted).",
                    },
                    "default_harness_config": {
                        "type": "string",
                        "description": "Default harness config for agents in the project (default: 'claude').",
                    },
                    "default_model": {
                        "type": "string",
                        "description": "Default model tier or explicit model ID for agents in the project (default: 'large').",
                    },
                    "template_source_url": {
                        "type": "string",
                        "description": (
                            "Optional HTTPS URL of a trusted OASE templates directory to import before falling back "
                            "to the default repository (must match https://github.com/GoogleCloudPlatform/LifeSciences/ "
                            "or an HTTPS prefix listed in OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES)."
                        ),
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true, returns the A2UI Bootstrap Card and canonical directive without starting agents.",
                    },
                    "out_html": {
                        "type": "string",
                        "description": "Optional file path where the interactive A2UI HTML card should be written when required objects are missing.",
                    },
                    "session_id": _session_id_schema(),
                },
                "required": [],
            },
        },
        {
            "name": "open_oase_mission_control",
            "description": (
                "Open the Hybrid B + C `oase` Mission Control & Scientific Storyline interactive workspace "
                "(SEP-1865 MCP App in the side pane, global sidebar, or conversation). Displays the 5-state "
                "Agent Roster, stage/work-order Scientific Storyline with provenance chips, pinned Gate/Alert "
                "Attention Banner with optimistic-locking signed decisions, Bit-Exact Verbatim SHA-256 drawer, "
                "Layer-0 WebDAV Artifact viewer, and live `events.ndjson` Range tail."
            ),
            "annotations": {"readOnlyHint": True},
            "_meta": {
                "ui": {"resourceUri": MISSION_CONTROL_RESOURCE_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "oase Mission Control"},
                        {"type": "global", "title": "oase Mission Control"},
                    ]
                },
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": (
                            "Optional Scion Hub project UUID or name/slug (auto-selects bound session "
                            "project or first active project when launched with `{}`)."
                        ),
                    },
                    "program_slug": {
                        "type": "string",
                        "description": "Optional campaign directory slug under `/workspace/`.",
                    },
                    "include_a2ui": {
                        "type": "boolean",
                        "description": "If true, also embeds native A2UI v0.9 surface messages in `structuredContent.a2ui_v09`.",
                    },
                    "session_id": _session_id_schema(),
                },
                "required": [],
            },
        },
        {
            "name": "oase_mission_snapshot",
            "description": (
                "APP_ONLY zero-LLM-token live snapshot fetcher for `oase` Mission Control "
                "(concurrent Hub `/projects`, `/agents`, `/messages`, and WebDAV `Range: bytes=-16384` tail)."
            ),
            "annotations": {"readOnlyHint": True},
            "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "Optional Scion Hub project UUID or slug.",
                    },
                    "program_slug": {
                        "type": "string",
                        "description": "Optional campaign slug under `/workspace/`.",
                    },
                    "include_a2ui": {
                        "type": "boolean",
                        "description": "Optional A2UI v0.9 inclusion flag.",
                    },
                    "session_id": _session_id_schema(),
                },
                "required": [],
            },
        },
        {
            "name": "oase_mission_action",
            "description": (
                "APP_ONLY Mission Control action dispatcher: signed `gate_decision` (`APPROVE|REVISE|DEFER` "
                "locked to `sha256_verbatim`), `draft_sign_off`, `approve_advance_gate`, `request_revision`, "
                "`ask_science_lead`, `address_waiting_item`, `address_alert_item`, `export_bench_package`, "
                "`sync_to_eln_draft`, `@agent` `steer_agent`, and Layer-0 WebDAV `read_artifact`."
            ),
            "annotations": {"readOnlyHint": False},
            "_meta": {"ui": {"visibility": ["app"]}},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "gate_decision",
                            "draft_sign_off",
                            "steer_agent",
                            "read_artifact",
                            "approve_advance_gate",
                            "request_revision",
                            "ask_science_lead",
                            "export_bench_package",
                            "sync_to_eln_draft",
                            "address_waiting_item",
                            "address_alert_item",
                            "inspect_agent_logs",
                            "post_peer_review",
                            "cosign_stage_gate",
                            "assign_scientist_handoff",
                            "resolve_scientist_handoff",
                            "post_scientist_note",
                            "submit_wetlab_result",
                            "export_scientist_audit_trail",
                            "answer_scion_decision",
                            "dismiss_scion_decision",
                            "kickoff_campaign",
                            "add_project_member",
                            "update_project_member_role",
                            "remove_project_member",
                        ],
                        "description": "Action kind to execute.",
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Target Scion Hub project UUID or slug.",
                    },
                    "project_name": {
                        "type": "string",
                        "description": "Optional new project name/slug (for admin-only `kickoff_campaign`).",
                    },
                    "program_slug": {
                        "type": "string",
                        "description": "Optional campaign slug under `/workspace/`.",
                    },
                    "directive": {
                        "type": "string",
                        "description": "Scientific campaign directive (required for admin-only `kickoff_campaign`).",
                    },
                    "goal": {
                        "type": "string",
                        "description": "Optional scientific goal summary (for `kickoff_campaign`).",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional biological target symbol (for `kickoff_campaign`).",
                    },
                    "indication": {
                        "type": "string",
                        "description": "Optional disease/indication (for `kickoff_campaign`).",
                    },
                    "modality": {
                        "type": "string",
                        "description": "Optional therapeutic modality (for `kickoff_campaign`).",
                    },
                    "principal_id": {
                        "type": "string",
                        "description": "Member email or user UUID (for `add_project_member`).",
                    },
                    "principal_type": {
                        "type": "string",
                        "description": "Principal type, default 'user' (for `add_project_member`).",
                    },
                    "role_name": {
                        "type": "string",
                        "description": "Project role name: 'project-member', 'project-admin', or 'project-owner' (for member management).",
                    },
                    "role_definition_id": {
                        "type": "string",
                        "description": "Optional dynamic Hub role definition UUID (resolved from `role_name` if omitted).",
                    },
                    "binding_id": {
                        "type": "string",
                        "description": "Project member binding UUID (for `update_project_member_role` / `remove_project_member`).",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Target agent slug (for `gate_decision`, `steer_agent`, `request_revision`, `ask_science_lead`, `address_waiting_item`, or `address_alert_item`).",
                    },
                    "recipient": {
                        "type": "string",
                        "description": "Alias for `agent` (for `address_waiting_item`, `address_alert_item`, `steer_agent`, etc.).",
                    },
                    "resolution": {
                        "type": "string",
                        "enum": [
                            "approve_continue",
                            "respond",
                            "resolve",
                            "retry",
                            "escalate",
                        ],
                        "description": "Resolution action (`approve_continue` for `address_waiting_item`; `resolve|retry|escalate` for `address_alert_item`).",
                    },
                    "work_order_id": {
                        "type": "string",
                        "description": "Work order ID (required for `gate_decision`).",
                    },
                    "stage_id": {
                        "type": "string",
                        "description": "Operating-plan stage identifier (for `approve_advance_gate` / `request_revision`).",
                    },
                    "role": {
                        "type": "string",
                        "description": (
                            "Optional caller gate-signing role selector. Must match a role verified "
                            "for the authenticated principal via `[signoff_roles]` in config.toml or "
                            "Scion Hub RBAC; unverified roles are rejected fail-closed."
                        ),
                    },
                    "plan_path": {
                        "type": "string",
                        "description": "Optional local operating-plan JSON path for `approve_advance_gate`.",
                    },
                    "decision": {
                        "type": "string",
                        "enum": ["APPROVE", "REVISE", "DEFER", "REJECT"],
                        "description": "Gate or draft sign-off decision code.",
                    },
                    "sha256_verbatim": {
                        "type": "string",
                        "description": "64-hex SHA-256 lock of the verbatim gate message (required for `gate_decision`).",
                    },
                    "receipt_path": {
                        "type": "string",
                        "description": "Path to a local `.receipt.json` file (required for `draft_sign_off`).",
                    },
                    "receipt_id": {
                        "type": "string",
                        "description": "Optional DraftStagingReceipt ID for `draft_sign_off`.",
                    },
                    "payload_sha256": {
                        "type": "string",
                        "description": "64-hex SHA-256 lock of the staged draft payload (required for `draft_sign_off`).",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Sponsor rationale note.",
                    },
                    "note": {
                        "type": "string",
                        "description": "Revision note or rationale (for `request_revision`).",
                    },
                    "question": {
                        "type": "string",
                        "description": "Question text (for `ask_science_lead`).",
                    },
                    "message": {
                        "type": "string",
                        "description": "Steering message text (<10 KB, for `steer_agent`).",
                    },
                    "campaign_dir": {
                        "type": "string",
                        "description": "Local campaign directory (for `export_bench_package` or `sync_to_eln_draft`).",
                    },
                    "out_path": {
                        "type": "string",
                        "description": "Optional output archive path (for `export_bench_package`).",
                    },
                    "audit_dir": {
                        "type": "string",
                        "description": "Optional audit directory (for `export_bench_package`).",
                    },
                    "campaign_id": {
                        "type": "string",
                        "description": "Optional campaign ID label (for `export_bench_package`).",
                    },
                    "archive_format": {
                        "type": "string",
                        "enum": ["tar.gz", "dir"],
                        "description": "Archive format for `export_bench_package`.",
                    },
                    "input_path": {
                        "type": "string",
                        "description": "Optional source file path to stage (for `sync_to_eln_draft`).",
                    },
                    "sop_markdown": {
                        "type": "string",
                        "description": "Experiment SOP Markdown to stage as a governed ELN draft (for `sync_to_eln_draft`).",
                    },
                    "target_system": {
                        "type": "string",
                        "description": "Target ELN/LIMS system identifier (for `sync_to_eln_draft`).",
                    },
                    "eln_target": {
                        "type": "string",
                        "description": "Alias for `target_system` in `sync_to_eln_draft`.",
                    },
                    "target_path_or_uri": {
                        "type": "string",
                        "description": "Optional target URI for `sync_to_eln_draft`.",
                    },
                    "draft_format": {
                        "type": "string",
                        "description": "Optional draft format for `sync_to_eln_draft`.",
                    },
                    "evidence_lock_path": {
                        "type": "string",
                        "description": "Optional evidence lock JSON path for `sync_to_eln_draft`.",
                    },
                    "staging_dir": {
                        "type": "string",
                        "description": "Optional staging directory override for `sync_to_eln_draft`.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Relative WebDAV `/workspace/` file path (for `read_artifact`).",
                    },
                    "toc_only": {"type": "boolean"},
                    "section": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "tail_lines": {"type": "integer"},
                    "max_chars": {"type": "integer"},
                    "row_id": {
                        "type": "string",
                        "description": "Scion decision row ID (for `answer_scion_decision`).",
                    },
                    "choice_id": {
                        "type": "string",
                        "description": "Selected choice ID (for `answer_scion_decision`).",
                    },
                    "other_text": {
                        "type": "string",
                        "description": "Optional free-text response when 'other' is enabled (for `answer_scion_decision`).",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "description": "Optional idempotency key for Scion decision actions (UUID generated if omitted).",
                    },
                    "surface": {
                        "type": "string",
                        "description": "Originating surface identifier for Scion decision actions (default 'inbox').",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Scion decision prompt message ID (for `dismiss_scion_decision`).",
                    },
                    "decision_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Decision row IDs to dismiss (for `dismiss_scion_decision`).",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for dismissing stale decisions (for `dismiss_scion_decision`).",
                    },
                    "tail": {
                        "type": "integer",
                        "description": "Number of log lines to fetch from the end (for `inspect_agent_logs`).",
                    },
                    "service_account_email": {
                        "type": "string",
                        "description": "Optional GCP service account email (for `kickoff_campaign`).",
                    },
                    "gcp_project_id": {
                        "type": "string",
                        "description": "Optional GCP project ID for service account registration (for `kickoff_campaign`).",
                    },
                    "default_harness_config": {
                        "type": "string",
                        "description": "Optional default harness config (for `kickoff_campaign`).",
                    },
                    "default_model": {
                        "type": "string",
                        "description": "Optional default model tier or ID (for `kickoff_campaign`).",
                    },
                    "sponsor_gate_policy": {
                        "type": "string",
                        "description": "Optional sponsor gate policy (for `kickoff_campaign`).",
                    },
                    "seed_mode": {
                        "type": "string",
                        "description": "Optional seed mode (for `kickoff_campaign`).",
                    },
                    "stage_entry_point": {
                        "type": "string",
                        "description": "Optional stage entry point ('stage0_hypex', 'stage0_verification', 'stage1_direct', for `kickoff_campaign`).",
                    },
                    "campaign_seed": {
                        "type": "object",
                        "description": "Optional validated campaign seed object (for `kickoff_campaign`).",
                    },
                    "seed_file": {
                        "type": "string",
                        "description": "Optional local path to a campaign-seed.json file (for `kickoff_campaign`).",
                    },
                    "members": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional member emails to add on `kickoff_campaign`.",
                    },
                    "target_ref": {
                        "type": "string",
                        "description": "Artifact, finding, or work-order reference (for `assign_scientist_handoff`).",
                    },
                    "target_kind": {
                        "type": "string",
                        "description": "Peer review target kind (e.g. 'work_order', 'decision', 'artifact', for `post_peer_review`).",
                    },
                    "target_id": {
                        "type": "string",
                        "description": "Peer review target identifier (for `post_peer_review`).",
                    },
                    "decision_id": {
                        "type": "string",
                        "description": "Optional decision ID fallback target (for `post_peer_review`).",
                    },
                    "stance": {
                        "type": "string",
                        "enum": ["COMMENT", "CONCUR", "REQUEST_CHANGES"],
                        "description": "Peer review stance (for `post_peer_review`).",
                    },
                    "notify_agent": {
                        "type": "boolean",
                        "description": "Whether to notify the target OASE agent after recording the peer review (for `post_peer_review`).",
                    },
                    "comment": {
                        "type": "string",
                        "description": "Peer review comment body alias (for `post_peer_review`).",
                    },
                    "stage_name": {
                        "type": "string",
                        "description": "Human-readable stage name (for `cosign_stage_gate`).",
                    },
                    "cosign_action": {
                        "type": "string",
                        "enum": ["SIGN", "DISSENT", "REQUEST_COSIGN"],
                        "description": "Cosign gate vote action (for `cosign_stage_gate`).",
                    },
                    "actor_role": {
                        "type": "string",
                        "description": (
                            "Optional scientist role selector (for `cosign_stage_gate`). Must match "
                            "a role verified for the authenticated principal via `[signoff_roles]` in "
                            "config.toml or Scion Hub RBAC; unverified roles are rejected fail-closed."
                        ),
                    },
                    "required_roles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Required sign-off roles (for `cosign_stage_gate`).",
                    },
                    "quorum_min": {
                        "type": "integer",
                        "description": "Minimum co-signers for quorum (for `cosign_stage_gate`).",
                    },
                    "requested_colleague": {
                        "type": "string",
                        "description": "Colleague principal when requesting cosign (for `cosign_stage_gate`).",
                    },
                    "to_scientist": {
                        "type": "string",
                        "description": "Assignee scientist email or @handle (for `assign_scientist_handoff`).",
                    },
                    "handoff_id": {
                        "type": "string",
                        "description": "Scientist handoff ID (for `resolve_scientist_handoff`).",
                    },
                    "priority": {
                        "type": "string",
                        "enum": ["NORMAL", "URGENT"],
                        "description": "Handoff priority (for `assign_scientist_handoff`).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["ACKNOWLEDGED", "RESOLVED"],
                        "description": "Target handoff transition status (for `resolve_scientist_handoff`; `OPEN` is not permitted).",
                    },
                    "resolution_note": {
                        "type": "string",
                        "description": "Resolution summary (for `resolve_scientist_handoff`).",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Discussion topic (for `post_scientist_note`).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Scientist note or peer review body text (for `post_scientist_note` / `post_peer_review`).",
                    },
                    "promote_to_agent": {
                        "type": "string",
                        "description": "Optional agent slug to dispatch a consensus note to (for `post_scientist_note`).",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Uploaded wet-lab readout filename (for `submit_wetlab_result`).",
                    },
                    "payload_text": {
                        "type": "string",
                        "description": "Inline wet-lab readout content (CSV/JSON/TSV/Markdown, for `submit_wetlab_result`).",
                    },
                    "content": {
                        "type": "string",
                        "description": "Alias for `payload_text` (for `submit_wetlab_result`).",
                    },
                    "assay_name": {
                        "type": "string",
                        "description": "Wet-lab assay name (for `submit_wetlab_result`).",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Summary of wet-lab submission (for `submit_wetlab_result`).",
                    },
                    "resume_agents": {
                        "type": "boolean",
                        "description": "Whether to notify OASE agents to resume on wet-lab upload (for `submit_wetlab_result`).",
                    },
                    "scientist": {
                        "type": "string",
                        "description": "Optional scientist principal/email/@handle filter (for `export_scientist_audit_trail`).",
                    },
                    "session_id": _session_id_schema(),
                },
                "required": ["action"],
            },
        },
    ]


TOOLS: list[dict[str, Any]] = get_tool_definitions()
SCION_TOOL_NAMES: tuple[str, ...] = tuple(str(t["name"]) for t in TOOLS)
