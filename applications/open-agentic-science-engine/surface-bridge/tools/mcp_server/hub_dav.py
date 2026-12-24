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

"""Scion Hub authentication, direct HTTPS/REST transport, and WebDAV workspace tools."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from tools.mcp_server import facade_override
from tools.mcp_server.session_store import (
    _PROJECT_CTRL_FLAVOR_CACHE,
    _PROJECT_CTRL_FLAVOR_LOCK,
    _RUN_FILE_RE,
    _SHA256_HEX_RE,
    AUTH_TOKEN_S,
    SERVICE_CALL_S,
    _dav_staged_cache_dir,
    _dde_client_module,
    _economics_ledger,
    _ensure_project_scion_dir,
    _home_dir,
    _hub_url,
    _is_safe_project_id,
    _oase_client_module,
    _oase_config_subdir,
    _populate_projects_cache,
    _resolve_session_id,
    _resolve_session_program_slug,
    _resolve_session_project_id,
    _safe_hub_url,
    _safe_parse_xml,
    _sanitize_local_token,
    _scicore_module,
    _scion_cwd,
    _validate_cli_identifier,
    get_session_binding,
)


class NdjsonIntegrityError(RuntimeError):
    """Raised when a WebDAV NDJSON stream fails parse, digest/HMAC, chain, or watermark checks."""


def _normalize_resolved_bin(resolved: str | None) -> str | None:
    if not resolved:
        return None
    if os.path.isabs(resolved) or (
        len(resolved) >= 3 and resolved[1] == ":" and resolved[2] in ("/", "\\")
    ):
        return resolved
    return os.path.abspath(resolved)


def _resolve_scion_bin(home: str) -> str | None:
    """Resolve an executable `scion` binary via `shutil.which` (POSIX + Windows PATHEXT parity)."""
    explicit = os.environ.get("SCION_BIN", "").strip()
    local_bin = os.path.join(home, ".local", "bin")
    raw_path = os.environ.get("PATH", "")
    parts = [p for p in raw_path.split(os.pathsep) if p]
    if local_bin and local_bin not in parts:
        parts.insert(0, local_bin)
    search_path = os.pathsep.join(parts)
    if explicit:
        return _normalize_resolved_bin(shutil.which(explicit, path=search_path))
    for cand in (
        os.path.join(local_bin, "scion-bin"),
        os.path.join(local_bin, "scion"),
    ):
        resolved = shutil.which(cand)
        if resolved:
            return _normalize_resolved_bin(resolved)
    resolved = shutil.which("scion-bin", path=search_path) or shutil.which(
        "scion", path=search_path
    )
    return _normalize_resolved_bin(resolved)


def _scion_bin(home: str) -> str:
    explicit = os.environ.get("SCION_BIN", "").strip()
    resolved = _resolve_scion_bin(home)
    if resolved:
        return resolved
    return explicit or "scion"


def _has_scion_cli(home: str | None = None) -> bool:
    """Returns True when an executable `scion` CLI binary is available (unless `SCION_FORCE_HUB_REST=1`)."""
    if os.environ.get("SCION_FORCE_HUB_REST", "").strip() == "1":
        return False
    h = home or _home_dir()
    return _resolve_scion_bin(h) is not None


def _credentials_path(home: str) -> str:
    return os.environ.get("SCION_CREDENTIALS_PATH") or os.path.join(
        home, ".scion", "credentials.json"
    )


def _ensure_host_env(*, require_hub_url: bool = True) -> dict[str, str]:
    """Ensures host HOME, PATH, and (when required or configured) SCION_HUB_ENDPOINT."""
    env = dict(os.environ)
    home = _home_dir()
    env.setdefault("HOME", home)
    if not env.get("SCION_HUB_ENDPOINT"):
        if require_hub_url:
            env["SCION_HUB_ENDPOINT"] = _hub_url()
        else:
            try:
                env["SCION_HUB_ENDPOINT"] = _hub_url()
            except Exception:
                pass

    local_bin = os.path.join(home, ".local", "bin")
    default_path = os.pathsep.join(("/usr/bin", "/bin"))
    raw_path = env.get("PATH", default_path)
    path_parts = [p for p in raw_path.split(os.pathsep) if p]
    if local_bin not in path_parts:
        path_parts.insert(0, local_bin)
    env["PATH"] = os.pathsep.join(path_parts)
    # Never expose bridge-internal collaboration HMAC secrets to spawned CLI tools.
    env.pop("OASE_COLLAB_HMAC_KEY", None)
    return env


def _gcloud_bin(env: dict[str, str] | None = None) -> str:
    """Resolve the gcloud executable (handles `gcloud.cmd` on Windows)."""
    explicit = (env or {}).get("GCLOUD_BIN", "").strip() or os.environ.get(
        "GCLOUD_BIN", ""
    ).strip()
    search_path = (env or {}).get("PATH") or os.environ.get("PATH")
    if explicit:
        return shutil.which(explicit, path=search_path) or explicit
    return shutil.which("gcloud", path=search_path) or "gcloud"


def _hub_transport():
    """`scicore.hub_transport`: bounded reads, direct-HTTPS retries, and WebDAV ETag cache."""
    return _scicore_module("hub_transport")


def _iap_transport():
    """`scicore.iap_transport`: IAP / Cloud Run transport auth headers, OAuth refresh, and error detection."""
    return _scicore_module("iap_transport")


def _raise_if_iap_rejection(ans: Any, url: str, method: str) -> None:
    """Fail closed with actionable IAP remediation if ``ans`` came from Google Cloud IAP."""
    iap = _iap_transport()
    rejection = iap.detect_iap_response(
        getattr(ans, "status", None),
        getattr(ans, "headers", None),
        getattr(ans, "body", None),
    )
    if rejection is not None:
        t_mode = str(getattr(ans, "transport_mode", "") or "")
        t_source = str(getattr(ans, "transport_source", "") or "")
        raise RuntimeError(
            iap.format_iap_error(
                url,
                method,
                rejection,
                body=str(getattr(ans, "body", "") or ""),
                transport_sent=bool(t_mode),
                transport_mode=t_mode,
                transport_source=t_source,
            )
        )


def _is_transient_status(status: int | None) -> bool:
    return status in _scicore_module("transient").TRANSIENT_STATUSES


def _direct_https_answer(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: str | bytes | None = None,
    timeout: float | None = SERVICE_CALL_S,
):
    """Execute one direct-HTTPS Hub request with transient retries and bounded reads."""
    ht = _hub_transport()
    try:
        return ht.direct_https(method, url, headers or {}, data, timeout=timeout)
    except ht.ResponseTooLarge as exc:
        raise RuntimeError(f"HTTPS {method} {url}: {exc}") from exc
    except ht.HubNetworkError as exc:
        raise RuntimeError(
            f"HTTPS {method} {url} network error: {exc}. "
            "Remediation: verify network connectivity to SCION_HUB_URL or set `SCION_BEARER_TOKEN`."
        ) from exc


def _direct_https_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: str | bytes | None = None,
    timeout: float | None = SERVICE_CALL_S,
) -> str:
    """Execute a direct HTTPS request and fail closed on HTTP >= 400 or sign-in pages."""
    ans = _direct_https_answer(
        url, method=method, headers=headers, data=data, timeout=timeout
    )
    return _direct_body(ans, url, method)


def _direct_body(ans: Any, url: str, method: str) -> str:
    """Return the body of a direct-HTTPS answer, raising on IAP rejections, HTTP errors, or sign-in pages."""
    _raise_if_iap_rejection(ans, url, method)
    if ans.status >= 400:
        raise RuntimeError(
            f"HTTPS {method} {url} failed with HTTP {ans.status} after {ans.attempts} attempt(s): "
            f"{ans.body[:400] or '(empty body)'}. "
            "Remediation: run `gcloud auth application-default login`, set `SCION_BEARER_TOKEN` "
            "(or `SCION_HUB_TOKEN`), or mount `~/.scion/credentials.json`."
        )
    body = ans.body
    if (
        "401 Unauthorized" in body[:200]
        or "<title>Signin</title>" in body[:500]
        or "<title>Sign in" in body[:500]
    ):
        raise RuntimeError(
            f"Hub authentication rejected request for {url}. "
            "Remediation: run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN`."
        )
    return body


_TOKEN_REFRESH_LOCK = threading.Lock()


def _explicit_app_token() -> str:
    """Return explicit app-layer Hub bearer token (`SCION_BEARER_TOKEN` or `SCION_HUB_TOKEN`)."""
    return (
        os.environ.get("SCION_BEARER_TOKEN", "").strip()
        or os.environ.get("SCION_HUB_TOKEN", "").strip()
    )


def _lookup_hub_cred(hubs: Any, hub_key: str) -> dict[str, Any] | None:
    """Look up a Hub entry in ``credentials.json`` preferring exact key then canonical origin."""
    if not isinstance(hubs, dict):
        return None
    direct = hubs.get(hub_key)
    if isinstance(direct, dict):
        return direct
    iap = _iap_transport()
    target_origin = iap.normalize_origin(hub_key)
    if not target_origin:
        return None
    canonical = hubs.get(target_origin)
    if isinstance(canonical, dict):
        return canonical
    for k, v in hubs.items():
        if isinstance(v, dict) and iap.normalize_origin(str(k)) == target_origin:
            return v
    return None


def _has_app_layer_credentials(hub_url: str | None = None) -> bool:
    """Return True if an explicit Hub token or cached `~/.scion/credentials.json` entry exists."""
    if _explicit_app_token():
        return True
    home = _home_dir()
    cred_path = _credentials_path(home)
    if not os.path.isfile(cred_path):
        return False
    hub_key = (hub_url or _safe_hub_url() or "").rstrip("/")
    if not hub_key:
        return False
    try:
        with open(cred_path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        hub_cred = (
            _lookup_hub_cred(data.get("hubs"), hub_key)
            if isinstance(data, dict)
            else None
        )
        if isinstance(hub_cred, dict) and (
            str(hub_cred.get("accessToken") or "").strip()
            or str(hub_cred.get("refreshToken") or "").strip()
        ):
            return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return False


def _resolve_app_auth_headers(hub_url: str | None = None) -> dict[str, str]:
    """Return app-layer `Authorization` header, bypassing ADC login in proxy/IAP-only mode.

    When IAP or Cloud Run transport auth is configured and no explicit app-layer
    credential (`SCION_BEARER_TOKEN`, `SCION_HUB_TOKEN`, or `~/.scion/credentials.json`)
    is present, omit `Authorization` so Hubs running `auth.mode: proxy` authenticate
    the user directly from the verified IAP assertion.
    """
    hub_key = (hub_url or _safe_hub_url() or "").rstrip("/")
    iap = _iap_transport()
    transport_active = bool(hub_key and iap.is_transport_configured(hub_key))
    if transport_active:
        if not _has_app_layer_credentials(hub_key):
            return {}
        # Validate explicit transport overrides before attempting app-layer token
        # refresh / gcloud ADC login so broken transport config is never masked.
        iap.resolve_transport_for_url(hub_key, mint_from_audience=False)
    token = _ensure_hub_token(hub_url)
    return {"Authorization": f"Bearer {token}"}


def _ensure_hub_token(hub_url: str | None = None) -> str:
    """Return a valid Scion Hub Bearer accessToken, refreshing via ADC over HTTPS if expired."""
    explicit_tok = _explicit_app_token()
    if explicit_tok:
        return explicit_tok
    with _TOKEN_REFRESH_LOCK:
        return _ensure_hub_token_locked(hub_url)


def _ensure_hub_token_locked(hub_url: str | None = None) -> str:
    env = _ensure_host_env()
    home = env["HOME"]
    cred_path = _credentials_path(home)
    hub_key = (hub_url or _hub_url()).rstrip("/")

    refresh_tok = ""
    cached_user: dict[str, Any] = {}
    if os.path.exists(cred_path):
        try:
            with open(cred_path, encoding="utf-8-sig") as f:
                data = json.load(f)
            hub_cred = (
                _lookup_hub_cred(data.get("hubs"), hub_key)
                if isinstance(data, dict)
                else None
            ) or {}
            tok = hub_cred.get("accessToken", "")
            exp_str = hub_cred.get("expiresAt", "")
            refresh_tok = str(hub_cred.get("refreshToken") or "").strip()
            if isinstance(hub_cred.get("user"), dict):
                cached_user = dict(hub_cred["user"])
            if tok and exp_str:
                exp = datetime.fromisoformat(str(exp_str).replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=UTC)
                if exp > datetime.now(UTC) + timedelta(minutes=2):
                    return tok
            elif tok and not exp_str:
                return tok
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    if refresh_tok:
        try:
            oase_mod = _oase_client_module()
            token_helper = oase_mod.HubToken(
                hub_key,
                path=cred_path,
                refresh_http=lambda url, payload: json.loads(
                    _direct_https_request(
                        url,
                        method="POST",
                        headers={"Content-Type": "application/json"},
                        data=payload,
                        timeout=AUTH_TOKEN_S,
                    )
                ),
            )
            rotated = token_helper._try_http_refresh(refresh_tok, cached_user)
            if rotated:
                return rotated
        except Exception as refresh_exc:
            # Do not mask an IAP / transport-auth failure behind an ADC login attempt.
            if _iap_transport().is_transport_error(refresh_exc):
                raise
            print(
                f"[scion_mcp_server] Hub refresh token exchange fell back to ADC login: {refresh_exc}",
                file=sys.stderr,
            )

    gcloud_override = (env.get("GCLOUD_BIN") or "").strip() or os.environ.get(
        "GCLOUD_BIN", ""
    ).strip()
    try:
        try:
            adc_proc = subprocess.run(
                [_gcloud_bin(env), "auth", "application-default", "print-access-token"],
                env=env,
                capture_output=True,
                text=True,
                timeout=AUTH_TOKEN_S,
                check=False,
            )
        except OSError as exc:
            remediation = (
                f"Remediation: check `GCLOUD_BIN` ({gcloud_override!r}) points to a valid "
                "`gcloud` executable (e.g. `gcloud.cmd` on Windows) or unset it."
                if gcloud_override
                else "Remediation: install Google Cloud SDK and run "
                "`gcloud auth application-default login`, or set `SCION_BEARER_TOKEN`."
            )
            raise RuntimeError(
                f"Could not invoke gcloud: {exc}. {remediation}"
            ) from exc
        if adc_proc.returncode != 0 or not adc_proc.stdout.strip():
            raise RuntimeError(
                f"Failed to obtain GCP ADC token (exit {adc_proc.returncode}): "
                f"{adc_proc.stderr.strip()}. "
                "Remediation: run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN`."
            )
        adc_token = adc_proc.stdout.strip()
        if os.environ.get("SCION_USE_ADC_BEARER") == "1":
            return adc_token

        login_payload = json.dumps({"provider": "google", "providerToken": adc_token})
        login_url = f"{hub_key}/api/v1/auth/login"
        raw_login_out = _direct_https_request(
            login_url,
            method="POST",
            headers={"Content-Type": "application/json"},
            data=login_payload,
            timeout=AUTH_TOKEN_S,
        )
        resp = json.loads(raw_login_out)
        access_token = resp.get("accessToken", "")
        if not access_token:
            raise RuntimeError(
                f"Hub /api/v1/auth/login response missing accessToken: {raw_login_out[:300]}"
            )

        cred_parent = os.path.dirname(cred_path)
        if cred_parent:
            existed = os.path.exists(cred_parent)
            os.makedirs(cred_parent, mode=0o700, exist_ok=True)
            if not existed:
                os.chmod(cred_parent, 0o700)
        exp_time = (
            (datetime.now(UTC) + timedelta(seconds=int(resp.get("expiresIn", 900))))
            .isoformat()
            .replace("+00:00", "Z")
        )
        existing = {"version": 1, "hubs": {}}
        if os.path.exists(cred_path):
            try:
                with open(cred_path, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("hubs"), dict):
                    existing = loaded
            except (OSError, ValueError):
                pass
        existing["hubs"][hub_key] = {
            "accessToken": access_token,
            "refreshToken": resp.get("refreshToken", ""),
            "expiresAt": exp_time,
            "user": resp.get("user", {}),
        }
        _scicore_module("figure_waiver").write_private_json(cred_path, existing)
        return access_token
    except Exception as exc:
        if _iap_transport().is_transport_error(exc):
            raise
        raise RuntimeError(f"SCION_HUB_AUTH_ERROR: {exc}") from exc


def _impl_sso_http(
    url: str,
    method: str = "GET",
    headers: list[str] | None = None,
    data: str | None = None,
    timeout: float | None = SERVICE_CALL_S,
) -> str:
    """Execute an authenticated Scion Hub HTTPS request."""
    _ensure_host_env()
    hdr_dict = _resolve_app_auth_headers()
    for h in headers or []:
        if ":" in h:
            k, v = h.split(":", 1)
            hdr_dict[k.strip()] = v.strip()
    ans = _direct_https_answer(
        url, method=method, headers=hdr_dict, data=data, timeout=timeout
    )
    return _direct_body(ans, url, method)


def _sso_http(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_sso_http", _sso_http)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_sso_http(*args, **kwargs)


def _impl_sso_http_status(
    url: str,
    method: str = "GET",
    headers: list[str] | None = None,
    data: str | None = None,
    timeout: float | None = SERVICE_CALL_S,
) -> tuple[int | None, str]:
    """Like `_sso_http` but returns `(http_status, body)` for writes without JSON bodies."""
    _ensure_host_env()
    hdr_dict = _resolve_app_auth_headers()
    for h in headers or []:
        if ":" in h:
            k, v = h.split(":", 1)
            hdr_dict[k.strip()] = v.strip()
    ans = _direct_https_answer(
        url, method=method, headers=hdr_dict, data=data, timeout=timeout
    )
    _raise_if_iap_rejection(ans, url, method)
    return ans.status, ans.body


def _sso_http_status(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_sso_http_status", _sso_http_status)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_sso_http_status(*args, **kwargs)


def _impl_run_scion(argv: list[str], timeout: float | None = SERVICE_CALL_S) -> str:
    """Runs the `scion` CLI binary with a fresh Hub token and isolated per-project `.scion` dir."""
    env = _ensure_host_env()
    hub_key = (env.get("SCION_HUB_ENDPOINT") or _safe_hub_url() or "").rstrip("/")
    iap = _iap_transport()
    transport_active = bool(hub_key and iap.is_transport_configured(hub_key, env))
    tr = None
    if transport_active:
        # Validate the transport config first (before any app-layer token refresh), and
        # apply the same precedence as the REST path, but leave audience-based minting
        # to the `scion` CLI itself.
        tr = iap.resolve_transport_for_url(hub_key, env, mint_from_audience=False)
    if not transport_active or _has_app_layer_credentials(hub_key):
        _ensure_hub_token()
    if tr is not None:
        if tr.active:
            env["SCION_TRANSPORT_MODE"] = tr.mode
            if tr.source.startswith(("iap_oauth:", "env:SCION_IAP_")):
                env.pop("SCION_TRANSPORT_TOKEN_FILE", None)
                env.pop("SCION_TRANSPORT_TOKEN", None)
            token_file = os.path.expanduser(tr.token_file) if tr.token_file else ""
            if (
                token_file
                and os.path.isfile(token_file)
                and not os.path.islink(token_file)
            ):
                if not (env.get("SCION_TRANSPORT_TOKEN_FILE") or "").strip():
                    env["SCION_TRANSPORT_TOKEN_FILE"] = token_file
            elif tr.token and not (env.get("SCION_TRANSPORT_TOKEN_FILE") or "").strip():
                if not (env.get("SCION_TRANSPORT_TOKEN") or "").strip():
                    env["SCION_TRANSPORT_TOKEN"] = tr.token
    bin_path = _scion_bin(env["HOME"])
    effective_argv = list(argv)
    cwd = _scion_cwd(env["HOME"])
    if "-g" in effective_argv:
        g_idx = effective_argv.index("-g")
        if g_idx + 1 < len(effective_argv):
            target_proj = str(effective_argv[g_idx + 1]).strip()
            if target_proj and not os.path.isdir(target_proj):
                proj_dir = _ensure_project_scion_dir(env["HOME"], target_proj)
                effective_argv[g_idx + 1] = proj_dir
                cwd = proj_dir
    elif "--project" in effective_argv:
        p_idx = effective_argv.index("--project")
        if p_idx + 1 < len(effective_argv):
            target_proj = str(effective_argv[p_idx + 1]).strip()
            if target_proj:
                cwd = _ensure_project_scion_dir(env["HOME"], target_proj)
    cmd = [bin_path, *effective_argv]
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"scion {' '.join(argv)} failed (exit {proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def _run_scion(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_run_scion", _run_scion)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_run_scion(*args, **kwargs)


_DEFAULT_RUN_SCION = _run_scion


def _use_scion_cli() -> bool:
    """Defaults to direct Hub REST over HTTPS (~77 ms warm vs ~5-14 s Go CLI).

    Uses `_run_scion` only when monkeypatched in unit tests or when `SCION_PREFER_CLI=1` is set
    and an executable `scion` binary is available.
    """
    if facade_override("_run_scion", _run_scion) is not None:
        return True
    if os.environ.get("SCION_FORCE_HUB_REST", "").strip() == "1":
        return False
    if os.environ.get("SCION_PREFER_CLI", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return _has_scion_cli(_home_dir())
    return False


def _hub_rest_status_payload() -> str:
    """Authenticated Hub status over REST (`/api/v1/auth/me` + `/api/v1/projects`) executed concurrently."""
    hub_url = _hub_url()
    with ThreadPoolExecutor(max_workers=2) as pool:
        proj_fut = pool.submit(_sso_http, f"{hub_url}/api/v1/projects", "GET")
        me_fut = pool.submit(_sso_http, f"{hub_url}/api/v1/auth/me", "GET")
        projects_raw = proj_fut.result()
        projects_parsed = json.loads(projects_raw)
        _populate_projects_cache(hub_url, projects_parsed)
        projects_list = (
            projects_parsed.get("projects", [])
            if isinstance(projects_parsed, dict)
            else (projects_parsed if isinstance(projects_parsed, list) else [])
        )
        user_info: dict[str, Any] = {}
        me_ok = False
        me_error: str | None = None
        try:
            me_raw = me_fut.result()
            me_parsed = json.loads(me_raw)
            if isinstance(me_parsed, dict) and not me_parsed.get("error"):
                cand_user = (
                    me_parsed.get("user", me_parsed)
                    if isinstance(me_parsed.get("user"), dict)
                    else me_parsed
                )
                if isinstance(cand_user, dict) and bool(cand_user):
                    user_info = cand_user
                    me_ok = True
        except Exception as exc:
            user_info = {}
            me_error = f"{type(exc).__name__}: {exc}"
    projects_ok = isinstance(projects_parsed, (dict, list)) and bool(
        projects_raw.strip()
    )
    auth_ok = bool(projects_ok and me_ok)
    payload: dict[str, Any] = {
        "endpoint": hub_url,
        "status": "ok" if auth_ok else "degraded",
        "authenticated": auth_ok,
        "authentication_basis": (
            "GET /api/v1/auth/me + GET /api/v1/projects HTTP 200 JSON"
            if auth_ok
            else "GET /api/v1/auth/me failed or unverified"
        ),
        "transport": "hub_rest",
        "projectCount": len(projects_list),
        "user": user_info,
    }
    if me_error:
        payload["auth_error"] = me_error
    return json.dumps(payload, indent=2)


def _hub_rest_create_agent(
    project_id: str,
    agent_name: str,
    *,
    template: str = "",
    role: str = "",
    prompt: str = "",
) -> dict[str, Any]:
    """Creates/starts a Scion agent directly over Hub REST `POST /api/v1/projects/{id}/agents`."""
    hub_url = _hub_url()
    payload: dict[str, Any] = {
        "name": agent_name,
        "projectId": project_id,
        "notify": True,
    }
    if template:
        payload["template"] = template
    if role:
        payload["agentRole"] = role
    if prompt:
        payload["task"] = prompt
    status, raw = _sso_http_status(
        f"{hub_url}/api/v1/projects/{project_id}/agents",
        method="POST",
        headers=["Content-Type: application/json"],
        data=json.dumps(payload),
    )
    if status == 409 or "already exists" in (raw or "").lower():
        raise RuntimeError(
            f"Hub POST /api/v1/projects/{project_id}/agents ({agent_name!r}) conflict (HTTP {status}): "
            f"agent already exists ({(raw or '')[:240]})"
        )
    if status is None or status < 200 or status >= 300:
        raise RuntimeError(
            f"Hub POST /api/v1/projects/{project_id}/agents ({agent_name!r}) failed (HTTP {status}): "
            f"{(raw or '')[:300]}"
        )
    parsed = json.loads(raw) if (raw or "").strip() else {}
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        err = parsed["error"]
        raise RuntimeError(
            f"Hub refused agent start for {agent_name!r} in project {project_id}: "
            f"{err.get('code')}: {err.get('message')}"
        )
    return parsed if isinstance(parsed, dict) else {"raw": parsed}


def _tool_hub_status(_: dict[str, Any]) -> str:
    if not _use_scion_cli():
        return _hub_rest_status_payload()
    try:
        return _run_scion(["hub", "status", "--format", "json"])
    except RuntimeError as exc:
        if (
            _run_scion is _DEFAULT_RUN_SCION
            and facade_override("_run_scion", _run_scion) is None
            and (
                "/healthz" in str(exc)
                or "context deadline exceeded" in str(exc).lower()
            )
        ):
            return _hub_rest_status_payload()
        raise


def _tool_list_projects(_: dict[str, Any]) -> str:
    hub_url = _hub_url()
    raw = _sso_http(f"{hub_url}/api/v1/projects")
    parsed = json.loads(raw)
    _populate_projects_cache(hub_url, parsed)
    return json.dumps(parsed, indent=2)


def _tool_list_agents(args: dict[str, Any]) -> str:
    project_id = _resolve_session_project_id(args)
    if not _use_scion_cli():
        raw = _sso_http(
            f"{_hub_url()}/api/v1/projects/{project_id}/agents", method="GET"
        )
        return json.dumps(json.loads(raw), indent=2)
    return _run_scion(["list", "-g", project_id, "--format", "json"])


def _tool_agent_logs(args: dict[str, Any]) -> str:
    agent_name = str(args.get("agent_name", "")).strip()
    if not agent_name:
        raise ValueError(
            "`agent_name` is required (e.g. 'science-program-lead', 'controller', 'computational-biologist')."
        )
    safe_agent = _validate_cli_identifier(agent_name, what="agent_name")
    project_id = _resolve_session_project_id(args)
    tail = int(args.get("tail", 80))
    if not _use_scion_cli():
        enc_agent = urllib.parse.quote(safe_agent, safe="")
        raw = _sso_http(
            f"{_hub_url()}/api/v1/projects/{project_id}/agents/{enc_agent}/logs?tail={tail}",
            method="GET",
        )
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("logs"), str):
                return parsed["logs"]
        except ValueError:
            pass
        return raw
    return _run_scion(["logs", "--tail", str(tail), "-g", project_id, "--", safe_agent])


def _tool_list_conversations(args: dict[str, Any]) -> str:
    argv = ["conversation", "list", "--json"]
    project_id: str | None = None
    if args.get("project_id") or args.get("project_name") or args.get("project"):
        project_id = _resolve_session_project_id(args)
        argv.extend(["--project", project_id])
    else:
        existing = get_session_binding(args=args)
        if existing and existing.get("project_id"):
            project_id = existing["project_id"]
            argv.extend(["--project", project_id])
    if not _use_scion_cli():
        q = (
            f"?projectId={urllib.parse.quote(project_id, safe='')}"
            if project_id
            else ""
        )
        hub_raw = _sso_http(f"{_hub_url()}/api/v1/conversations{q}", method="GET")
        return json.dumps(json.loads(hub_raw), indent=2)
    out = _run_scion(argv)
    if project_id:
        try:
            parsed = json.loads(out)
            if isinstance(parsed, dict) and parsed.get("conversations") == []:
                hub_raw = _sso_http(
                    f"{_hub_url()}/api/v1/conversations?projectId={urllib.parse.quote(project_id, safe='')}"
                )
                hub_parsed = json.loads(hub_raw)
                if isinstance(hub_parsed, dict) and isinstance(
                    hub_parsed.get("conversations"), list
                ):
                    return json.dumps(hub_parsed, indent=2)
        except Exception:
            pass
    return out


def _tool_get_messages(args: dict[str, Any]) -> str:
    conv_id = str(args.get("conversation_id", "")).strip()
    if conv_id:
        safe_cid = _validate_cli_identifier(conv_id, what="conversation_id")
        if not _use_scion_cli():
            enc_cid = urllib.parse.quote(safe_cid, safe="")
            raw = _sso_http(
                f"{_hub_url()}/api/v1/conversations/{enc_cid}/messages", method="GET"
            )
            return json.dumps(json.loads(raw), indent=2)
        return _run_scion(["conversation", "messages", "--json", "--", safe_cid])

    filter_pid: str | None = None
    if args.get("project_id") or args.get("project_name") or args.get("project"):
        filter_pid = _resolve_session_project_id(args)
    else:
        existing = get_session_binding(args=args)
        if existing and existing.get("project_id"):
            filter_pid = existing["project_id"]

    agent = str(args.get("agent_name", "")).strip()
    limit = int(args.get("limit", 25))
    if not _use_scion_cli():
        params: dict[str, str] = {"all": "true", "limit": str(max(limit, 50))}
        if agent:
            params["agent"] = agent
        if filter_pid:
            params["project"] = filter_pid
        raw = _sso_http(
            f"{_hub_url()}/api/v1/messages?{urllib.parse.urlencode(params)}",
            method="GET",
        )
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            if filter_pid:
                data["items"] = [
                    m for m in data["items"] if m.get("projectId") == filter_pid
                ]
            data["items"] = data["items"][:limit]
        return json.dumps(data, indent=2)

    argv = ["messages", "--all", "--json"]
    if agent:
        argv.extend(["--agent", _validate_cli_identifier(agent, what="agent_name")])
    out = _run_scion(argv)
    try:
        data = json.loads(out)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            if filter_pid:
                data["items"] = [
                    m for m in data["items"] if m.get("projectId") == filter_pid
                ]
            data["items"] = data["items"][:limit]
            return json.dumps(data, indent=2)
    except (ValueError, TypeError):
        pass
    return out


def _dav_url(project_id: str, rel_path: str) -> str:
    clean_pid = (project_id or "").strip()
    if not _is_safe_project_id(clean_pid):
        raise ValueError(f"Invalid project_id for WebDAV request: {project_id!r}")
    if "\\" in rel_path or "\x00" in rel_path:
        raise ValueError(
            f"Unsafe WebDAV path {rel_path!r}: backslashes and NUL bytes are forbidden"
        )
    clean = rel_path.lstrip("/")
    segs: list[str] = []
    for seg in clean.split("/"):
        if not seg:
            continue
        unq = urllib.parse.unquote(seg)
        if (
            seg in (".", "..")
            or unq in (".", "..")
            or "/" in unq
            or "\\" in unq
            or "\x00" in unq
        ):
            raise ValueError(
                f"Unsafe WebDAV path traversal segment {seg!r} in {rel_path!r}"
            )
        segs.append(urllib.parse.quote(unq, safe=""))
    quoted = "/".join(segs)
    base = f"{_hub_url()}/api/v1/projects/{urllib.parse.quote(clean_pid, safe='')}/dav"
    return f"{base}/{quoted}" if quoted else f"{base}/"


def _tool_dav_list(args: dict[str, Any]) -> str:
    project_id = _resolve_session_project_id(args)
    rel_path = str(args.get("path", "")).strip()
    url = _dav_url(project_id, rel_path)
    if not url.endswith("/"):
        url += "/"
    status, xml_text = _sso_http_status(url, method="PROPFIND", headers=["Depth: 1"])
    if (
        status == 404
        or "<title>404 Not Found</title>" in xml_text
        or "404 page not found" in xml_text.lower()
    ):
        raise FileNotFoundError(f"WebDAV path not found ({status}): {rel_path!r}")
    if status is None or status >= 400:
        raise RuntimeError(
            f"WebDAV PROPFIND failed (HTTP {status}) for {rel_path!r}: {xml_text[:240]}"
        )
    root = _safe_parse_xml(xml_text)
    ns = {"D": "DAV:"}
    entries = []
    for resp in root.findall("D:response", ns):
        href_el = resp.find("D:href", ns)
        prop = resp.find("D:propstat/D:prop", ns)
        if href_el is None or prop is None:
            continue
        href = urllib.parse.unquote(href_el.text or "")
        is_dir = prop.find("D:resourcetype/D:collection", ns) is not None
        size_el = prop.find("D:getcontentlength", ns)
        mtime_el = prop.find("D:getlastmodified", ns)
        size_txt = (size_el.text or "").strip() if size_el is not None else ""
        entries.append(
            {
                "href": href,
                "type": "directory" if is_dir else "file",
                "size": int(size_txt) if size_txt.isdigit() else 0,
                "lastModified": mtime_el.text if mtime_el is not None else "",
            }
        )
    return json.dumps(
        {"project_id": project_id, "path": rel_path or "/", "entries": entries},
        indent=2,
    )


_DAV_READ_CACHE_LOCK = threading.Lock()
_DAV_READ_CACHE: OrderedDict[tuple[str, str, int], tuple[float, str]] = OrderedDict()
_DAV_READ_CACHE_MAXSIZE = 64
_DAV_READ_CACHE_TTL_S = 15.0
_DAV_META_CACHE: dict[tuple[str, str, int], dict[str, Any]] = {}
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)", flags=re.IGNORECASE)


def _dav_cache_lru_get(
    cache_key: tuple[str, str, int], now: float
) -> tuple[str, dict[str, Any]] | None:
    with _DAV_READ_CACHE_LOCK:
        entry = _DAV_READ_CACHE.get(cache_key)
        if entry is None:
            return None
        ts, cached_body = entry
        if now - ts > _DAV_READ_CACHE_TTL_S:
            _DAV_READ_CACHE.pop(cache_key, None)
            _DAV_META_CACHE.pop(cache_key, None)
            return None
        _DAV_READ_CACHE.move_to_end(cache_key)
        hit_meta = dict(
            _DAV_META_CACHE.get(cache_key) or {}, fetched="memory (<= 15 s old)"
        )
    _economics_ledger().record_http_call(
        _safe_hub_url() or "oase-dav-local-cache",
        method="GET",
        status_code=200,
        bytes_received=0,
        bytes_avoided=len(cached_body.encode("utf-8")),
        cache_hit=True,
        cache_mode="local_cache",
        latency_ms=0.0,
    )
    return cached_body, hit_meta


def _dav_cache_lru_put(
    cache_key: tuple[str, str, int],
    now: float,
    body: str,
    meta: dict[str, Any] | None = None,
) -> None:
    with _DAV_READ_CACHE_LOCK:
        _DAV_READ_CACHE[cache_key] = (now, body)
        _DAV_READ_CACHE.move_to_end(cache_key)
        if meta is not None:
            _DAV_META_CACHE[cache_key] = {
                k: v for k, v in meta.items() if k != "fetched"
            }
        while len(_DAV_READ_CACHE) > _DAV_READ_CACHE_MAXSIZE:
            evicted_key, _ = _DAV_READ_CACHE.popitem(last=False)
            _DAV_META_CACHE.pop(evicted_key, None)


def _extract_markdown_toc(lines: list[str]) -> list[dict[str, Any]]:
    """Extracts Markdown headings with 1-based `[line..end_line]` section bounds."""
    headings: list[dict[str, Any]] = []
    in_fence = False
    total = len(lines)
    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _MD_HEADING_RE.match(raw_line)
        if m:
            headings.append(
                {
                    "level": len(m.group(1)),
                    "title": m.group(2).strip(),
                    "line": idx,
                    "end_line": total,
                }
            )
    for i, h in enumerate(headings):
        for j in range(i + 1, len(headings)):
            if headings[j]["level"] <= h["level"]:
                h["end_line"] = headings[j]["line"] - 1
                break
    return headings


def _impl_dav_put(
    url: str,
    content_bytes: bytes,
    content_type: str = "application/octet-stream",
    timeout: float | None = SERVICE_CALL_S,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Authenticated WebDAV PUT returning `(status_code, response_body)`. Fails closed on error."""
    _ensure_host_env()
    hdr_dict = _resolve_app_auth_headers()
    hdr_dict["Content-Type"] = content_type
    if extra_headers:
        hdr_dict.update(extra_headers)
    ans = _direct_https_answer(
        url,
        method="PUT",
        headers=hdr_dict,
        data=content_bytes,
        timeout=timeout or SERVICE_CALL_S,
    )
    _raise_if_iap_rejection(ans, url, "PUT")
    return int(ans.status or 0), str(ans.body or "")


