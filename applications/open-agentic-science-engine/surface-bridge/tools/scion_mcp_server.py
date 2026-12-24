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

"""Host-side MCP stdio and HTTP server for OASE (Open Agentic Science Engine) Scion Hub (`scion`).

Thin facade and executable entrypoint backed by modular components in ``tools/mcp_server/``:
- :mod:`tools.mcp_server.session_store` (session bindings, project resolution, local path confinement)
- :mod:`tools.mcp_server.hub_dav` (Hub auth, direct HTTPS/REST, WebDAV helpers & core tools)
- :mod:`tools.mcp_server.inbound_relay` (inbound message polling & wakeup delivery)
- :mod:`tools.mcp_server.project_bootstrap` (project creation, SA/template/seed setup, campaign bootstrap)
- :mod:`tools.mcp_server.mission_snapshot` (concurrent Mission Control snapshot gatherers)
- :mod:`tools.mcp_server.mission_actions` (Mission Control action handler dispatch table)
- :mod:`tools.mcp_server.tool_schemas` (MCP JSON Schema definitions & canonical tool name list)
- :mod:`tools.mcp_server.transport` (JSON-RPC 2.0 dispatcher, stdio, Streamable HTTP, self-test)
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)


def _load_path_bootstrap() -> Any:
    cached = sys.modules.get("tools.mcp_server._path_bootstrap") or sys.modules.get(
        "_oase_path_bootstrap"
    )
    if cached is not None:
        return cached
    for rel in (
        ("tools", "mcp_server", "_path_bootstrap.py"),
        ("mcp_server", "_path_bootstrap.py"),
    ):
        cand = os.path.join(_SCRIPT_DIR, *rel)
        if os.path.isfile(cand):
            spec = importlib.util.spec_from_file_location("_oase_path_bootstrap", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return sys.modules.setdefault("_oase_path_bootstrap", mod)
    return importlib.import_module("tools.mcp_server._path_bootstrap")


_PATH_BOOTSTRAP = _load_path_bootstrap()
_is_safe_env_scicore_dir = _PATH_BOOTSTRAP.is_safe_env_scicore_dir
_sys_path_insert_index_before_site = _PATH_BOOTSTRAP.sys_path_insert_index_before_site


def _bootstrap_bridge_sys_path() -> None:
    _PATH_BOOTSTRAP.bootstrap_bridge_sys_path(_SCRIPT_DIR, _REPO_ROOT)


_bootstrap_bridge_sys_path()

sys.modules.setdefault("tools.scion_mcp_server", sys.modules[__name__])

from tools.mcp_server.hub_dav import (  # noqa: E402, F401
    _DAV_META_CACHE,
    _DAV_READ_CACHE,
    _DAV_READ_CACHE_LOCK,
    _DAV_READ_CACHE_MAXSIZE,
    _DAV_READ_CACHE_TTL_S,
    _DEFAULT_RUN_SCION,
    _TOKEN_REFRESH_LOCK,
    _credentials_path,
    _dav_append_ndjson,
    _dav_cache_dir,
    _dav_cache_lru_get,
    _dav_cache_lru_put,
    _dav_cache_paths,
    _dav_get,
    _dav_mkcol,
    _dav_mkcol_recursive,
    _dav_put,
    _dav_url,
    _decision_log_rel,
    _direct_body,
    _direct_https_answer,
    _direct_https_request,
    _ensure_host_env,
    _ensure_hub_token,
    _ensure_hub_token_locked,
    _extract_markdown_toc,
    _fetch_collaboration_bundle_optional,
    _fetch_dav_body,
    _fetch_dav_body_meta,
    _gcloud_bin,
    _has_scion_cli,
    _hub_rest_create_agent,
    _hub_rest_status_payload,
    _hub_transport,
    _is_transient_status,
    _liability_tracker_rel,
    _run_scion,
    _scion_bin,
    _sso_http,
    _sso_http_status,
    _stage_dav_file_locally,
    _tool_agent_logs,
    _tool_dav_list,
    _tool_dav_read,
    _tool_dde_finding,
    _tool_decision_log,
    _tool_get_messages,
    _tool_hub_status,
    _tool_list_agents,
    _tool_list_conversations,
    _tool_list_projects,
    _tool_request_work_order,
    _tool_send_message,
    _tool_start_agent,
    _use_scion_cli,
)
from tools.mcp_server.inbound_relay import (  # noqa: E402, F401
    _deliver_inbound_to_surface,
    _extract_dm_agent_tokens,
    _iso_ts_gt,
    _iso_ts_lte,
    _iso_ts_sort_key,
    _parse_iso_utc,
    _save_inbound_relay_ledger,
    format_inbound_oase_wakeup,
    poll_inbound_oase_messages,
)
from tools.mcp_server.mission_actions import (  # noqa: E402, F401
    _MISSION_ACTION_HANDLERS,
    _tool_oase_mission_action,
)
from tools.mcp_server.mission_snapshot import (  # noqa: E402, F401
    _build_scion_decision_error_response,
    _collect_mission_control_snapshot,
    _dav_propfind_entries_optional,
    _enforce_snapshot_budget,
    _extract_auth_me_role,
    _fetch_admin_roles_optional,
    _fetch_auth_me_optional,
    _fetch_dav_artifacts_and_sop_optional,
    _fetch_decision_log_entries_optional,
    _fetch_events_ndjson_tail_lines,
    _fetch_liability_tracker_md_optional,
    _fetch_project_members_optional,
    _fetch_scion_decisions_optional,
    _fetch_work_order_docs_optional,
    _format_mission_control_summary_text,
    _load_mission_control_html,
    _materialize_dav_bench_dir,
    _normalize_wo_status,
    _persist_latest_snapshot_for_sidecar,
    _probe_project_program_slug_optional,
    _require_member_management_access,
    _require_oase_admin,
    _resolve_authenticated_user_email,
    _resolve_project_role_uuid,
    _tool_oase_mission_snapshot,
    _tool_open_oase_mission_control,
    get_resource_definitions,
)
from tools.mcp_server.project_bootstrap import (  # noqa: E402, F401
    ALL_OASE_TEMPLATES,
    CRITICAL_OASE_TEMPLATES,
    DEFAULT_OASE_TEMPLATE_SOURCE_URLS,
    DEFAULT_SCION_AGENT_MODEL,
    DEFAULT_SCION_HARNESS_CONFIG,
    TRUSTED_OASE_TEMPLATE_SOURCE_PREFIXES,
    _configure_project_service_account,
    _default_scion_service_account_email,
    _default_scion_service_account_gcp_project,
    _ensure_project_members,
    _ensure_project_oase_templates,
    _ensure_project_shared_dirs,
    _extract_shared_dir_names,
    _extract_template_names,
    _infer_gcp_project_from_sa_email,
    _normalize_members_arg,
    _raise_a2ui_input_required,
    _safe_hub_url,
    _slugify_project_ref,
    _stage_campaign_seed_webdav,
    _tool_bootstrap_campaign,
    _tool_create_project,
    _validate_template_source_url,
    _verify_controller_template,
)
from tools.mcp_server.session_store import (  # noqa: E402, F401
    _PROJECT_CTRL_FLAVOR_CACHE,
    _PROJECT_CTRL_FLAVOR_LOCK,
    _PROJECTS_LIST_CACHE,
    _PROJECTS_LIST_CACHE_LOCK,
    _RESOLVED_PROJECT_NAMES,
    _SESSION_BINDINGS,
    _SESSION_RAW_IO_CACHE,
    _SESSION_RAW_IO_CACHE_LOCK,
    AUTH_TOKEN_S,
    INBOUND_SESSION_STALE_AFTER_S,
    LOCAL_SERVICE_S,
    MISSION_CONTROL_MIME_TYPE,
    MISSION_CONTROL_RESOURCE_URI,
    PROTOCOL_VERSION,
    SERVER_NAME,
    SERVER_VERSION,
    SERVICE_CALL_S,
    VALID_GATE_DECISIONS,
    OaseInitiationInputRequiredError,
    _allowed_local_root_pairs,
    _allowed_local_roots,
    _collect_local_staged_drafts,
    _dav_staged_cache_dir,
    _dde_client_module,
    _detect_session_surface,
    _economics_ledger,
    _ensure_project_scion_dir,
    _env_seconds,
    _home_dir,
    _hub_url,
    _infer_session_id_from_db,
    _oase_client_module,
    _populate_projects_cache,
    _resolve_allowed_local_path,
    _resolve_project_id,
    _resolve_session_id,
    _resolve_session_program_slug,
    _resolve_session_project_id,
    _safe_parse_xml,
    _sanitize_local_token,
    _scicore_module,
    _scion_cwd,
    _session_state_dir,
    _session_state_file,
    _validate_cli_identifier,
    _validate_gateway_url,
    _validate_git_url,
    bind_session_project,
    get_session_binding,
    reset_session_bindings,
)
from tools.mcp_server.tool_schemas import (  # noqa: E402, F401
    SCION_TOOL_NAMES,
    TOOLS,
    _project_id_schema,
    _session_id_schema,
    get_tool_definitions,
)
from tools.mcp_server.transport import (  # noqa: E402, F401
    TOOL_HANDLERS,
    _default_http_token_file,
    _run_self_test_body,
    create_mcp_http_server,
    ensure_http_bearer_token,
    handle_tool_call,
    main,
    process_mcp_request,
    run_http_server,
    run_self_test,
    run_stdio_server,
)

__all__ = [
    "MISSION_CONTROL_MIME_TYPE",
    "MISSION_CONTROL_RESOURCE_URI",
    "PROTOCOL_VERSION",
    "SCION_TOOL_NAMES",
    "SERVER_NAME",
    "SERVER_VERSION",
    "TOOLS",
    "TOOL_HANDLERS",
    "OaseInitiationInputRequiredError",
    "Path",
    "bind_session_project",
    "create_mcp_http_server",
    "ensure_http_bearer_token",
    "format_inbound_oase_wakeup",
    "get_resource_definitions",
    "get_session_binding",
    "get_tool_definitions",
    "handle_tool_call",
    "main",
    "poll_inbound_oase_messages",
    "process_mcp_request",
    "reset_session_bindings",
    "run_http_server",
    "run_self_test",
    "run_stdio_server",
]

if __name__ == "__main__":
    raise SystemExit(main())
