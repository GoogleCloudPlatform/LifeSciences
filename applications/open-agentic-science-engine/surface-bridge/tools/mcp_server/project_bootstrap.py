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

"""Scion Hub project provisioning, service account/template setup, and campaign bootstrapping."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools.mcp_server import facade_override
from tools.mcp_server.hub_dav import (
    _hub_rest_create_agent,
    _run_scion,
    _sso_http,
    _sso_http_status,
    _tool_send_message,
    _use_scion_cli,
)
from tools.mcp_server.session_store import (
    _RESOLVED_PROJECT_NAMES,
    _SESSION_BINDINGS_LOCK,
    _UUID_RE,
    SERVICE_CALL_S,
    OaseInitiationInputRequiredError,
    _dde_client_module,
    _hub_url,
    _oase_client_module,
    _resolve_allowed_local_path,
    _resolve_project_id,
    _resolve_session_id,
    _safe_hub_url,
    _scicore_module,
    _validate_cli_identifier,
    _validate_git_url,
    bind_session_project,
    get_session_binding,
)

DEFAULT_SCION_HARNESS_CONFIG = "claude"
DEFAULT_SCION_AGENT_MODEL = "large"


def _default_scion_service_account_email() -> str:
    return _scicore_module("platform_config").oase_default_service_account_email() or ""


def _default_scion_service_account_gcp_project() -> str:
    return _scicore_module("platform_config").oase_default_gcp_project() or ""


def _infer_gcp_project_from_sa_email(email: str) -> str:
    cleaned = (email or "").strip()
    if "@" in cleaned and cleaned.endswith(".iam.gserviceaccount.com"):
        domain = cleaned.split("@", 1)[1]
        return domain[: -len(".iam.gserviceaccount.com")].strip()
    return ""


def _configure_project_service_account(
    project_id: str,
    *,
    service_account_email: str | None = None,
    gcp_project_id: str | None = None,
    default_harness_config: str = DEFAULT_SCION_HARNESS_CONFIG,
    default_model: str = DEFAULT_SCION_AGENT_MODEL,
) -> dict[str, Any]:
    """Registers & verifies a GCP service account on a Scion Hub project and sets it as the project default.

    Executes the two UserIdentity-gated Hub REST operations without requiring the Web UI:
    1. `POST /api/v1/projects/{projectId}/gcp-service-accounts` (auto-verifies impersonation;
       falls back to `GET /api/v1/projects/{projectId}/gcp-service-accounts` if 409 already exists,
       and `POST .../verify` if not yet verified).
    2. `PUT /api/v1/projects/{projectId}/settings` with
       `{"defaultGCPIdentityMode": "assign", "defaultGCPIdentityServiceAccountID": "<sa.id>", ...}`.
    """
    pid = (project_id or "").strip()
    if not pid:
        raise ValueError(
            "`project_id` is required to configure a project service account."
        )
    sa_email = (
        service_account_email
        if service_account_email is not None
        else _default_scion_service_account_email()
    ).strip()
    if not sa_email:
        raise ValueError(
            "`service_account_email` is required (pass explicitly or configure [oase] default_service_account_email in config.toml)."
        )
    resolved_gcp_project = (
        (gcp_project_id or "").strip()
        or _infer_gcp_project_from_sa_email(sa_email)
        or _default_scion_service_account_gcp_project()
    )
    if not resolved_gcp_project:
        raise ValueError(
            f"Could not infer `gcp_project_id` from {sa_email!r}; pass `gcp_project_id` explicitly."
        )

    hub_url = _hub_url()
    sa_col_url = f"{hub_url}/api/v1/projects/{pid}/gcp-service-accounts"
    sa_raw = _sso_http(
        sa_col_url,
        method="POST",
        headers=["Content-Type: application/json"],
        data=json.dumps({"email": sa_email, "projectId": resolved_gcp_project}),
    )
    sa_parsed = json.loads(sa_raw)

    if isinstance(sa_parsed, dict) and isinstance(sa_parsed.get("error"), dict):
        err = sa_parsed["error"]
        err_msg = str(err.get("message") or "").lower()
        err_code = str(err.get("code") or "").lower()
        if "already exists" in err_msg or "conflict" in err_code:
            list_raw = _sso_http(sa_col_url, method="GET")
            list_parsed = json.loads(list_raw)
            items = (
                list_parsed
                if isinstance(list_parsed, list)
                else (list_parsed.get("items") or [])
            )
            matched = next(
                (
                    item
                    for item in items
                    if isinstance(item, dict) and item.get("email") == sa_email
                ),
                None,
            )
            if matched is None:
                raise RuntimeError(
                    f"Scion Hub reported {sa_email!r} already exists in project {pid}, "
                    f"but GET {sa_col_url} did not return it."
                )
            sa_parsed = matched
        else:
            raise RuntimeError(
                f"Scion Hub refused service account registration for {sa_email!r} on project {pid}: "
                f"{err.get('code')}: {err.get('message')}"
            )

    sa_obj = (
        sa_parsed.get("serviceAccount", sa_parsed)
        if isinstance(sa_parsed, dict)
        else {}
    )
    sa_id = str(sa_obj.get("id") or "").strip()
    if not sa_id:
        raise RuntimeError(
            f"Scion Hub response from {sa_col_url} missing service account id: {sa_raw[:300]}"
        )

    verified = bool(sa_obj.get("verified"))
    if not verified and not sa_obj.get("verificationFailed"):
        ver_raw = _sso_http(
            f"{sa_col_url}/{sa_id}/verify",
            method="POST",
            headers=["Content-Type: application/json"],
            data="{}",
        )
        try:
            ver_parsed = json.loads(ver_raw)
            if isinstance(ver_parsed, dict):
                sa_obj = ver_parsed.get("serviceAccount", ver_parsed)
                verified = bool(sa_obj.get("verified"))
        except ValueError:
            pass

    if not verified:
        ver_err = (
            sa_obj.get("verificationError")
            or (sa_obj.get("error") or {}).get("message")
            or "unverified"
        )
        raise RuntimeError(
            f"GCP service account {sa_email!r} (id={sa_id}) failed Hub impersonation verification: "
            f"{ver_err}. Remediation: grant the Hub service account `roles/iam.serviceAccountTokenCreator` "
            f"on `{sa_email}` in GCP project `{resolved_gcp_project}`."
        )

    settings_url = f"{hub_url}/api/v1/projects/{pid}/settings"
    # PUT replaces the whole settings object (scion-cli
    # pkg/hub/project_settings_handlers.go applyProjectSettingsToAnnotations runs
    # setOrDelete on every field), so read the current settings and merge.
    current_raw = _sso_http(settings_url, method="GET")
    try:
        current = json.loads(current_raw)
    except ValueError as exc:
        raise RuntimeError(
            f"GET {settings_url} did not return JSON ({current_raw[:200]!r}); nothing was written, "
            "because PUT replaces every setting."
        ) from exc
    if not isinstance(current, dict) or isinstance(current.get("error"), dict):
        raise RuntimeError(
            f"Scion Hub refused GET {settings_url}: {current!r}; nothing was written."
        )
    settings_payload: dict[str, Any] = dict(current)
    settings_payload["defaultGCPIdentityMode"] = "assign"
    settings_payload["defaultGCPIdentityServiceAccountID"] = sa_id
    if default_harness_config:
        settings_payload["defaultHarnessConfig"] = default_harness_config
    if default_model:
        settings_payload["defaultModel"] = default_model

    put_raw = _sso_http(
        settings_url,
        method="PUT",
        headers=["Content-Type: application/json"],
        data=json.dumps(settings_payload),
    )
    put_parsed = json.loads(put_raw)
    if isinstance(put_parsed, dict) and isinstance(put_parsed.get("error"), dict):
        err = put_parsed["error"]
        raise RuntimeError(
            f"Scion Hub refused PUT {settings_url}: {err.get('code')}: {err.get('message')}"
        )

    return {
        "service_account_id": sa_id,
        "email": sa_email,
        "gcp_project_id": resolved_gcp_project,
        "verified": verified,
        "verified_basis": (
            "the Hub service-account object's `verified` field "
            "(POST .../gcp-service-accounts or POST .../verify response)"
        ),
        "default_gcp_identity_mode": "assign",
        "default_harness_config": default_harness_config,
        "default_model": default_model,
        "settings": put_parsed,
    }


# Pinned to a verified immutable commit; keep in sync with `scicore.seed_validation`
# (avoid top-level `_scicore_module` import so `tools.mcp_server` stays lazily coupled).
# Two-step pin lifecycle: after landing updates to `templates/*/scion-agent.yaml`,
# bump this commit SHA in a follow-up change so default template imports resolve to
# the updated manifests.
PINNED_OASE_TEMPLATE_COMMIT = "e385984b7b814d10facf1eb951be0f0b970ae924"
DEFAULT_OASE_TEMPLATE_SOURCE_URLS: tuple[str, ...] = (
    f"https://github.com/GoogleCloudPlatform/LifeSciences/tree/{PINNED_OASE_TEMPLATE_COMMIT}/applications/open-agentic-science-engine/templates",
)
TRUSTED_OASE_TEMPLATE_SOURCE_PREFIXES: tuple[str, ...] = (
    DEFAULT_OASE_TEMPLATE_SOURCE_URLS
)
_FORBIDDEN_ENCODED_SEP_RE = re.compile(r"%(?:00|2f|5c)", re.IGNORECASE)


def _parse_https_origin_prefix(
    raw_url: Any, *, what: str
) -> tuple[str, int, tuple[str, ...]]:
    """Parse and validate a strict HTTPS URL into ``(host_lower, port, path_segments)``."""
    if not isinstance(raw_url, str):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Invalid {what} {raw_url!r}: expected an https:// URL string."
        )
    clean = raw_url.strip()
    if (
        not clean
        or clean.startswith("-")
        or "\x00" in clean
        or "\\" in clean
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in clean)
    ):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Invalid {what} {raw_url!r}: "
            "unsafe characters, whitespace, or leading '-'."
        )
    try:
        parsed = urllib.parse.urlsplit(clean)
        host = (parsed.hostname or "").lower()
        raw_port = parsed.port
    except ValueError as exc:
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Malformed {what} {raw_url!r}: {exc}"
        ) from exc
    if parsed.netloc.endswith(":"):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Malformed {what} {raw_url!r}: empty port specifier."
        )
    port = 443 if raw_port is None else raw_port
    if port < 1 or port > 65535:
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Invalid port {port} in {what} {raw_url!r}."
        )
    if parsed.scheme != "https" or not host:
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: {what} {raw_url!r} must use https:// with a valid host."
        )
    if (
        parsed.username
        or parsed.password
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
        or "?" in clean
        or "#" in clean
    ):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: {what} {raw_url!r} must not contain userinfo, query, or fragment."
        )
    raw_path = parsed.path or ""
    if _FORBIDDEN_ENCODED_SEP_RE.search(raw_path):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: {what} {raw_url!r} contains forbidden percent-encoded separators."
        )
    segments: list[str] = []
    for raw_seg in raw_path.split("/"):
        if not raw_seg:
            continue
        decoded = raw_seg
        for _ in range(5):
            unquoted = urllib.parse.unquote(decoded)
            if unquoted == decoded:
                break
            decoded = unquoted
        else:
            if urllib.parse.unquote(decoded) != decoded:
                raise ValueError(
                    f"UNTRUSTED_TEMPLATE_SOURCE_URL: {what} {raw_url!r} contains nested percent-encoding in segment {raw_seg!r}."
                )
        if (
            decoded in (".", "..")
            or "/" in decoded
            or "\\" in decoded
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
        ):
            raise ValueError(
                f"UNTRUSTED_TEMPLATE_SOURCE_URL: {what} {raw_url!r} contains unsafe or traversal path segment {raw_seg!r}."
            )
        segments.append(decoded)
    return host, port, tuple(segments)


def _allowed_template_source_prefixes() -> list[tuple[str, int, tuple[str, ...]]]:
    """Return parsed trusted HTTPS template repository origin/path prefixes (including operator env overrides)."""
    allowed = [
        _parse_https_origin_prefix(
            p, what="TRUSTED_OASE_TEMPLATE_SOURCE_PREFIXES entry"
        )
        for p in TRUSTED_OASE_TEMPLATE_SOURCE_PREFIXES
    ]
    extra = os.environ.get("OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES", "")
    if not extra:
        return allowed
    entries = [entry.strip() for entry in extra.split(",") if entry.strip()]
    if not entries:
        raise ValueError(
            "UNTRUSTED_TEMPLATE_SOURCE_URL: OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES is set "
            "but contains no valid HTTPS origin prefixes."
        )
    for entry in entries:
        host, port, segs = _parse_https_origin_prefix(
            entry, what="OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES entry"
        )
        _reject_untrusted_github_pr_or_non_tree(host, segs, raw_url=entry)
        allowed.append((host, port, segs))
    return allowed


def _is_github_host(host: str) -> bool:
    return host.rstrip(".") in ("github.com", "www.github.com")


def _reject_untrusted_github_pr_or_non_tree(
    host: str, segments: tuple[str, ...], *, raw_url: Any
) -> None:
    """Reject GitHub pull-request refs (cross-fork / unmerged PRs), unpinned refs/* prefixes, and non-/tree/ endpoints."""
    if not _is_github_host(host):
        return
    if len(segments) < 4 or segments[2].lower() != "tree":
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: GitHub template URL {raw_url!r} must use "
            "the /tree/<ref>/<path> form (non-tree routes such as /pull/, /blob/, /commit/ are forbidden)."
        )
    lower_tail = tuple(s.lower() for s in segments[3:])
    if lower_tail[0] in ("pull", "merge-requests"):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: GitHub pull-request ref in {raw_url!r} is forbidden."
        )
    if lower_tail[0] == "refs" and (
        len(lower_tail) < 3 or lower_tail[1] not in ("heads", "tags")
    ):
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: GitHub refs/* URL {raw_url!r} must pin an explicit "
            "refs/heads/<branch> or refs/tags/<tag> target (bare refs/ and refs/pull/ are forbidden)."
        )


def _normalize_github_prefix(segs: tuple[str, ...]) -> tuple[str, ...]:
    """Lowercase only owner/repo (first two segments); preserve case for deeper paths."""
    return tuple(s.lower() if idx < 2 else s for idx, s in enumerate(segs))


def _validate_template_source_url(url: Any) -> str:
    """Validate ``template_source_url`` against HTTPS, ref pinning, and trusted repository allowlist."""
    host, port, segments = _parse_https_origin_prefix(url, what="template_source_url")
    clean = url.strip()
    allowed = _allowed_template_source_prefixes()
    _reject_untrusted_github_pr_or_non_tree(host, segments, raw_url=url)

    for allow_host, allow_port, allow_segs in allowed:
        if host != allow_host or port != allow_port:
            continue
        if len(segments) < len(allow_segs):
            continue
        if _is_github_host(allow_host):
            cand_prefix = _normalize_github_prefix(segments[: len(allow_segs)])
            req_prefix = _normalize_github_prefix(allow_segs)
        else:
            cand_prefix = segments[: len(allow_segs)]
            req_prefix = allow_segs
        if cand_prefix == req_prefix:
            return clean
    allowed_display = ", ".join(
        f"https://{f'[{h}]' if ':' in h else h}{'' if p == 443 else f':{p}'}/{'/'.join(s)}"
        for h, p, s in allowed
    )
    raise ValueError(
        f"UNTRUSTED_TEMPLATE_SOURCE_URL: Refusing template_source_url {url!r}; "
        f"must target the pinned OASE template commit or an allowed prefix [{allowed_display}]. "
        "Set OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES to authorize an additional trusted HTTPS origin."
    )


def _resolve_template_source_url_arg(args: dict[str, Any]) -> str | None:
    """Extract and validate an explicit ``template_source_url`` argument, failing closed on invalid/blank overrides."""
    if "template_source_url" not in args or args["template_source_url"] is None:
        return None
    raw = args["template_source_url"]
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            f"UNTRUSTED_TEMPLATE_SOURCE_URL: Invalid template_source_url {raw!r}: "
            "must be a non-empty https:// URL string (or omit to use defaults)."
        )
    return _validate_template_source_url(raw)


CRITICAL_OASE_TEMPLATES: tuple[str, ...] = (
    "research-operations-controller",
    "science-program-lead",
    "bootstrapper",
    "head-of-discovery",
    "finding-validator",
    "hypex-supervisor",
)
ALL_OASE_TEMPLATES: tuple[str, ...] = (
    "admet-dmpk-scientist",
    "bootstrapper",
    "computational-biologist",
    "computational-chemist",
    "experimental-biologist",
    "finding-validator",
    "head-of-discovery",
    "hypex-evolution",
    "hypex-generation",
    "hypex-meta-review",
    "hypex-proximity",
    "hypex-reflection",
    "hypex-supervisor",
    "hypex-tournament",
    "medicinal-chemist",
    "preclinical-toxicologist",
    "project-curator",
    "regulatory-scientist",
    "research-operations-controller",
    "science-program-lead",
    "scientific-reviewer",
    "structural-biologist",
)


def _extract_shared_dir_names(parsed: Any) -> set[str]:
    items = (
        parsed
        if isinstance(parsed, list)
        else ((parsed or {}).get("sharedDirs") or (parsed or {}).get("items") or [])
        if isinstance(parsed, dict)
        else []
    )
    out: set[str] = set()
    for item in items:
        if isinstance(item, dict) and item.get("name"):
            out.add(str(item["name"]).strip())
        elif isinstance(item, str) and item.strip():
            out.add(item.strip())
    return out


def _ensure_project_shared_dirs(
    project_id: str,
    *,
    required_dirs: tuple[str, ...] = ("tools",),
) -> dict[str, Any]:
    """Ensures required project shared directories (e.g. `tools` -> `/scion-volumes/tools`) exist on the Hub project.

    Without the `tools` shared directory (`read_only: false`), `bootstrapper` cannot install
    `/scion-volumes/tools/env.sh` + `oase` CLI (`oase init` / `oase doctor`).
    """
    pid = (project_id or "").strip()
    if not pid:
        raise ValueError(
            "`project_id` is required to ensure project shared directories."
        )
    hub_url = _hub_url()
    col_url = f"{hub_url}/api/v1/projects/{pid}/shared-dirs"
    raw = _sso_http(col_url, method="GET")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"SHARED_DIRS_CHECK_FAILED: GET {col_url} did not return JSON: {raw[:200]!r}"
        ) from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raise RuntimeError(
            f"SHARED_DIRS_CHECK_FAILED: Scion Hub refused GET {col_url}: "
            f"{err.get('code')}: {err.get('message')}"
        )
    present = _extract_shared_dir_names(parsed)
    created: list[str] = []
    for req_dir in required_dirs:
        d_name = str(req_dir).strip()
        if not d_name or d_name in present:
            continue
        post_raw = _sso_http(
            col_url,
            method="POST",
            headers=["Content-Type: application/json"],
            data=json.dumps({"name": d_name}),
        )
        try:
            post_parsed = json.loads(post_raw)
        except ValueError as exc:
            raise RuntimeError(
                f"SHARED_DIRS_PROVISION_FAILED: POST {col_url} ({d_name!r}) did not return JSON: {post_raw[:200]!r}"
            ) from exc
        if isinstance(post_parsed, dict) and isinstance(post_parsed.get("error"), dict):
            err = post_parsed["error"]
            msg = str(err.get("message") or "").lower()
            code = str(err.get("code") or "").lower()
            if "already exists" not in msg and "conflict" not in code:
                raise RuntimeError(
                    f"SHARED_DIRS_PROVISION_FAILED: Scion Hub refused POST {col_url} ({d_name!r}): "
                    f"{err.get('code')}: {err.get('message')}"
                )
        present.add(d_name)
        created.append(d_name)

    missing = [d for d in required_dirs if d not in present]
    if missing:
        raise RuntimeError(
            f"SHARED_DIRS_MISSING: project {pid} is missing required shared directorie(s) {missing!r}."
        )
    return {
        "shared_dirs": sorted(present),
        "created": created,
    }


def _extract_template_names(parsed: Any) -> set[str]:
    items = (
        parsed
        if isinstance(parsed, list)
        else (
            (parsed or {}).get("templates")
            or (parsed or {}).get("imported")
            or (parsed or {}).get("items")
            or []
        )
        if isinstance(parsed, dict)
        else []
    )
    out: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            status = str(item.get("status") or "active").lower()
            if status not in ("active", "ready", ""):
                continue
            for k in ("slug", "name"):
                val = str(item.get(k) or "").strip()
                if val:
                    out.add(val)
        elif isinstance(item, str) and item.strip():
            out.add(item.strip())
    return out


def _ensure_project_oase_templates(
    project_id: str,
    *,
    source_urls: tuple[str, ...] = DEFAULT_OASE_TEMPLATE_SOURCE_URLS,
    required_templates: tuple[str, ...] = CRITICAL_OASE_TEMPLATES,
) -> dict[str, Any]:
    """Ensures the OASE agent templates are imported into the project and all 6 critical templates exist by name.

    Per the negotiated `controller` sign-off (2026-10-12):
    - Scion Hub has zero global templates (`scope=global`); every project must have project-scoped templates.
    - Verifies that all 6 critical templates (`research-operations-controller`, `science-program-lead`,
      `bootstrapper`, `head-of-discovery`, `finding-validator`, `hypex-supervisor`) are present BY NAME.
    - If any is missing, imports from `DEFAULT_OASE_TEMPLATE_SOURCE_URLS` via
      `POST /api/v1/projects/{id}/import-templates` and re-verifies. Fails closed if any critical template
      remains missing.
    """
    pid = (project_id or "").strip()
    if not pid:
        raise ValueError("`project_id` is required to ensure OASE project templates.")
    _allowed_template_source_prefixes()
    validated_source_urls = tuple(
        _validate_template_source_url(src_url) for src_url in source_urls
    )
    hub_url = _hub_url()
    list_url = f"{hub_url}/api/v1/templates?scope=project&scopeId={pid}"
    raw = _sso_http(list_url, method="GET")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"OASE_TEMPLATES_CHECK_FAILED: GET {list_url} did not return JSON: {raw[:200]!r}"
        ) from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raise RuntimeError(
            f"OASE_TEMPLATES_CHECK_FAILED: Scion Hub refused GET {list_url}: "
            f"{err.get('code')}: {err.get('message')}"
        )
    present = _extract_template_names(parsed)
    missing = [t for t in required_templates if t not in present]
    imported_from: str | None = None
    import_errors: list[str] = []

    if missing:
        import_url = f"{hub_url}/api/v1/projects/{pid}/import-templates"
        for u in validated_source_urls:
            imp_raw = _sso_http(
                import_url,
                method="POST",
                headers=["Content-Type: application/json"],
                data=json.dumps({"sourceUrl": u}),
                timeout=SERVICE_CALL_S,  # census: one Hub call is a service_call_s attempt
            )
            try:
                imp_parsed = json.loads(imp_raw)
            except ValueError:
                import_errors.append(f"{u}: non-JSON response {imp_raw[:160]!r}")
                continue
            if isinstance(imp_parsed, dict) and isinstance(
                imp_parsed.get("error"), dict
            ):
                err = imp_parsed["error"]
                import_errors.append(f"{u}: {err.get('code')}: {err.get('message')}")
                continue
            present.update(_extract_template_names(imp_parsed))
            missing = [t for t in required_templates if t not in present]
            if not missing:
                imported_from = u
                break
        if missing:
            # Re-query project templates once in case import response omitted full template list
            recheck_raw = _sso_http(list_url, method="GET")
            try:
                present.update(_extract_template_names(json.loads(recheck_raw)))
            except Exception:
                pass
            missing = [t for t in required_templates if t not in present]

    if missing:
        err_detail = (
            f" Import attempts: {'; '.join(import_errors)}" if import_errors else ""
        )
        raise RuntimeError(
            f"OASE_TEMPLATES_MISSING: project {pid} is missing critical OASE template(s) {missing!r} "
            f"(present={sorted(present)!r}).{err_detail} "
            "Refusing to proceed because starting agents without project templates falls back to "
            "`template: default` with no OASE system instructions."
        )

    return {
        "verified_critical_templates": list(required_templates),
        "template_count": len(present),
        "imported_from": imported_from,
        "templates": sorted(present),
    }


def _verify_controller_template(
    project_id: str,
    *,
    expected_template: str = "research-operations-controller",
) -> dict[str, Any]:
    """Verifies after `scion start controller` that the controller agent did NOT fall back to `template: default`.

    Per the negotiated `controller` sign-off (2026-10-12 §2b):
    If `controller` shows `template: default`, empty, or anything other than `research-operations-controller`,
    deletes `controller` immediately (`scion delete controller --force -g <project_id>`) and fails closed.
    """
    pid = (project_id or "").strip()
    if not pid:
        raise ValueError("`project_id` is required to verify controller template.")
    hub_url = _hub_url()
    agents_url = f"{hub_url}/api/v1/projects/{pid}/agents"
    raw = _sso_http(agents_url, method="GET")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"CONTROLLER_VERIFY_FAILED: GET {agents_url} did not return JSON: {raw[:200]!r}"
        ) from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raise RuntimeError(
            f"CONTROLLER_VERIFY_FAILED: Scion Hub refused GET {agents_url}: "
            f"{err.get('code')}: {err.get('message')}"
        )
    agents = (
        parsed
        if isinstance(parsed, list)
        else ((parsed or {}).get("agents") or (parsed or {}).get("items") or [])
        if isinstance(parsed, dict)
        else []
    )
    ctrl = next(
        (
            a
            for a in agents
            if isinstance(a, dict)
            and (
                str(a.get("name") or "").strip() == "controller"
                or str(a.get("slug") or "").strip() == "controller"
            )
        ),
        None,
    )
    if ctrl is None:
        raise RuntimeError(
            f"CONTROLLER_VERIFY_FAILED: 'controller' agent not found in GET {agents_url} after start."
        )
    actual_template = str(ctrl.get("template") or "").strip()
    if actual_template != expected_template:
        deleted = False
        try:
            if _use_scion_cli():
                _run_scion(
                    ["delete", "controller", "--force", "-g", pid]
                )  # default SERVICE_CALL_S
                deleted = True
            else:
                del_status, _ = _sso_http_status(
                    f"{hub_url}/api/v1/projects/{pid}/agents/controller?force=true",
                    method="DELETE",
                )
                deleted = bool(del_status is not None and 200 <= del_status < 300)
        except Exception:
            pass
        raise RuntimeError(
            f"CONTROLLER_TEMPLATE_MISMATCH: controller in project {pid} started with "
            f"template={actual_template!r} instead of {expected_template!r} "
            f"(deleted={deleted}); refusing to let an un-templated controller improvise."
        )
    return {
        "agent_id": ctrl.get("id"),
        "name": str(ctrl.get("name") or "controller"),
        "template": actual_template,
        "status": ctrl.get("status"),
    }


def _normalize_members_arg(raw_members: Any) -> list[str]:
    if not raw_members:
        return []
    if isinstance(raw_members, str):
        return [m.strip() for m in raw_members.split(",") if m.strip()]
    if isinstance(raw_members, (list, tuple)):
        out: list[str] = []
        for item in raw_members:
            for part in str(item).split(","):
                if part.strip():
                    out.append(part.strip())
        return out
    return []


def _ensure_project_members(
    project_id: str,
    members: Sequence[str],
    *,
    role_name: str = "project-member",
) -> list[dict[str, Any]]:
    """Adds user emails or principal IDs to a Scion Hub project via `POST /api/v1/projects/{id}/members`."""
    clean_members = [str(m).strip() for m in members if str(m).strip()]
    if not clean_members:
        return []
    hub_url = _hub_url()
    roles_raw = _sso_http(f"{hub_url}/api/v1/admin/roles", method="GET")
    roles_parsed = json.loads(roles_raw)
    role_items = roles_parsed.get("items", []) if isinstance(roles_parsed, dict) else []
    role_id = None
    for r in role_items:
        if (
            isinstance(r, dict)
            and r.get("scopeType") == "project"
            and r.get("name") in (role_name, "project-member", "member")
        ):
            role_id = r.get("id")
            if r.get("name") == role_name:
                break
    if not role_id:
        raise RuntimeError(
            f"PROJECT_ROLE_NOT_FOUND: could not find project role {role_name!r} in GET {hub_url}/api/v1/admin/roles"
        )
    members_url = f"{hub_url}/api/v1/projects/{project_id}/members"
    added: list[dict[str, Any]] = []
    for member_email in clean_members:
        add_raw = _sso_http(
            members_url,
            method="POST",
            headers=["Content-Type: application/json"],
            data=json.dumps(
                {
                    "roleDefinitionId": role_id,
                    "principalType": "user",
                    "principalId": member_email,
                }
            ),
        )
        add_parsed = json.loads(add_raw)
        if isinstance(add_parsed, dict) and isinstance(add_parsed.get("error"), dict):
            err = add_parsed["error"]
            err_code = str(err.get("code") or "").lower()
            err_msg = str(err.get("message") or "").lower()
            if "already" in err_code or "conflict" in err_code or "already" in err_msg:
                added.append(
                    {
                        "principalId": member_email,
                        "roleDefinitionId": role_id,
                        "status": "already_member",
                    }
                )
                continue
            raise RuntimeError(
                f"PROJECT_MEMBER_ADD_FAILED: Scion Hub refused POST {members_url} for {member_email!r}: "
                f"{err.get('code')}: {err.get('message')}"
            )
        added.append(add_parsed)
    return added


def _raise_a2ui_input_required(
    *,
    card: Any,
    missing_required_fields: list[dict[str, Any]],
    session_id: str,
    out_html: str | None = None,
) -> None:
    a2ui_mod = _scicore_module("a2ui")
    a2ui_html = a2ui_mod.A2UIRenderer.render_html(card)
    a2ui_markdown = a2ui_mod.A2UIRenderer.render_markdown(card)
    written_html: str | None = None
    if out_html and str(out_html).strip():
        safe_html_path = _resolve_allowed_local_path(
            str(out_html).strip(), what="out_html"
        )
        safe_html_path.parent.mkdir(parents=True, exist_ok=True)
        safe_html_path.write_text(a2ui_html, encoding="utf-8")
        written_html = str(safe_html_path)
    summary_parts = [
        str(f.get("description") or f"`{f.get('field')}` is required.")
        for f in missing_required_fields
        if isinstance(f, dict)
    ]
    msg = (
        "OASE_INITIATION_INPUT_REQUIRED: "
        + " ".join(summary_parts)
        + " An interactive A2UI Project & Campaign Initiation Card has been surfaced (`a2ui_card`, `a2ui_html`, `a2ui_markdown`) to collect the missing required object(s)."
    )
    raise OaseInitiationInputRequiredError(
        msg,
        missing_required_fields=missing_required_fields,
        a2ui_card=card.to_dict(),
        a2ui_html=a2ui_html,
        a2ui_markdown=a2ui_markdown,
        session_id=session_id,
        out_html=written_html,
    )


def _slugify_project_ref(val: str) -> str:
    """Normalizes a human project name into a Scion Hub slug (lowercase a-z0-9 and single hyphens, <=63 chars)."""
    return re.sub(r"[^a-z0-9]+", "-", (val or "").strip().lower()).strip("-")[:63]


def _tool_create_project(args: dict[str, Any]) -> str:
    """Step 1 of the surface campaign creation protocol: create a dedicated Scion Hub Project
    and automatically:
    1a. Create project (`POST /api/v1/projects`),
    1b. Register & verify GCP service account + bind default harness & model (`PUT /settings`),
    1c. Provision the `tools` shared directory (`POST /api/v1/projects/{id}/shared-dirs`),
    1d. Import & verify the OASE templates including the 6 critical templates by name
        (`POST /api/v1/projects/{id}/import-templates`)."""
    raw_slug = (
        str(
            args.get("slug")
            or args.get("project_slug")
            or args.get("project_name")
            or args.get("name")
            or ""
        )
        .strip()
        .strip("/")
    )
    slug = _slugify_project_ref(raw_slug) if raw_slug else ""
    name = str(
        args.get("name")
        or args.get("project_name")
        or args.get("display_name")
        or raw_slug
        or slug
    ).strip()
    workspace_mode = str(args.get("workspace_mode") or "shared-plain").strip()
    if workspace_mode == "hub-managed":
        workspace_mode = "shared-plain"
    git_url = str(args.get("git_url") or "").strip()
    branch = str(args.get("branch") or "").strip()
    if workspace_mode != "shared-plain":
        raise ValueError(
            f"`workspace_mode={workspace_mode!r}` cannot be honoured: without `git_url` the Hub ignores "
            "workspaceMode (scion-cli pkg/hub/handlers_projects_core.go CreateProjectRequest), and with "
            "`git_url` this tool runs `scion hub projects create <git-url>`, which takes no workspace-mode "
            "flag (cmd/hub.go). Omit it to get the Hub default (per-agent for git projects)."
        )
    sid = _resolve_session_id(args)
    existing = get_session_binding(sid)
    if existing is not None:
        raise ValueError(
            f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
            f"{existing['project_id']!r} (name={existing.get('project_name') or existing.get('project_ref')!r}); "
            f"refusing to create a second project ({slug or 'new-project'!r}) in the same chat session. "
            "Start a new chat session (or pass a distinct `session_id`) for each project."
        )

    sa_email = str(
        args.get("service_account_email")
        if args.get("service_account_email") is not None
        else _default_scion_service_account_email()
    ).strip()
    gcp_project_id = str(args.get("gcp_project_id") or "").strip() or None
    default_harness_config = str(
        args.get("default_harness_config") or DEFAULT_SCION_HARNESS_CONFIG
    ).strip()
    default_model = str(args.get("default_model") or DEFAULT_SCION_AGENT_MODEL).strip()
    configure_sa = bool(args.get("configure_service_account", True))
    import_templates = bool(args.get("import_templates", True))
    template_source_url = _resolve_template_source_url_arg(args)
    if import_templates:
        _allowed_template_source_prefixes()
    raw_members = _normalize_members_arg(args.get("members"))

    missing_fields: list[dict[str, Any]] = []
    if not slug:
        missing_fields.append(
            {
                "field": "project_name",
                "parameter": "slug / project_name",
                "label": "OASE Project Name / Slug",
                "required_by": "Scion Hub POST /api/v1/projects & GE Session Project Lock",
                "description": "`slug` (or `project_name` / `project_slug`) is required to create a Scion Hub project and bind this session.",
            }
        )
    if configure_sa and not sa_email:
        missing_fields.append(
            {
                "field": "service_account_email",
                "parameter": "service_account_email",
                "label": "Default GCP Service Account Email",
                "required_by": "Scion Hub POST /api/v1/projects/{id}/gcp-service-accounts (defaultGCPIdentityMode='assign')",
                "description": "`service_account_email` is required to register and assign the project's default GCP identity (or configure [oase] default_service_account_email in config.toml).",
            }
        )

    if missing_fields:
        a2ui_mod = _scicore_module("a2ui")
        card = a2ui_mod.A2UICardFactory.create_scion_project_creation_card(
            program_slug=slug,
            program_directive=str(
                args.get("program_directive") or args.get("directive") or ""
            ),
            project_name=name or slug,
            create_project=True,
            members=raw_members,
            missing_required_fields=missing_fields,
            default_harness_config=default_harness_config,
            default_model=default_model,
            service_account_email=sa_email or None,
            workspace_mode=workspace_mode,
            gcp_project_id=gcp_project_id,
            hub_url=_safe_hub_url(),
        )
        _raise_a2ui_input_required(
            card=card,
            missing_required_fields=missing_fields,
            session_id=sid,
            out_html=str(args.get("out_html") or "").strip() or None,
        )

    label_map = _dde_client_module().labels_to_map(args.get("labels"))
    ensure_shared_dirs = bool(args.get("ensure_shared_dirs", True))
    source_urls = (
        (template_source_url, *DEFAULT_OASE_TEMPLATE_SOURCE_URLS)
        if template_source_url
        else DEFAULT_OASE_TEMPLATE_SOURCE_URLS
    )

    hub_url = _hub_url()
    if git_url:
        safe_git_url = _validate_git_url(git_url)
        safe_slug = _validate_cli_identifier(slug, what="slug")
        argv = [
            "hub",
            "projects",
            "create",
            "--slug",
            safe_slug,
            "--name",
            name,
            "--json",
        ]
        if branch:
            argv.extend(["--branch", _validate_cli_identifier(branch, what="branch")])
        argv.extend(["--", safe_git_url])
        raw = _run_scion(argv, timeout=SERVICE_CALL_S)
        parsed = json.loads(raw)
    else:
        payload: dict[str, Any] = {
            "name": name,
            "slug": slug,
        }
        if label_map:
            payload["labels"] = label_map
        raw = _sso_http(
            f"{hub_url}/api/v1/projects",
            method="POST",
            headers=["Content-Type: application/json"],
            data=json.dumps(payload),
        )
        parsed = json.loads(raw)

    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raise RuntimeError(
            f"Scion Hub refused project creation for {slug!r}: "
            f"{err.get('code')}: {err.get('message')}"
        )

    proj = parsed.get("project", parsed) if isinstance(parsed, dict) else {}
    project_id = str(proj.get("id") or proj.get("projectId") or "").strip()
    if not project_id:
        raise RuntimeError(f"Scion Hub response missing project id: {raw[:300]}")

    sa_info = None
    if configure_sa and sa_email and sa_email.lower() != "none":
        sa_info = _configure_project_service_account(
            project_id,
            service_account_email=sa_email,
            gcp_project_id=gcp_project_id,
            default_harness_config=default_harness_config,
            default_model=default_model,
        )

    shared_dirs_info = None
    if ensure_shared_dirs:
        shared_dirs_info = _ensure_project_shared_dirs(project_id)

    templates_info = None
    if import_templates:
        templates_info = _ensure_project_oase_templates(
            project_id,
            source_urls=source_urls,
        )

    members_added = _ensure_project_members(
        project_id,
        raw_members,
    )

    local_shadow_dir = str(args.get("local_shadow_dir") or "").strip()
    settings_path = None
    if local_shadow_dir:
        safe_shadow_dir = _resolve_allowed_local_path(
            local_shadow_dir, what="local_shadow_dir"
        )
        scion_dir = Path(safe_shadow_dir) / ".scion"
        if scion_dir.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: {scion_dir} must not be a symlink."
            )
        scion_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        settings_file = scion_dir / "settings.yaml"
        if settings_file.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: {settings_file} must not be a symlink."
            )
        settings_path = str(settings_file)
        settings_yaml = (
            'schema_version: "1"\n'
            f"project_id: {json.dumps(str(project_id))}\n"
            "hub:\n"
            "  enabled: true\n"
            "  linked: true\n"
            f"  endpoint: {json.dumps(str(hub_url))}\n"
            f"  project_id: {json.dumps(str(project_id))}\n"
        )
        tmp_settings = (
            scion_dir / f".settings.yaml.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        )
        fd = os.open(str(tmp_settings), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(settings_yaml)
            os.replace(tmp_settings, settings_file)
        except Exception:
            if tmp_settings.exists():
                tmp_settings.unlink()
            raise

    resolved_slug = str(proj.get("slug") or slug)
    resolved_name = str(proj.get("name") or name or resolved_slug)
    with _SESSION_BINDINGS_LOCK:
        _RESOLVED_PROJECT_NAMES[project_id] = resolved_name
    bound = bind_session_project(
        sid,
        project_id,
        project_ref=resolved_slug,
        project_name=resolved_name,
        program_slug=None,
    )

    return json.dumps(
        {
            "status": "CREATED",
            "session_id": sid,
            "project_id": project_id,
            "project_name": bound["project_name"],
            "slug": resolved_slug,
            "name": resolved_name,
            "workspace_mode": workspace_mode,
            "hub_url": hub_url,
            "hub_ui_url": f"{hub_url}/projects/{project_id}",
            "dav_base_url": f"{hub_url}/api/v1/projects/{project_id}/dav/",
            "service_account": sa_info,
            "shared_dirs": shared_dirs_info,
            "templates": templates_info,
            "members_added": members_added,
            "local_settings_path": settings_path,
        },
        indent=2,
    )


def _stage_campaign_seed_webdav(
    project_id: str,
    program_slug: str,
    seed: dict[str, Any],
    *,
    expected_seed_mode: str,
    companion_files: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validates `dde.campaign-seed.v1` / `oase.campaign-seed.v2` and stages it via WebDAV to `/workspace/.seed/<slug>/campaign-seed.json`.

    When `companion_files` are present, stages all companion files and writes `CHECKSUMS.json` LAST.
    Raises unless every write and read-back verification is confirmed.
    """
    dde_client = _dde_client_module()
    validated = dde_client.validate_campaign_seed(
        seed, expected_seed_mode=expected_seed_mode
    )
    serialized = json.dumps(validated, indent=2, sort_keys=True) + "\n"
    slug_clean = dde_client._validate_safe_slug(program_slug, what="program_slug")

    scratch_root = "/scion-volumes/scratchpad"
    if os.path.isdir(scratch_root) and os.access(scratch_root, os.W_OK):
        path_cls = facade_override("Path", Path) or Path
        scratch_root_path = path_cls(scratch_root).resolve()
        seed_dir_path = (scratch_root_path / slug_clean / "seed").resolve()
        if not seed_dir_path.is_relative_to(scratch_root_path):
            raise ValueError(
                f"Scratchpad seed directory escapes {scratch_root_path}: {seed_dir_path}"
            )
        seed_dir_path.mkdir(parents=True, exist_ok=True)
        seed_file_path = seed_dir_path / "campaign-seed.json"
        seed_file_path.write_text(serialized, encoding="utf-8")
        seed_file = str(seed_file_path)
        staged_files: list[dict[str, Any]] = []
        if companion_files is not None:
            normalized = dde_client._normalize_companion_files(
                companion_files, serialized
            )
            ordered = [rel for rel in sorted(normalized) if rel != "CHECKSUMS.json"]
            if "CHECKSUMS.json" in normalized:
                ordered.append("CHECKSUMS.json")
            for rel in ordered:
                clean_rel, _ = dde_client._validate_safe_rel_path(rel)
                body = normalized[rel]
                dest_path = (seed_dir_path / clean_rel).resolve()
                if dest_path == seed_dir_path or not dest_path.is_relative_to(
                    seed_dir_path
                ):
                    raise ValueError(
                        f"Companion path {rel!r} escapes seed directory {seed_dir_path}"
                    )
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_text(body, encoding="utf-8")
                staged_files.append(
                    {
                        "path": clean_rel,
                        "container_path": str(dest_path),
                        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                        "bytes": len(body.encode("utf-8")),
                    }
                )
        return {
            "transport": "scratchpad",
            "container_path": seed_file,
            "dav_url": None,
            "checksum": validated["provenance"]["checksum"],
            "seed_mode": validated["seed_mode"],
            "stage_entry_point": validated["stage_entry_point"],
            "staged_files": staged_files,
            "staged_file_count": len(staged_files),
        }

    def _request(method: str, url: str, extra: dict[str, str], body: str | None):
        return _sso_http_status(
            url,
            method=method,
            headers=[f"{k}: {v}" for k, v in extra.items()],
            data=body,
        )

    if companion_files is not None:
        return dde_client.stage_seed_bundle_over_webdav(
            _request,
            hub_url=_hub_url(),
            project_id=project_id,
            program_slug=slug_clean,
            validated_seed=validated,
            companion_files=companion_files,
        )

    return dde_client.stage_seed_over_webdav(
        _request,
        hub_url=_hub_url(),
        project_id=project_id,
        program_slug=slug_clean,
        validated_seed=validated,
    )


def _tool_bootstrap_campaign(args: dict[str, Any]) -> str:
    """Implements controller's cross-surface OASE/DDE campaign bootstrap protocol across all 3 seed modes."""
    program_slug = str(args.get("program_slug") or "").strip().strip("/")
    program_directive = str(
        args.get("program_directive") or args.get("directive") or ""
    ).strip()
    project_name_arg = (
        str(args.get("project_name") or args.get("name") or args.get("slug") or "")
        .strip()
        .strip("/")
    )

    raw_policy = (
        str(
            args.get("sponsor_gate_policy") or args.get("stage_gate_policy") or "manual"
        )
        .strip()
        .lower()
    )
    policy_aliases = {"strict": "manual", "advisory": "pre-authorized"}
    gate_policy = policy_aliases.get(raw_policy, raw_policy)
    if gate_policy not in ("manual", "pre-authorized", "budget-gated"):
        raise ValueError(
            f"`sponsor_gate_policy` must be 'manual', 'pre-authorized', or 'budget-gated', got {raw_policy!r}."
        )

    seed_mode = str(args.get("seed_mode") or "hypex").strip().lower()
    if seed_mode not in ("hypex", "sciarchitect", "bring_your_own"):
        raise ValueError(
            f"`seed_mode` must be 'hypex', 'sciarchitect', or 'bring_your_own', got {seed_mode!r}."
        )

    campaign_seed = args.get("campaign_seed")
    companion_files = (
        args.get("companion_files")
        if isinstance(args.get("companion_files"), dict)
        else None
    )
    seed_file = str(args.get("seed_file") or "").strip()
    sciarchitect_run_dir = str(args.get("sciarchitect_run_dir") or "").strip()
    if campaign_seed is None and seed_file:
        safe_seed_file = _resolve_allowed_local_path(
            seed_file, what="seed_file", must_exist=True
        )
        with open(safe_seed_file, encoding="utf-8") as f:
            campaign_seed = json.load(f)

    A2UICardFactory = _scicore_module("a2ui").A2UICardFactory
    _oase_mod = _oase_client_module()
    build_seed_bundle_from_sciarchitect_run = (
        _oase_mod.build_seed_bundle_from_sciarchitect_run
    )
    validate_campaign_seed = _oase_mod.validate_campaign_seed

    if seed_mode == "sciarchitect" and campaign_seed is None and sciarchitect_run_dir:
        safe_run_dir = _resolve_allowed_local_path(
            sciarchitect_run_dir, what="sciarchitect_run_dir", must_exist=True
        )
        bundle = build_seed_bundle_from_sciarchitect_run(
            str(safe_run_dir),
            indication=str(args.get("indication") or program_directive),
            scientific_objective=program_directive,
            stage_entry_point=str(
                args.get("stage_entry_point") or "stage0_verification"
            ).strip(),
        )
        campaign_seed = bundle["campaign_seed"]
        if companion_files is None:
            companion_files = bundle["companion_files"]

    if seed_mode in ("sciarchitect", "bring_your_own") and campaign_seed is not None:
        campaign_seed = validate_campaign_seed(
            campaign_seed, expected_seed_mode=seed_mode
        )

    stage_entry_point = str(args.get("stage_entry_point") or "").strip() or None
    if not stage_entry_point:
        if isinstance(campaign_seed, dict) and campaign_seed.get("stage_entry_point"):
            stage_entry_point = str(campaign_seed["stage_entry_point"]).strip()
        else:
            stage_entry_point = (
                "stage0_hypex" if seed_mode == "hypex" else "stage0_verification"
            )

    if seed_mode == "hypex" and stage_entry_point != "stage0_hypex":
        raise ValueError(
            f"`seed_mode='hypex'` requires `stage_entry_point='stage0_hypex'`, got {stage_entry_point!r}."
        )
    if seed_mode in ("sciarchitect", "bring_your_own") and stage_entry_point not in (
        "stage0_verification",
        "stage1_direct",
    ):
        raise ValueError(
            f"`seed_mode={seed_mode!r}` requires `stage_entry_point` in ('stage0_verification', 'stage1_direct'), "
            f"got {stage_entry_point!r}."
        )

    default_harness_config = str(
        args.get("default_harness_config") or DEFAULT_SCION_HARNESS_CONFIG
    ).strip()
    default_model = str(args.get("default_model") or DEFAULT_SCION_AGENT_MODEL).strip()
    sa_email = str(
        args.get("service_account_email")
        if args.get("service_account_email") is not None
        else _default_scion_service_account_email()
    ).strip()
    seed_artifact_path = str(args.get("seed_artifact_path") or "").strip() or None

    target = str(args.get("target") or args.get("target_gene") or "").strip() or None
    indication = str(args.get("indication") or "").strip() or None
    modality = str(args.get("modality") or "").strip() or None
    stage_budget = (
        args.get("stage_budget") if isinstance(args.get("stage_budget"), dict) else None
    )
    excluded_modalities = (
        [str(x) for x in args["excluded_modalities"]]
        if isinstance(args.get("excluded_modalities"), list)
        else None
    )
    known_liabilities = (
        [str(x) for x in args["known_liabilities"]]
        if isinstance(args.get("known_liabilities"), list)
        else None
    )
    labels = (
        [str(x) for x in args["labels"]] if isinstance(args.get("labels"), list) else []
    )
    raw_members = _normalize_members_arg(args.get("members"))
    template_source_url_arg = _resolve_template_source_url_arg(args)
    if bool(args.get("import_templates", True)):
        _allowed_template_source_prefixes()
    dry_run = bool(args.get("dry_run", False))
    create_new_project = bool(
        args.get("create_project") or args.get("create_project_if_missing") or False
    )
    explicit_proj_id = str(args.get("project_id") or "").strip()
    if bool(args.get("create_project")) and explicit_proj_id:
        raise ValueError(
            f"`create_project=true` and `project_id={explicit_proj_id!r}` were both given; "
            "pass one: an existing project to bootstrap into, or create_project to make a new one."
        )
    explicit_proj = (
        explicit_proj_id
        if create_new_project
        else (
            explicit_proj_id
            or project_name_arg
            or str(args.get("project") or "").strip()
        )
    )
    sid = _resolve_session_id(args)
    existing = get_session_binding(sid)

    missing_fields: list[dict[str, Any]] = []
    if not program_slug:
        missing_fields.append(
            {
                "field": "program_slug",
                "parameter": "program_slug",
                "label": "Program Workspace Slug",
                "required_by": "OASE controller & oase init (/workspace/<program_slug>/)",
                "description": "`program_slug` is required (the program directory slug under `/workspace/`).",
            }
        )
    if not program_directive:
        missing_fields.append(
            {
                "field": "program_directive",
                "parameter": "program_directive",
                "label": "Program Scientific Directive",
                "required_by": "OASE controller & science-program-lead charter",
                "description": "`program_directive` is required (the scientific objective for the campaign).",
            }
        )
    if (
        not dry_run
        and not explicit_proj
        and not create_new_project
        and existing is None
    ):
        missing_fields.append(
            {
                "field": "project_name",
                "parameter": "project_id / project_name / create_project",
                "label": "OASE Project Name or Hub Project ID",
                "required_by": "1-Hub-Project-per-Campaign & GE Session Project Lock",
                "description": (
                    "`project_id` is required: name the Hub project to bootstrap into (`project_id` or "
                    "`project_name`), or pass `create_project=true` to create one. No project is created implicitly."
                ),
            }
        )
    if not dry_run and create_new_project and not (project_name_arg or program_slug):
        missing_fields.append(
            {
                "field": "project_name",
                "parameter": "project_name / program_slug",
                "label": "OASE Project Name / Slug",
                "required_by": "Scion Hub POST /api/v1/projects & GE Session Project Lock",
                "description": "`project_name` (or `program_slug`) is required when `create_project=true`.",
            }
        )
    if (
        not dry_run
        and seed_mode in ("sciarchitect", "bring_your_own")
        and campaign_seed is None
    ):
        missing_fields.append(
            {
                "field": "campaign_seed",
                "parameter": "campaign_seed / seed_file / sciarchitect_run_dir",
                "label": f"Validated Campaign Seed ({seed_mode})",
                "required_by": f"OASE controller WebDAV seed staging (/workspace/.seed/{program_slug or '<slug>'}/campaign-seed.json)",
                "description": (
                    f"`campaign_seed` (or `seed_file` / `sciarchitect_run_dir`) is required when `seed_mode={seed_mode!r}` "
                    "so the seed artifact is staged via WebDAV before starting `controller`."
                ),
            }
        )
    if (
        not dry_run
        and (create_new_project or bool(args.get("configure_service_account", False)))
        and not sa_email
    ):
        missing_fields.append(
            {
                "field": "service_account_email",
                "parameter": "service_account_email",
                "label": "Default GCP Service Account Email",
                "required_by": "Scion Hub POST /api/v1/projects/{id}/gcp-service-accounts (defaultGCPIdentityMode='assign')",
                "description": "`service_account_email` is required to register and assign the project's default GCP identity (or configure [oase] default_service_account_email in config.toml).",
            }
        )

    if missing_fields:
        card = A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug=program_slug,
            program_directive=program_directive,
            project_name=project_name_arg
            or (existing.get("project_name") if existing else None)
            or program_slug,
            create_project=create_new_project,
            members=raw_members,
            missing_required_fields=missing_fields,
            target=target,
            indication=indication,
            modality=modality,
            sponsor_gate_policy=gate_policy,
            seed_mode=seed_mode,
            stage_entry_point=stage_entry_point,
            seed_artifact_path=seed_artifact_path,
            campaign_seed=campaign_seed,
            default_harness_config=default_harness_config,
            default_model=default_model,
            service_account_email=sa_email or None,
            stage_budget=stage_budget,
            excluded_modalities=excluded_modalities,
            known_liabilities=known_liabilities,
            labels=labels,
            hub_project_id=(
                explicit_proj
                if _UUID_RE.match(explicit_proj)
                else (existing["project_id"] if existing else None)
            ),
            hub_url=_safe_hub_url(),
        )
        _raise_a2ui_input_required(
            card=card,
            missing_required_fields=missing_fields,
            session_id=sid,
            out_html=str(args.get("out_html") or "").strip() or None,
        )

    # Hub project routes take the UUID only: scion-cli handleProjectRoutes ->
    # store GetProject -> uuid.Parse, ErrNotFound for a slug. A name or slug is
    # resolved here with the read-only GET /api/v1/projects lookup, which raises
    # if nothing matches, so neither the card nor the dry run ever names a slug
    # as the project ID.
    resolved_proj = _resolve_project_id(explicit_proj) if explicit_proj else None
    if existing is not None:
        if (
            not create_new_project
            and project_name_arg
            and existing.get("project_name")
            and project_name_arg.lower()
            not in (
                str(existing.get("project_name") or "").lower(),
                str(existing.get("project_ref") or "").lower(),
                str(existing["project_id"]).lower(),
            )
        ):
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to project_name "
                f"{existing['project_name']!r} (project_id={existing['project_id']!r}); refusing to "
                f"bootstrap into a different project_name {project_name_arg!r} in the same chat session."
            )
        if resolved_proj and existing["project_id"] != resolved_proj:
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
                f"{existing['project_id']!r} (ref={existing.get('project_ref')!r}); refusing to bootstrap "
                f"into a different project {resolved_proj!r} (ref={explicit_proj!r}) in the same chat session."
            )
        if create_new_project:
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
                f"{existing['project_id']!r}; refusing to create a second project ({project_name_arg or program_slug!r}) "
                "in the same chat session."
            )
        if existing.get("program_slug") and existing["program_slug"] != program_slug:
            raise ValueError(
                f"SESSION_PROGRAM_LOCKED: chat session {sid!r} (project {existing['project_id']!r}) is "
                f"already bound to program {existing['program_slug']!r}; refusing to bootstrap a second "
                f"program {program_slug!r} in the same chat session."
            )

    hub_url = _hub_url()
    with _SESSION_BINDINGS_LOCK:
        cached_proj_name = (
            _RESOLVED_PROJECT_NAMES.get(resolved_proj) if resolved_proj else None
        )
    resolved_proj_name = (
        project_name_arg
        or (existing.get("project_name") if existing else None)
        or cached_proj_name
        or (
            explicit_proj
            if (explicit_proj and not _UUID_RE.match(explicit_proj))
            else None
        )
        or program_slug
    )

    card = A2UICardFactory.create_dde_campaign_bootstrap_card(
        program_slug=program_slug,
        program_directive=program_directive,
        project_name=resolved_proj_name,
        create_project=create_new_project,
        members=raw_members,
        target=target,
        indication=indication,
        modality=modality,
        sponsor_gate_policy=gate_policy,
        seed_mode=seed_mode,
        stage_entry_point=stage_entry_point,
        seed_artifact_path=seed_artifact_path,
        campaign_seed=campaign_seed,
        default_harness_config=default_harness_config,
        default_model=default_model,
        service_account_email=sa_email,
        stage_budget=stage_budget,
        excluded_modalities=excluded_modalities,
        known_liabilities=known_liabilities,
        labels=labels,
        hub_project_id=resolved_proj,
        hub_url=hub_url,
    )
    canonical_directive = card.metadata["canonical_directive"]

    if dry_run:
        A2UIRenderer = _scicore_module("a2ui").A2UIRenderer
        rendered_html = A2UIRenderer.render_html(card)
        out_html_arg = str(args.get("out_html") or "").strip()
        resolved_out_html: str | None = None
        if out_html_arg:
            out_html_path = _resolve_allowed_local_path(out_html_arg, what="out_html")
            out_html_path.parent.mkdir(parents=True, exist_ok=True)
            out_html_path.write_text(rendered_html, encoding="utf-8")
            resolved_out_html = str(out_html_path)
        return json.dumps(
            {
                "status": "DRY_RUN_READY",
                "session_id": sid,
                "project_name": resolved_proj_name,
                "program_slug": program_slug,
                "sponsor_gate_policy": gate_policy,
                "seed_mode": seed_mode,
                "stage_entry_point": stage_entry_point,
                "default_harness_config": default_harness_config,
                "default_model": default_model,
                "canonical_directive": canonical_directive,
                "hub_url": hub_url,
                "project_id": resolved_proj,
                "out_html": resolved_out_html,
                "a2ui_card": card.to_dict(),
                "a2ui_html": rendered_html,
            },
            indent=2,
        )

    # Step 1: Resolve or create the dedicated 1-Hub-Project-per-campaign.
    # A missing project_id is refused unless this chat session was already bound
    # (e.g. via `create_project` in Step 1 of the same chat session).
    created_project = None
    if resolved_proj:
        project_id = resolved_proj
    elif create_new_project:
        raw_new_slug = (
            str(args.get("slug") or args.get("project_slug") or "").strip().strip("/")
        )
        new_proj_slug = (
            _slugify_project_ref(raw_new_slug)
            or _slugify_project_ref(project_name_arg)
            or _slugify_project_ref(program_slug)
            or project_name_arg
            or program_slug
        )
        display_name = str(
            args.get("name") or project_name_arg or program_slug or new_proj_slug
        ).strip()
        created_raw = _tool_create_project(
            {
                "slug": new_proj_slug,
                "project_name": display_name,
                "name": display_name,
                "labels": args.get("labels"),
                "members": args.get("members"),
                "local_shadow_dir": args.get("local_shadow_dir"),
                "service_account_email": args.get("service_account_email"),
                "gcp_project_id": args.get("gcp_project_id"),
                "default_harness_config": default_harness_config,
                "default_model": default_model,
                "ensure_shared_dirs": args.get("ensure_shared_dirs", True),
                "import_templates": args.get("import_templates", True),
                "template_source_url": template_source_url_arg,
                "session_id": sid,
            }
        )
        created_project = json.loads(created_raw)
        project_id = created_project["project_id"]
        resolved_proj_name = created_project.get("project_name") or new_proj_slug
    elif existing is not None:
        project_id = existing["project_id"]
        resolved_proj_name = existing.get("project_name") or resolved_proj_name
    else:
        raise ValueError(
            "`project_id` is required: name the Hub project to bootstrap into (UUID or "
            "project slug/name), or pass `create_project=true` to create one. "
            "No project is created implicitly."
        )

    # Pre-flight verification gate (when attaching to an existing project not just created above):
    # Verify `tools` shared-dir and the 6 critical OASE templates BEFORE staging or starting controller.
    sa_info = created_project.get("service_account") if created_project else None
    shared_dirs_info = created_project.get("shared_dirs") if created_project else None
    templates_info = created_project.get("templates") if created_project else None
    members_added = created_project.get("members_added", []) if created_project else []
    if created_project is None:
        if (
            bool(args.get("configure_service_account", False))
            and sa_email
            and sa_email.lower() != "none"
        ):
            sa_info = _configure_project_service_account(
                project_id,
                service_account_email=sa_email,
                gcp_project_id=str(args.get("gcp_project_id") or "").strip() or None,
                default_harness_config=default_harness_config,
                default_model=default_model,
            )
        if bool(args.get("ensure_shared_dirs", True)):
            shared_dirs_info = _ensure_project_shared_dirs(project_id)
        if bool(args.get("import_templates", True)):
            source_urls = (
                (template_source_url_arg, *DEFAULT_OASE_TEMPLATE_SOURCE_URLS)
                if template_source_url_arg
                else DEFAULT_OASE_TEMPLATE_SOURCE_URLS
            )
            templates_info = _ensure_project_oase_templates(
                project_id,
                source_urls=source_urls,
            )
        if raw_members:
            members_added = _ensure_project_members(project_id, raw_members)

    # Step 2: Write .scion/settings.yaml if local_shadow_dir was given and not already written
    settings_path = (
        created_project.get("local_settings_path") if created_project else None
    )
    local_shadow_dir = str(args.get("local_shadow_dir") or "").strip()
    if local_shadow_dir and not settings_path:
        safe_shadow_dir = _resolve_allowed_local_path(
            local_shadow_dir, what="local_shadow_dir"
        )
        scion_dir = Path(safe_shadow_dir) / ".scion"
        if scion_dir.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: {scion_dir} must not be a symlink."
            )
        scion_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        settings_file = scion_dir / "settings.yaml"
        if settings_file.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: {settings_file} must not be a symlink."
            )
        settings_path = str(settings_file)
        settings_yaml = (
            'schema_version: "1"\n'
            f"project_id: {json.dumps(str(project_id))}\n"
            "hub:\n"
            "  enabled: true\n"
            "  linked: true\n"
            f"  endpoint: {json.dumps(str(hub_url))}\n"
            f"  project_id: {json.dumps(str(project_id))}\n"
        )
        tmp_settings = (
            scion_dir / f".settings.yaml.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        )
        fd = os.open(str(tmp_settings), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(settings_yaml)
            os.replace(tmp_settings, settings_file)
        except Exception:
            if tmp_settings.exists():
                tmp_settings.unlink()
            raise

    # Step 3: Stage campaign-seed.json (and optional companion bundle + CHECKSUMS.json) via WebDAV
    staged_seed_info = None
    if seed_mode in ("sciarchitect", "bring_your_own") and campaign_seed is not None:
        staged_seed_info = _stage_campaign_seed_webdav(
            project_id,
            program_slug,
            campaign_seed,
            expected_seed_mode=seed_mode,
            companion_files=companion_files,
        )
        seed_artifact_path = staged_seed_info["container_path"]
        card = A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug=program_slug,
            program_directive=program_directive,
            project_name=resolved_proj_name,
            create_project=create_new_project,
            members=raw_members,
            target=target,
            indication=indication,
            modality=modality,
            sponsor_gate_policy=gate_policy,
            seed_mode=seed_mode,
            stage_entry_point=stage_entry_point,
            seed_artifact_path=seed_artifact_path,
            campaign_seed=campaign_seed,
            default_harness_config=default_harness_config,
            default_model=default_model,
            service_account_email=sa_email,
            stage_budget=stage_budget,
            excluded_modalities=excluded_modalities,
            known_liabilities=known_liabilities,
            labels=labels,
            hub_project_id=project_id,
            hub_url=hub_url,
        )
        canonical_directive = card.metadata["canonical_directive"]

    # Step 4: Start ONLY controller (--type research-operations-controller)
    # Do not pass `--role baseline`: Scion Hub's `AgentRoleBaseline` lacks `project:agent:create`,
    # which `controller` requires to spawn `bootstrapper` and `science-program-lead`.
    # If controller is already running in this project, dispatch the directive via message.
    try:
        explicit_role = str(args.get("controller_role") or "").strip()
        if not _use_scion_cli():
            created_ctrl = _hub_rest_create_agent(
                project_id,
                "controller",
                template="research-operations-controller",
                role=explicit_role,
                prompt=canonical_directive,
            )
            start_out = json.dumps(created_ctrl)
            dispatch_mode = "hub_rest_start_controller"
        else:
            ctrl_argv = [
                "start",
                "--type",
                "research-operations-controller",
                "-g",
                project_id,
            ]
            if explicit_role:
                ctrl_argv.extend(
                    [
                        "--role",
                        _validate_cli_identifier(explicit_role, what="controller_role"),
                    ]
                )
            ctrl_argv.extend(["--", "controller", canonical_directive])
            start_out = _run_scion(
                ctrl_argv,
                timeout=SERVICE_CALL_S,
            )
            dispatch_mode = "scion_start_controller"
    except Exception as start_exc:
        if (
            "already exists" in str(start_exc).lower()
            or "already running" in str(start_exc).lower()
        ):
            msg_res = json.loads(
                _tool_send_message(
                    {
                        "recipient": "controller",
                        "message": canonical_directive,
                        "project_id": project_id,
                        "session_id": sid,
                    }
                )
            )
            start_out = msg_res.get("scion_output", "")
            dispatch_mode = "scion_message_existing_controller"
        else:
            raise

    # Step 5: Post-start verification that controller is running with template `research-operations-controller`
    # (not `template: default`). If mismatch, delete controller and fail closed.
    controller_verification = None
    if bool(args.get("verify_controller_template", True)):
        controller_verification = _verify_controller_template(project_id)

    bound = bind_session_project(
        sid,
        project_id,
        project_ref=explicit_proj or resolved_proj_name or program_slug,
        project_name=resolved_proj_name,
        program_slug=program_slug,
    )

    # Rebuild card with resolved project_id
    card = A2UICardFactory.create_dde_campaign_bootstrap_card(
        program_slug=program_slug,
        program_directive=program_directive,
        project_name=bound.get("project_name") or resolved_proj_name,
        create_project=create_new_project,
        members=raw_members,
        target=target,
        indication=indication,
        modality=modality,
        sponsor_gate_policy=gate_policy,
        seed_mode=seed_mode,
        stage_entry_point=stage_entry_point,
        seed_artifact_path=seed_artifact_path,
        campaign_seed=campaign_seed,
        default_harness_config=default_harness_config,
        default_model=default_model,
        service_account_email=sa_email,
        stage_budget=stage_budget,
        excluded_modalities=excluded_modalities,
        known_liabilities=known_liabilities,
        labels=labels,
        hub_project_id=project_id,
        hub_url=hub_url,
    )

    return json.dumps(
        {
            "status": "BOOTSTRAPPED",
            "session_id": sid,
            "dispatch_mode": dispatch_mode,
            "project_id": project_id,
            "project_name": bound.get("project_name") or resolved_proj_name,
            "program_slug": program_slug,
            "sponsor_gate_policy": gate_policy,
            "seed_mode": seed_mode,
            "stage_entry_point": stage_entry_point,
            "seed_artifact_path": card.metadata.get("seed_artifact_path"),
            "staged_seed": staged_seed_info,
            "service_account": sa_info,
            "shared_dirs": shared_dirs_info,
            "templates": templates_info,
            "members_added": members_added,
            "controller_verification": controller_verification,
            "default_harness_config": default_harness_config,
            "default_model": default_model,
            "canonical_directive": canonical_directive,
            "hub_ui_url": f"{hub_url}/projects/{project_id}",
            "dav_workspace_url": f"{hub_url}/api/v1/projects/{project_id}/dav/{program_slug}/",
            "local_settings_path": settings_path,
            "created_project": created_project,
            "scion_output": start_out,
            "a2ui_card": card.to_dict(),
        },
        indent=2,
    )
