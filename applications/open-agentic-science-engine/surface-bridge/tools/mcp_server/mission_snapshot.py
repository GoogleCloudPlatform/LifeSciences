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

"""Concurrent Mission Control snapshot gatherers, RBAC probes, and MCP UI resource definitions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from tools.mcp_server.hub_dav import (
    _CONTENT_RANGE_RE,
    _credentials_path,
    _dav_get,
    _dav_url,
    _decision_log_rel,
    _fetch_collaboration_bundle_optional,
    _fetch_dav_body_meta,
    _liability_tracker_rel,
    _run_scion,
    _sso_http,
    _sso_http_status,
    _use_scion_cli,
)
from tools.mcp_server.session_store import (
    _PROJECT_CTRL_FLAVOR_CACHE,
    _PROJECT_CTRL_FLAVOR_LOCK,
    MISSION_CONTROL_MIME_TYPE,
    MISSION_CONTROL_RESOURCE_URI,
    _collect_local_staged_drafts,
    _economics_ledger,
    _home_dir,
    _hub_url,
    _is_safe_project_id,
    _populate_projects_cache,
    _resolve_project_id,
    _resolve_session_project_id,
    _safe_hub_url,
    _safe_parse_xml,
    _scicore_module,
    get_session_binding,
)


def _load_mission_control_html() -> str:
    """Loads the self-contained SEP-1865 Mission Control HTML, honoring `OASE_MISSION_CONTROL_HTML`."""
    override = os.environ.get("OASE_MISSION_CONTROL_HTML", "").strip()
    if override:
        override_path = os.path.abspath(os.path.expanduser(override))
        if not os.path.isfile(override_path):
            raise FileNotFoundError(
                f"OASE_MISSION_CONTROL_HTML override file does not exist: {override_path!r}"
            )
        with open(override_path, encoding="utf-8") as fh:
            html_body = fh.read()
        if not html_body.strip():
            raise ValueError(
                f"OASE_MISSION_CONTROL_HTML override file is empty: {override_path!r}"
            )
        return html_body
    return _scicore_module(
        "oase_surface_envelope"
    ).render_mission_control_mcp_app_html()


def get_resource_definitions() -> list[dict[str, Any]]:
    """Returns MCP resources exposed by `scion` (SEP-1865 `ui://` Mission Control app)."""
    return [
        {
            "uri": MISSION_CONTROL_RESOURCE_URI,
            "name": "oase Mission Control",
            "description": (
                "Hybrid B + C oase Mission Control & Scientific Storyline interactive MCP App "
                "(5-state Agent Roster, Scientific Storyline, Bit-Exact Verbatim SHA-256, "
                "Layer-0 WebDAV Artifact viewer, and Live events.ndjson Range tail)."
            ),
            "mimeType": MISSION_CONTROL_MIME_TYPE,
            "_meta": {"ui": {"prefersBorder": False}},
        }
    ]


def _resolve_authenticated_user_email() -> str:
    """Resolves the authenticated Scion Hub user's email for signed `GATE_DECISION` attribution."""
    explicit = os.environ.get("SCION_USER_EMAIL", "").strip()
    if "@" in explicit:
        return explicit

    home = _home_dir()
    cred_path = _credentials_path(home)
    hub_key = (_safe_hub_url() or "").rstrip("/")
    if hub_key and os.path.isfile(cred_path):
        try:
            with open(cred_path, encoding="utf-8") as fh:
                cred_data = json.load(fh)
            hub_entry = (
                (cred_data.get("hubs") or {}).get(hub_key)
                if isinstance(cred_data, dict)
                else None
            )
            if isinstance(hub_entry, dict) and isinstance(hub_entry.get("user"), dict):
                cached_email = str(hub_entry["user"].get("email") or "").strip()
                if "@" in cached_email:
                    return cached_email
        except (OSError, ValueError):
            pass

    me_raw = _sso_http(f"{_hub_url()}/api/v1/auth/me", method="GET")
    me_parsed = json.loads(me_raw)
    if isinstance(me_parsed, dict):
        u_obj = (
            me_parsed.get("user", me_parsed)
            if isinstance(me_parsed.get("user"), dict)
            else me_parsed
        )
        if isinstance(u_obj, dict):
            live_email = str(u_obj.get("email") or "").strip()
            if "@" in live_email:
                return live_email
    raise RuntimeError(
        "GATE_DECISION_AUTH_UNVERIFIED: could not verify authenticated user email from "
        "`SCION_USER_EMAIL`, `~/.scion/credentials.json`, or `GET /api/v1/auth/me`."
    )


def _probe_project_program_slug_optional(
    project_id: str, session_id: str
) -> str | None:
    """Best-effort read-only lookup of `program_slug` from `.oase-project-lock.json` / `.dde-project-lock.json`."""
    for lock_filename in (".oase-project-lock.json", ".dde-project-lock.json"):
        try:
            status, _hdrs, body = _dav_get(_dav_url(project_id, lock_filename))
        except (FileNotFoundError, RuntimeError, ValueError):
            continue
        if status == 200 and (body or "").strip():
            try:
                lock_data = json.loads(body)
            except ValueError:
                continue
            if isinstance(lock_data, dict):
                slug = (
                    str(
                        lock_data.get("bound_program_slug")
                        or lock_data.get("bound_program_dir")
                        or ""
                    )
                    .strip()
                    .strip("/")
                )
                if slug.startswith("workspace/"):
                    slug = slug[len("workspace/") :].strip("/")
                if slug:
                    return slug
    return None


def _fetch_events_ndjson_tail_lines(
    project_id: str,
    program_slug: str | None,
    *,
    max_lines: int = 80,
) -> list[str]:
    """Fetches the trailing lines of `.oase/control/events.ndjson` (or `.dde/control/events.ndjson`) via `Range: bytes=-16384`."""
    if not project_id or not program_slug:
        return []
    flavor_key = (project_id, program_slug)
    with _PROJECT_CTRL_FLAVOR_LOCK:
        cached_flavor = _PROJECT_CTRL_FLAVOR_CACHE.get(flavor_key)
    ctrl_order = (
        (
            cached_flavor,
            ".dde/control" if cached_flavor == ".oase/control" else ".oase/control",
        )
        if cached_flavor in (".oase/control", ".dde/control")
        else (".oase/control", ".dde/control")
    )
    for ctrl_dir in ctrl_order:
        rel_path = f"{program_slug}/{ctrl_dir}/events.ndjson"
        try:
            r_status, r_headers, r_body = _dav_get(
                _dav_url(project_id, rel_path),
                {"Range": "bytes=-16384"},
            )
        except FileNotFoundError:
            continue
        if (
            r_status == 404
            or "<title>404 Not Found</title>" in (r_body or "")
            or (r_body or "").strip() == "404 page not found"
        ):
            continue
        if r_status == 206:
            with _PROJECT_CTRL_FLAVOR_LOCK:
                _PROJECT_CTRL_FLAVOR_CACHE[flavor_key] = ctrl_dir
            cr_raw = (r_headers or {}).get("content-range", "")
            m_cr = _CONTENT_RANGE_RE.match(cr_raw.strip())
            r_start = int(m_cr.group(1)) if m_cr else 0
            part_lines = (r_body or "").splitlines()
            complete = (
                part_lines[1:] if (r_start > 0 and len(part_lines) > 1) else part_lines
            )
            return [ln for ln in complete if ln.strip()][-max_lines:]
        if r_status == 200:
            with _PROJECT_CTRL_FLAVOR_LOCK:
                _PROJECT_CTRL_FLAVOR_CACHE[flavor_key] = ctrl_dir
            return [ln for ln in (r_body or "").splitlines() if ln.strip()][-max_lines:]
        if r_status == 416:
            return []
        print(
            f"[scion_mcp_server] WebDAV Range GET {rel_path!r} in project {project_id} failed "
            f"(HTTP {r_status}): {(r_body or '')[:240]}",
            file=sys.stderr,
        )
        return []
    return []


def _persist_latest_snapshot_for_sidecar(snapshot: dict[str, Any]) -> None:
    """Atomically writes the latest Mission Control snapshot for the Mission Control side pane.

    Never fails the MCP call if the target directory is unwritable.
    """
    override = os.environ.get("OASE_MISSION_PANE_SNAPSHOT_PATH", "").strip()
    if override.lower() in ("none", "0", "false", "off"):
        return
    if not override and os.environ.get("PYTEST_CURRENT_TEST"):
        # Never let offline unit tests clobber the user's live Mission Pane snapshot file.
        return
    target = (
        Path(override).expanduser()
        if override
        else (
            Path(_home_dir())
            / ".local"
            / "share"
            / "oase-mission-pane"
            / "latest_snapshot.json"
        )
    )
    tmp_path = target.with_name(
        f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    )
    try:
        existed = target.parent.exists()
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not existed:
            os.chmod(target.parent, 0o700)
        encoded = json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_path, target)
    except OSError as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        print(
            f"[scion_mcp_server] Could not persist sidecar snapshot to {target}: {exc}",
            file=sys.stderr,
        )