def _dav_put(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_dav_put", _dav_put)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_dav_put(*args, **kwargs)


def _impl_dav_mkcol(url: str, timeout: float | None = SERVICE_CALL_S) -> int:
    """Issue a WebDAV MKCOL and fail closed on unexpected HTTP/network errors."""
    _ensure_host_env()
    hdr_dict = _resolve_app_auth_headers()
    ans = _direct_https_answer(
        url,
        method="MKCOL",
        headers=hdr_dict,
        timeout=timeout or SERVICE_CALL_S,
    )
    _raise_if_iap_rejection(ans, url, "MKCOL")
    status = int(ans.status or 0)
    if status not in (200, 201, 204, 405):
        raise RuntimeError(
            f"WebDAV MKCOL failed for {url!r} (HTTP {status}): {str(ans.body or '')[:240]}"
        )
    return status


def _dav_mkcol(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_dav_mkcol", _dav_mkcol)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_dav_mkcol(*args, **kwargs)


def _dav_mkcol_recursive(
    project_id: str,
    parent_rel: str,
    timeout: float | None = SERVICE_CALL_S,
) -> None:
    """Create every intermediate WebDAV collection segment from root to `parent_rel`."""
    parts = [seg for seg in str(parent_rel or "").strip("/").split("/") if seg]
    accum = ""
    for seg in parts:
        accum = f"{accum}/{seg}" if accum else seg
        _dav_mkcol(_dav_url(project_id, accum), timeout=timeout)


def _resolve_campaign_dav_rel(program_slug: str, rel_path: str) -> str:
    dde_mod = _dde_client_module()
    clean_slug = (
        dde_mod._validate_safe_slug(program_slug, what="program_slug")
        if str(program_slug or "").strip()
        else ""
    )
    clean_rel, _ = dde_mod._validate_safe_rel_path(str(rel_path or "").strip())
    return f"{clean_slug}/{clean_rel}" if clean_slug else clean_rel


def _dav_concurrency_headers(
    hdrs: Mapping[str, str] | None,
    *,
    full_rel: str,
    require_validator: bool,
) -> dict[str, str]:
    norm_hdrs = {
        str(k).strip().lower(): str(v).strip() for k, v in (hdrs or {}).items()
    }
    etag = norm_hdrs.get("etag", "")
    # RFC 9110 §13.1.1: If-Match requires strong comparison, so weak ETags
    # (W/"...") cannot be used and must fall back to Last-Modified.
    if etag and not etag.lower().startswith("w/"):
        return {"If-Match": etag}
    last_modified = norm_hdrs.get("last-modified", "")
    if last_modified:
        return {"If-Unmodified-Since": last_modified}
    if require_validator:
        raise RuntimeError(
            f"WebDAV GET for {full_rel!r} returned neither a strong ETag nor "
            "Last-Modified concurrency validator; refusing unguarded append."
        )
    return {}


def _dav_append_ndjson_impl(
    project_id: str,
    program_slug: str,
    rel_path: str,
    *,
    record: dict[str, Any] | None = None,
    record_builder: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
    max_attempts: int = 5,
    require_validator: bool = False,
    mkcol_before_get: bool = False,
) -> tuple[str, dict[str, Any]]:
    full_rel = _resolve_campaign_dav_rel(program_slug, rel_path)
    parent_rel = full_rel.rsplit("/", 1)[0] if "/" in full_rel else ""
    mkcol_done = False
    if mkcol_before_get and parent_rel:
        _dav_mkcol_recursive(project_id, parent_rel)
        mkcol_done = True
    target_url = _dav_url(project_id, full_rel)
    attempts = max(1, int(max_attempts))
    last_status = 0
    last_out = ""
    collab_mod = _scicore_module("oase_collab")
    stream_schema = _expected_collab_schema_for_path(collab_mod, full_rel)
    norm_program_slug = str(program_slug or "").strip()
    effective_require_validator = bool(require_validator or stream_schema is not None)
    resolved_hmac_key: Any = collab_mod._KEY_UNSET
    if stream_schema is not None:
        try:
            resolved_hmac_key = collab_mod._resolve_collab_hmac_key()
        except ValueError as exc:
            raise NdjsonIntegrityError(
                f"NDJSON integrity/parse failure in {full_rel!r}: {exc}"
            ) from exc
    for _ in range(attempts):
        st_get, hdrs, body = _dav_get(target_url)
        if st_get == 200:
            existing_records = (
                _parse_dav_ndjson_strict(
                    body,
                    full_rel=full_rel,
                    expected_project_id=project_id,
                    expected_program_slug=norm_program_slug,
                    hmac_key=resolved_hmac_key,
                )
                if body
                else []
            )
            if stream_schema is not None:
                _check_and_advance_collab_watermark(
                    project_id,
                    full_rel,
                    existing_records,
                )
            existing = (body.rstrip("\n") + "\n") if body else ""
            extra_headers = _dav_concurrency_headers(
                hdrs, full_rel=full_rel, require_validator=effective_require_validator
            )
        elif st_get == 404:
            existing_records = []
            if stream_schema is not None:
                _check_and_advance_collab_watermark(project_id, full_rel, None)
            existing = ""
            extra_headers = {"If-None-Match": "*"}
        else:
            raise RuntimeError(
                f"WebDAV GET before append failed for {full_rel!r} (HTTP {st_get}): {(body or '')[:240]}"
            )
        rec = record_builder(existing_records) if record_builder is not None else record
        assert rec is not None
        if stream_schema is not None:
            prev_sha = (
                str(existing_records[-1].get("sha256") or "").strip().lower() or None
                if existing_records
                else None
            )
            rec = dict(rec)
            collab_mod.sign_collab_record(
                rec,
                hmac_key=resolved_hmac_key,
                stream_seq=len(existing_records) + 1,
                prev_record_sha256=prev_sha,
            )
        if st_get == 404 and not mkcol_done and parent_rel:
            _dav_mkcol_recursive(project_id, parent_rel)
            mkcol_done = True
        new_line = json.dumps(rec, sort_keys=True, ensure_ascii=True) + "\n"
        payload = (existing + new_line).encode("utf-8")
        st_put, put_out = _dav_put(
            target_url,
            payload,
            content_type="application/x-ndjson; charset=utf-8",
            extra_headers=extra_headers,
        )
        if st_put in (200, 201, 204):
            if stream_schema is not None:
                _check_and_advance_collab_watermark(
                    project_id, full_rel, rec, post_commit=True
                )
            return full_rel, rec
        last_status, last_out = st_put, put_out
        if st_put == 412:
            continue
        raise RuntimeError(
            f"WebDAV PUT failed for {full_rel!r} (HTTP {st_put}): {put_out[:300]}"
        )
    raise RuntimeError(
        f"WebDAV PUT optimistic concurrency conflict for {full_rel!r} after {attempts} attempts "
        f"(HTTP {last_status}): {last_out[:300]}"
    )


def _dav_append_ndjson(
    project_id: str,
    program_slug: str,
    rel_path: str,
    record: dict[str, Any],
    *,
    max_attempts: int = 5,
) -> str:
    """Appends one canonical JSON line to a campaign WebDAV NDJSON file with optimistic concurrency.

    For collaboration streams, updates *record* in place with the committed chain
    and signature fields (``stream_seq``, ``prev_record_sha256``, ``sha256``,
    and optional ``hmac_sha256``).
    """
    full_rel, committed = _dav_append_ndjson_impl(
        project_id,
        program_slug,
        rel_path,
        record=record,
        max_attempts=max_attempts,
        require_validator=False,
        mkcol_before_get=True,
    )
    if committed is not record:
        record.clear()
        record.update(committed)
    return full_rel


_COLLAB_WATERMARK_LOCK = threading.Lock()
_HMAC_KEY_UNSET = object()


def _collab_watermark_dir() -> str | None:
    """Dedicated private `0700` directory for host-local collaboration stream watermarks."""
    return _oase_config_subdir("OASE_COLLAB_WATERMARK_DIR", "collab_watermarks")


def _collab_watermark_file(project_id: str | None = None) -> str | None:
    wm_dir = _collab_watermark_dir()
    if not wm_dir:
        return None
    if project_id:
        shard = hashlib.sha256(str(project_id).encode("utf-8")).hexdigest()[:16]
        return os.path.join(wm_dir, f".collab-wm--{shard}.json")
    return os.path.join(wm_dir, ".collab-watermarks.json")


def _extract_stream_tip(
    tip_or_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[int, str]:
    if not tip_or_records:
        return 0, ""
    last = tip_or_records if isinstance(tip_or_records, Mapping) else tip_or_records[-1]
    raw_seq = last.get("stream_seq")
    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
        return raw_seq, str(last.get("sha256") or "").strip().lower()
    return 0, ""


def _parse_watermark_entry(entry: Any, *, full_rel: str) -> tuple[int, str]:
    if not isinstance(entry, dict):
        raise NdjsonIntegrityError(
            f"NDJSON integrity/parse failure: malformed watermark entry for {full_rel!r}."
        )
    raw_seq = entry.get("stream_seq")
    raw_tip = entry.get("tip_sha256")
    if (
        isinstance(raw_seq, bool)
        or not isinstance(raw_seq, int)
        or raw_seq <= 0
        or not isinstance(raw_tip, str)
        or not _SHA256_HEX_RE.match(raw_tip)
    ):
        raise NdjsonIntegrityError(
            f"NDJSON integrity/parse failure: malformed watermark entry for {full_rel!r}."
        )
    return raw_seq, raw_tip


def _watermark_ancestry_matches(
    tip_or_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    prev_seq: int,
    prev_tip: str,
    obs_seq: int,
) -> bool:
    """Verify that an advancing stream still includes ``(prev_seq, prev_tip)`` in its history."""
    if not tip_or_records:
        return False
    if isinstance(tip_or_records, Mapping):
        if obs_seq != prev_seq + 1:
            return False
        rec_prev = str(tip_or_records.get("prev_record_sha256") or "").strip().lower()
        return rec_prev == prev_tip
    if len(tip_or_records) < prev_seq:
        return False
    anc = tip_or_records[prev_seq - 1]
    anc_seq = anc.get("stream_seq")
    anc_sha = str(anc.get("sha256") or "").strip().lower()
    return (
        not isinstance(anc_seq, bool)
        and isinstance(anc_seq, int)
        and anc_seq == prev_seq
        and anc_sha == prev_tip
    )


def _check_and_advance_collab_watermarks(
    project_id: str,
    observations: Sequence[
        tuple[str, Mapping[str, Any] | Sequence[Mapping[str, Any]] | None]
    ],
    *,
    post_commit: bool = False,
) -> dict[str, str]:
    """Verify and advance host-local monotonic stream-tip watermarks in one cross-process locked batch.

    Returns a mapping ``{full_rel: error_message}`` for any stream whose tip regressed
    or diverged. Raises :class:`NdjsonIntegrityError` if the host watermark file or its
    storage directory is corrupt, oversized, symlinked, untrusted, or cannot be persisted.
    """
    if not observations:
        return {}
    wfile = _collab_watermark_file(project_id)
    if not wfile:
        collab_mod = _scicore_module("oase_collab")
        if collab_mod._env_require_chain() or collab_mod._env_require_hmac():
            raise NdjsonIntegrityError(
                "NDJSON integrity/parse failure: host collaboration watermarks cannot be "
                "disabled while OASE_COLLAB_REQUIRE_CHAIN or OASE_COLLAB_REQUIRE_HMAC is active."
            )
        return {}
    try:
        hub_base = _hub_url()
    except Exception:
        hub_base = ""
    fw = _scicore_module("figure_waiver")
    wpath = fw._abs_no_resolve(wfile)
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    violations: dict[str, str] = {}

    with _COLLAB_WATERMARK_LOCK:
        dir_fd: int | None = None
        lock_fd = -1
        try:
            try:
                dir_fd, pinned_parent = fw.open_pinned_dir(
                    wpath.parent,
                    create=True,
                    mode=0o700,
                    require_private_leaf=True,
                    migrate_legacy_oase_parent=True,
                )
            except OSError as exc:
                raise NdjsonIntegrityError(
                    f"NDJSON integrity/parse failure: host collaboration watermark directory "
                    f"untrusted or unwritable ({exc})."
                ) from exc

            if fcntl is not None:
                lock_name = f"{wpath.name}.lock"
                lock_flags = (
                    os.O_CREAT
                    | os.O_RDWR
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0)
                )
                try:
                    if dir_fd is not None:
                        lock_fd = os.open(lock_name, lock_flags, 0o600, dir_fd=dir_fd)
                    else:
                        lock_fd = os.open(
                            str(pinned_parent / lock_name), lock_flags, 0o600
                        )
                    lst = os.fstat(lock_fd)
                    if not stat.S_ISREG(lst.st_mode):
                        raise OSError(
                            f"Watermark lockfile is not a regular file: {lock_name}"
                        )
                    if euid is not None and lst.st_uid not in (0, euid):
                        raise OSError(
                            f"Watermark lockfile has untrusted owner: {lock_name}"
                        )
                    if os.name == "posix" and (lst.st_mode & 0o022):
                        raise OSError(
                            f"Watermark lockfile has overly permissive mode: {lock_name}"
                        )
                    if (
                        os.name == "posix"
                        and euid is not None
                        and lst.st_uid == euid
                        and (lst.st_mode & 0o077)
                        and hasattr(os, "fchmod")
                    ):
                        os.fchmod(lock_fd, 0o600)
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise NdjsonIntegrityError(
                        f"NDJSON integrity/parse failure: cannot lock host collaboration "
                        f"watermark file ({exc})."
                    ) from exc

            try:
                loaded, _st = fw.read_json_from_pinned_dir(
                    dir_fd, wpath.name, dir_path=pinned_parent, strict=True
                )
            except (OSError, ValueError) as exc:
                raise NdjsonIntegrityError(
                    f"NDJSON integrity/parse failure: host collaboration watermark file "
                    f"unreadable or tampered ({exc})."
                ) from exc
            marks = dict(loaded) if isinstance(loaded, dict) else {}
            dirty = False
            for full_rel, tip_or_records in observations:
                obs_seq, obs_tip = _extract_stream_tip(tip_or_records)
                stream_key = f"{hub_base}|{project_id}|{full_rel}"
                prev_seq = 0
                if stream_key in marks:
                    prev_seq, prev_tip = _parse_watermark_entry(
                        marks[stream_key], full_rel=full_rel
                    )
                    if obs_seq < prev_seq:
                        if post_commit:
                            # Conditional PUT already committed; a concurrent writer advanced past us.
                            continue
                        violations[full_rel] = (
                            f"NDJSON integrity/parse failure in {full_rel!r}: collaboration stream "
                            f"truncated or deleted (observed stream_seq={obs_seq} < watermark={prev_seq})."
                        )
                        continue
                    if obs_seq == prev_seq:
                        if obs_tip != prev_tip:
                            violations[full_rel] = (
                                f"NDJSON integrity/parse failure in {full_rel!r}: collaboration stream "
                                f"tip digest diverged at stream_seq={obs_seq}."
                            )
                        continue
                    if not _watermark_ancestry_matches(
                        tip_or_records,
                        prev_seq=prev_seq,
                        prev_tip=prev_tip,
                        obs_seq=obs_seq,
                    ):
                        violations[full_rel] = (
                            f"NDJSON integrity/parse failure in {full_rel!r}: collaboration stream "
                            f"history diverged from watermark at stream_seq={prev_seq}."
                        )
                        continue
                if obs_seq > prev_seq and _SHA256_HEX_RE.match(obs_tip):
                    marks[stream_key] = {"stream_seq": obs_seq, "tip_sha256": obs_tip}
                    dirty = True
            if dirty:
                try:
                    fw.write_private_json(wpath, marks)
                except OSError as exc:
                    raise NdjsonIntegrityError(
                        f"NDJSON integrity/parse failure: failed to persist host collaboration "
                        f"watermark ({exc})."
                    ) from exc
        finally:
            if lock_fd >= 0:
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                os.close(lock_fd)
            if dir_fd is not None:
                os.close(dir_fd)
    return violations


def _check_and_advance_collab_watermark(
    project_id: str,
    full_rel: str,
    tip_or_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    post_commit: bool = False,
) -> None:
    """Detect tail truncation or full deletion of a chained collaboration stream via host-local monotonic tip watermarks."""
    violations = _check_and_advance_collab_watermarks(
        project_id, [(full_rel, tip_or_records)], post_commit=post_commit
    )
    err = violations.get(full_rel)
    if err:
        raise NdjsonIntegrityError(err)


def _expected_collab_schema_for_path(collab_mod: Any, rel_path: str) -> str | None:
    norm = "/".join(seg for seg in str(rel_path or "").strip().split("/") if seg)
    path_schemas = getattr(collab_mod, "COLLAB_DAV_PATH_SCHEMAS", {})
    if norm in path_schemas:
        return path_schemas[norm]
    for suffix, schema in path_schemas.items():
        if norm.endswith("/" + suffix):
            return schema
    return None


def _parse_dav_ndjson_strict(
    body: str,
    *,
    full_rel: str,
    expected_schema: str | None = None,
    expected_project_id: str | None = None,
    expected_program_slug: str | None = None,
    hmac_key: Any = _HMAC_KEY_UNSET,
) -> list[dict[str, Any]]:
    """Strictly parses and verifies a WebDAV NDJSON body, rejecting HTML pages, malformed lines, and stream/digest tampering."""
    head = (body or "")[:500]
    if (
        "<title>Sign in" in head
        or "<title>Signin" in head
        or "<title>404 Not Found</title>" in head
    ):
        raise NdjsonIntegrityError(
            f"WebDAV GET for {full_rel!r} returned an unexpected HTML response."
        )
    collab_mod = _scicore_module("oase_collab")
    resolved_schema = expected_schema or _expected_collab_schema_for_path(
        collab_mod, full_rel
    )
    is_collab_stream = resolved_schema is not None
    key_arg = collab_mod._KEY_UNSET if hmac_key is _HMAC_KEY_UNSET else hmac_key
    try:
        return collab_mod.parse_ndjson_records(
            body,
            strict=True,
            verify_integrity=is_collab_stream,
            hmac_key=key_arg,
            expected_schema=resolved_schema,
            expected_project_id=expected_project_id if is_collab_stream else None,
            expected_program_slug=expected_program_slug if is_collab_stream else None,
        )
    except ValueError as exc:
        raise NdjsonIntegrityError(
            f"NDJSON integrity/parse failure in {full_rel!r}: {exc}"
        ) from exc


def _dav_read_ndjson(
    project_id: str,
    program_slug: str,
    rel_path: str,
) -> list[dict[str, Any]]:
    """Reads and strictly parses a campaign WebDAV NDJSON file fail-closed (404 -> [])."""
    collab_mod = _scicore_module("oase_collab")
    full_rel = _resolve_campaign_dav_rel(program_slug, rel_path)
    is_collab = _expected_collab_schema_for_path(collab_mod, full_rel) is not None
    st_get, _hdrs, body = _dav_get(_dav_url(project_id, full_rel))
    if st_get == 404:
        if is_collab:
            _check_and_advance_collab_watermark(project_id, full_rel, None)
        return []
    if st_get != 200:
        raise RuntimeError(
            f"WebDAV GET failed for {full_rel!r} (HTTP {st_get}): {(body or '')[:240]}"
        )
    recs = _parse_dav_ndjson_strict(
        body,
        full_rel=full_rel,
        expected_project_id=project_id,
        expected_program_slug=str(program_slug or "").strip(),
    )
    if is_collab:
        _check_and_advance_collab_watermark(project_id, full_rel, recs)
    return recs


def _dav_compare_and_append_ndjson(
    project_id: str,
    program_slug: str,
    rel_path: str,
    record_builder: Callable[[list[dict[str, Any]]], dict[str, Any]],
    *,
    max_attempts: int = 5,
) -> tuple[str, dict[str, Any]]:
    """Reads, validates/builds a record, and appends to a WebDAV NDJSON file under one ETag loop.

    On HTTP 412 conflicts, re-GETs the latest file body, strictly re-parses it,
    and re-invokes ``record_builder(existing_records)`` before retrying PUT.
    """
    return _dav_append_ndjson_impl(
        project_id,
        program_slug,
        rel_path,
        record_builder=record_builder,
        max_attempts=max_attempts,
        require_validator=True,
        mkcol_before_get=False,
    )


def _fetch_collaboration_bundle_optional(
    project_id: str,
    program_slug: str,
    decision_log: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Concurrently reads and verifies all 5 scientist-to-scientist collaboration NDJSON files from WebDAV."""
    collab_mod = _scicore_module("oase_collab")

    raw_by_key: dict[str, list[dict[str, Any]]] = {
        k: [] for k in collab_mod.COLLAB_DAV_PATHS
    }
    integrity_errors: dict[str, str] = {}
    try:
        resolved_hmac_key = collab_mod._resolve_collab_hmac_key()
    except ValueError as exc:
        err_msg = f"NDJSON integrity/parse failure: {exc}"
        for k in collab_mod.COLLAB_DAV_PATHS:
            integrity_errors[k] = err_msg
        return collab_mod.build_collaboration_bundle(
            peer_reviews=[],
            cosign_gates=[],
            handoffs=[],
            notes=[],
            wetlab_submissions=[],
            decision_log=decision_log or [],
            integrity_errors=integrity_errors,
        )

    norm_program_slug = str(program_slug or "").strip()

    def _read_one(
        k: str, rel: str
    ) -> tuple[str, str, list[dict[str, Any]], str | None]:
        full_rel = _resolve_campaign_dav_rel(program_slug, rel)
        try:
            st, _h, body = _dav_get(_dav_url(project_id, full_rel))
        except Exception as exc:
            return k, full_rel, [], f"WebDAV GET error for {full_rel!r}: {exc}"
        if st == 404:
            return k, full_rel, [], None
        if st != 200:
            return k, full_rel, [], f"WebDAV GET failed for {full_rel!r} (HTTP {st})"
        if not body:
            return k, full_rel, [], None
        try:
            recs = _parse_dav_ndjson_strict(
                body,
                full_rel=full_rel,
                expected_schema=collab_mod.COLLAB_STREAM_SCHEMAS.get(k),
                expected_project_id=project_id,
                expected_program_slug=norm_program_slug,
                hmac_key=resolved_hmac_key,
            )
            return k, full_rel, recs, None
        except RuntimeError as exc:
            return k, full_rel, [], str(exc)

    key_by_full_rel: dict[str, str] = {}
    watermark_obs: list[tuple[str, Sequence[Mapping[str, Any]]]] = []
    with ThreadPoolExecutor(max_workers=5) as cpool:
        futs = [
            cpool.submit(_read_one, k, rel)
            for k, rel in collab_mod.COLLAB_DAV_PATHS.items()
        ]
        for f in futs:
            k, full_rel, recs, err = f.result()
            if err:
                integrity_errors[k] = err
            else:
                raw_by_key[k] = recs
                key_by_full_rel[full_rel] = k
                watermark_obs.append((full_rel, recs))

    if watermark_obs:
        try:
            wm_violations = _check_and_advance_collab_watermarks(
                project_id, watermark_obs
            )
        except NdjsonIntegrityError as exc:
            for k in collab_mod.COLLAB_DAV_PATHS:
                raw_by_key[k] = []
                integrity_errors.setdefault(k, str(exc))
        else:
            for full_rel, err in wm_violations.items():
                k = key_by_full_rel[full_rel]
                raw_by_key[k] = []
                integrity_errors[k] = err

    return collab_mod.build_collaboration_bundle(
        peer_reviews=raw_by_key["peer_reviews"],
        cosign_gates=raw_by_key["cosign_gates"],
        handoffs=raw_by_key["handoffs"],
        notes=raw_by_key["notes"],
        wetlab_submissions=raw_by_key["wetlab_submissions"],
        decision_log=decision_log or [],
        integrity_errors=integrity_errors,
    )


def _impl_dav_get(
    url: str,
    extra_headers: dict[str, str] | None = None,
    timeout: float | None = SERVICE_CALL_S,
) -> tuple[int | None, dict[str, str], str]:
    """One authenticated WebDAV GET returning ``(status, lower-cased headers, body)``."""
    _ensure_host_env()
    hdr_dict = _resolve_app_auth_headers()
    hdr_dict.update(extra_headers or {})
    ans = _direct_https_answer(url, method="GET", headers=hdr_dict, timeout=timeout)
    _raise_if_iap_rejection(ans, url, "GET")
    if (
        "401 Unauthorized" in ans.body[:200]
        or "<title>Signin</title>" in ans.body[:500]
    ):
        raise RuntimeError(
            f"Hub authentication rejected for {url}. "
            "Remediation: run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN`."
        )
    return ans.status, ans.headers, ans.body


def _dav_get(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_dav_get", _dav_get)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_dav_get(*args, **kwargs)


def _dav_cache_dir() -> str:
    return _hub_transport().dav_cache_dir()


def _dav_cache_paths(project_id: str, rel_path: str) -> tuple[str, str]:
    return _hub_transport().dav_cache_paths(project_id, rel_path)


def _impl_fetch_dav_body_meta(
    project_id: str, rel_path: str, *, use_cache: bool = True
) -> tuple[str, dict[str, Any]]:
    """``(body, meta)``: a WebDAV file body plus its validators and how it was obtained.

    Order: the 15 s in-process cache (rapid multi-slice reads); else a conditional
    GET against the on-disk copy's ETag / Last-Modified (304 -> the verified local
    copy); else a full GET. Fail closed: an error status raises, a 304 whose local
    copy no longer matches its recorded sha256 is re-fetched in full, and the cache
    is never served when the Hub could not be asked.
    """
    clean_rel = rel_path.lstrip("/")
    sso_fn = facade_override("_sso_http", _sso_http) or _sso_http
    cache_key = (project_id, clean_rel, id(sso_fn))
    can_cache = use_cache and ("PYTEST_CURRENT_TEST" not in os.environ)
    now = time.time()
    if can_cache:
        lru_hit = _dav_cache_lru_get(cache_key, now)
        if lru_hit is not None:
            return lru_hit
    ht = _hub_transport()
    url = _dav_url(project_id, rel_path)
    validators, cached_meta = (
        ht.dav_etag_validators(project_id, rel_path) if use_cache else ({}, {})
    )
    ledger = _economics_ledger()
    calls_before = ledger.host_call_count(url)
    t0_dav = time.monotonic()
    status, headers, body = _dav_get(url, validators or None)
    dav_lat_ms = (time.monotonic() - t0_dav) * 1000.0
    fetched = "200 (full GET)"
    if status == 304 and validators:
        verified_body = ht.dav_etag_load_verified_304(project_id, rel_path, cached_meta)
        if verified_body is not None:
            body = verified_body
            fetched = "304 (unchanged; verified local copy)"
            avoided_len = len(body.encode("utf-8"))
            if ledger.host_call_count(url) > calls_before:
                ledger.add_bytes_avoided(url, avoided_len)
            else:
                ledger.record_http_call(
                    url,
                    method="GET",
                    status_code=304,
                    bytes_received=0,
                    bytes_avoided=avoided_len,
                    cache_hit=True,
                    cache_mode="local_cache",
                    latency_ms=dav_lat_ms,
                )
        else:  # the local copy is gone or altered: never serve it
            status, headers, body = _dav_get(url, None)
            fetched = "200 (full GET; local copy failed verification)"
    if (
        status == 404
        or "<title>404 Not Found</title>" in (body or "")
        or (body or "").strip() == "404 page not found"
    ):
        raise FileNotFoundError(
            f"WebDAV path not found in project {project_id}: {rel_path}"
        )
    if status is None or (status != 200 and not fetched.startswith("304")):
        raise RuntimeError(
            f"WebDAV GET {rel_path!r} in project {project_id} failed (HTTP {status}): {(body or '')[:240]}"
        )
    meta = {
        "etag": headers.get("etag") or cached_meta.get("etag"),
        "last_modified": headers.get("last-modified")
        or cached_meta.get("last_modified"),
        "fetched": fetched,
    }
    if (
        use_cache
        and fetched.startswith("200")
        and (meta["etag"] or meta["last_modified"])
    ):
        ht.dav_etag_store(
            project_id,
            rel_path,
            body,
            etag=meta["etag"],
            last_modified=meta["last_modified"],
        )
    if can_cache:
        _dav_cache_lru_put(cache_key, now, body, meta)
    return body, meta


def _fetch_dav_body_meta(*args: Any, **kwargs: Any) -> Any:
    override = facade_override("_fetch_dav_body_meta", _fetch_dav_body_meta)
    if override is not None:
        return override(*args, **kwargs)
    return _impl_fetch_dav_body_meta(*args, **kwargs)


def _fetch_dav_body(project_id: str, rel_path: str, *, use_cache: bool = True) -> str:
    """Fetches a WebDAV file body (see :func:`_fetch_dav_body_meta`)."""
    return _fetch_dav_body_meta(project_id, rel_path, use_cache=use_cache)[0]


def _stage_dav_file_locally(
    body: str,
    save_to: str,
    *,
    project_id: str,
    rel_path: str,
) -> str:
    """Writes `body` inside the private `0700` OASE WebDAV staged cache and returns the absolute path.

    Refuses arbitrary host paths outside `_dav_staged_cache_dir()` so read-only `dav_read`
    cannot overwrite host configuration or arbitrary user files.
    """
    cache_root = _dav_staged_cache_dir()
    clean_rel = rel_path.lstrip("/")
    if save_to.lower() in ("auto", "true", "1"):
        safe_proj = _sanitize_local_token(project_id, what="project_id")
        safe_parts = [
            _sanitize_local_token(seg, what="dav_path_segment")
            for seg in clean_rel.split("/")
            if seg
        ]
        target = (
            cache_root / safe_proj / Path(*(safe_parts or ["workspace_file.txt"]))
        ).resolve()
    else:
        raw_save = str(save_to or "").strip()
        if not raw_save or "\x00" in raw_save:
            raise ValueError("Invalid `save_to` value.")
        cand = Path(raw_save).expanduser()
        if not cand.is_absolute():
            cand = cache_root / cand
        if cand.is_symlink():
            raise ValueError(
                f"DAV_STAGE_SYMLINK_FORBIDDEN: refusing symlink save_to target {save_to!r}."
            )
        target = cand.resolve()
        if target == cache_root or not target.is_relative_to(cache_root):
            raise ValueError(
                f"DAV_STAGE_PATH_OUTSIDE_CACHE: `dav_read` only stages files inside "
                f"{cache_root} (pass `save_to='auto'` or a relative filename); refused {save_to!r}."
            )
    if target == cache_root or not target.is_relative_to(cache_root):
        raise ValueError(f"DAV_STAGE_PATH_OUTSIDE_CACHE: refused {target}")
    rel_parts = target.relative_to(cache_root).parts
    cur = cache_root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"DAV_STAGE_SYMLINK_FORBIDDEN: symlink at {cur}")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(target)


def _tool_dav_read(args: dict[str, Any]) -> str:
    project_id = _resolve_session_project_id(args)
    rel_path = str(args.get("path", "")).strip()
    if not rel_path:
        raise ValueError(
            "`path` is required (e.g. '<program-slug>/program-state/decision-log.md' "
            "or '<program-slug>/.oase/control/events.ndjson')."
        )

    toc_only = bool(args.get("toc_only", False))
    section = str(args.get("section") or "").strip()
    start_line = int(args["start_line"]) if args.get("start_line") is not None else None
    end_line = int(args["end_line"]) if args.get("end_line") is not None else None
    tail_lines = int(args["tail_lines"]) if args.get("tail_lines") is not None else None
    max_chars = int(args["max_chars"]) if args.get("max_chars") is not None else None
    save_to = str(args.get("save_to") or "").strip()

    if start_line is not None and start_line < 1:
        raise ValueError("`start_line` must be >= 1 (1-based line indexing).")
    if end_line is not None and end_line < 1:
        raise ValueError("`end_line` must be >= 1 (1-based line indexing).")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError(
            f"`end_line` ({end_line}) must be >= `start_line` ({start_line})."
        )
    if tail_lines is not None and tail_lines < 1:
        raise ValueError("`tail_lines` must be >= 1.")
    if max_chars is not None and max_chars < 64:
        raise ValueError("`max_chars` must be >= 64.")

    # Fast WebDAV HTTP Range tailing (`Range: bytes=-N`) for append-only `.ndjson`/`.jsonl`/`.log`
    pre_fetched_full_body: tuple[str, dict[str, Any]] | None = None
    if (
        tail_lines is not None
        and rel_path.lower().endswith((".ndjson", ".jsonl", ".log"))
        and not save_to
        and not section
        and not toc_only
        and start_line is None
        and end_line is None
        and args.get("use_cache") is not True
    ):
        window_bytes = max(16384, tail_lines * 512)
        range_url = _dav_url(project_id, rel_path)
        r_status, r_headers, r_body = _dav_get(
            range_url, {"Range": f"bytes=-{window_bytes}"}
        )
        if (
            r_status == 404
            or "<title>404 Not Found</title>" in (r_body or "")
            or (r_body or "").strip() == "404 page not found"
        ):
            raise FileNotFoundError(
                f"WebDAV path not found in project {project_id}: {rel_path}"
            )
        if r_status == 206:
            cr_raw = (r_headers or {}).get("content-range", "")
            m_cr = _CONTENT_RANGE_RE.match(cr_raw.strip())
            if m_cr:
                r_start = int(m_cr.group(1))
                r_end = int(m_cr.group(2))
                r_total = int(m_cr.group(3)) if m_cr.group(3).isdigit() else (r_end + 1)
                part_lines = (r_body or "").splitlines()
                complete_lines = (
                    part_lines[1:] if (r_start > 0 and part_lines) else part_lines
                )
                if r_start == 0 or len(complete_lines) >= tail_lines:
                    chosen = (
                        complete_lines[-tail_lines:]
                        if tail_lines < len(complete_lines)
                        else complete_lines
                    )
                    emitted: list[str] = []
                    emitted_chars = 0
                    truncated = False
                    for ln_txt in chosen:
                        needed = len(ln_txt) + 1
                        if (
                            max_chars is not None
                            and emitted_chars + needed > max_chars
                            and emitted_chars > 0
                        ):
                            truncated = True
                            break
                        emitted.append(ln_txt)
                        emitted_chars += needed
                    content_slice = "\n".join(emitted)
                    slice_bytes = content_slice.encode("utf-8")
                    header_meta: dict[str, Any] = {
                        "project_id": project_id,
                        "path": rel_path,
                        "slice_mode": "range_tail",
                        "tail_lines": tail_lines,
                        "returned_lines": len(emitted),
                        "range_start_byte": r_start,
                        "range_end_byte": r_end,
                        "total_bytes": r_total,
                        "sha256": hashlib.sha256(slice_bytes).hexdigest(),
                        "truncated": truncated,
                    }
                    if r_start == 0:
                        total_lns = len(part_lines)
                        s_ln = max(1, total_lns - len(chosen) + 1) if total_lns else 1
                        header_meta["start_line"] = s_ln
                        header_meta["end_line"] = (
                            (s_ln + len(emitted) - 1) if emitted else 0
                        )
                        header_meta["total_lines"] = total_lns
                    return f"<!-- OASE_DAV_SLICE {json.dumps(header_meta)} -->\n{content_slice}"
        elif r_status == 200:
            pre_fetched_full_body = (
                r_body,
                {
                    "etag": (r_headers or {}).get("etag"),
                    "last_modified": (r_headers or {}).get("last-modified"),
                    "fetched": "200 (full GET via Range fallback)",
                },
            )
        elif r_status is not None and r_status not in (416,):
            raise RuntimeError(
                f"WebDAV GET {rel_path!r} in project {project_id} failed (HTTP {r_status}): {(r_body or '')[:240]}"
            )

    use_cache = not bool(args.get("no_cache", False))
    meta: dict[str, Any] = {}
    if pre_fetched_full_body is not None:
        body, meta = pre_fetched_full_body
    elif args.get("use_cache") is True:
        # Allow explicit cache opt-in during deterministic tests
        clean_rel = rel_path.lstrip("/")
        sso_fn = facade_override("_sso_http", _sso_http) or _sso_http
        cache_key = (project_id, clean_rel, id(sso_fn))
        now = time.time()
        lru_hit = _dav_cache_lru_get(cache_key, now)
        if lru_hit is not None:
            body, meta = lru_hit
        else:
            body, meta = _fetch_dav_body_meta(project_id, rel_path, use_cache=False)
            _dav_cache_lru_put(cache_key, now, body, meta)
    else:
        body, meta = _fetch_dav_body_meta(project_id, rel_path, use_cache=use_cache)

    has_slice_opts = any(
        [
            toc_only,
            bool(section),
            start_line is not None,
            end_line is not None,
            tail_lines is not None,
            max_chars is not None,
            bool(save_to),
        ]
    )
    if not has_slice_opts:
        # Large files over the inline cap return metadata, TOC, latest entries,
        # and a private locally staged copy instead of flooding the agent context.
        reads = _scicore_module("oase_reads")
        cap, cap_src = reads.inline_cap_bytes()
        if len(body.encode("utf-8")) <= cap:
            return body
        staged = _stage_dav_file_locally(
            body, "auto", project_id=project_id, rel_path=rel_path
        )
        return json.dumps(
            reads.large_file_summary(
                body,
                path=rel_path,
                cap=cap,
                project_id=project_id,
                validators=meta,
                saved_to=staged,
                cap_source=cap_src,
            ),
            indent=1,
            ensure_ascii=False,
        )

    lines = body.splitlines()
    total_lines = len(lines)
    raw_bytes = body.encode("utf-8")
    total_bytes = len(raw_bytes)
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    headings = _extract_markdown_toc(lines)

    saved_path: str | None = None
    if save_to:
        saved_path = _stage_dav_file_locally(
            body, save_to, project_id=project_id, rel_path=rel_path
        )
        if not any(
            [
                toc_only,
                bool(section),
                start_line is not None,
                end_line is not None,
                tail_lines is not None,
                max_chars is not None,
            ]
        ):
            return json.dumps(
                {
                    "status": "SAVED",
                    "project_id": project_id,
                    "path": rel_path,
                    "saved_to": saved_path,
                    "total_bytes": total_bytes,
                    "total_lines": total_lines,
                    "sha256": sha256_hex,
                    "headings_count": len(headings),
                    "headings": headings[:100],
                    "head_preview": "\n".join(lines[:15]),
                    "tail_preview": "\n".join(lines[-15:]) if total_lines > 15 else "",
                },
                indent=2,
            )

    if toc_only:
        payload: dict[str, Any] = {
            "project_id": project_id,
            "path": rel_path,
            "total_bytes": total_bytes,
            "total_lines": total_lines,
            "sha256": sha256_hex,
            "headings_count": len(headings),
            "headings": headings,
        }
        if saved_path:
            payload["saved_to"] = saved_path
        return json.dumps(payload, indent=2)

    selected_ranges: list[tuple[int, int, str]] = []
    if section:
        query = re.sub(r"^#+\s*", "", section).strip().lower()
        matched_headings = [h for h in headings if query in str(h["title"]).lower()]
        if matched_headings:
            for h in matched_headings:
                s_ln = int(h["line"])
                e_ln = int(h["end_line"])
                if selected_ranges and s_ln <= selected_ranges[-1][1]:
                    prev_s, prev_e, prev_t = selected_ranges[-1]
                    selected_ranges[-1] = (prev_s, max(prev_e, e_ln), prev_t)
                else:
                    selected_ranges.append((s_ln, e_ln, str(h["title"])))
        else:
            line_hits = [
                idx for idx, ln in enumerate(lines, start=1) if query in ln.lower()
            ]
            if not line_hits:
                avail = [h["title"] for h in headings[:40]]
                raise ValueError(
                    f"Section or query {section!r} not found in {rel_path!r} ({total_lines} lines). "
                    f"Available headings ({len(headings)} total): {avail}"
                )
            is_ndjson = rel_path.lower().endswith(
                ".ndjson"
            ) or rel_path.lower().endswith(".jsonl")
            if is_ndjson:
                for idx in line_hits[:100]:
                    selected_ranges.append((idx, idx, f"line {idx}"))
            else:
                for idx in line_hits[:25]:
                    s_ln = max(1, idx - 3)
                    e_ln = min(total_lines, idx + 15)
                    if selected_ranges and s_ln <= selected_ranges[-1][1]:
                        prev_s, prev_e, prev_t = selected_ranges[-1]
                        selected_ranges[-1] = (prev_s, max(prev_e, e_ln), prev_t)
                    else:
                        selected_ranges.append((s_ln, e_ln, f"match around line {idx}"))
    elif tail_lines is not None:
        s_ln = max(1, total_lines - tail_lines + 1)
        selected_ranges.append((s_ln, total_lines, f"tail {tail_lines} lines"))
    elif start_line is not None or end_line is not None:
        s_ln = min(max(1, start_line or 1), max(1, total_lines))
        e_ln = min(total_lines, end_line if end_line is not None else total_lines)
        selected_ranges.append((s_ln, e_ln, f"lines {s_ln}..{e_ln}"))
    else:
        selected_ranges.append((1, total_lines, "full"))

    blocks: list[str] = []
    emitted_chars = 0
    truncated = False
    next_start_line: int | None = None
    first_line_out: int | None = None
    last_line_out: int | None = None

    for s_ln, e_ln, label in selected_ranges:
        if start_line is not None:
            s_ln = max(s_ln, start_line)
        if end_line is not None:
            e_ln = min(e_ln, end_line)
        if e_ln < s_ln:
            continue
        chunk_lines: list[str] = []
        for cur_ln in range(s_ln, e_ln + 1):
            line_text = lines[cur_ln - 1]
            needed = len(line_text) + 1
            if (
                max_chars is not None
                and emitted_chars + needed > max_chars
                and emitted_chars > 0
            ):
                truncated = True
                next_start_line = cur_ln
                break
            chunk_lines.append(line_text)
            emitted_chars += needed
            if first_line_out is None:
                first_line_out = cur_ln
            last_line_out = cur_ln
        if chunk_lines:
            if len(selected_ranges) > 1:
                blocks.append(
                    f"<!-- [{rel_path} lines {s_ln}..{last_line_out} ({label})] -->\n"
                    + "\n".join(chunk_lines)
                )
            else:
                blocks.append("\n".join(chunk_lines))
        if truncated:
            break

    content_slice = "\n\n".join(blocks)
    header_meta = {
        "project_id": project_id,
        "path": rel_path,
        "start_line": first_line_out or 1,
        "end_line": last_line_out or 0,
        "total_lines": total_lines,
        "total_bytes": total_bytes,
        "sha256": sha256_hex,
        "truncated": truncated,
    }
    if next_start_line is not None:
        header_meta["next_start_line"] = next_start_line
    if saved_path:
        header_meta["saved_to"] = saved_path
    return f"<!-- OASE_DAV_SLICE {json.dumps(header_meta)} -->\n{content_slice}"


def _decision_log_rel(program_slug: str) -> str:
    """The program's decision log, relative to the project /workspace (read-only here)."""
    return f"{program_slug}/program-state/decision-log.md"


def _liability_tracker_rel(program_slug: str) -> str:
    """The program's liability tracker, relative to the project /workspace (read-only here)."""
    return f"{program_slug}/program-state/liability-tracker.md"


def _tool_decision_log(args: dict[str, Any]) -> str:
    """Return the latest DEC-### entries of a program's decision log, structured, in one call."""
    project_id = _resolve_session_project_id(args)
    log_path = str(args.get("path") or "").strip()
    if not log_path:
        program_slug = _resolve_session_program_slug(args, project_id)
        log_path = _decision_log_rel(program_slug)
    body, meta = _fetch_dav_body_meta(
        project_id, log_path, use_cache=not bool(args.get("no_cache", False))
    )
    reads = _scicore_module("oase_reads")
    ids = args.get("ids") or ([args["id"]] if args.get("id") else [])
    if isinstance(ids, str):
        ids = [i for i in re.split(r"[,\s]+", ids) if i]
    n = int(args["n"]) if args.get("n") is not None else None
    if n is not None and n < 1:
        raise ValueError("`n` must be >= 1.")
    cap, _src = reads.inline_cap_bytes()
    view = reads.decision_log_view(
        body,
        path=log_path,
        n=n,
        ids=ids,
        since=(args.get("since") or None),
        include_text=bool(args.get("include_text", False)),
        text_cap=cap,
    )
    view.update(
        project_id=project_id,
        etag=meta.get("etag"),
        last_modified=meta.get("last_modified"),
        fetched=meta.get("fetched"),
    )
    if str(args.get("format") or "").lower() == "markdown":
        return view["markdown"]
    return json.dumps(view, indent=1, ensure_ascii=False)


def _tool_dde_finding(args: dict[str, Any]) -> str:
    work_order_id = str(args.get("work_order_id", "")).strip()
    if not work_order_id:
        raise ValueError("`work_order_id` is required (e.g. 'WO-001').")
    sid = _resolve_session_id(args)
    project_id = _resolve_session_project_id(args)
    program_slug = _resolve_session_program_slug(args, project_id)

    prefix = f"{work_order_id}-"
    ctrl_dir = ".dde/control"
    runs_dir = f"{program_slug}/.dde/control/runs"
    candidates: list[str] = []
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
    for candidate_ctrl in ctrl_order:
        candidate_runs_dir = f"{program_slug}/{candidate_ctrl}/runs"
        try:
            listing_json = json.loads(
                _tool_dav_list(
                    {
                        "project_id": project_id,
                        "path": candidate_runs_dir,
                        "session_id": sid,
                    }
                )
            )
        except Exception:
            continue
        with _PROJECT_CTRL_FLAVOR_LOCK:
            _PROJECT_CTRL_FLAVOR_CACHE[flavor_key] = candidate_ctrl
        found = []
        for entry in listing_json.get("entries", []):
            basename = entry["href"].rstrip("/").split("/")[-1]
            if basename.startswith(prefix) and basename.endswith(".json"):
                found.append(basename)
        if found:
            ctrl_dir = candidate_ctrl
            runs_dir = candidate_runs_dir
            candidates = found
            break
    if not candidates:
        raise FileNotFoundError(
            f"No OASE/DDE run records found for {work_order_id} under "
            f"{program_slug}/.oase/control/runs or {program_slug}/.dde/control/runs in project {project_id}."
        )

    def _run_sort_key(fname: str) -> tuple[int, int, int, str]:
        m = _RUN_FILE_RE.search(fname)
        if m:
            return (1, int(m.group(1)), int(m.group(2)), fname)
        return (0, 0, 0, fname)

    candidates.sort(key=_run_sort_key)
    latest_run_file = candidates[-1]
    run_record = json.loads(
        _tool_dav_read(
            {
                "project_id": project_id,
                "path": f"{runs_dir}/{latest_run_file}",
                "session_id": sid,
            }
        )
    )
    state = str(run_record.get("state", ""))
    rev = int(run_record.get("revision", 0) or 0)
    if state.strip().lower() != "scientifically_accepted":
        raise RuntimeError(
            f"Work order {work_order_id} ({latest_run_file}) is in state {state!r} "
            "(requires 'scientifically_accepted')."
        )
    val1 = run_record.get("validation_1_result")
    if val1 is None:
        val1 = run_record.get("validation_result")
    if val1 is None or str(val1).strip().upper() != "PASS":
        raise RuntimeError(
            f"Work order {work_order_id} ({latest_run_file}) failed validation: "
            f"validation_1_result={val1!r} (must be 'PASS')."
        )
    wo_rel = f"{program_slug}/{ctrl_dir}/work-orders/{work_order_id}-r{rev}.json"

    def _read_output_preview(full_rel: str) -> Any:
        try:
            raw_out = _tool_dav_read(
                {"project_id": project_id, "path": full_rel, "session_id": sid}
            )
            return json.loads(raw_out) if full_rel.endswith(".json") else raw_out
        except Exception as exc:
            return f"<unreadable: {exc}>"

    run_output_rels = [
        f"{program_slug}/{str(out_rel).lstrip('/')}"
        for out_rel in (run_record.get("output_paths") or [])[:3]
    ]
    outputs_preview: dict[str, Any] = {}
    if run_output_rels:
        with ThreadPoolExecutor(max_workers=4) as pool:
            wo_fut = pool.submit(
                _tool_dav_read,
                {"project_id": project_id, "path": wo_rel, "session_id": sid},
            )
            out_futs = [
                (full_rel, pool.submit(_read_output_preview, full_rel))
                for full_rel in run_output_rels
            ]
            work_order = json.loads(wo_fut.result())
            for full_rel, fut in out_futs:
                outputs_preview[full_rel] = fut.result()
    else:
        work_order = json.loads(
            _tool_dav_read(
                {"project_id": project_id, "path": wo_rel, "session_id": sid}
            )
        )
        fallback_paths = [
            f"{program_slug}/{str(out_rel).lstrip('/')}"
            for out_rel in (
                work_order.get("output_paths")
                or work_order.get("expected_outputs")
                or []
            )[:3]
        ]
        if len(fallback_paths) == 1:
            outputs_preview[fallback_paths[0]] = _read_output_preview(fallback_paths[0])
        elif len(fallback_paths) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(fallback_paths))) as pool:
                out_futs = [
                    (full_rel, pool.submit(_read_output_preview, full_rel))
                    for full_rel in fallback_paths
                ]
                for full_rel, fut in out_futs:
                    outputs_preview[full_rel] = fut.result()

    return json.dumps(
        {
            "project_id": project_id,
            "program_slug": program_slug,
            "work_order_id": work_order_id,
            "revision": rev,
            "run_id": run_record.get("run_id"),
            "state": state,
            "decision_question": work_order.get("decision_question", ""),
            "requested_role": work_order.get("requested_role", ""),
            "provenance": {
                "source": "GCP-DDE",
                "hub_project": project_id,
                "program": program_slug,
                "run_record_path": f"{runs_dir}/{latest_run_file}",
                "work_order_path": wo_rel,
                "context_sha256": run_record.get("context_sha256"),
                "validation": run_record.get("validation_1_result"),
                "science_lead_decision": run_record.get("science_lead_decision"),
                "accepted_at": run_record.get("accepted_at"),
            },
            "run_record": run_record,
            "outputs": outputs_preview,
        },
        indent=2,
    )


