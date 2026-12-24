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

"""Mission Control action handlers and dispatch table (`oase_mission_action`)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tools.mcp_server.hub_dav import (
    NdjsonIntegrityError,
    _dav_append_ndjson,
    _dav_compare_and_append_ndjson,
    _dav_mkcol_recursive,
    _dav_put,
    _dav_read_ndjson,
    _dav_url,
    _fetch_collaboration_bundle_optional,
    _sso_http_status,
    _tool_agent_logs,
    _tool_dav_read,
    _tool_send_message,
)
from tools.mcp_server.mission_snapshot import (
    _build_scion_decision_error_response,
    _collect_mission_control_snapshot,
    _fetch_dav_artifacts_and_sop_optional,
    _fetch_decision_log_entries_optional,
    _materialize_dav_bench_dir,
    _probe_project_program_slug_optional,
    _require_member_management_access,
    _require_oase_admin,
    _resolve_authenticated_user_email,
    _resolve_project_role_uuid,
    _resolve_verified_caller_roles,
)
from tools.mcp_server.project_bootstrap import (
    _slugify_project_ref,
    _tool_bootstrap_campaign,
    _tool_create_project,
)
from tools.mcp_server.session_store import (
    _SHA256_HEX_RE,
    _UUID_RE,
    VALID_GATE_DECISIONS,
    _dde_client_module,
    _home_dir,
    _hub_url,
    _is_safe_project_id,
    _resolve_allowed_local_path,
    _resolve_project_id,
    _resolve_session_project_id,
    _scicore_module,
    get_session_binding,
)

_ACTION_ALIASES: dict[str, str] = {
    "approve_needs_you_item": "approve_advance_gate",
    "request_revision_item": "request_revision",
    "sync_to_lab_notebook": "sync_to_eln_draft",
}

_HUB_GATE_SIGNOFF_ROLES: frozenset[str] = frozenset(
    {"admin", "project-owner", "project-admin"}
)


def _select_gate_signoff_role(
    eligible_roles: Sequence[str],
    *,
    requested_role: str,
    stage_id: str,
) -> str:
    if requested_role:
        by_lower = {r.lower(): r for r in eligible_roles}
        matched = by_lower.get(requested_role.lower())
    else:
        matched = eligible_roles[0] if eligible_roles else None
    if matched is None:
        raise PermissionError(
            f"UNAUTHORIZED_SIGNOFF_ROLE: authenticated principal is not "
            f"authorized to sign off stage {stage_id!r}."
        )
    return matched


def _validate_plan_project_id(
    plan_data: dict[str, Any],
    plan_p: Path,
    args: dict[str, Any],
) -> str | None:
    """Validates `plan_data['project_id']` against session/caller bindings.

    Only a `project_id` embedded inside `plan_data` itself is authoritative for
    project-scoped Hub RBAC roles; never fall back to a caller-selectable chat
    session binding on an unbound local operating plan.
    """
    raw_plan_pid = plan_data.get("project_id")
    if raw_plan_pid is None or (
        isinstance(raw_plan_pid, str) and not raw_plan_pid.strip()
    ):
        plan_pid = None
    elif isinstance(raw_plan_pid, str):
        plan_pid = raw_plan_pid.strip()
        if not _is_safe_project_id(plan_pid):
            raise ValueError(
                f"Invalid `project_id` in operating plan {plan_p}: {plan_pid!r}"
            )
    else:
        raise ValueError(
            f"Invalid `project_id` in operating plan {plan_p}: expected string."
        )

    raw_pid = str(args.get("project_id") or args.get("project_name") or "").strip()
    if not plan_pid and not raw_pid:
        return None

    explicit_sid = str(args.get("session_id") or args.get("_session_id") or "").strip()
    bound = get_session_binding(explicit_sid or None, args=args)
    bound_pid = (
        str(bound.get("project_id") or "").strip()
        if isinstance(bound, dict) and bound.get("project_id")
        else None
    )
    if plan_pid and bound_pid and plan_pid != bound_pid:
        raise ValueError(
            f"SESSION_PROJECT_LOCKED: operating plan project {plan_pid!r} conflicts "
            f"with bound session project {bound_pid!r}."
        )
    resolved_bound_pid: str | None = None
    if raw_pid and bound_pid:
        resolved_bound_pid = _resolve_session_project_id(args, bind=False)
    if raw_pid and plan_pid and raw_pid != plan_pid and resolved_bound_pid != plan_pid:
        if _UUID_RE.match(raw_pid):
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: caller project_id {raw_pid!r} conflicts "
                f"with operating plan project_id {plan_pid!r}."
            )
        try:
            resolved_raw_pid = _resolve_project_id(raw_pid)
        except Exception as exc:
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: caller project reference {raw_pid!r} "
                f"could not be verified against operating plan project_id {plan_pid!r}."
            ) from exc
        if resolved_raw_pid != plan_pid:
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: caller project {raw_pid!r} ({resolved_raw_pid!r}) "
                f"conflicts with operating plan project_id {plan_pid!r}."
            )
    return plan_pid


def _resolve_action_project_context(args: dict[str, Any]) -> tuple[str, str]:
    raw_pid = str(args.get("project_id") or args.get("project_name") or "").strip()
    explicit_sid = str(args.get("session_id") or args.get("_session_id") or "").strip()
    if explicit_sid:
        resolved_pid = _resolve_session_project_id(args)
        effective_sid = explicit_sid
    else:
        if not raw_pid:
            bound = get_session_binding()
            if bound and bound.get("project_id"):
                resolved_pid = str(bound["project_id"])
            else:
                raise ValueError("`project_id` is required for `oase_mission_action`.")
        else:
            resolved_pid = _resolve_project_id(raw_pid)
        effective_sid = f"mc-ui-{resolved_pid}"
    return resolved_pid, effective_sid


def _action_kickoff_campaign(args: dict[str, Any], action: str) -> dict[str, Any]:
    hub_url = _hub_url().rstrip("/")
    rbac_err = _require_oase_admin(hub_url, "kickoff_campaign")
    if rbac_err is not None:
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(rbac_err, indent=2)}],
            "structuredContent": rbac_err,
        }
    directive = str(
        args.get("directive") or args.get("program_directive") or ""
    ).strip()
    if not directive:
        raise ValueError(
            "`directive` (or `program_directive`) is required for `action='kickoff_campaign'`."
        )
    project_name = str(args.get("project_name") or "").strip()
    project_id_arg = str(args.get("project_id") or "").strip()
    program_slug = str(args.get("program_slug") or "").strip().strip("/")
    kickoff_sid = (
        str(args.get("session_id") or args.get("_session_id") or "").strip()
        or f"mc-kickoff-{secrets.token_hex(4)}"
    )

    created_project_parsed: dict[str, Any] | None = None
    target_project_id = project_id_arg
    if project_name and not target_project_id:
        create_args: dict[str, Any] = {
            "project_name": project_name,
            "slug": project_name,
            "session_id": kickoff_sid,
        }
        for opt_k in (
            "service_account_email",
            "gcp_project_id",
            "default_harness_config",
            "default_model",
            "members",
        ):
            if args.get(opt_k) is not None:
                create_args[opt_k] = args[opt_k]
        created_raw = _tool_create_project(create_args)
        try:
            created_project_parsed = json.loads(created_raw)
        except ValueError:
            created_project_parsed = {"raw": created_raw}
        if isinstance(created_project_parsed, dict):
            target_project_id = str(
                created_project_parsed.get("project_id")
                or (created_project_parsed.get("project") or {}).get("id")
                or created_project_parsed.get("id")
                or ""
            ).strip()

    if not target_project_id:
        bound = get_session_binding(args.get("session_id"))
        if bound and bound.get("project_id"):
            target_project_id = str(bound["project_id"])
    if not target_project_id:
        raise ValueError(
            "`project_id` or `project_name` is required for `action='kickoff_campaign'`."
        )

    boot_args: dict[str, Any] = {
        "project_id": target_project_id,
        "program_slug": program_slug
        or _slugify_project_ref(project_name or target_project_id),
        "program_directive": directive,
        "session_id": kickoff_sid,
    }
    if project_name:
        boot_args["project_name"] = project_name
    for opt_k in (
        "goal",
        "target",
        "indication",
        "modality",
        "sponsor_gate_policy",
        "seed_mode",
        "stage_entry_point",
        "campaign_seed",
        "seed_file",
    ):
        if args.get(opt_k) is not None and str(args.get(opt_k) or "").strip():
            boot_args[opt_k] = args[opt_k]

    boot_raw = _tool_bootstrap_campaign(boot_args)
    try:
        boot_parsed = json.loads(boot_raw)
    except ValueError:
        boot_parsed = {"raw": boot_raw}

    final_pid = (
        str(boot_parsed.get("project_id") or "").strip()
        if isinstance(boot_parsed, dict)
        else ""
    ) or target_project_id
    final_slug = (
        str(boot_parsed.get("program_slug") or "").strip()
        if isinstance(boot_parsed, dict)
        else ""
    ) or boot_args["program_slug"]

    refreshed_snapshot: dict[str, Any] | None = None
    try:
        refreshed_snapshot = _collect_mission_control_snapshot(
            {"project_id": final_pid, "program_slug": final_slug},
            allow_unreachable_empty_launch=False,
        )
    except Exception:
        refreshed_snapshot = None

    result_struct: dict[str, Any] = {
        "ok": True,
        "status": "CAMPAIGN_KICKOFF_STARTED",
        "action": "kickoff_campaign",
        "project_id": final_pid,
        "project_name": project_name or None,
        "program_slug": final_slug,
        "directive": directive,
        "created_project": created_project_parsed,
        "bootstrap": boot_parsed,
    }
    if refreshed_snapshot is not None:
        result_struct["snapshot"] = refreshed_snapshot
    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_answer_scion_decision(args: dict[str, Any], action: str) -> dict[str, Any]:
    row_id = str(args.get("row_id") or "").strip()
    if (
        not row_id
        or "/" in row_id
        or "\\" in row_id
        or ".." in row_id
        or "\x00" in row_id
    ):
        raise ValueError(
            "`row_id` is required and must be a valid decision row ID for `action='answer_scion_decision'`."
        )
    choice_id = str(args.get("choice_id") or "").strip()
    if not choice_id:
        raise ValueError(
            "`choice_id` is required for `action='answer_scion_decision'`."
        )
    other_text = str(args.get("other_text") or "").strip()
    idempotency_key = str(args.get("idempotency_key") or "").strip() or str(
        uuid.uuid4()
    )
    surface = str(args.get("surface") or "inbox").strip() or "inbox"

    req_body: dict[str, Any] = {
        "choice_id": choice_id,
        "idempotency_key": idempotency_key,
        "surface": surface,
    }
    if other_text:
        req_body["other_text"] = other_text

    hub_url = _hub_url().rstrip("/")
    post_url = (
        f"{hub_url}/api/v1/decisions/{urllib.parse.quote(row_id, safe='')}/answer"
    )
    status, resp_body = _sso_http_status(
        post_url,
        method="POST",
        headers=["Content-Type: application/json"],
        data=json.dumps(req_body),
    )
    if status is None or status < 200 or status >= 300:
        return _build_scion_decision_error_response(status, resp_body, action)

    parsed_resp: dict[str, Any] = {}
    if resp_body and resp_body.strip():
        try:
            obj = json.loads(resp_body)
            if isinstance(obj, dict):
                parsed_resp = obj
        except ValueError:
            parsed_resp = {}

    refreshed_snapshot: dict[str, Any] | None = None
    if (
        str(args.get("project_id") or args.get("project_name") or "").strip()
        or get_session_binding()
    ):
        try:
            refreshed_snapshot = _collect_mission_control_snapshot(
                args, allow_unreachable_empty_launch=False
            )
        except Exception:
            refreshed_snapshot = None

    result_struct: dict[str, Any] = {
        "ok": True,
        "status": "SCION_DECISION_ANSWERED",
        "action": "answer_scion_decision",
        "http_status": status,
        "row_id": row_id,
        "choice_id": choice_id,
        "other_text": other_text or None,
        "idempotency_key": idempotency_key,
        "surface": surface,
        "decision": parsed_resp.get("decision"),
        "response_message_id": parsed_resp.get("responseMessageId"),
        "replayed": bool(parsed_resp.get("replayed", False)),
        "response": parsed_resp,
    }
    if refreshed_snapshot is not None:
        result_struct["snapshot"] = refreshed_snapshot
    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_dismiss_scion_decision(args: dict[str, Any], action: str) -> dict[str, Any]:
    message_id = str(args.get("message_id") or "").strip()
    if (
        not message_id
        or "/" in message_id
        or "\\" in message_id
        or ".." in message_id
        or "\x00" in message_id
    ):
        raise ValueError(
            "`message_id` is required and must be a valid prompt message ID for `action='dismiss_scion_decision'`."
        )
    raw_dids = args.get("decision_ids")
    if isinstance(raw_dids, str):
        decision_ids = [x.strip() for x in raw_dids.split(",") if x.strip()]
    elif isinstance(raw_dids, list):
        decision_ids = [str(x).strip() for x in raw_dids if str(x or "").strip()]
    else:
        decision_ids = []
    if not decision_ids:
        raise ValueError(
            "`decision_ids` (non-empty list of decision row IDs) is required for `action='dismiss_scion_decision'`."
        )
    reason = str(args.get("reason") or "").strip()
    idempotency_key = str(args.get("idempotency_key") or "").strip() or str(
        uuid.uuid4()
    )
    surface = str(args.get("surface") or "inbox").strip() or "inbox"

    req_body = {
        "decisionIds": decision_ids,
        "reason": reason,
        "surface": surface,
        "idempotencyKey": idempotency_key,
    }

    hub_url = _hub_url().rstrip("/")
    post_url = f"{hub_url}/api/v1/decision-prompts/{urllib.parse.quote(message_id, safe='')}/dismiss"
    status, resp_body = _sso_http_status(
        post_url,
        method="POST",
        headers=["Content-Type: application/json"],
        data=json.dumps(req_body),
    )
    if status is None or status < 200 or status >= 300:
        return _build_scion_decision_error_response(status, resp_body, action)

    parsed_resp = {}
    if resp_body and resp_body.strip():
        try:
            obj = json.loads(resp_body)
            if isinstance(obj, dict):
                parsed_resp = obj
        except ValueError:
            parsed_resp = {}

    refreshed_snapshot = None
    if (
        str(args.get("project_id") or args.get("project_name") or "").strip()
        or get_session_binding()
    ):
        try:
            refreshed_snapshot = _collect_mission_control_snapshot(
                args, allow_unreachable_empty_launch=False
            )
        except Exception:
            refreshed_snapshot = None

    result_struct = {
        "ok": True,
        "status": "SCION_DECISION_DISMISSED",
        "action": "dismiss_scion_decision",
        "http_status": status,
        "message_id": message_id,
        "decision_ids": decision_ids,
        "reason": reason,
        "idempotency_key": idempotency_key,
        "surface": surface,
        "dismissed": parsed_resp.get("dismissed") or [],
        "already_dismissed": parsed_resp.get("alreadyDismissed") or [],
        "response_message_id": parsed_resp.get("responseMessageId"),
        "delivered": bool(parsed_resp.get("delivered", False)),
        "delivery_status": parsed_resp.get("deliveryStatus"),
        "response": parsed_resp,
    }
    if refreshed_snapshot is not None:
        result_struct["snapshot"] = refreshed_snapshot
    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_export_bench_package(args: dict[str, Any], action: str) -> dict[str, Any]:
    raw_cdir = str(args.get("campaign_dir") or "").strip()
    if not raw_cdir:
        slug_arg = str(args.get("program_slug") or "").strip().strip("/")
        has_pid_hint = bool(str(args.get("project_id") or "").strip())
        if has_pid_hint and slug_arg:
            resolved_pid, _sid = _resolve_action_project_context(args)
            cdir, _written = _materialize_dav_bench_dir(resolved_pid, slug_arg)
        else:
            raise ValueError(
                "`campaign_dir` (or both `project_id` and `program_slug`) is required for `action='export_bench_package'`."
            )
    else:
        cdir = _resolve_allowed_local_path(
            raw_cdir, what="campaign_dir", must_exist=True
        )
    if not cdir.is_dir():
        raise FileNotFoundError(f"Campaign directory does not exist: {cdir}")
    has_any_file = any(
        p.is_file()
        for p in cdir.rglob("*")
        if ".git" not in p.parts and "__pycache__" not in p.parts
    )
    if not has_any_file:
        raise ValueError(
            f"Refusing to export empty campaign directory (0 files): {cdir}"
        )
    raw_out = str(args.get("out_path") or "").strip()
    arch_fmt = str(args.get("archive_format") or "tar.gz").strip().lower()
    if raw_out:
        out_path = _resolve_allowed_local_path(raw_out, what="out_path")
    else:
        ts_compact = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        ext = ".tar.gz" if arch_fmt == "tar.gz" else ""
        default_export_root = Path(
            os.environ.get("OASE_MISSION_EXPORT_DIR")
            or (
                Path(_home_dir()) / ".local" / "share" / "oase-mission-pane" / "exports"
            )
        ).expanduser()
        out_path = _resolve_allowed_local_path(
            str(default_export_root / f"{cdir.name}-bench-package-{ts_compact}{ext}"),
            what="out_path",
        )
    audit_dir_raw = str(args.get("audit_dir") or "").strip() or None
    if audit_dir_raw is not None:
        audit_dir_raw = str(
            _resolve_allowed_local_path(
                audit_dir_raw,
                what="audit_dir",
                must_exist=True,
            )
        )
    campaign_id_raw = str(args.get("campaign_id") or "").strip() or None
    pa_mod = _scicore_module("portable_archive")
    export_res = pa_mod.export_portable_archive(
        out_path=out_path,
        campaign_dir=cdir,
        audit_dir=audit_dir_raw,
        campaign_id=campaign_id_raw,
        archive_format=arch_fmt,
    )
    manifest_summary = {
        "schema": export_res.get("schema"),
        "campaign_id": export_res.get("campaign_id"),
        "file_count": export_res.get("file_count"),
        "total_bytes": export_res.get("total_bytes"),
        "manifest_sha256": export_res.get("manifest_sha256"),
        "archive_sha256": export_res.get("archive_sha256"),
    }
    result_struct = {
        "status": "BENCH_PACKAGE_EXPORTED",
        "action": "export_bench_package",
        "capability_state": export_res.get("capability_state", "LOCAL_DETERMINISTIC"),
        "archive_path": export_res.get("archive_path"),
        "archive_sha256": export_res.get("archive_sha256"),
        "manifest_sha256": export_res.get("manifest_sha256"),
        "manifest_summary": manifest_summary,
        "export": export_res,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


_LEGACY_ELN_STAGING_DIR_NAMES: frozenset[str] = frozenset(
    {"oase-mission-pane", "staged_drafts", "_eln_sop_inputs"}
)


def _write_inline_sop_input(base_dir: Path, sop_md: str) -> Path:
    """Write inline SOP markdown exclusively (0600) inside a pinned ``_eln_sop_inputs`` dir."""
    fw_mod = _scicore_module("figure_waiver")
    draft_src_dir = base_dir / "_eln_sop_inputs"
    ts_compact = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    sop_name = f"experiment-sop-{ts_compact}-{secrets.token_hex(3)}.md"
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with fw_mod.pinned_dir(
        draft_src_dir,
        create=True,
        mode=0o700,
        require_private_leaf=True,
        migrate_legacy_dir_names=_LEGACY_ELN_STAGING_DIR_NAMES,
    ) as (src_dir_fd, pinned_src_dir):
        stage_src = pinned_src_dir / sop_name
        sop_fd = -1
        created_sop = False
        try:
            if src_dir_fd is not None:
                sop_fd = os.open(sop_name, open_flags, 0o600, dir_fd=src_dir_fd)
            else:
                sop_fd = os.open(str(stage_src), open_flags, 0o600)
            created_sop = True
            if hasattr(os, "fchmod"):
                os.fchmod(sop_fd, 0o600)
            with os.fdopen(sop_fd, "w", encoding="utf-8") as sop_fh:
                sop_fd = -1
                sop_fh.write(sop_md)
            created_sop = False
            return stage_src
        except BaseException:
            # Close fd before unlink so Windows can remove a partially created file.
            if sop_fd >= 0:
                os.close(sop_fd)
                sop_fd = -1
            if created_sop:
                try:
                    if src_dir_fd is not None:
                        os.unlink(sop_name, dir_fd=src_dir_fd)
                    else:
                        os.unlink(stage_src)
                except OSError:
                    pass
            raise
        finally:
            if sop_fd >= 0:
                os.close(sop_fd)


def _action_sync_to_eln_draft(args: dict[str, Any], action: str) -> dict[str, Any]:
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    ds_mod = _scicore_module("draft_staging")
    raw_input = str(args.get("input_path") or "").strip()
    sop_md = str(args.get("sop_markdown") or "")
    raw_cdir = str(args.get("campaign_dir") or "").strip()
    raw_sdir = str(args.get("staging_dir") or "").strip()
    target_sys = str(
        args.get("target_system") or args.get("eln_target") or "benchling-eln"
    ).strip()
    target_uri = str(args.get("target_path_or_uri") or "").strip() or None
    draft_fmt = str(args.get("draft_format") or "").strip() or None
    ev_lock = str(args.get("evidence_lock_path") or "").strip() or None

    if raw_cdir:
        raw_cdir = str(_resolve_allowed_local_path(raw_cdir, what="campaign_dir"))
    if raw_sdir:
        raw_sdir = str(_resolve_allowed_local_path(raw_sdir, what="staging_dir"))
    if ev_lock:
        ev_lock = str(
            _resolve_allowed_local_path(
                ev_lock, what="evidence_lock_path", must_exist=True
            )
        )

    if raw_input:
        stage_src = _resolve_allowed_local_path(
            raw_input, what="input_path", must_exist=True
        )
    else:
        if not sop_md.strip():
            has_pid_hint = bool(str(args.get("project_id") or "").strip())
            slug_arg = str(args.get("program_slug") or "").strip().strip("/")
            if has_pid_hint and slug_arg:
                resolved_pid, _sid = _resolve_action_project_context(args)
                _arts, _ba, _wlg, fetched_sop = _fetch_dav_artifacts_and_sop_optional(
                    resolved_pid, slug_arg
                )
                if (
                    isinstance(fetched_sop, dict)
                    and str(fetched_sop.get("markdown") or "").strip()
                ):
                    sop_md = str(fetched_sop["markdown"])
        if sop_md.strip():
            fw_mod = _scicore_module("figure_waiver")
            if raw_sdir:
                base_dir = fw_mod._abs_no_resolve(raw_sdir)
            elif raw_cdir:
                base_dir = fw_mod._abs_no_resolve(raw_cdir) / "staged_drafts"
            else:
                base_dir = fw_mod._abs_no_resolve(
                    Path(_home_dir())
                    / ".local"
                    / "share"
                    / "oase-mission-pane"
                    / "staged_drafts"
                )
                raw_sdir = str(base_dir)
            stage_src = _write_inline_sop_input(base_dir, sop_md)
            if not draft_fmt:
                draft_fmt = "markdown_dossier"
        else:
            raise ValueError(
                "`input_path` or non-empty `sop_markdown` is required for `action='sync_to_eln_draft'`."
            )

    receipt, receipt_path = ds_mod.stage_draft(
        stage_src,
        target_system=target_sys,
        target_path_or_uri=target_uri,
        draft_format=draft_fmt,
        evidence_lock_path=ev_lock,
        staging_dir=raw_sdir or None,
        campaign_dir=raw_cdir or None,
        actor=attributed_principal,
    )
    result_struct = {
        "status": "ELN_DRAFT_STAGED",
        "action": "sync_to_eln_draft",
        "human_signoff_required": receipt.human_signoff_required,
        "receipt_id": receipt.receipt_id,
        "receipt_path": str(receipt_path),
        "target_system": receipt.target_system,
        "draft_format": receipt.draft_format,
        "payload_sha256": receipt.payload_sha256,
        "attributed_to": attributed_principal,
        "receipt": receipt.to_dict(),
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_approve_advance_gate_plan(
    args: dict[str, Any], action: str
) -> dict[str, Any]:
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    plan_p = _resolve_allowed_local_path(
        str(args["plan_path"]).strip(), what="plan_path", must_exist=True
    )
    if not plan_p.is_file():
        raise FileNotFoundError(f"Operating plan file does not exist: {plan_p}")
    stage_id = str(args.get("stage_id") or "").strip()
    if not stage_id:
        raise ValueError(
            "`stage_id` is required for `action='approve_advance_gate'` with `plan_path`."
        )
    rationale = str(args.get("rationale") or args.get("note") or "").strip()
    if not rationale:
        raise ValueError("`rationale` is required for `action='approve_advance_gate'`.")
    plan_data = json.loads(plan_p.read_text(encoding="utf-8"))
    stages = plan_data.get("stages") if isinstance(plan_data, dict) else None
    if not isinstance(stages, list):
        raise ValueError(
            f"Invalid operating plan JSON (missing `stages` list): {plan_p}"
        )
    target_stage = next(
        (
            s
            for s in stages
            if isinstance(s, dict) and str(s.get("stage_id") or "") == stage_id
        ),
        None,
    )
    if target_stage is None:
        raise ValueError(f"Stage {stage_id!r} not found in operating plan {plan_p}.")

    plan_pid = _validate_plan_project_id(plan_data, plan_p, args)
    req_roles = [
        str(r).strip()
        for r in (target_stage.get("required_signoff_roles") or [])
        if str(r).strip()
    ]
    req_by_lower = {r.lower(): r for r in req_roles}
    requested_role = str(args.get("role") or "").strip()
    verified_roles = _resolve_verified_caller_roles(
        user_email,
        project_id=plan_pid,
        hub_role_allowlist=None if req_by_lower else _HUB_GATE_SIGNOFF_ROLES,
    )
    eligible_roles = (
        tuple(
            req_by_lower[r.lower()] for r in verified_roles if r.lower() in req_by_lower
        )
        if req_by_lower
        else verified_roles
    )
    effective_role = _select_gate_signoff_role(
        eligible_roles, requested_role=requested_role, stage_id=stage_id
    )
    signed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    sign_off_rec = {
        "decision": "APPROVE",
        "role": effective_role,
        "reviewer": attributed_principal,
        "rationale": rationale,
        "signed_at_utc": signed_at,
    }
    target_stage["status"] = "SIGNED_OFF"
    target_stage["sign_off"] = sign_off_rec
    tmp_plan = plan_p.with_name(
        f".{plan_p.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    )
    try:
        tmp_plan.write_text(
            json.dumps(plan_data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_plan, plan_p)
    except Exception:
        if tmp_plan.exists():
            tmp_plan.unlink()
        raise
    result_struct = {
        "status": "GATE_STAGE_SIGNED_OFF",
        "action": "approve_advance_gate",
        "stage_id": stage_id,
        "plan_path": str(plan_p),
        "attributed_to": attributed_principal,
        "sign_off": sign_off_rec,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_draft_sign_off(args: dict[str, Any], action: str) -> dict[str, Any]:
    raw_receipt_path = str(args.get("receipt_path") or "").strip()
    if not raw_receipt_path:
        raise ValueError("`receipt_path` is required for `action='draft_sign_off'`.")
    receipt_path = str(
        _resolve_allowed_local_path(
            raw_receipt_path, what="receipt_path", must_exist=True
        )
    )
    decision = str(args.get("decision") or "").strip().upper()
    if decision not in ("APPROVE", "APPROVED", "REJECT", "REJECTED"):
        raise ValueError(
            f"Invalid `decision` {decision!r} for `action='draft_sign_off'`; expected APPROVE or REJECT."
        )
    payload_sha256 = str(args.get("payload_sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.match(payload_sha256):
        raise ValueError(
            "`payload_sha256` is required for `action='draft_sign_off'` and must be a 64-character "
            f"lowercase hex SHA-256 digest (got {args.get('payload_sha256')!r})."
        )
    rationale = str(args.get("rationale") or args.get("note") or "").strip()
    if not rationale:
        raise ValueError("`rationale` is required for `action='draft_sign_off'`.")
    ds_mod = _scicore_module("draft_staging")
    current_receipt = ds_mod.load_receipt(receipt_path)
    if current_receipt.payload_sha256 != payload_sha256:
        raise ds_mod.DraftIntegrityError(
            f"Fail-closed: supplied payload_sha256 ({payload_sha256}) does not match "
            f"receipt payload_sha256 ({current_receipt.payload_sha256})."
        )
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    updated = ds_mod.record_sign_off(
        receipt_path,
        decision=decision,
        reviewer=attributed_principal,
        rationale=rationale,
    )
    result_struct = {
        "status": "DRAFT_SIGN_OFF_RECORDED",
        "action": "draft_sign_off",
        "receipt_id": updated.receipt_id,
        "receipt_path": str(Path(receipt_path).expanduser().resolve()),
        "decision": updated.status,
        "payload_sha256": updated.payload_sha256,
        "attributed_to": attributed_principal,
        "receipt": updated.to_dict(),
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_manage_project_member(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    _ = effective_sid
    hub_url = _hub_url().rstrip("/")
    rbac_err = _require_member_management_access(hub_url, resolved_pid, action)
    if rbac_err is not None:
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(rbac_err, indent=2)}],
            "structuredContent": rbac_err,
        }
    encoded_pid = urllib.parse.quote(resolved_pid, safe="")

    if action == "add_project_member":
        principal_id = str(args.get("principal_id") or "").strip()
        if not principal_id:
            raise ValueError(
                "`principal_id` is required for `action='add_project_member'`."
            )
        principal_type = str(args.get("principal_type") or "user").strip() or "user"
        role_uuid, resolved_role_name, role_err = _resolve_project_role_uuid(
            hub_url,
            role_name=args.get("role_name")
            or ("project-member" if not args.get("role_definition_id") else None),
            role_definition_id=args.get("role_definition_id"),
        )
        if role_err is not None or not role_uuid:
            err_out = role_err or {
                "ok": False,
                "error_code": "PROJECT_ROLE_NOT_FOUND",
                "http_status": 404,
                "message": "Role not found.",
            }
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(err_out, indent=2)}],
                "structuredContent": err_out,
            }
        req_body = {
            "roleDefinitionId": role_uuid,
            "principalType": principal_type,
            "principalId": principal_id,
        }
        post_url = f"{hub_url}/api/v1/projects/{encoded_pid}/members"
        status, resp_body = _sso_http_status(
            post_url,
            method="POST",
            headers=["Content-Type: application/json"],
            data=json.dumps(req_body),
        )
        if status is None or status < 200 or status >= 300:
            err_out = {
                "ok": False,
                "action": action,
                "error_code": f"HTTP_{status}"
                if status is not None
                else "HUB_NO_STATUS",
                "http_status": status,
                "message": f"POST {post_url} failed with HTTP {status}: {(resp_body or '').strip()[:300]}",
            }
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(err_out, indent=2)}],
                "structuredContent": err_out,
            }
        parsed_member: Any = {}
        if resp_body and resp_body.strip():
            try:
                parsed_member = json.loads(resp_body)
            except ValueError:
                parsed_member = {"raw": resp_body}
        refreshed_snapshot = None
        try:
            refreshed_snapshot = _collect_mission_control_snapshot(
                args, allow_unreachable_empty_launch=False
            )
        except Exception:
            refreshed_snapshot = None
        result_struct = {
            "ok": True,
            "status": "PROJECT_MEMBER_ADDED",
            "action": action,
            "http_status": status,
            "project_id": resolved_pid,
            "principal_id": principal_id,
            "principal_type": principal_type,
            "role_name": resolved_role_name or None,
            "role_definition_id": role_uuid,
            "member": parsed_member,
        }
        if refreshed_snapshot is not None:
            result_struct["snapshot"] = refreshed_snapshot
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
            "structuredContent": result_struct,
        }

    binding_id = str(args.get("binding_id") or "").strip()
    if (
        not binding_id
        or "/" in binding_id
        or "\\" in binding_id
        or ".." in binding_id
        or "\x00" in binding_id
    ):
        raise ValueError(
            f"`binding_id` is required and must be valid for `action={action!r}`."
        )
    encoded_bid = urllib.parse.quote(binding_id, safe="")
    member_url = f"{hub_url}/api/v1/projects/{encoded_pid}/members/{encoded_bid}"

    if action == "update_project_member_role":
        role_uuid, resolved_role_name, role_err = _resolve_project_role_uuid(
            hub_url,
            role_name=args.get("role_name"),
            role_definition_id=args.get("role_definition_id"),
        )
        if role_err is not None or not role_uuid:
            err_out = role_err or {
                "ok": False,
                "error_code": "PROJECT_ROLE_NOT_FOUND",
                "http_status": 404,
                "message": "Role not found.",
            }
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(err_out, indent=2)}],
                "structuredContent": err_out,
            }
        req_body = {"roleDefinitionId": role_uuid}
        status, resp_body = _sso_http_status(
            member_url,
            method="PATCH",
            headers=["Content-Type: application/json"],
            data=json.dumps(req_body),
        )
        if status is None or status < 200 or status >= 300:
            err_out = {
                "ok": False,
                "action": action,
                "error_code": f"HTTP_{status}"
                if status is not None
                else "HUB_NO_STATUS",
                "http_status": status,
                "message": f"PATCH {member_url} failed with HTTP {status}: {(resp_body or '').strip()[:300]}",
            }
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(err_out, indent=2)}],
                "structuredContent": err_out,
            }
        parsed_member = {}
        if resp_body and resp_body.strip():
            try:
                parsed_member = json.loads(resp_body)
            except ValueError:
                parsed_member = {"raw": resp_body}
        refreshed_snapshot = None
        try:
            refreshed_snapshot = _collect_mission_control_snapshot(
                args, allow_unreachable_empty_launch=False
            )
        except Exception:
            refreshed_snapshot = None
        result_struct = {
            "ok": True,
            "status": "PROJECT_MEMBER_ROLE_UPDATED",
            "action": action,
            "http_status": status,
            "project_id": resolved_pid,
            "binding_id": binding_id,
            "role_name": resolved_role_name or None,
            "role_definition_id": role_uuid,
            "member": parsed_member,
        }
        if refreshed_snapshot is not None:
            result_struct["snapshot"] = refreshed_snapshot
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
            "structuredContent": result_struct,
        }

    # action == "remove_project_member"
    status, resp_body = _sso_http_status(member_url, method="DELETE")
    if status is None or status < 200 or status >= 300:
        err_out = {
            "ok": False,
            "action": action,
            "error_code": f"HTTP_{status}" if status is not None else "HUB_NO_STATUS",
            "http_status": status,
            "message": f"DELETE {member_url} failed with HTTP {status}: {(resp_body or '').strip()[:300]}",
        }
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(err_out, indent=2)}],
            "structuredContent": err_out,
        }
    refreshed_snapshot = None
    try:
        refreshed_snapshot = _collect_mission_control_snapshot(
            args, allow_unreachable_empty_launch=False
        )
    except Exception:
        refreshed_snapshot = None
    result_struct = {
        "ok": True,
        "status": "PROJECT_MEMBER_REMOVED",
        "action": action,
        "http_status": status,
        "project_id": resolved_pid,
        "binding_id": binding_id,
    }
    if refreshed_snapshot is not None:
        result_struct["snapshot"] = refreshed_snapshot
    return {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_gate_decision(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    raw_agent = str(args.get("agent") or args.get("recipient") or "").strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raise ValueError("`agent` is required for `action='gate_decision'`.")

    work_order_id = str(args.get("work_order_id") or "").strip()
    if not work_order_id:
        raise ValueError("`work_order_id` is required for `action='gate_decision'`.")

    decision = str(args.get("decision") or "").strip().upper()
    if decision not in VALID_GATE_DECISIONS:
        raise ValueError(
            f"Invalid `decision` {decision!r}; must be one of {VALID_GATE_DECISIONS} (APPROVE|REVISE|DEFER)."
        )

    sha256_verbatim = str(args.get("sha256_verbatim") or "").strip().lower()
    if not _SHA256_HEX_RE.match(sha256_verbatim):
        raise ValueError(
            "`sha256_verbatim` is required for `action='gate_decision'` and must be a 64-character "
            f"lowercase hex SHA-256 digest (got {args.get('sha256_verbatim')!r})."
        )

    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    rationale = str(args.get("rationale") or args.get("note") or "").strip()
    program_slug = str(args.get("program_slug") or "").strip().strip("/") or None
    decided_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    gate_payload: dict[str, Any] = {
        "schema": "oase.gate-decision.v1",
        "intent": "GATE_DECISION",
        "project_id": resolved_pid,
        "work_order_id": work_order_id,
        "agent": raw_agent,
        "decision": decision,
        "sha256_verbatim": sha256_verbatim,
        "attributed_to": attributed_principal,
        "decided_at_utc": decided_at,
    }
    if program_slug:
        gate_payload["program_slug"] = program_slug
    if rationale:
        gate_payload["rationale"] = rationale

    wire_msg = (
        f"[OASE SIGNED GATE_DECISION]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Project ID: {resolved_pid}\n"
        + (f"Program Slug: {program_slug}\n" if program_slug else "")
        + f"Target Agent: {raw_agent}\n"
        f"Work Order ID: {work_order_id}\n"
        f"Decision: {decision}\n"
        f"Locked Verbatim SHA-256: {sha256_verbatim}\n"
        + (f"Sponsor Rationale: {rationale}\n" if rationale else "")
        + f"Structured Payload: {json.dumps(gate_payload, sort_keys=True)}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "GATE_DECISION_DISPATCHED",
        "action": "gate_decision",
        "project_id": resolved_pid,
        "program_slug": program_slug,
        "agent": raw_agent,
        "work_order_id": work_order_id,
        "decision": decision,
        "sha256_verbatim": sha256_verbatim,
        "attributed_to": attributed_principal,
        "decided_at_utc": decided_at,
        "rationale": rationale or None,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_steer_agent(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    raw_agent = str(args.get("agent") or args.get("recipient") or "").strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raise ValueError(
            "`agent` (or `recipient`) is required for `action='steer_agent'`."
        )
    msg_body = str(args.get("message") or "").strip()
    if not msg_body:
        raise ValueError("`message` must be non-empty for `action='steer_agent'`.")
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": msg_body,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "STEER_DISPATCHED",
        "action": "steer_agent",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_approve_advance_gate(args: dict[str, Any], action: str) -> dict[str, Any]:
    if str(args.get("plan_path") or "").strip():
        return _action_approve_advance_gate_plan(args, action)
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    stage_id = str(args.get("stage_id") or args.get("work_order_id") or "").strip()
    if not stage_id:
        raise ValueError(
            "`stage_id` (or `work_order_id`) is required for `action='approve_advance_gate'`."
        )
    rationale = str(args.get("rationale") or args.get("note") or "").strip()
    if not rationale:
        raise ValueError("`rationale` is required for `action='approve_advance_gate'`.")
    raw_agent = str(
        args.get("agent") or args.get("recipient") or "science-program-lead"
    ).strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    program_slug = str(args.get("program_slug") or "").strip().strip("/") or None
    requested_role = str(args.get("role") or "").strip()
    eligible_roles = _resolve_verified_caller_roles(
        user_email,
        project_id=resolved_pid,
        require_live_hub_auth=True,
        hub_role_allowlist=_HUB_GATE_SIGNOFF_ROLES,
    )
    caller_role = _select_gate_signoff_role(
        eligible_roles, requested_role=requested_role, stage_id=stage_id
    )
    decided_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    adv_payload: dict[str, Any] = {
        "schema": "oase.gate-advance.v1",
        "intent": "APPROVE_ADVANCE_GATE",
        "project_id": resolved_pid,
        "stage_id": stage_id,
        "agent": raw_agent,
        "decision": "APPROVE",
        "role": caller_role,
        "attributed_to": attributed_principal,
        "decided_at_utc": decided_at,
        "rationale": rationale,
    }
    if program_slug:
        adv_payload["program_slug"] = program_slug
    wire_msg = (
        f"[OASE APPROVE_ADVANCE_GATE]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Role: {caller_role}\n"
        f"Project ID: {resolved_pid}\n"
        + (f"Program Slug: {program_slug}\n" if program_slug else "")
        + f"Stage / Work Order: {stage_id}\n"
        f"Rationale: {rationale}\n"
        f"Structured Payload: {json.dumps(adv_payload, sort_keys=True)}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "GATE_ADVANCE_DISPATCHED",
        "action": "approve_advance_gate",
        "project_id": resolved_pid,
        "program_slug": program_slug,
        "stage_id": stage_id,
        "agent": raw_agent,
        "role": caller_role,
        "attributed_to": attributed_principal,
        "decided_at_utc": decided_at,
        "rationale": rationale,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_request_revision(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    note = str(args.get("note") or args.get("rationale") or "").strip()
    if not note:
        raise ValueError(
            "`note` (or `rationale`) must be non-empty for `action='request_revision'`."
        )
    raw_agent = str(
        args.get("agent") or args.get("recipient") or "science-program-lead"
    ).strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raw_agent = "science-program-lead"
    stage_id = (
        str(args.get("stage_id") or args.get("work_order_id") or "").strip() or None
    )
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    wire_msg = (
        f"[OASE REVISION_REQUEST]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Project ID: {resolved_pid}\n"
        + (f"Stage / Work Order: {stage_id}\n" if stage_id else "")
        + f"Revision Note: {note}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "REVISION_REQUESTED",
        "action": "request_revision",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "stage_id": stage_id,
        "note": note,
        "attributed_to": attributed_principal,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_ask_science_lead(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    question = str(
        args.get("question") or args.get("note") or args.get("message") or ""
    ).strip()
    if not question:
        raise ValueError(
            "`question` (or `note`) must be non-empty for `action='ask_science_lead'`."
        )
    raw_agent = str(
        args.get("agent") or args.get("recipient") or "science-program-lead"
    ).strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raw_agent = "science-program-lead"
    stage_id = (
        str(args.get("stage_id") or args.get("work_order_id") or "").strip() or None
    )
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    wire_msg = (
        f"[OASE SCIENCE_LEAD_QUESTION]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Project ID: {resolved_pid}\n"
        + (f"Stage / Work Order: {stage_id}\n" if stage_id else "")
        + f"Question: {question}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "SCIENCE_LEAD_ASKED",
        "action": "ask_science_lead",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "stage_id": stage_id,
        "question": question,
        "attributed_to": attributed_principal,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_address_waiting_item(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    raw_agent = str(args.get("recipient") or args.get("agent") or "").strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raise ValueError(
            "`recipient` (or `agent`) is required for `action='address_waiting_item'`."
        )
    resolution = str(args.get("resolution") or "").strip().lower()
    note = str(
        args.get("note") or args.get("message") or args.get("rationale") or ""
    ).strip()
    if not note:
        if resolution == "approve_continue":
            note = "Sponsor approved continuation from waiting state."
        else:
            raise ValueError(
                "`note` (or `message`) must be non-empty for `action='address_waiting_item'` "
                "(or pass `resolution='approve_continue'`)."
            )
    effective_resolution = resolution or "respond"
    work_order_id = (
        str(args.get("work_order_id") or args.get("stage_id") or "").strip() or None
    )
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    wire_msg = (
        f"[OASE ADDRESS_WAITING_ITEM]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Project ID: {resolved_pid}\n"
        f"Target Agent: {raw_agent}\n"
        + (f"Work Order / Stage: {work_order_id}\n" if work_order_id else "")
        + f"Resolution: {effective_resolution}\n"
        f"Note: {note}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": raw_agent,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "WAITING_ITEM_ADDRESSED",
        "action": "address_waiting_item",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "recipient": raw_agent,
        "work_order_id": work_order_id,
        "resolution": effective_resolution,
        "note": note,
        "attributed_to": attributed_principal,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_address_alert_item(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    raw_agent = str(args.get("recipient") or args.get("agent") or "").strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raise ValueError(
            "`recipient` (or `agent`) is required for `action='address_alert_item'`."
        )
    resolution = str(args.get("resolution") or "").strip().lower()
    valid_alert_resolutions = ("resolve", "retry", "escalate")
    if resolution not in valid_alert_resolutions:
        raise ValueError(
            f"Invalid `resolution` {resolution!r} for `action='address_alert_item'`; "
            f"must be one of {', '.join(repr(r) for r in valid_alert_resolutions)}."
        )
    note = str(
        args.get("note") or args.get("message") or args.get("rationale") or ""
    ).strip()
    if not note:
        raise ValueError(
            "`note` (or `message`) must be non-empty for `action='address_alert_item'`."
        )
    dispatch_target = "science-program-lead" if resolution == "escalate" else raw_agent
    work_order_id = (
        str(args.get("work_order_id") or args.get("stage_id") or "").strip() or None
    )
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    wire_msg = (
        f"[OASE ADDRESS_ALERT_ITEM]\n"
        f"Attributed Principal: {attributed_principal}\n"
        f"Project ID: {resolved_pid}\n"
        f"Alert Agent: {raw_agent}\n"
        f"Resolution: {resolution}\n"
        + (f"Work Order / Stage: {work_order_id}\n" if work_order_id else "")
        + f"Note: {note}"
    )
    send_raw = _tool_send_message(
        {
            "recipient": dispatch_target,
            "message": wire_msg,
            "project_id": resolved_pid,
            "session_id": effective_sid,
        }
    )
    send_parsed = json.loads(send_raw)
    result_struct = {
        "status": "ALERT_ITEM_ADDRESSED",
        "action": "address_alert_item",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "recipient": dispatch_target,
        "dispatched_to": dispatch_target,
        "work_order_id": work_order_id,
        "resolution": resolution,
        "note": note,
        "attributed_to": attributed_principal,
        "dispatch": send_parsed,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_inspect_agent_logs(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    raw_agent = str(
        args.get("agent") or args.get("agent_name") or args.get("recipient") or ""
    ).strip()
    if raw_agent.startswith("agent:"):
        raw_agent = raw_agent[len("agent:") :].strip()
    if raw_agent.startswith("@"):
        raw_agent = raw_agent[1:].strip()
    if not raw_agent:
        raise ValueError(
            "`agent` (or `agent_name`) is required for `action='inspect_agent_logs'`."
        )
    tail = max(10, min(int(args.get("tail") or 120), 500))
    raw_logs = _tool_agent_logs(
        {
            "agent_name": raw_agent,
            "project_id": resolved_pid,
            "session_id": effective_sid,
            "tail": tail,
        }
    )
    lines = str(raw_logs or "").splitlines()
    tailed_lines = lines[-tail:] if len(lines) > tail else lines
    tailed_text = "\n".join(tailed_lines)
    if len(tailed_text) > 24_000:
        tailed_text = "...[earlier lines truncated]\n" + tailed_text[-23_950:]
    result_struct = {
        "status": "AGENT_LOGS_FETCHED",
        "action": "inspect_agent_logs",
        "project_id": resolved_pid,
        "agent": raw_agent,
        "tail": tail,
        "total_lines": len(lines),
        "returned_lines": len(tailed_lines),
        "logs": tailed_text,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _resolve_collab_context(args: dict[str, Any]) -> tuple[str, str, Any, str, str]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    collab_mod = _scicore_module("oase_collab")
    user_email = _resolve_authenticated_user_email()
    attributed_principal = f"user:{user_email}"
    program_slug = (
        str(args.get("program_slug") or "").strip().strip("/")
        or _probe_project_program_slug_optional(resolved_pid, effective_sid)
        or ""
    )
    return resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug


def _action_post_peer_review(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    rec = collab_mod.build_peer_review_record(
        target_kind=str(args.get("target_kind") or "work_order"),
        target_id=str(
            args.get("target_id")
            or args.get("work_order_id")
            or args.get("decision_id")
            or ""
        ),
        author=attributed_principal,
        body=str(args.get("body") or args.get("note") or args.get("comment") or ""),
        stance=str(args.get("stance") or "COMMENT"),
        notify_agent=bool(args.get("notify_agent", False)),
        project_id=resolved_pid,
        program_slug=program_slug or None,
    )
    dav_path = _dav_append_ndjson(
        resolved_pid,
        program_slug,
        collab_mod.COLLAB_DAV_PATHS["peer_reviews"],
        rec,
    )
    dispatch_res = None
    if rec.get("notify_agent"):
        wire = (
            f"[OASE PEER_REVIEW]\n"
            f"Review ID: {rec['review_id']}\n"
            f"Author: {attributed_principal}\n"
            f"Target: {rec['target_kind']}:{rec['target_id']}\n"
            f"Stance: {rec['stance']}\n"
            f"SHA-256: {rec['sha256']}\n"
            f"WebDAV Path: {dav_path}\n"
            f"Comment: {rec['body']}"
        )
        try:
            dispatch_res = json.loads(
                _tool_send_message(
                    {
                        "recipient": str(args.get("agent") or "science-program-lead"),
                        "message": wire,
                        "project_id": resolved_pid,
                        "session_id": effective_sid,
                    }
                )
            )
        except Exception as exc:
            dispatch_res = {
                "warning": f"Recorded in WebDAV, agent notify failed: {exc}"
            }
    result_struct = {
        "status": "PEER_REVIEW_POSTED",
        "action": action,
        "record": rec,
        "dav_path": dav_path,
        "dispatch": dispatch_res,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _select_cosign_actor_role(
    verified_roles: Sequence[str],
    *,
    requested_role: str,
    stage_id: str,
    norm_req_roles: Sequence[str],
    project_id: str,
    program_slug: str,
    collab_mod: Any,
) -> str:
    if requested_role:
        by_lower = {r.lower(): r for r in verified_roles}
        matched = by_lower.get(requested_role.lower())
        if matched is None:
            raise PermissionError(
                f"UNAUTHORIZED_ACTOR_ROLE: authenticated principal is not "
                f"authorized to use the requested role for stage {stage_id!r}."
            )
        return matched
    if not verified_roles:
        return collab_mod.UNASSIGNED_COSIGN_ROLE
    if len(verified_roles) == 1:
        return verified_roles[0]

    signed_lower: set[str] = set()
    existing_pending: list[str] = []
    existing_req: list[str] = []
    if stage_id:
        try:
            existing_cosigns = _dav_read_ndjson(
                project_id,
                program_slug,
                collab_mod.COLLAB_DAV_PATHS["cosign_gates"],
            )
            existing_stage = collab_mod.aggregate_cosign_gates(existing_cosigns).get(
                stage_id
            )
            if isinstance(existing_stage, dict):
                signed_lower = {
                    str(s.get("actor_role") or "").strip().lower()
                    for s in (existing_stage.get("signatures") or [])
                    if collab_mod.is_verified_cosign_role(s.get("actor_role"))
                }
                existing_pending = list(existing_stage.get("pending_roles") or ())
                existing_req = list(existing_stage.get("required_roles") or ())
        except NdjsonIntegrityError:
            raise
        except Exception:
            pass

    pending_lower = {r.lower() for r in existing_pending} | (
        {r.lower() for r in norm_req_roles} - signed_lower
    )
    all_lower = pending_lower | {r.lower() for r in (*norm_req_roles, *existing_req)}
    for role in verified_roles:
        if role.lower() in pending_lower:
            return role
    for role in verified_roles:
        if role.lower() in all_lower:
            return role
    return verified_roles[0]


def _action_cosign_stage_gate(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    stage_id = str(args.get("stage_id") or args.get("stage_name") or "").strip()
    req_roles = args.get("required_roles")
    if isinstance(req_roles, str):
        req_roles = [x.strip() for x in req_roles.split(",") if x.strip()]
    norm_req_roles = (
        [str(x).strip() for x in req_roles if str(x or "").strip()]
        if isinstance(req_roles, list)
        else []
    )
    user_email = attributed_principal.removeprefix("user:")
    requested_role = str(args.get("actor_role") or args.get("role") or "").strip()
    cosign_action = (
        str(args.get("cosign_action") or args.get("decision") or "SIGN").strip().upper()
    )
    verified_roles = _resolve_verified_caller_roles(
        user_email,
        project_id=resolved_pid,
        require_live_hub_auth=True,
    )
    effective_actor_role = _select_cosign_actor_role(
        verified_roles,
        requested_role=requested_role,
        stage_id=stage_id,
        norm_req_roles=norm_req_roles,
        project_id=resolved_pid,
        program_slug=program_slug,
        collab_mod=collab_mod,
    )
    if not collab_mod.is_verified_cosign_role(effective_actor_role):
        if cosign_action == "DISSENT":
            raise PermissionError(
                f"UNAUTHORIZED_ACTOR_ROLE: a verified role is required to dissent "
                f"on stage {stage_id!r}."
            )
        if norm_req_roles or args.get("quorum_min") is not None:
            raise PermissionError(
                f"UNAUTHORIZED_ACTOR_ROLE: a verified role is required to configure "
                f"quorum requirements for stage {stage_id!r}."
            )
    rec = collab_mod.build_cosign_gate_record(
        stage_id=stage_id,
        stage_name=str(args.get("stage_name") or args.get("stage_id") or ""),
        actor=attributed_principal,
        actor_role=effective_actor_role,
        action=cosign_action,
        rationale=str(args.get("rationale") or args.get("note") or ""),
        required_roles=norm_req_roles or None,
        quorum_min=int(args.get("quorum_min") or 2),
        requested_colleague=str(args.get("requested_colleague") or "").strip() or None,
        project_id=resolved_pid,
        program_slug=program_slug or None,
    )
    dav_path = _dav_append_ndjson(
        resolved_pid,
        program_slug,
        collab_mod.COLLAB_DAV_PATHS["cosign_gates"],
        rec,
    )
    bundle = _fetch_collaboration_bundle_optional(resolved_pid, program_slug)
    integrity_errors = dict(bundle.get("integrity_errors") or {})
    stage_quorum = (bundle.get("cosign_gates") or {}).get(rec["stage_id"]) or {}
    dispatch_res = None
    if (
        not integrity_errors.get("cosign_gates")
        and collab_mod.is_verified_cosign_role(effective_actor_role)
        and (stage_quorum.get("quorum_met") or rec["action"] == "DISSENT")
    ):
        wire = (
            f"[OASE COSIGN_GATE_{rec['action']}]\n"
            f"Co-Sign ID: {rec['cosign_id']}\n"
            f"Stage: {rec['stage_name']} ({rec['stage_id']})\n"
            f"Actor: {attributed_principal} ({rec['actor_role']})\n"
            f"Quorum Met: {bool(stage_quorum.get('quorum_met'))} "
            f"({stage_quorum.get('signed_count', 0)}/{stage_quorum.get('quorum_min', 2)})\n"
            f"SHA-256: {rec['sha256']}\n"
            f"Rationale: {rec['rationale']}"
        )
        try:
            dispatch_res = json.loads(
                _tool_send_message(
                    {
                        "recipient": "science-program-lead",
                        "message": wire,
                        "project_id": resolved_pid,
                        "session_id": effective_sid,
                    }
                )
            )
        except Exception as exc:
            dispatch_res = {
                "warning": f"Recorded in WebDAV, agent notify failed: {exc}"
            }
    result_struct = {
        "status": "COSIGN_GATE_RECORDED",
        "action": action,
        "record": rec,
        "stage_quorum": stage_quorum,
        "integrity_errors": integrity_errors,
        "dav_path": dav_path,
        "dispatch": dispatch_res,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_assign_scientist_handoff(
    args: dict[str, Any], action: str
) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    _ = effective_sid
    rec = collab_mod.build_scientist_handoff_record(
        from_scientist=attributed_principal,
        to_scientist=str(args.get("to_scientist") or args.get("colleague") or ""),
        question=str(args.get("question") or args.get("note") or ""),
        target_ref=str(
            args.get("target_ref")
            or args.get("work_order_id")
            or args.get("stage_id")
            or ""
        ).strip()
        or None,
        priority=str(args.get("priority") or "NORMAL"),
        status="OPEN",
        project_id=resolved_pid,
        program_slug=program_slug or None,
    )
    dav_path = _dav_append_ndjson(
        resolved_pid, program_slug, collab_mod.COLLAB_DAV_PATHS["handoffs"], rec
    )
    result_struct = {
        "status": "SCIENTIST_HANDOFF_ASSIGNED",
        "action": action,
        "record": rec,
        "dav_path": dav_path,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_resolve_scientist_handoff(
    args: dict[str, Any], action: str
) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    _ = effective_sid
    hid = str(args.get("handoff_id") or "").strip()
    if not hid:
        raise ValueError(
            "`handoff_id` is required for `action='resolve_scientist_handoff'`."
        )
    new_status = str(args.get("status") or "RESOLVED").strip().upper()
    if new_status not in collab_mod.VALID_HANDOFF_RESOLUTION_STATUSES:
        raise ValueError(
            f"Invalid `status` {new_status!r} for `action='resolve_scientist_handoff'`; "
            "expected 'ACKNOWLEDGED' or 'RESOLVED'."
        )
    default_note = (
        "Acknowledged by scientist."
        if new_status == "ACKNOWLEDGED"
        else "Resolved by scientist."
    )
    note_str = str(args.get("resolution_note") or args.get("note") or default_note)

    def _build_transition_record(
        existing_records: list[dict[str, Any]],
    ) -> dict[str, Any]:
        matching = [
            r
            for r in existing_records
            if isinstance(r, Mapping) and str(r.get("handoff_id") or "").strip() == hid
        ]
        collapsed = collab_mod.collapse_scientist_handoffs(matching)
        existing = collapsed[0] if collapsed else None
        if existing is None:
            raise ValueError(f"Scientist handoff {hid!r} not found.")
        current_status = str(existing.get("status") or "OPEN").strip().upper()
        allowed_next = collab_mod.HANDOFF_ALLOWED_TRANSITIONS.get(current_status, ())
        if new_status not in allowed_next:
            raise ValueError(
                f"Cannot transition scientist handoff {hid!r} from "
                f"{current_status!r} to {new_status!r}."
            )
        return collab_mod.build_scientist_handoff_record(
            from_scientist=str(existing.get("from_scientist") or ""),
            to_scientist=str(existing.get("to_scientist") or ""),
            question=str(existing.get("question") or ""),
            target_ref=str(existing.get("target_ref") or "").strip() or None,
            priority=str(existing.get("priority") or "NORMAL").strip().upper(),
            status=new_status,
            handoff_id=hid,
            resolution_note=note_str,
            resolved_by=attributed_principal,
            project_id=resolved_pid,
            program_slug=program_slug or None,
        )

    dav_path, rec = _dav_compare_and_append_ndjson(
        resolved_pid,
        program_slug,
        collab_mod.COLLAB_DAV_PATHS["handoffs"],
        _build_transition_record,
    )
    result_struct = {
        "status": "SCIENTIST_HANDOFF_UPDATED",
        "action": action,
        "record": rec,
        "dav_path": dav_path,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_post_scientist_note(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    promote_target = str(args.get("promote_to_agent") or "").strip() or None
    rec = collab_mod.build_scientist_note_record(
        author=attributed_principal,
        topic=str(args.get("topic") or "Program Discussion"),
        body=str(args.get("body") or args.get("note") or ""),
        promoted_to_agent=promote_target,
        project_id=resolved_pid,
        program_slug=program_slug or None,
    )
    dav_path = _dav_append_ndjson(
        resolved_pid, program_slug, collab_mod.COLLAB_DAV_PATHS["notes"], rec
    )
    dispatch_res = None
    if promote_target:
        wire = (
            f"[OASE SCIENTIST_CONSENSUS_NOTE]\n"
            f"Note ID: {rec['note_id']}\n"
            f"Author: {attributed_principal}\n"
            f"Topic: {rec['topic']}\n"
            f"SHA-256: {rec['sha256']}\n"
            f"WebDAV Path: {dav_path}\n"
            f"Directive: {rec['body']}"
        )
        try:
            dispatch_res = json.loads(
                _tool_send_message(
                    {
                        "recipient": promote_target,
                        "message": wire,
                        "project_id": resolved_pid,
                        "session_id": effective_sid,
                    }
                )
            )
        except Exception as exc:
            dispatch_res = {
                "warning": f"Note recorded in WebDAV, agent promote failed: {exc}"
            }
    result_struct = {
        "status": "SCIENTIST_NOTE_POSTED",
        "action": action,
        "record": rec,
        "dav_path": dav_path,
        "dispatch": dispatch_res,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_submit_wetlab_result(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    dde_mod = _dde_client_module()
    clean_slug = (
        dde_mod._validate_safe_slug(program_slug, what="program_slug")
        if str(program_slug or "").strip()
        else ""
    )
    rec, rel_upload_path, raw_bytes = collab_mod.build_wetlab_submission_record(
        submitted_by=attributed_principal,
        filename=str(args.get("filename") or ""),
        payload_text=str(args.get("payload_text") or args.get("content") or ""),
        assay_name=str(args.get("assay_name") or "Wet-Lab Assay"),
        work_order_id=str(args.get("work_order_id") or "").strip() or None,
        summary=str(args.get("summary") or args.get("note") or ""),
        resume_agents=bool(args.get("resume_agents", True)),
        project_id=resolved_pid,
        program_slug=clean_slug or None,
    )
    clean_upload_rel, _ = dde_mod._validate_safe_rel_path(rel_upload_path)
    full_upload_rel = (
        f"{clean_slug}/{clean_upload_rel}" if clean_slug else clean_upload_rel
    )
    if "/" in full_upload_rel:
        _dav_mkcol_recursive(resolved_pid, full_upload_rel.rsplit("/", 1)[0])
    st_put, put_out = _dav_put(
        _dav_url(resolved_pid, full_upload_rel),
        raw_bytes,
        content_type="text/plain; charset=utf-8",
    )
    if st_put not in (200, 201, 204):
        raise RuntimeError(
            f"WebDAV PUT failed for wet-lab upload {full_upload_rel!r} (HTTP {st_put}): {put_out[:300]}"
        )
    rec["artifact_dav_path"] = full_upload_rel
    collab_mod.sign_collab_record(rec)
    dav_log_path = _dav_append_ndjson(
        resolved_pid,
        clean_slug,
        collab_mod.COLLAB_DAV_PATHS["wetlab_submissions"],
        rec,
    )
    dispatches: dict[str, Any] = {}
    if rec.get("resume_agents"):
        wire = (
            f"[OASE WETLAB_DATA_SUBMITTED]\n"
            f"Submission ID: {rec['submission_id']}\n"
            f"Submitted By: {attributed_principal}\n"
            f"Assay: {rec['assay_name']}\n"
            + (
                f"Work Order: {rec['work_order_id']}\n"
                if rec.get("work_order_id")
                else ""
            )
            + f"Workspace Path: /workspace/{full_upload_rel}\n"
            f"Payload SHA-256: {rec['payload_sha256']}\n"
            f"Summary: {rec['summary']}\n"
            f"Action Requested: Ingest verified wet-lab readout and resume campaign."
        )
        for ag_tgt in ("science-program-lead", "controller"):
            try:
                dispatches[ag_tgt] = json.loads(
                    _tool_send_message(
                        {
                            "recipient": ag_tgt,
                            "message": wire,
                            "project_id": resolved_pid,
                            "session_id": effective_sid,
                        }
                    )
                )
            except Exception as exc:
                dispatches[ag_tgt] = {"warning": str(exc)}
    result_struct = {
        "status": "WETLAB_RESULT_SUBMITTED",
        "action": action,
        "record": rec,
        "artifact_dav_path": full_upload_rel,
        "dav_log_path": dav_log_path,
        "dispatches": dispatches,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_export_scientist_audit_trail(
    args: dict[str, Any], action: str
) -> dict[str, Any]:
    resolved_pid, effective_sid, collab_mod, attributed_principal, program_slug = (
        _resolve_collab_context(args)
    )
    _ = (effective_sid, attributed_principal)
    scientist_filter = str(args.get("scientist") or "").strip() or None
    dec_entries = (
        _fetch_decision_log_entries_optional(resolved_pid, program_slug, n=50)
        if program_slug
        else []
    )
    bundle = _fetch_collaboration_bundle_optional(
        resolved_pid, program_slug, decision_log=dec_entries
    )
    integrity_errors = dict(bundle.get("integrity_errors") or {})
    if integrity_errors:
        raise RuntimeError(
            "COLLAB_INTEGRITY_ERROR: Refusing to export scientist audit trail while "
            f"collaboration streams failed integrity verification: {integrity_errors}"
        )
    trail, scientists = collab_mod.build_scientist_audit_trail(
        peer_reviews=bundle.get("peer_reviews") or [],
        cosign_gates=bundle.get("cosign_records") or [],
        handoffs=bundle.get("handoffs") or [],
        notes=bundle.get("notes") or [],
        wetlab_submissions=bundle.get("wetlab_submissions") or [],
        decision_log=dec_entries,
        scientist_filter=scientist_filter,
    )
    result_struct = {
        "status": "SCIENTIST_AUDIT_TRAIL_READY",
        "action": action,
        "project_id": resolved_pid,
        "program_slug": program_slug or None,
        "scientist_filter": scientist_filter,
        "scientists": scientists,
        "count": len(trail),
        "audit_trail": trail,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(result_struct, indent=2)}],
        "structuredContent": result_struct,
    }


def _action_read_artifact(args: dict[str, Any], action: str) -> dict[str, Any]:
    resolved_pid, effective_sid = _resolve_action_project_context(args)
    _ = action
    raw_path = str(args.get("path") or args.get("artifact_path") or "").strip()
    if not raw_path:
        raise ValueError("`path` is required for `action='read_artifact'`.")
    if raw_path.startswith("/workspace/"):
        raw_path = raw_path[len("/workspace/") :]
    clean_rel = raw_path.lstrip("/")
    if not clean_rel:
        raise ValueError(f"Invalid WebDAV artifact path: {args.get('path')!r}")

    dav_args: dict[str, Any] = {
        "project_id": resolved_pid,
        "path": clean_rel,
        "session_id": effective_sid,
    }
    for opt_key in (
        "toc_only",
        "section",
        "start_line",
        "end_line",
        "tail_lines",
        "max_chars",
    ):
        if args.get(opt_key) is not None:
            dav_args[opt_key] = args[opt_key]

    dav_out = _tool_dav_read(dav_args)
    slice_meta: dict[str, Any] | None = None
    body_text = dav_out
    sha_hex = ""
    if dav_out.startswith("<!-- OASE_DAV_SLICE "):
        first_nl = dav_out.find("\n")
        hdr_line = dav_out[:first_nl] if first_nl != -1 else dav_out
        body_text = dav_out[first_nl + 1 :] if first_nl != -1 else ""
        prefix = "<!-- OASE_DAV_SLICE "
        suffix = " -->"
        if hdr_line.endswith(suffix):
            try:
                slice_meta = json.loads(hdr_line[len(prefix) : -len(suffix)])
                sha_hex = str(slice_meta.get("sha256") or "")
            except ValueError:
                slice_meta = None
    if not sha_hex:
        sha_hex = hashlib.sha256(body_text.encode("utf-8")).hexdigest()

    result_struct = {
        "status": "ARTIFACT_READ",
        "action": "read_artifact",
        "project_id": resolved_pid,
        "path": clean_rel,
        "sha256": sha_hex,
        "slice_meta": slice_meta,
        "body": body_text,
    }
    return {
        "content": [{"type": "text", "text": dav_out}],
        "structuredContent": result_struct,
    }


_MISSION_ACTION_HANDLERS: dict[str, Callable[[dict[str, Any], str], dict[str, Any]]] = {
    "gate_decision": _action_gate_decision,
    "draft_sign_off": _action_draft_sign_off,
    "steer_agent": _action_steer_agent,
    "read_artifact": _action_read_artifact,
    "approve_advance_gate": _action_approve_advance_gate,
    "request_revision": _action_request_revision,
    "ask_science_lead": _action_ask_science_lead,
    "export_bench_package": _action_export_bench_package,
    "sync_to_eln_draft": _action_sync_to_eln_draft,
    "address_waiting_item": _action_address_waiting_item,
    "address_alert_item": _action_address_alert_item,
    "inspect_agent_logs": _action_inspect_agent_logs,
    "post_peer_review": _action_post_peer_review,
    "cosign_stage_gate": _action_cosign_stage_gate,
    "assign_scientist_handoff": _action_assign_scientist_handoff,
    "resolve_scientist_handoff": _action_resolve_scientist_handoff,
    "post_scientist_note": _action_post_scientist_note,
    "submit_wetlab_result": _action_submit_wetlab_result,
    "export_scientist_audit_trail": _action_export_scientist_audit_trail,
    "answer_scion_decision": _action_answer_scion_decision,
    "dismiss_scion_decision": _action_dismiss_scion_decision,
    "kickoff_campaign": _action_kickoff_campaign,
    "add_project_member": _action_manage_project_member,
    "update_project_member_role": _action_manage_project_member,
    "remove_project_member": _action_manage_project_member,
}


def _tool_oase_mission_action(args: dict[str, Any]) -> dict[str, Any]:
    """APP_ONLY action dispatcher for Mission Control UI 2.0 actions."""
    raw_action = str(args.get("action") or "").strip().lower()
    action = _ACTION_ALIASES.get(raw_action, raw_action)
    handler = _MISSION_ACTION_HANDLERS.get(action)
    if handler is None:
        valid_str = ", ".join(repr(a) for a in _MISSION_ACTION_HANDLERS)
        raise ValueError(f"Invalid `action` {action!r}; must be one of {valid_str}.")
    return handler(args, action)