def _enforce_snapshot_budget(
    structured: dict[str, Any], *, max_bytes: int = 950_000
) -> dict[str, Any]:
    """Keeps `structuredContent` strictly under the 1 MiB MCP payload cap without mutating `verbatim_raw`."""
    encoded = json.dumps(structured).encode("utf-8")
    if len(encoded) <= max_bytes:
        return structured
    trimmed = dict(structured)
    if (
        isinstance(trimmed.get("events_tail"), list)
        and len(trimmed["events_tail"]) > 20
    ):
        trimmed["events_tail"] = list(trimmed["events_tail"][-20:])
    while len(json.dumps(trimmed).encode("utf-8")) > max_bytes:
        sl = list(trimmed.get("storyline") or [])
        non_urgent_idx = next(
            (
                i
                for i in range(len(sl) - 1, -1, -1)
                if sl[i].get("status") not in ("Needs You", "Alert")
            ),
            None,
        )
        if non_urgent_idx is not None:
            sl.pop(non_urgent_idx)
            trimmed["storyline"] = sl
            continue
        if isinstance(trimmed.get("events_tail"), list) and trimmed["events_tail"]:
            trimmed["events_tail"] = trimmed["events_tail"][1:]
            continue
        break
    trimmed["budget_trimmed"] = True
    return trimmed


_DOC_FULL_TEXT_MAX_CHARS = 16_000
_WO_DOC_FILE_RE = re.compile(r"^(WO-[A-Za-z0-9]+)-r(\d+)\.json$", re.IGNORECASE)
_GENERIC_WO_TITLE_RE = re.compile(
    r"^(?:Work\s+Order\s+)?WO-[A-Za-z0-9]+(?:-r\d+)?(?:\s+Execution)?$", re.IGNORECASE
)


def _cap_full_text(text: str, *, max_chars: int = _DOC_FULL_TEXT_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "\n...[truncated]"
    return text[: max(0, max_chars - len(suffix))] + suffix


def _normalize_wo_status(raw_state: Any) -> str:
    s = str(raw_state or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not s:
        return "Working"
    if any(
        tok in s
        for tok in (
            "gate_required",
            "needs_you",
            "awaiting_sign",
            "awaiting_approval",
            "sign_off",
        )
    ):
        return "Needs You"
    if any(
        tok in s
        for tok in (
            "blocked",
            "failed",
            "fail",
            "error",
            "alert",
            "critical",
            "rejected",
        )
    ):
        return "Alert"
    if any(
        tok in s
        for tok in (
            "scientifically_accepted",
            "completed",
            "complete",
            "done",
            "accepted",
            "approved",
            "pass",
        )
    ):
        return "Done"
    if any(
        tok in s
        for tok in (
            "waiting",
            "pending",
            "queued",
            "paused",
            "idle",
            "draft",
            "created",
        )
    ):
        return "Waiting"
    if any(
        tok in s
        for tok in (
            "running",
            "in_progress",
            "working",
            "active",
            "executing",
            "dispatched",
            "started",
        )
    ):
        return "Working"
    return "Working"


def _fetch_decision_log_entries_optional(
    project_id: str,
    program_slug: str | None,
    *,
    n: int = 15,
) -> list[dict[str, Any]]:
    """Fetches latest structured DEC-### entries from WebDAV decision-log.md; fails soft to [] if absent."""
    if not program_slug:
        return []
    log_path = _decision_log_rel(program_slug)
    try:
        body, _meta = _fetch_dav_body_meta(project_id, log_path, use_cache=True)
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(
            f"[scion_mcp_server] decision_log fetch skipped for {project_id}/{log_path}: {exc}",
            file=sys.stderr,
        )
        return []
    reads = _scicore_module("oase_reads")
    view = reads.decision_log_view(body, path=log_path, n=n)
    raw_entries = view.get("entries")
    if not isinstance(raw_entries, list):
        return []
    body_lines = body.splitlines()
    out: list[dict[str, Any]] = []
    for raw_e in raw_entries:
        if not isinstance(raw_e, dict):
            continue
        entry = dict(raw_e)
        entry["source_path"] = log_path
        start_ln = entry.get("line")
        end_ln = entry.get("end_line")
        if (
            isinstance(start_ln, int)
            and isinstance(end_ln, int)
            and start_ln >= 1
            and end_ln >= start_ln
        ):
            section = "\n".join(body_lines[start_ln - 1 : end_ln])
            entry["full_text"] = _cap_full_text(section)
        else:
            entry["full_text"] = _cap_full_text(str(entry.get("summary") or ""))
        out.append(entry)
    return out


def _fetch_liability_tracker_md_optional(
    project_id: str,
    program_slug: str | None,
) -> tuple[str | None, str | None]:
    """Fetches WebDAV `liability-tracker.md`; fails soft to `(None, None)` if absent."""
    if not project_id or not program_slug:
        return None, None
    liab_path = _liability_tracker_rel(program_slug)
    try:
        body, _meta = _fetch_dav_body_meta(project_id, liab_path, use_cache=True)
        return body, liab_path
    except FileNotFoundError:
        return None, None
    except Exception as exc:
        print(
            f"[scion_mcp_server] liability_tracker fetch skipped for {project_id}/{liab_path}: {exc}",
            file=sys.stderr,
        )
        return None, None


def _extract_auth_me_role(me_obj: Any) -> tuple[str, dict[str, Any]]:
    """Extracts `(role, flat_me_dict)` from `/api/v1/auth/me` (supports flat or `{"user": {...}}`)."""
    flat: dict[str, Any] = {}
    if isinstance(me_obj, dict):
        user_sub = me_obj.get("user")
        if isinstance(user_sub, dict):
            flat.update(user_sub)
        for k, v in me_obj.items():
            if k != "user" and v is not None:
                flat[k] = v
    role = str(flat.get("role") or "unknown").strip().lower() or "unknown"
    return role, flat


def _fetch_auth_me_optional(hub_url: str) -> dict[str, Any] | None:
    """Fetches `GET /api/v1/auth/me` via `_sso_http_status`; fails soft to `None`."""
    clean_hub = str(hub_url or "").rstrip("/")
    if not clean_hub:
        return None
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/auth/me", method="GET")
        if status == 200 and body and body.strip():
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                return parsed
    except Exception as exc:
        print(f"[scion_mcp_server] auth/me fetch skipped: {exc}", file=sys.stderr)
    return None


_HUB_AUTH_REJECT_HTTP_RE = re.compile(r"\bHTTP\s+(?:401|403)\b")


def _is_hub_auth_rejection_body(body: str) -> bool:
    head_lower = (body or "")[:500].lower()
    return (
        "401 unauthorized" in head_lower
        or "<title>signin" in head_lower
        or "<title>sign in" in head_lower
    )


def _is_hub_app_auth_rejection(exc: BaseException) -> bool:
    text = str(exc)
    if "SCION_HUB_AUTH_ERROR" not in text:
        return False
    text_lower = text.lower()
    return (
        bool(_HUB_AUTH_REJECT_HTTP_RE.search(text))
        or "hub authentication rejected" in text_lower
        or "401 unauthorized" in text_lower
        or "<title>signin" in text_lower
        or "<title>sign in" in text_lower
    )


def _fetch_auth_me_for_verification(hub_url: str) -> dict[str, Any] | None:
    """Fetches `GET /api/v1/auth/me`, failing closed on auth/transport rejections and sign-in pages.

    Returns ``None`` only when the Hub is unreachable/offline or returns a
    non-authentication error, never when credentials are rejected.
    """
    clean_hub = str(hub_url or "").rstrip("/")
    if not clean_hub:
        return None
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/auth/me", method="GET")
    except Exception as exc:
        if _scicore_module("iap_transport").is_transport_error(exc):
            raise PermissionError(
                "HUB_AUTH_REJECTED: Scion Hub transport authentication was rejected."
            ) from exc
        if _is_hub_app_auth_rejection(exc):
            raise PermissionError(
                "HUB_AUTH_REJECTED: Scion Hub rejected app-layer authentication."
            ) from exc
        print(
            f"[scion_mcp_server] auth/me verification skipped: {exc}", file=sys.stderr
        )
        return None
    if status in (401, 403):
        raise PermissionError(
            f"HUB_AUTH_REJECTED: Scion Hub rejected authentication for `/api/v1/auth/me` (HTTP {status})."
        )
    if _is_hub_auth_rejection_body(body):
        raise PermissionError(
            "HUB_AUTH_REJECTED: Scion Hub returned an authentication rejection page for `/api/v1/auth/me`."
        )
    if status != 200 or not (body and body.strip()):
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _fetch_project_members_optional(
    hub_url: str,
    project_id: str,
) -> dict[str, Any] | None:
    """Fetches `GET /api/v1/projects/{projectId}/members`; fails soft to `None`."""
    clean_hub = str(hub_url or "").rstrip("/")
    clean_pid = str(project_id or "").strip()
    if not clean_hub or not clean_pid or not _is_safe_project_id(clean_pid):
        return None
    encoded_pid = urllib.parse.quote(clean_pid, safe="")
    try:
        status, body = _sso_http_status(
            f"{clean_hub}/api/v1/projects/{encoded_pid}/members",
            method="GET",
        )
        if status == 200 and body and body.strip():
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                return parsed
    except Exception as exc:
        print(
            f"[scion_mcp_server] project members fetch skipped for {clean_pid}: {exc}",
            file=sys.stderr,
        )
    return None


def _fetch_admin_roles_optional(hub_url: str) -> list[dict[str, Any]]:
    """Fetches `GET /api/v1/admin/roles`; gracefully degrades to `[]` on 403/404 or error."""
    clean_hub = str(hub_url or "").rstrip("/")
    if not clean_hub:
        return []
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/admin/roles", method="GET")
        if status != 200 or not body or not body.strip():
            return []
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            raw_list = parsed.get("roles")
            if not isinstance(raw_list, list):
                raw_list = parsed.get("items")
            if isinstance(raw_list, list):
                return [r for r in raw_list if isinstance(r, dict)]
        elif isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict)]
    except Exception as exc:
        print(f"[scion_mcp_server] admin/roles fetch skipped: {exc}", file=sys.stderr)
    return []