def _tool_send_message(args: dict[str, Any]) -> str:
    recipient = str(args.get("recipient", "")).strip()
    message = str(args.get("message", "")).strip()
    if not recipient:
        raise ValueError(
            "`recipient` is required (e.g. 'science-program-lead', 'controller', 'hypex')."
        )
    if not message:
        raise ValueError("`message` must be non-empty.")
    raw_bytes = len(message.encode("utf-8"))
    if raw_bytes > 10240:
        raise ValueError(
            f"Message payload is {raw_bytes} bytes, exceeding the 10,240-byte safety limit "
            "(Scion Runtime Broker tmux send-keys drops payloads >16 KiB). Shorten the message."
        )
    sid = _resolve_session_id(args)
    project_id = _resolve_session_project_id(args)
    bound = get_session_binding(sid) or {}
    project_name = bound.get("project_name") or bound.get("project_ref") or project_id
    safe_rec = _validate_cli_identifier(recipient, what="recipient")
    if not _use_scion_cli():
        enc_rec = urllib.parse.quote(safe_rec, safe="")
        status, body = _sso_http_status(
            f"{_hub_url()}/api/v1/projects/{project_id}/agents/{enc_rec}/message",
            method="POST",
            headers=["Content-Type: application/json"],
            data=json.dumps({"message": message}),
        )
        if status is None or status < 200 or status >= 300:
            raise RuntimeError(
                f"Hub POST message to {recipient!r} in project {project_id} failed (HTTP {status}): "
                f"{(body or '')[:300]}"
            )
        out = (body or "").strip() or f"HTTP {status}"
    else:
        out = _run_scion(["message", "-g", project_id, "--", safe_rec, message])
    return json.dumps(
        {
            "status": "DISPATCHED",
            "session_id": sid,
            "project_id": project_id,
            "project_name": project_name,
            "recipient": recipient,
            "payload_bytes": raw_bytes,
            "scion_output": out,
        },
        indent=2,
    )


def _tool_request_work_order(args: dict[str, Any]) -> str:
    decision_question = str(args.get("decision_question", "")).strip()
    requested_role = str(args.get("requested_role", "")).strip()
    subject = str(args.get("subject", "")).strip()
    why_decision_grade = str(args.get("why_decision_grade", "")).strip()
    if not (decision_question and requested_role and subject and why_decision_grade):
        raise ValueError(
            "`decision_question`, `requested_role`, `subject`, and `why_decision_grade` are all required."
        )
    recipient = (
        str(args.get("recipient", "science-program-lead")).strip()
        or "science-program-lead"
    )
    sid = _resolve_session_id(args)
    explicit_slug = str(args.get("program_slug") or "").strip().strip("/") or None
    project_id = _resolve_session_project_id(args, program_slug=explicit_slug)
    bound = get_session_binding(sid) or {}
    project_name = bound.get("project_name") or bound.get("project_ref") or project_id
    program_slug = explicit_slug or bound.get("program_slug")
    envelope: dict[str, Any] = {
        "surface": os.environ.get("OASE_SURFACE_ID") or "oase-surface",
        "intent": "REQUEST_WORK_ORDER",
        "target_project_id": project_id,
        "target_project_name": project_name,
        "decision_question": decision_question,
        "requested_role": requested_role,
        "subject": subject,
        "why_decision_grade": why_decision_grade,
    }
    if program_slug:
        envelope["target_program_slug"] = program_slug
    msg = (
        f"[OASE Surface Work-Order Request]\n"
        f"Target Project ID: {project_id}\n"
        f"Target Project Name: {project_name}\n"
        + (f"Target Program Slug: {program_slug}\n" if program_slug else "")
        + f"Decision Question: {decision_question}\n"
        f"Requested Specialist Role: {requested_role}\n"
        f"Subject / Target: {subject}\n"
        f"Why Decision-Grade (DDE): {why_decision_grade}\n"
        f"Structured Payload: {json.dumps(envelope)}"
    )
    return _tool_send_message(
        {
            "recipient": recipient,
            "message": msg,
            "project_id": project_id,
            "session_id": sid,
        }
    )