def _require_oase_admin(hub_url: str, action_name: str) -> dict[str, Any] | None:
    """Fail-closed guard verifying caller has Hub `role == 'admin'` via `GET /api/v1/auth/me`."""
    clean_hub = str(hub_url or "").rstrip("/")
    role = "unknown"
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/auth/me", method="GET")
        if status == 200 and body and body.strip():
            parsed = json.loads(body)
            role, _flat = _extract_auth_me_role(parsed)
            if role == "admin":
                return None
    except Exception:
        role = "unknown"
    return {
        "ok": False,
        "error_code": "ADMIN_REQUIRED",
        "http_status": 403,
        "message": f"Only oase admin-level users can perform {action_name} (current role: {role}).",
    }


def _require_member_management_access(
    hub_url: str,
    project_id: str,
    action_name: str,
) -> dict[str, Any] | None:
    """Fail-closed guard allowing Hub `role == 'admin'` OR project `canManageMembers == True`."""
    clean_hub = str(hub_url or "").rstrip("/")
    role = "unknown"
    caller_ids: set = set()
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/auth/me", method="GET")
        if status == 200 and body and body.strip():
            parsed = json.loads(body)
            role, flat = _extract_auth_me_role(parsed)
            if role == "admin":
                return None
            for k in ("id", "userId", "user_id", "email"):
                v = str(flat.get(k) or "").strip().lower()
                if v:
                    caller_ids.add(v)
    except Exception:
        role = "unknown"

    if project_id:
        encoded_pid = urllib.parse.quote(project_id, safe="")
        try:
            m_status, m_body = _sso_http_status(
                f"{clean_hub}/api/v1/projects/{encoded_pid}/members",
                method="GET",
            )
            if m_status == 200 and m_body and m_body.strip():
                m_parsed = json.loads(m_body)
                if isinstance(m_parsed, dict):
                    caps = (
                        m_parsed.get("_capabilities")
                        or m_parsed.get("capabilities")
                        or {}
                    )
                    if isinstance(caps, dict) and bool(
                        caps.get("canManageMembers") or caps.get("can_manage_members")
                    ):
                        return None
                    if caller_ids and isinstance(m_parsed.get("items"), list):
                        for it in m_parsed["items"]:
                            if not isinstance(it, dict):
                                continue
                            pid_l = (
                                str(
                                    it.get("principalId")
                                    or it.get("principal_id")
                                    or ""
                                )
                                .strip()
                                .lower()
                            )
                            rname_l = (
                                str(it.get("roleName") or it.get("role_name") or "")
                                .strip()
                                .lower()
                            )
                            if pid_l in caller_ids and rname_l in (
                                "project-owner",
                                "project-admin",
                            ):
                                return None
        except Exception:
            pass

    return {
        "ok": False,
        "error_code": "ADMIN_REQUIRED",
        "http_status": 403,
        "message": f"Only oase admin-level users can perform {action_name} (current role: {role}).",
    }


_PROJECT_ROLE_RANK: dict[str, int] = {
    "project-owner": 3,
    "project-admin": 2,
    "project-member": 1,
}


def _extract_verified_project_roles(
    hub_url: str,
    project_id: str,
    caller_ids: set[str],
) -> list[str]:
    members_raw = _fetch_project_members_optional(hub_url, project_id)
    if not isinstance(members_raw, dict) or not isinstance(
        members_raw.get("items"), list
    ):
        return []
    matched: list[tuple[int, str]] = []
    for item in members_raw["items"]:
        if not isinstance(item, dict):
            continue
        ptype = (
            str(item.get("principalType") or item.get("principal_type") or "user")
            .strip()
            .lower()
        )
        if ptype != "user":
            continue
        pid_l = (
            str(item.get("principalId") or item.get("principal_id") or "")
            .strip()
            .lower()
        )
        if not pid_l or pid_l not in caller_ids:
            continue
        rname = str(item.get("roleName") or item.get("role_name") or "").strip()
        if rname:
            matched.append((_PROJECT_ROLE_RANK.get(rname.lower(), 0), rname))
    matched.sort(key=lambda pair: pair[0], reverse=True)
    return [rname for _rank, rname in matched]