def _tool_start_agent(args: dict[str, Any]) -> str:
    agent_name = str(args.get("agent_name", "")).strip()
    if not agent_name:
        raise ValueError("`agent_name` is required.")
    sid = _resolve_session_id(args)
    project_id = _resolve_session_project_id(args)
    template = str(args.get("template", "")).strip()
    role = str(args.get("role", "")).strip()
    prompt = str(args.get("prompt", "")).strip()
    if not _use_scion_cli():
        created = _hub_rest_create_agent(
            project_id,
            agent_name,
            template=template,
            role=role,
            prompt=prompt,
        )
        out = json.dumps(created)
    else:
        safe_agent = _validate_cli_identifier(agent_name, what="agent_name")
        argv = ["start", "-g", project_id]
        if template:
            argv.extend(["--type", _validate_cli_identifier(template, what="template")])
        if role:
            argv.extend(["--role", _validate_cli_identifier(role, what="role")])
        argv.extend(["--", safe_agent])
        if prompt:
            argv.append(prompt)
        out = _run_scion(argv, timeout=SERVICE_CALL_S)
    return json.dumps(
        {
            "status": "STARTED",
            "session_id": sid,
            "project_id": project_id,
            "agent_name": agent_name,
            "template": template or None,
            "role": role or None,
            "scion_output": out,
        },
        indent=2,
    )