def _resolve_verified_caller_roles(
    user_email: str,
    *,
    project_id: str | None = None,
    require_live_hub_auth: bool = False,
    hub_role_allowlist: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Resolves verified roles for the authenticated principal from config.toml and Scion Hub RBAC.

    Sources (highest priority first):
      1. Operator-configured ``[signoff_roles]`` table in ``~/.config/oase/config.toml``.
      2. Live Scion Hub project membership roles (``GET /api/v1/projects/{project_id}/members``)
         and global Hub role (``GET /api/v1/auth/me``) when Hub verifies the same principal
         (optionally filtered by lowercase ``hub_role_allowlist`` while leaving ``[signoff_roles]``
         unfiltered).

    Never reads client-supplied MCP tool arguments. Raises ``PermissionError`` when a
    live Hub explicitly rejects credentials (HTTP 401/403 or transport-auth rejection),
    when ``/api/v1/auth/me`` omits or contradicts ``user_email``, or when
    ``require_live_hub_auth=True`` and live ``/api/v1/auth/me`` cannot be confirmed.
    """
    clean_pid: str | None = None
    if project_id is not None:
        clean_pid = str(project_id).strip()
        if clean_pid and not _is_safe_project_id(clean_pid):
            raise ValueError(
                f"Invalid project_id for role verification: {project_id!r}"
            )
        clean_pid = clean_pid or None

    cfg_mod = _scicore_module("platform_config")
    norm_email = cfg_mod.normalize_role_principal(user_email)
    if not norm_email:
        if require_live_hub_auth:
            raise PermissionError(
                "HUB_AUTH_UNVERIFIED: authenticated caller principal is empty."
            )
        return ()

    roles: list[str] = []
    seen_lower: set[str] = set()

    def _add(role_val: Any) -> None:
        r = str(role_val or "").strip()
        if r and r.lower() not in seen_lower:
            seen_lower.add(r.lower())
            roles.append(r)

    for cfg_role in cfg_mod.signoff_roles_for_principal(user_email):
        _add(cfg_role)

    hub_url = (_safe_hub_url() or "").rstrip("/")
    auth_me = _fetch_auth_me_for_verification(hub_url) if hub_url else None
    if not isinstance(auth_me, dict):
        if require_live_hub_auth:
            raise PermissionError(
                "HUB_AUTH_UNVERIFIED: live Scion Hub `/api/v1/auth/me` verification is required."
            )
        return tuple(roles)

    hub_role, flat_me = _extract_auth_me_role(auth_me)
    me_email = cfg_mod.normalize_role_principal(flat_me.get("email") or "")
    if not me_email or me_email != norm_email:
        # Live Hub either omitted email or authenticated a different principal
        # than user_email: fail closed (never echo email PII, never fall through).
        raise PermissionError(
            "HUB_PRINCIPAL_MISMATCH: live Scion Hub `/api/v1/auth/me` principal "
            "could not be verified against the authenticated caller."
        )

    caller_ids = {
        str(flat_me.get(k) or "").strip().lower()
        for k in ("id", "userId", "user_id", "email")
        if str(flat_me.get(k) or "").strip()
    }
    hub_roles: list[str] = []
    if clean_pid and caller_ids:
        hub_roles.extend(
            _extract_verified_project_roles(hub_url, clean_pid, caller_ids)
        )
    if hub_role and hub_role != "unknown":
        hub_roles.append(hub_role)

    for rname in hub_roles:
        if hub_role_allowlist is None or rname.lower() in hub_role_allowlist:
            _add(rname)

    return tuple(roles)


def _resolve_project_role_uuid(
    hub_url: str,
    *,
    role_name: str | None = None,
    role_definition_id: str | None = None,
) -> tuple[str | None, str, dict[str, Any] | None]:
    """Resolves a project role name (`project-member`|`project-admin`|`project-owner`) to its dynamic Hub UUID."""
    explicit_id = str(role_definition_id or "").strip()
    clean_name = str(role_name or "").strip()
    if explicit_id:
        return explicit_id, clean_name, None
    if not clean_name:
        return (
            None,
            "",
            {
                "ok": False,
                "error_code": "INVALID_ROLE",
                "http_status": 400,
                "message": "Either `role_name` or `role_definition_id` is required.",
            },
        )
    clean_hub = str(hub_url or "").rstrip("/")
    try:
        status, body = _sso_http_status(f"{clean_hub}/api/v1/admin/roles", method="GET")
    except Exception as exc:
        return (
            None,
            clean_name,
            {
                "ok": False,
                "error_code": "ROLES_LOOKUP_FAILED",
                "http_status": 502,
                "message": f"Failed to query {clean_hub}/api/v1/admin/roles: {exc}",
            },
        )
    if status != 200 or not body or not body.strip():
        return (
            None,
            clean_name,
            {
                "ok": False,
                "error_code": "ROLES_LOOKUP_FAILED",
                "http_status": status or 502,
                "message": f"GET {clean_hub}/api/v1/admin/roles returned HTTP {status}: {(body or '').strip()[:300]}",
            },
        )
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        return (
            None,
            clean_name,
            {
                "ok": False,
                "error_code": "ROLES_LOOKUP_FAILED",
                "http_status": 502,
                "message": f"Invalid JSON from GET {clean_hub}/api/v1/admin/roles: {exc}",
            },
        )
    raw_list: list[Any] = []
    if isinstance(parsed, dict):
        cand = parsed.get("roles")
        if not isinstance(cand, list):
            cand = parsed.get("items")
        if isinstance(cand, list):
            raw_list = cand
    elif isinstance(parsed, list):
        raw_list = parsed

    target_l = clean_name.lower()
    for r in raw_list:
        if not isinstance(r, dict):
            continue
        scope = str(r.get("scopeType") or r.get("scope_type") or "").strip().lower()
        rname = str(r.get("name") or "").strip()
        rid = str(r.get("id") or "").strip()
        if scope == "project" and rid and rname.lower() == target_l:
            return rid, rname, None

    return (
        None,
        clean_name,
        {
            "ok": False,
            "error_code": "PROJECT_ROLE_NOT_FOUND",
            "http_status": 404,
            "message": f"Project role {clean_name!r} not found in GET {clean_hub}/api/v1/admin/roles.",
        },
    )


def _fetch_work_order_docs_optional(
    project_id: str,
    program_slug: str | None,
    *,
    max_docs: int = 25,
) -> list[dict[str, Any]]:
    """Fetches highest-revision `WO-*-r*.json` docs from WebDAV `.oase/control/work-orders/`; fails soft to `[]`."""
    if not project_id or not program_slug:
        return []
    flavor_key = (project_id, program_slug)
    with _PROJECT_CTRL_FLAVOR_LOCK:
        cached_flavor = _PROJECT_CTRL_FLAVOR_CACHE.get(flavor_key)
    ctrl_order = (
        (
            cached_flavor,
            ".dde/control" if cached_flavor == ".oase/control" else ".oase/control",
        )
        if cached_flavor in (".oase/control", ".dde/control")
        else (".oase/control", ".dde/control")
    )

    selected_dir: str | None = None
    best_by_wo: dict[str, tuple[int, str, str]] = {}
    for ctrl_dir in ctrl_order:
        wo_dir = f"{program_slug}/{ctrl_dir}/work-orders"
        url = _dav_url(project_id, wo_dir)
        if not url.endswith("/"):
            url += "/"
        try:
            status, xml_text = _sso_http_status(
                url, method="PROPFIND", headers=["Depth: 1"]
            )
        except Exception as exc:
            print(
                f"[scion_mcp_server] work_orders PROPFIND skipped for {project_id}/{wo_dir}: {exc}",
                file=sys.stderr,
            )
            continue
        if (
            status is None
            or status == 404
            or "<title>404 Not Found</title>" in (xml_text or "")
            or "404 page not found" in (xml_text or "").lower()
        ):
            continue
        if status >= 400:
            print(
                f"[scion_mcp_server] work_orders PROPFIND HTTP {status} for {project_id}/{wo_dir}",
                file=sys.stderr,
            )
            continue
        try:
            root = _safe_parse_xml(xml_text)
        except (ET.ParseError, ValueError) as exc:
            print(
                f"[scion_mcp_server] work_orders XML parse error for {project_id}/{wo_dir}: {exc}",
                file=sys.stderr,
            )
            continue
        with _PROJECT_CTRL_FLAVOR_LOCK:
            _PROJECT_CTRL_FLAVOR_CACHE[flavor_key] = ctrl_dir
        selected_dir = wo_dir
        ns = {"D": "DAV:"}
        for resp in root.findall("D:response", ns):
            href_el = resp.find("D:href", ns)
            if href_el is None or not href_el.text:
                continue
            href = urllib.parse.unquote(href_el.text).rstrip("/")
            basename = href.split("/")[-1]
            m = _WO_DOC_FILE_RE.match(basename)
            if not m:
                continue
            wo_id = m.group(1).upper()
            rev = int(m.group(2))
            prev = best_by_wo.get(wo_id)
            if prev is None or rev > prev[0]:
                best_by_wo[wo_id] = (rev, basename, f"{wo_dir}/{basename}")
        break

    if not selected_dir or not best_by_wo:
        return []

    def _wo_sort_key(item: tuple[str, tuple[int, str, str]]) -> tuple[int, str]:
        wo_key = item[0]
        m_num = re.search(r"(\d+)", wo_key)
        return (int(m_num.group(1)) if m_num else 0, wo_key)

    ordered = sorted(best_by_wo.items(), key=_wo_sort_key, reverse=True)[
        : max(1, int(max_docs))
    ]

    def _load_one(wo_id: str, rev: int, rel_path: str) -> dict[str, Any] | None:
        try:
            raw_body, _meta = _fetch_dav_body_meta(project_id, rel_path, use_cache=True)
            doc = json.loads(raw_body)
        except Exception as exc:
            print(
                f"[scion_mcp_server] work_order doc fetch skipped for {project_id}/{rel_path}: {exc}",
                file=sys.stderr,
            )
            return None
        if not isinstance(doc, dict):
            return None

        wid = str(doc.get("work_order_id") or doc.get("id") or wo_id).strip() or wo_id
        try:
            doc_rev = (
                int(doc.get("revision")) if doc.get("revision") is not None else rev
            )
        except (TypeError, ValueError):
            doc_rev = rev
        dq = str(doc.get("decision_question") or "").strip()
        raw_title = str(doc.get("title") or "").strip()
        if dq:
            title = dq
        elif raw_title and not _GENERIC_WO_TITLE_RE.match(raw_title):
            title = raw_title
        else:
            title = raw_title or f"Work Order {wid}"
        if len(title) > 160:
            title = title[:157].rstrip() + "..."

        requested_role = str(
            doc.get("requested_role")
            or doc.get("role")
            or doc.get("assigned_role")
            or ""
        ).strip()
        stage = (
            str(doc.get("stage") or doc.get("stage_id") or "").strip() or "Work Orders"
        )
        cycle = doc.get("cycle")
        raw_state = str(doc.get("state") or doc.get("status") or "").strip()
        norm_status = _normalize_wo_status(raw_state)
        context_val = doc.get("context")
        updated_at = str(
            doc.get("updated_at")
            or doc.get("updatedAt")
            or doc.get("created_at")
            or doc.get("createdAt")
            or ""
        ).strip()

        agents_list: list[str] = []
        for ag_cand in (
            requested_role,
            str(doc.get("assigned_agent") or "").strip(),
            str(doc.get("agent") or "").strip(),
        ):
            if ag_cand and ag_cand not in agents_list:
                agents_list.append(ag_cand)

        header_lines = [
            f"# {wid} (r{doc_rev})",
            f"Status: {norm_status}" + (f" ({raw_state})" if raw_state else ""),
            f"Stage: {stage}"
            + (
                f" | Cycle: {cycle}" if cycle is not None and str(cycle).strip() else ""
            ),
        ]
        if requested_role:
            header_lines.append(f"Requested Role: {requested_role}")
        header_lines.append(f"Source: {rel_path}")
        if dq:
            header_lines.append(f"\n### Decision Question\n{dq}")
        if context_val is not None and str(context_val).strip():
            if isinstance(context_val, dict):
                ctx_parts: list[str] = []
                if context_val.get("target"):
                    ctx_parts.append(f"- **Target:** {context_val['target']}")
                raw_content = str(context_val.get("content") or "").strip()
                if raw_content:
                    # Convert inline " - Key: Value" sequences into clean Markdown list items.
                    formatted_content = re.sub(
                        r"\s+-\s+([A-Za-z0-9][A-Za-z0-9 /_-]{1,40}:)",
                        r"\n- **\1**",
                        raw_content,
                    )
                    ctx_parts.append(formatted_content)
                links = context_val.get("artifact_links")
                if isinstance(links, list) and links:
                    ctx_parts.append(
                        "- **Artifact Links:** " + ", ".join(str(x) for x in links)
                    )
                if context_val.get("snapshot"):
                    snap_ref = str(context_val["snapshot"])
                    snap_sha = str(context_val.get("snapshot_sha256") or "")[:12]
                    ctx_parts.append(
                        f"- **Context Snapshot:** `{snap_ref}`"
                        + (f" (`{snap_sha}`)" if snap_sha else "")
                    )
                for ck, cv in context_val.items():
                    if ck in (
                        "target",
                        "content",
                        "artifact_links",
                        "snapshot",
                        "snapshot_sha256",
                    ):
                        continue
                    if cv not in (None, "", [], {}):
                        ctx_parts.append(f"- **{ck}:** {cv}")
                ctx_str = "\n".join(ctx_parts).strip()
            else:
                ctx_str = str(context_val).strip()
            if ctx_str:
                header_lines.append(f"\n### Context & Scope\n{ctx_str}")
        pretty_json = json.dumps(doc, indent=2, ensure_ascii=False)
        full_text = _cap_full_text(
            "\n".join(header_lines) + "\n\n--- Work Order JSON ---\n" + pretty_json
        )

        return {
            "work_order_id": wid,
            "revision": doc_rev,
            "title": title,
            "decision_question": dq,
            "requested_role": requested_role,
            "stage": stage,
            "cycle": cycle,
            "state": raw_state,
            "status": norm_status,
            "context": context_val,
            "source_path": rel_path,
            "updated_at": updated_at,
            "agents": agents_list,
            "summary": dq
            or str(doc.get("summary") or doc.get("objective") or "").strip(),
            "full_text": full_text,
        }

    docs: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(6, len(ordered))) as pool:
        futs = [
            pool.submit(_load_one, wo_id, rev, rel_path)
            for wo_id, (rev, _fn, rel_path) in ordered
        ]
        for fut in futs:
            item = fut.result()
            if item is not None:
                docs.append(item)
    return docs


def _dav_propfind_entries_optional(
    project_id: str, rel_dir: str
) -> list[dict[str, Any]]:
    """Lists immediate WebDAV children (files and directories) under `rel_dir`; fails soft to `[]`."""
    clean_rel = str(rel_dir or "").strip().strip("/")
    url = _dav_url(project_id, clean_rel)
    if not url.endswith("/"):
        url += "/"
    try:
        status, xml_text = _sso_http_status(
            url, method="PROPFIND", headers=["Depth: 1"]
        )
    except Exception:
        return []
    if (
        status is None
        or status >= 400
        or "<title>404 Not Found</title>" in (xml_text or "")
    ):
        return []
    try:
        root = _safe_parse_xml(xml_text)
    except (ET.ParseError, ValueError):
        return []
    ns = {"D": "DAV:"}
    prefix_marker = f"/api/v1/projects/{project_id}/dav/"
    out: list[dict[str, Any]] = []
    for resp in root.findall("D:response", ns):
        href_el = resp.find("D:href", ns)
        prop = resp.find("D:propstat/D:prop", ns)
        if href_el is None or prop is None:
            continue
        href = urllib.parse.unquote(href_el.text or "")
        rel = (
            href.split(prefix_marker, 1)[1].strip("/")
            if prefix_marker in href
            else href.strip("/")
        )
        if not rel or rel == clean_rel:
            continue
        is_dir = prop.find("D:resourcetype/D:collection", ns) is not None
        size_el = prop.find("D:getcontentlength", ns)
        out.append(
            {
                "rel_path": rel,
                "name": rel.split("/")[-1],
                "is_dir": is_dir,
                "size": int(size_el.text)
                if (size_el is not None and size_el.text and size_el.text.isdigit())
                else 0,
            }
        )
    return out


def _fetch_dav_artifacts_and_sop_optional(
    project_id: str,
    program_slug: str | None,
    decision_log: Sequence[dict[str, Any]] = (),
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
]:
    """Discovers live Layer-0 WebDAV deliverable artifacts and Experiment SOP/wet-lab gate metadata.

    Generic across all campaigns (zero hardcoded domain names): inspects root deliverables,
    `findings/*`, `program-state/`, `executive/`, and `gates/*`, hashing each discovered file
    and loading any wet-lab readiness or SOP markdown document for the Artifacts & ELN pane.
    """
    if not project_id or not program_slug:
        return [], None, None, None

    slug = program_slug.strip("/")
    candidate_files: list[tuple[str, str]] = []  # (rel_path, stage_label)
    seen_paths: set[str] = set()

    def _add_file(rel_p: str, stage_lbl: str) -> None:
        if rel_p in seen_paths:
            return
        fname = rel_p.split("/")[-1].lower()
        if not (
            fname.endswith(".md")
            or fname.endswith(".json")
            or fname.endswith(".csv")
            or fname.endswith(".tsv")
        ):
            return
        if fname.startswith(".") or fname.endswith(".ndjson"):
            return
        seen_paths.add(rel_p)
        candidate_files.append((rel_p, stage_lbl))

    # 1. Probe root, executive, program-state, findings, and gates concurrently
    top_dirs = [
        (slug, "Campaign Root"),
        (f"{slug}/executive", "Executive Summary"),
        (f"{slug}/program-state", "Program State"),
        (f"{slug}/findings", "Findings"),
        (f"{slug}/gates", "Stage Gates"),
    ]
    sub_dirs_to_scan: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {
            pool.submit(_dav_propfind_entries_optional, project_id, d): (d, lbl)
            for d, lbl in top_dirs
        }
        for fut in as_completed(futs):
            d_path, lbl = futs[fut]
            for ent in fut.result():
                if ent["is_dir"]:
                    if d_path in (f"{slug}/findings", f"{slug}/gates"):
                        sub_lbl = f"{lbl} / {ent['name']}"
                        sub_dirs_to_scan.append((ent["rel_path"], sub_lbl))
                else:
                    if d_path == slug and ent["name"].lower() not in (
                        "validation_record.md",
                        "experiment-sop.md",
                        "wet-lab-sop.md",
                    ):
                        continue
                    _add_file(ent["rel_path"], lbl)

    if sub_dirs_to_scan:
        with ThreadPoolExecutor(max_workers=min(8, len(sub_dirs_to_scan))) as pool:
            futs = {
                pool.submit(_dav_propfind_entries_optional, project_id, d): lbl
                for d, lbl in sub_dirs_to_scan
            }
            for fut in as_completed(futs):
                lbl = futs[fut]
                for ent in fut.result():
                    if not ent["is_dir"]:
                        _add_file(ent["rel_path"], lbl)

    if not candidate_files:
        return [], None, None, None

    # Prioritize core scientific deliverables and cap concurrent downloads
    def _rank_file(item: tuple[str, str]) -> tuple[int, str]:
        rp = item[0].lower()
        if "sop" in rp or "wet-lab" in rp or "wet_lab" in rp:
            return (0, rp)
        if "validation_record" in rp or "/findings/" in rp:
            return (1, rp)
        if "/gates/" in rp or "decision-log" in rp or "liability-tracker" in rp:
            return (2, rp)
        return (3, rp)

    candidate_files.sort(key=_rank_file)
    selected = candidate_files[:14]

    artifacts: list[dict[str, Any]] = []
    sop_doc: dict[str, Any] | None = None
    sop_rel_path: str | None = None

    def _fetch_one(
        rel_p: str, stage_lbl: str
    ) -> tuple[dict[str, Any], str | None] | None:
        try:
            body, _meta = _fetch_dav_body_meta(project_id, rel_p, use_cache=True)
        except Exception:
            return None
        sha = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()
        fname = rel_p.split("/")[-1]
        rec = {
            "name": fname,
            "path": rel_p,
            "stage": stage_lbl,
            "sha256": sha,
            "size_bytes": len(body.encode("utf-8", errors="replace")),
            "kind": "sop"
            if (
                "sop" in fname.lower()
                or "wet-lab" in fname.lower()
                or "wet_lab" in fname.lower()
            )
            else "file",
        }
        is_sop = rec["kind"] == "sop"
        if fname.lower().endswith(".md"):
            rec["excerpt"] = _cap_full_text(body, max_chars=7400)
        return rec, (body if is_sop else None)

    with ThreadPoolExecutor(max_workers=min(6, len(selected))) as pool:
        futs = [pool.submit(_fetch_one, rp, lbl) for rp, lbl in selected]
        for fut in futs:
            res = fut.result()
            if res is None:
                continue
            rec, sop_body = res
            artifacts.append(rec)
            if sop_body and sop_doc is None:
                sop_rel_path = rec["path"]
                first_heading = next(
                    (
                        ln.lstrip("#").strip()
                        for ln in sop_body.splitlines()
                        if ln.strip().startswith("#")
                    ),
                    rec["name"],
                )
                m_pid = re.search(
                    r"Protocol\s+ID\*{0,2}\s*:\s*\*{0,2}\s*([A-Za-z0-9._-]+)",
                    sop_body,
                    flags=re.IGNORECASE,
                )
                parsed_pid = (
                    m_pid.group(1).strip()
                    if m_pid
                    else f"SOP-{rec['sha256'][:8].upper()}"
                )
                sop_doc = {
                    "title": first_heading,
                    "protocol_id": parsed_pid,
                    "source_path": rec["path"],
                    "sha256": rec["sha256"],
                    "markdown": _cap_full_text(sop_body, max_chars=8000),
                }

    wet_lab_reached = bool(sop_doc) or any(
        "wet-lab" in str(d.get("title") or "").lower()
        or "wet-lab" in str(d.get("summary") or "").lower()
        or "wet_lab" in str(d.get("status") or "").lower()
        for d in (decision_log or [])
        if isinstance(d, dict)
    )
    wet_lab_gate: dict[str, Any] | None = None
    if wet_lab_reached or sop_doc is not None:
        wet_lab_gate = {
            "wet_lab_gate_reached": wet_lab_reached,
            "reason": (
                "Computational boundary reached; autonomous spend paused pending wet-lab validation."
                if wet_lab_reached
                else "Wet-lab protocol staged."
            ),
            "sop_path": sop_rel_path,
            "experiment_sop": sop_doc,
        }

    bench_artifacts: dict[str, Any] = {
        "project_id": project_id,
        "program_slug": slug,
        "source": "scion_webdav",
        "file_count": len(artifacts),
        "sop_attached": sop_doc is not None,
        "sop_path": sop_rel_path,
    }
    return artifacts, bench_artifacts, wet_lab_gate, sop_doc


def _materialize_dav_bench_dir(
    project_id: str, program_slug: str
) -> tuple[Path, list[str]]:
    """Materializes live WebDAV campaign deliverables into a local export directory for portable archiving."""
    artifacts, _ba, _wlg, _sop = _fetch_dav_artifacts_and_sop_optional(
        project_id, program_slug
    )
    if not artifacts:
        raise ValueError(
            f"No live WebDAV deliverable artifacts found for project={project_id!r}, program_slug={program_slug!r}."
        )
    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", program_slug.strip("/")) or "campaign"
    export_root = (
        Path(
            os.environ.get("OASE_MISSION_EXPORT_DIR")
            or (
                Path(_home_dir()) / ".local" / "share" / "oase-mission-pane" / "exports"
            )
        )
        .expanduser()
        .resolve()
        / safe_slug
    )
    export_root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for art in artifacts:
        rel_p = str(art.get("path") or "").strip("/")
        if not rel_p:
            continue
        sub_rel = (
            rel_p[len(program_slug.strip("/")) + 1 :]
            if rel_p.startswith(program_slug.strip("/") + "/")
            else rel_p
        )
        dest = (export_root / sub_rel).resolve()
        if dest == export_root or not dest.is_relative_to(export_root):
            continue
        body, _meta = _fetch_dav_body_meta(project_id, rel_p, use_cache=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
        written.append(str(dest))
    return export_root, written


def _fetch_scion_decisions_optional(
    hub_url: str,
    project_id: str,
) -> dict[str, Any]:
    """Fetches Scion native decisions (`?tab=pending` and `?tab=made`) concurrently via `_sso_http_status`.

    If the Hub returns HTTP 404 (feature flag off / older Hub), degrades cleanly to
    `supported: False` with zero error spam.
    """
    unsupported: dict[str, Any] = {
        "supported": False,
        "counts": {"waiting_on_you": 0, "waiting_on_others": 0},
        "pending_prompts": [],
        "made_entries": [],
    }
    clean_hub = str(hub_url or "").rstrip("/")
    clean_pid = str(project_id or "").strip()
    if not clean_hub or not clean_pid:
        return unsupported

    encoded_pid = urllib.parse.quote(clean_pid, safe="")
    pending_url = f"{clean_hub}/api/v1/projects/{encoded_pid}/decisions?tab=pending"
    made_url = f"{clean_hub}/api/v1/projects/{encoded_pid}/decisions?tab=made"

    def _get_tab(url: str) -> tuple[int | None, str]:
        return _sso_http_status(url, method="GET")

    try:
        with ThreadPoolExecutor(max_workers=2) as dec_pool:
            f_pending = dec_pool.submit(_get_tab, pending_url)
            f_made = dec_pool.submit(_get_tab, made_url)
            pending_status, pending_body = f_pending.result()
            made_status, made_body = f_made.result()
    except Exception as exc:
        print(
            f"[scion_mcp_server] scion decisions fetch skipped for {clean_pid}: {exc}",
            file=sys.stderr,
        )
        return unsupported

    if pending_status in (404, 405, 501):
        return unsupported
    if pending_status is None or pending_status >= 400:
        print(
            f"[scion_mcp_server] scion decisions pending tab returned HTTP {pending_status} for {clean_pid}",
            file=sys.stderr,
        )
        return unsupported

    try:
        pending_parsed = (
            json.loads(pending_body) if pending_body and pending_body.strip() else {}
        )
    except ValueError:
        pending_parsed = {}
    if not isinstance(pending_parsed, dict):
        pending_parsed = {}

    made_entries: list[dict[str, Any]] = []
    if made_status == 200 and made_body and made_body.strip():
        try:
            made_parsed = json.loads(made_body)
            if isinstance(made_parsed, dict) and isinstance(
                made_parsed.get("entries"), list
            ):
                made_entries = [
                    e for e in made_parsed["entries"] if isinstance(e, dict)
                ]
        except ValueError:
            made_entries = []

    raw_counts = (
        pending_parsed.get("counts")
        if isinstance(pending_parsed.get("counts"), dict)
        else {}
    )
    waiting_on_you = int(
        raw_counts.get("waitingOnYou")
        if raw_counts.get("waitingOnYou") is not None
        else (raw_counts.get("waiting_on_you") or 0)
    )
    waiting_on_others = int(
        raw_counts.get("waitingOnOthers")
        if raw_counts.get("waitingOnOthers") is not None
        else (raw_counts.get("waiting_on_others") or 0)
    )
    raw_prompts = pending_parsed.get("prompts")
    pending_prompts = (
        [p for p in raw_prompts if isinstance(p, dict)]
        if isinstance(raw_prompts, list)
        else []
    )

    return {
        "supported": True,
        "counts": {
            "waiting_on_you": waiting_on_you,
            "waiting_on_others": waiting_on_others,
        },
        "pending_prompts": pending_prompts,
        "made_entries": made_entries,
    }


def _build_scion_decision_error_response(
    status: int | None,
    body: str,
    action: str,
) -> dict[str, Any]:
    """Builds a fail-closed structured MCP error response for Scion decision write endpoints."""
    parsed: dict[str, Any] = {}
    if body and body.strip():
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = {}
    err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
    scion_code = str(
        err_obj.get("code")
        or parsed.get("code")
        or parsed.get("error_code")
        or (parsed.get("error") if isinstance(parsed.get("error"), str) else "")
        or ""
    ).strip()
    scion_msg = str(
        err_obj.get("message") or parsed.get("message") or parsed.get("detail") or ""
    ).strip()
    haystack = f"{scion_code} {scion_msg} {body or ''}".lower()

    if status == 403 and (
        "session_required" in haystack or "interactive_state" in haystack
    ):
        msg = scion_msg or (
            "Scion requires an interactive user session JWT/OIDC token (not a PAT/UAT) "
            "to answer or dismiss decisions."
        )
        err_struct: dict[str, Any] = {
            "ok": False,
            "action": action,
            "error_code": "SESSION_REQUIRED",
            "session_required": True,
            "http_status": 403,
            "scion_error_code": scion_code or "session_required",
            "message": msg,
            "remediation": (
                "Authenticate with an interactive Scion user session (`scion auth login` via browser OIDC) "
                "or sign off directly in the Scion Hub web UI. Never bypass or fake sign-off."
            ),
        }
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(err_struct, indent=2)}],
            "structuredContent": err_struct,
        }

    if status == 409:
        err_code = scion_code or "CONFLICT"
        msg = (
            scion_msg
            or f"Scion decision conflict (HTTP 409): {(body or '').strip()[:300]}"
        )
        err_struct = {
            "ok": False,
            "action": action,
            "error_code": err_code,
            "session_required": False,
            "http_status": 409,
            "scion_error_code": scion_code or err_code,
            "message": msg,
        }
        return {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps(err_struct, indent=2)}],
            "structuredContent": err_struct,
        }

    err_code = scion_code or (
        f"HTTP_{status}" if status is not None else "HUB_NO_STATUS"
    )
    msg = scion_msg or f"Scion Hub returned HTTP {status}: {(body or '').strip()[:300]}"
    err_struct = {
        "ok": False,
        "action": action,
        "error_code": err_code,
        "session_required": False,
        "http_status": status,
        "scion_error_code": scion_code or err_code,
        "message": msg,
    }
    return {
        "isError": True,
        "content": [{"type": "text", "text": json.dumps(err_struct, indent=2)}],
        "structuredContent": err_struct,
    }


def _collect_mission_control_snapshot(
    args: dict[str, Any],
    *,
    allow_unreachable_empty_launch: bool = False,
) -> dict[str, Any]:
    """Fetches live Hub projects, agents, messages, WebDAV `events.ndjson` tail, and `decision-log.md` concurrently."""
    env_mod = _scicore_module("oase_surface_envelope")
    t0 = time.monotonic()

    explicit_proj_arg = str(
        args.get("project_id") or args.get("project_name") or args.get("project") or ""
    ).strip()
    explicit_slug_arg = str(args.get("program_slug") or "").strip().strip("/") or None
    explicit_sid = str(args.get("session_id") or args.get("_session_id") or "").strip()

    existing_binding: dict[str, Any] | None = None
    if explicit_sid:
        existing_binding = get_session_binding(explicit_sid)
        if existing_binding is not None and explicit_proj_arg:
            _resolve_session_project_id(args, bind=False)
    else:
        existing_binding = get_session_binding()

    try:
        hub_url = _hub_url()
        projects_raw = _sso_http(f"{hub_url}/api/v1/projects", method="GET")
        projects_parsed = json.loads(projects_raw)
        _populate_projects_cache(hub_url, projects_parsed)
    except Exception as exc:
        if allow_unreachable_empty_launch and not explicit_proj_arg:
            rtt_err = round((time.monotonic() - t0) * 1000.0, 2)
            snap = env_mod.build_mission_control_snapshot(
                projects=[],
                selected_project_id=existing_binding.get("project_id")
                if existing_binding
                else None,
                program_slug=explicit_slug_arg
                or (existing_binding.get("program_slug") if existing_binding else None),
                agents=[],
                messages=[],
                events_ndjson_lines=[],
                findings=[],
                decision_log=[],
                rtt_ms=rtt_err,
                hub_url=_safe_hub_url(),
                economics=_economics_ledger().snapshot(),
                staged_drafts=_collect_local_staged_drafts(args),
            )
            snap["capability_state"] = "DEPENDENCY_UNAVAILABLE"
            snap["hub_status"] = "UNREACHABLE"
            snap["hub_error"] = (
                f"{type(exc).__name__}: {exc}"
                if _scicore_module("iap_transport").is_transport_error(exc)
                else (
                    f"{type(exc).__name__}: {exc}. Remediation: verify `SCION_HUB_URL` / `[oase] hub_url` "
                    "in `~/.config/oase/config.toml` and run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN` "
                    "(or configure IAP transport via `oase-bridge iap-login` if your Hub is behind IAP)."
                )
            )
            _persist_latest_snapshot_for_sidecar(snap)
            return snap
        raise

    projects_list: list[dict[str, Any]] = []
    raw_proj_items = (
        projects_parsed.get("projects", [])
        if isinstance(projects_parsed, dict)
        else (projects_parsed if isinstance(projects_parsed, list) else [])
    )
    for p in raw_proj_items:
        if isinstance(p, dict) and p.get("id"):
            projects_list.append(p)

    selected_pid: str | None = None
    if explicit_proj_arg:
        selected_pid = _resolve_project_id(explicit_proj_arg)
    elif existing_binding and existing_binding.get("project_id"):
        selected_pid = str(existing_binding["project_id"])
    else:
        env_proj = (
            os.environ.get("DDE_HUB_PROJECT_ID", "").strip()
            or os.environ.get("OASE_PROJECT", "").strip()
            or os.environ.get("OASE_PROJECT_NAME", "").strip()
        )
        if env_proj:
            selected_pid = _resolve_project_id(env_proj)
        elif projects_list:
            selected_pid = str(projects_list[0]["id"])

    agents_list: list[dict[str, Any]] = []
    messages_list: list[dict[str, Any]] = []
    events_lines: list[str] = []
    decision_entries: list[dict[str, Any]] = []
    work_order_docs: list[dict[str, Any]] = []
    collaboration_bundle: dict[str, Any] | None = None
    dav_artifacts: list[dict[str, Any]] = []
    dav_bench_artifacts: dict[str, Any] | None = None
    dav_wet_lab_gate: dict[str, Any] | None = None
    dav_experiment_sop: dict[str, Any] | None = None
    scion_decisions_raw: dict[str, Any] | None = None
    liabilities_md: str | None = None
    liabilities_dav_path: str | None = None
    auth_me_raw: dict[str, Any] | None = None
    project_members_raw: dict[str, Any] | None = None
    admin_roles_raw: list[dict[str, Any]] = []
    resolved_slug: str | None = explicit_slug_arg
    if (
        not resolved_slug
        and existing_binding
        and existing_binding.get("project_id") == selected_pid
    ):
        resolved_slug = existing_binding.get("program_slug")
    if not resolved_slug:
        resolved_slug = (
            os.environ.get("DDE_PROGRAM_SLUG", "").strip().strip("/")
            or os.environ.get("OASE_PROGRAM_SLUG", "").strip().strip("/")
            or None
        )
    project_slug_fallback: str | None = None
    if selected_pid:
        for p_item in projects_list:
            if str(p_item.get("id") or "") == selected_pid:
                cand_slug = str(p_item.get("slug") or "").strip().strip("/")
                if cand_slug:
                    project_slug_fallback = cand_slug
                break

    if selected_pid:
        ui_sid = explicit_sid or f"mc-ui-{selected_pid}"

        def _fetch_agents() -> list[dict[str, Any]]:
            if not _use_scion_cli():
                raw_ag = _sso_http(
                    f"{hub_url}/api/v1/projects/{selected_pid}/agents", method="GET"
                )
            else:
                raw_ag = _run_scion(["list", "-g", selected_pid, "--format", "json"])
            parsed_ag = json.loads(raw_ag)
            items = (
                parsed_ag
                if isinstance(parsed_ag, list)
                else (
                    (parsed_ag or {}).get("agents")
                    or (parsed_ag or {}).get("items")
                    or []
                )
                if isinstance(parsed_ag, dict)
                else []
            )
            return [a for a in items if isinstance(a, dict)]

        def _fetch_messages() -> list[dict[str, Any]]:
            if not _use_scion_cli():
                q = urllib.parse.urlencode(
                    {"all": "true", "limit": "50", "project": selected_pid}
                )
                raw_m = _sso_http(f"{hub_url}/api/v1/messages?{q}", method="GET")
            else:
                raw_m = _run_scion(["messages", "--all", "--json"])
            parsed_m = json.loads(raw_m)
            m_items = (
                parsed_m.get("items")
                if isinstance(parsed_m, dict)
                and isinstance(parsed_m.get("items"), list)
                else (parsed_m if isinstance(parsed_m, list) else [])
            )
            return [
                m
                for m in m_items
                if isinstance(m, dict)
                and (not m.get("projectId") or m.get("projectId") == selected_pid)
            ][:40]

        def _fetch_slug_and_events() -> tuple[
            str | None,
            list[str],
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[str, Any] | None,
            list[dict[str, Any]],
            dict[str, Any] | None,
            dict[str, Any] | None,
            dict[str, Any] | None,
            str | None,
            str | None,
        ]:
            slug_now = (
                resolved_slug
                or _probe_project_program_slug_optional(selected_pid, ui_sid)
                or project_slug_fallback
            )
            if not slug_now:
                return None, [], [], [], None, [], None, None, None, None, None
            with ThreadPoolExecutor(max_workers=6) as dav_pool:
                f_ev_tail = dav_pool.submit(
                    _fetch_events_ndjson_tail_lines, selected_pid, slug_now
                )
                f_dec_log = dav_pool.submit(
                    _fetch_decision_log_entries_optional, selected_pid, slug_now, n=15
                )
                f_wo_docs = dav_pool.submit(
                    _fetch_work_order_docs_optional, selected_pid, slug_now
                )
                f_collab = dav_pool.submit(
                    _fetch_collaboration_bundle_optional, selected_pid, slug_now
                )
                f_arts = dav_pool.submit(
                    _fetch_dav_artifacts_and_sop_optional, selected_pid, slug_now
                )
                f_liab = dav_pool.submit(
                    _fetch_liability_tracker_md_optional, selected_pid, slug_now
                )
                ev_res = f_ev_tail.result()
                dec_res = f_dec_log.result()
                wo_res = f_wo_docs.result()
                collab_res = f_collab.result()
                arts_res, bench_res, wlg_res, sop_res = f_arts.result()
                liab_md_res, liab_path_res = f_liab.result()
                if isinstance(collab_res, dict) and dec_res:
                    collab_mod = _scicore_module("oase_collab")
                    trail, scientists = collab_mod.build_scientist_audit_trail(
                        peer_reviews=collab_res.get("peer_reviews") or [],
                        cosign_gates=collab_res.get("cosign_records") or [],
                        handoffs=collab_res.get("handoffs") or [],
                        notes=collab_res.get("notes") or [],
                        wetlab_submissions=collab_res.get("wetlab_submissions") or [],
                        decision_log=dec_res,
                    )
                    collab_res["audit_trail"] = trail
                    collab_res["scientists"] = scientists
                if wlg_res is None and any(
                    "wet-lab" in str(d.get("title") or "").lower()
                    or "wet-lab" in str(d.get("summary") or "").lower()
                    for d in (dec_res or [])
                    if isinstance(d, dict)
                ):
                    wlg_res = {
                        "wet_lab_gate_reached": True,
                        "reason": "Computational boundary reached; autonomous spend paused pending wet-lab validation.",
                        "experiment_sop": sop_res,
                    }
                return (
                    slug_now,
                    ev_res,
                    dec_res,
                    wo_res,
                    collab_res,
                    arts_res,
                    bench_res,
                    wlg_res,
                    sop_res,
                    liab_md_res,
                    liab_path_res,
                )

        with ThreadPoolExecutor(max_workers=6) as pool:
            f_ag = pool.submit(_fetch_agents)
            f_ms = pool.submit(_fetch_messages)
            f_ev = pool.submit(_fetch_slug_and_events)
            f_dec = pool.submit(_fetch_scion_decisions_optional, hub_url, selected_pid)
            f_me = pool.submit(_fetch_auth_me_optional, hub_url)
            f_mem = pool.submit(_fetch_project_members_optional, hub_url, selected_pid)
            agents_list = f_ag.result()
            messages_list = f_ms.result()
            (
                resolved_slug,
                events_lines,
                decision_entries,
                work_order_docs,
                collaboration_bundle,
                dav_artifacts,
                dav_bench_artifacts,
                dav_wet_lab_gate,
                dav_experiment_sop,
                liabilities_md,
                liabilities_dav_path,
            ) = f_ev.result()
            scion_decisions_raw = f_dec.result()
            auth_me_raw = f_me.result()
            project_members_raw = f_mem.result()
        caller_role, _ = _extract_auth_me_role(auth_me_raw)
        if caller_role == "admin":
            admin_roles_raw = _fetch_admin_roles_optional(hub_url)
    else:
        auth_me_raw = _fetch_auth_me_optional(hub_url)
        caller_role, _ = _extract_auth_me_role(auth_me_raw)
        if caller_role == "admin":
            admin_roles_raw = _fetch_admin_roles_optional(hub_url)

    rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
    snapshot = env_mod.build_mission_control_snapshot(
        projects=projects_list,
        selected_project_id=selected_pid,
        program_slug=resolved_slug,
        agents=agents_list,
        messages=messages_list,
        events_ndjson_lines=events_lines,
        findings=[],
        decision_log=decision_entries,
        work_order_docs=work_order_docs,
        collaboration=collaboration_bundle,
        artifacts=dav_artifacts,
        bench_artifacts=dav_bench_artifacts,
        wet_lab_gate=dav_wet_lab_gate,
        experiment_sop=dav_experiment_sop,
        scion_decisions_raw=scion_decisions_raw,
        liabilities_md=liabilities_md,
        liabilities_dav_path=liabilities_dav_path,
        auth_me_raw=auth_me_raw,
        project_members_raw=project_members_raw,
        admin_roles_raw=admin_roles_raw,
        rtt_ms=rtt_ms,
        hub_url=hub_url,
        economics=_economics_ledger().snapshot(),
        staged_drafts=_collect_local_staged_drafts(args),
    )
    snapshot["hub_status"] = "OK"

    if bool(args.get("include_a2ui", False)):
        snapshot["a2ui_v09"] = env_mod.build_a2ui_v09_mission_control(snapshot)

    budgeted = _enforce_snapshot_budget(snapshot)
    _persist_latest_snapshot_for_sidecar(budgeted)
    return budgeted


def _format_mission_control_summary_text(snapshot: dict[str, Any]) -> str:
    """Builds concise human-readable text for LLM `content` alongside `structuredContent`."""
    if snapshot.get("hub_status") == "UNREACHABLE":
        return (
            "oase Mission Control opened in fail-closed selector state (Hub unreachable).\n"
            f"Diagnostic: {snapshot.get('hub_error')}"
        )
    pid = snapshot.get("selected_project_id") or "(none)"
    pname = snapshot.get("selected_project_name") or pid
    slug = snapshot.get("program_slug") or "(unprobed)"
    counts = snapshot.get("summary_counts") or {}
    san = snapshot.get("sanitize_summary") or {}
    rtt = snapshot.get("rtt_ms")
    lines = [
        f"oase Mission Control — Project: {pname} ({pid}) | Program: {slug}",
        (
            f"Agents ({counts.get('total_agents', 0)}): "
            f"Needs You={counts.get('needs_you', 0)}, "
            f"Working={counts.get('working', 0)}, "
            f"Waiting={counts.get('waiting', 0)}, "
            f"Done={counts.get('done', 0)}, "
            f"Alert={counts.get('alert', 0)}"
        ),
        (
            f"sanitizeView: {san.get('verified_envelopes', 0)}/{san.get('total_envelopes', 0)} envelopes verified"
            + (
                f" | RTT: {rtt:.1f} ms"
                if isinstance(rtt, (int, float)) and not isinstance(rtt, bool)
                else ""
            )
        ),
    ]
    econ = snapshot.get("economics")
    if isinstance(econ, dict):
        hit_rate = econ.get("cache_hit_rate_pct", "NOT_ASSESSED")
        hit_s = (
            f"{hit_rate:.1f}%"
            if isinstance(hit_rate, (int, float)) and not isinstance(hit_rate, bool)
            else str(hit_rate)
        )
        lines.append(
            f"Economics ({econ.get('gate_policy', 'LOGGED_NOT_GATED')}): "
            f"API calls={econ.get('total_api_calls', 0)}, "
            f"cache hits={econ.get('cache_hits', 0)} ({hit_s}), "
            f"bytes saved={econ.get('total_bytes_avoided', 0)} B"
        )
    drafts = snapshot.get("staged_drafts") or []
    if drafts:
        pending_n = sum(
            1
            for d in drafts
            if isinstance(d, dict) and d.get("status") == "STAGED_AWAITING_SIGN_OFF"
        )
        lines.append(
            f"Staged Drafts: {len(drafts)} total ({pending_n} awaiting human sign-off)"
        )
    for aq in (snapshot.get("attention_queue") or [])[:3]:
        lines.append(
            f"[{aq.get('state', 'Needs You')}] @{aq.get('agent')}: "
            f"{(aq.get('human_view') or {}).get('headline', '')} "
            f"(sha256:{str(aq.get('sha256_verbatim') or '')[:16]})"
        )
    return "\n".join(lines)


def _tool_open_oase_mission_control(args: dict[str, Any]) -> dict[str, Any]:
    """Model + App visible entrypoint that opens the SEP-1865 Mission Control UI."""
    snapshot = _collect_mission_control_snapshot(
        args, allow_unreachable_empty_launch=True
    )
    summary_text = _format_mission_control_summary_text(snapshot)
    return {
        "content": [{"type": "text", "text": summary_text}],
        "structuredContent": snapshot,
    }


def _tool_oase_mission_snapshot(args: dict[str, Any]) -> dict[str, Any]:
    """APP_ONLY zero-LLM-token live snapshot fetcher for Mission Control."""
    has_explicit_proj = bool(
        str(
            args.get("project_id")
            or args.get("project_name")
            or args.get("project")
            or ""
        ).strip()
    )
    snapshot = _collect_mission_control_snapshot(
        args,
        allow_unreachable_empty_launch=not has_explicit_proj,
    )
    return {
        "content": [
            {"type": "text", "text": _format_mission_control_summary_text(snapshot)}
        ],
        "structuredContent": snapshot,
    }
