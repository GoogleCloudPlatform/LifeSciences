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

"""Transport-layer authentication for Scion Hubs behind Google Cloud IAP or Cloud Run.

Provides a zero-third-party-dependency Python stdlib implementation compatible with
both the ``scion`` CLI's transport conventions and IAP programmatic authentication
for user accounts (Desktop OAuth 2.0 client allowlisted in
``accessSettings.oauthSettings.programmaticClients``):

* Outer headers (app-layer ``Authorization`` is left untouched):
  - ``mode="iap"`` -> ``Proxy-Authorization: Bearer <id_token>``
  - ``mode="cloudrun_invoker"`` -> ``X-Serverless-Authorization: Bearer <id_token>``
* Resolution precedence:
  1. Explicit ``SCION_TRANSPORT_TOKEN_FILE`` (live-reloaded, symlink-rejected) and/or
     ``SCION_TRANSPORT_TOKEN`` with ``SCION_TRANSPORT_MODE`` (or ``context.yaml`` mode).
  2. User-identity OAuth refresh credentials from env (``SCION_IAP_CLIENT_ID``,
     ``SCION_IAP_CLIENT_SECRET``, ``SCION_IAP_REFRESH_TOKEN``) or per-Hub ``0600``
     store (``${XDG_CONFIG_HOME:-~/.config}/oase/iap_credentials.json``, populated by
     ``oase-bridge iap-login``), minting/refreshing user ID tokens via
     ``https://oauth2.googleapis.com/token``.
  3. ``SCION_TRANSPORT_AUDIENCE`` or ``~/.scion/context.yaml``
     (``hubs.<name>.transport.{mode, audience}``) using service-account /
     impersonated-SA ADC or GCE metadata server (failing closed with remediation if
     plain ``authorized_user`` ADC is configured).
* Centralized IAP rejection detection (``X-Goog-IAP-Generated-Response`` header,
  ``Invalid IAP credentials`` body, or 3xx redirect to ``accounts.google.com``).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import html
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from scicore import figure_waiver as _fw
from scicore import timeouts as _timeouts

ENV_TRANSPORT_MODE = "SCION_TRANSPORT_MODE"
ENV_TRANSPORT_TOKEN_FILE = "SCION_TRANSPORT_TOKEN_FILE"
ENV_TRANSPORT_TOKEN = "SCION_TRANSPORT_TOKEN"
ENV_TRANSPORT_AUDIENCE = "SCION_TRANSPORT_AUDIENCE"
ENV_CONTEXT_PATH = "SCION_CONTEXT_PATH"

ENV_IAP_CREDENTIALS_PATH = "OASE_IAP_CREDENTIALS_PATH"
ENV_IAP_CLIENT_ID = "SCION_IAP_CLIENT_ID"
ENV_IAP_CLIENT_SECRET = "SCION_IAP_CLIENT_SECRET"
ENV_IAP_REFRESH_TOKEN = "SCION_IAP_REFRESH_TOKEN"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GCE_METADATA_HOST = "169.254.169.254"
GCE_METADATA_IDENTITY_URL = (
    f"http://{GCE_METADATA_HOST}/computeMetadata/v1/instance/"
    "service-accounts/default/identity"
)

IAP_DOCS_URL = "https://cloud.google.com/iap/docs/authentication-howto"
SCION_IAP_DOCS_URL = (
    "https://googlecloudplatform.github.io/scion/hosted/ha/auth-proxy-iap/"
)

VALID_TRANSPORT_MODES: frozenset[str] = frozenset({"iap", "cloudrun_invoker"})
TRANSPORT_HEADER_BY_MODE: dict[str, str] = {
    "iap": "Proxy-Authorization",
    "cloudrun_invoker": "X-Serverless-Authorization",
}

_EXCLUDED_TRANSPORT_HOSTS: frozenset[str] = frozenset(
    {
        "oauth2.googleapis.com",
        "accounts.google.com",
        "www.googleapis.com",
        GCE_METADATA_HOST,
    }
)

REFRESH_BUFFER_S = 300.0
_FILE_RETAIN_GRACE_S = 2.0
_FILE_READ_RETRIES = 3
_MAX_TOKEN_FILE_BYTES = 65536

_STATE_LOCK = threading.RLock()
# path -> (mtime_ns, size, ino, last_seen_monotonic, token, exp_ts)
_TOKEN_FILE_CACHE: dict[str, tuple[int, int, int, float, str, float | None]] = {}
# cache_key -> (token, exp_ts, email, verified_mirror_token_file)
_MEMORY_TOKEN_CACHE: dict[str, tuple[str, float | None, str, str]] = {}


class _NoRedirectOAuthHandler(urllib.request.HTTPRedirectHandler):
    """Refuse automatic redirects on OAuth token exchanges."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


_METADATA_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectOAuthHandler()
)


def _build_oauth_opener() -> urllib.request.OpenerDirector:
    """Build an HTTPS OAuth opener reflecting current runtime proxy settings."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(urllib.request.getproxies()),
        _NoRedirectOAuthHandler(),
    )


def _default_oauth_urlopen(
    req: urllib.request.Request, timeout: float | None = None
) -> Any:
    parsed = urllib.parse.urlsplit(req.full_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Refusing non-HTTPS OAuth URL: {req.full_url!r}")
    return _build_oauth_opener().open(req, timeout=timeout)


def _default_metadata_urlopen(
    req: urllib.request.Request, timeout: float | None = None
) -> Any:
    parsed = urllib.parse.urlsplit(req.full_url)
    if parsed.hostname != GCE_METADATA_HOST:
        raise ValueError(f"Refusing non-metadata URL: {req.full_url!r}")
    return _METADATA_OPENER.open(req, timeout=timeout)


@dataclass(frozen=True)
class TransportResolution:
    """Resolved transport-layer credential state for a Hub request."""

    active: bool
    mode: str = ""
    header_name: str = ""
    token: str = ""
    source: str = ""
    audience: str = ""
    email: str = ""
    expires_at: float | None = None
    token_file: str = ""

    def headers(self) -> dict[str, str]:
        if not self.active or not self.header_name or not self.token:
            return {}
        return {self.header_name: f"Bearer {self.token}"}


@dataclass(frozen=True)
class IapRejection:
    """Structured classification of an IAP-generated HTTP rejection."""

    reason: str
    redirect_origin: str = ""
    status: int = 0


def reset_caches() -> None:
    """Clear in-memory token file and OIDC token caches (primarily for unit tests)."""
    with _STATE_LOCK:
        _TOKEN_FILE_CACHE.clear()
        _MEMORY_TOKEN_CACHE.clear()


def normalize_origin(url: str) -> str:
    """Return canonical ``scheme://host[:port]`` (lowercased host) or ``""``."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port is not None and port != default_port:
        host_part = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    else:
        host_part = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_part}"


def parse_jwt_claims(token: str) -> dict[str, Any]:
    """Decode JWT payload claims without signature verification (local expiry/diagnostics only)."""
    parts = str(token or "").strip().split(".")
    if len(parts) != 3 or not parts[1]:
        return {}
    payload_b64 = parts[1]
    pad = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + pad)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def jwt_expiry_timestamp(token: str) -> float | None:
    """Return numeric ``exp`` claim (Unix seconds) from a JWT, or ``None``."""
    claims = parse_jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def _iso_from_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def _parse_iso_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _home_dir(env: Mapping[str, str]) -> str:
    return (
        (env.get("HOME") or "").strip()
        or (env.get("USERPROFILE") or "").strip()
        or os.path.expanduser("~")
    )


def iap_credentials_path(env: Mapping[str, str] | None = None) -> Path:
    """Return path to the private ``0600`` OASE IAP OAuth credentials store."""
    env_map = os.environ if env is None else env
    explicit = (env_map.get(ENV_IAP_CREDENTIALS_PATH) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = (env_map.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path(_home_dir(env_map)) / ".config")
    return base / "oase" / "iap_credentials.json"


def scion_context_path(env: Mapping[str, str] | None = None) -> Path:
    """Return path to ``~/.scion/context.yaml`` (overrideable via ``SCION_CONTEXT_PATH``)."""
    env_map = os.environ if env is None else env
    explicit = (env_map.get(ENV_CONTEXT_PATH) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path(_home_dir(env_map)) / ".scion" / "context.yaml"


def _normalize_mode(raw: str | None, *, source: str) -> str:
    val = str(raw or "").strip().lower()
    if not val or val == "none":
        return ""
    if val not in VALID_TRANSPORT_MODES:
        raise ValueError(
            f"SCION_TRANSPORT_CONFIG_ERROR: invalid transport mode {raw!r} from {source} "
            f"(expected one of {sorted(VALID_TRANSPORT_MODES)} or 'none')."
        )
    return val


def _check_regular_no_symlink(path: Path, *, what: str) -> os.stat_result:
    """Verify ``path`` is a regular file and not a symlink (and has no symlink leaf)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise
    except PermissionError as exc:
        raise PermissionError(_explicit_path_error(what, path, exc)) from exc
    except OSError as exc:
        raise RuntimeError(_explicit_path_error(what, path, exc)) from exc
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError(
            f"SCION_TRANSPORT_SYMLINK_FORBIDDEN: {what} ({path}) must be a regular file, not a symlink."
        )
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(
            f"SCION_TRANSPORT_INVALID_FILE: {what} ({path}) must be a regular file."
        )
    return st


def _validate_token_value(token: str, *, source: str) -> str:
    """Validate that a transport token is non-empty ASCII free of whitespace/control chars."""
    cleaned = str(token or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError(
            f"SCION_TRANSPORT_EMPTY_TOKEN: transport token from {source} is empty."
        )
    if not cleaned.isascii() or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in cleaned
    ):
        raise ValueError(
            f"SCION_TRANSPORT_INVALID_TOKEN: transport token from {source} contains "
            "invalid non-ASCII, whitespace, or control characters."
        )
    return cleaned


def read_token_file(
    raw_path: str,
    *,
    now_monotonic: Callable[[], float] = time.monotonic,
    now_wall: Callable[[], float] = time.time,
) -> tuple[str, float | None]:
    """Read an OIDC token from ``raw_path`` with symlink rejection and live mtime reload.

    Retries briefly if the file is transiently absent during an atomic rename and
    retains the last successful unexpired read for up to 2 seconds (matching
    ``scion`` CLI behavior).
    """
    path = Path(raw_path).expanduser()
    cache_key = str(path)
    last_missing: FileNotFoundError | None = None

    for attempt in range(_FILE_READ_RETRIES):
        try:
            st = _check_regular_no_symlink(path, what="SCION_TRANSPORT_TOKEN_FILE")
            with _STATE_LOCK:
                cached = _TOKEN_FILE_CACHE.get(cache_key)
                if (
                    cached is not None
                    and cached[0] == st.st_mtime_ns
                    and cached[1] == st.st_size
                    and cached[2] == st.st_ino
                ):
                    _TOKEN_FILE_CACHE[cache_key] = (
                        cached[0],
                        cached[1],
                        cached[2],
                        now_monotonic(),
                        cached[4],
                        cached[5],
                    )
                    return cached[4], cached[5]
            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(str(path), open_flags)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PermissionError(
                        f"SCION_TRANSPORT_SYMLINK_FORBIDDEN: SCION_TRANSPORT_TOKEN_FILE ({path}) "
                        "must be a regular file, not a symlink."
                    ) from exc
                if isinstance(exc, FileNotFoundError):
                    raise
                if isinstance(exc, PermissionError):
                    raise PermissionError(
                        _explicit_path_error(ENV_TRANSPORT_TOKEN_FILE, path, exc)
                    ) from exc
                raise RuntimeError(
                    _explicit_path_error(ENV_TRANSPORT_TOKEN_FILE, path, exc)
                ) from exc
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError(
                        f"SCION_TRANSPORT_INVALID_FILE: SCION_TRANSPORT_TOKEN_FILE ({path}) "
                        "must be a regular file."
                    )
            except Exception:
                os.close(fd)
                raise
            try:
                with os.fdopen(fd, "r", encoding="utf-8-sig") as fh:
                    raw_text = fh.read(_MAX_TOKEN_FILE_BYTES + 1)
            except UnicodeDecodeError as exc:
                raise ValueError(
                    f"SCION_TRANSPORT_INVALID_TOKEN: transport token file {path} is not valid UTF-8: {exc}"
                ) from exc
            if len(raw_text) > _MAX_TOKEN_FILE_BYTES:
                raise ValueError(
                    f"SCION_TRANSPORT_INVALID_FILE: transport token file {path} exceeds "
                    f"{_MAX_TOKEN_FILE_BYTES} bytes."
                )
            token = _validate_token_value(raw_text, source=str(path))
            exp_ts = jwt_expiry_timestamp(token)
            with _STATE_LOCK:
                _TOKEN_FILE_CACHE[cache_key] = (
                    fst.st_mtime_ns,
                    fst.st_size,
                    fst.st_ino,
                    now_monotonic(),
                    token,
                    exp_ts,
                )
            return token, exp_ts
        except FileNotFoundError as exc:
            last_missing = exc
            if attempt + 1 < _FILE_READ_RETRIES:
                time.sleep(0.02)
                continue
        except PermissionError as exc:
            if is_transport_error(exc):
                raise
            raise PermissionError(
                _explicit_path_error(ENV_TRANSPORT_TOKEN_FILE, path, exc)
            ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                _explicit_path_error(ENV_TRANSPORT_TOKEN_FILE, path, exc)
            ) from exc

    with _STATE_LOCK:
        cached = _TOKEN_FILE_CACHE.get(cache_key)
        if cached is not None:
            _mtime, _size, _ino, last_seen_mono, tok, exp_ts = cached
            if (now_monotonic() - last_seen_mono) <= _FILE_RETAIN_GRACE_S and (
                exp_ts is None or exp_ts > now_wall()
            ):
                return tok, exp_ts

    raise FileNotFoundError(
        f"SCION_TRANSPORT_TOKEN_FILE does not exist: {path}"
    ) from last_missing


def write_private_token_file(raw_path: str, token: str) -> Path:
    """Atomically write a raw token string to ``raw_path`` with mode ``0600``."""
    path = Path(raw_path).expanduser()
    if path.is_symlink():
        raise PermissionError(
            f"SCION_TRANSPORT_SYMLINK_FORBIDDEN: refusing to write token to symlink {path}."
        )
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token.strip() + "\n")
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    return path


# ---------------------------------------------------------------------------
# Minimal stdlib YAML subset parser for ~/.scion/context.yaml
# ---------------------------------------------------------------------------


def _strip_yaml_comment(raw: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(raw):
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#" and (idx == 0 or raw[idx - 1].isspace()):
                return raw[:idx].rstrip()
    return raw.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in ("null", "~", "Null", "NULL"):
        return None
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return json.loads(val)
        except ValueError:
            return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if val.startswith("{") and val.endswith("}"):
        return _parse_yaml_flow_map(val[1:-1])
    return val


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in inner:
        if in_quote:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            cur.append(ch)
        elif ch in ("{", "["):
            depth += 1
            cur.append(ch)
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(cur).strip()
            if part:
                items.append(part)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_yaml_flow_map(inner: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in _split_flow_items(inner):
        if ":" not in item:
            continue
        k_raw, v_raw = item.split(":", 1)
        k = str(_parse_yaml_scalar(k_raw) or "").strip()
        if k:
            out[k] = _parse_yaml_scalar(v_raw)
    return out


def _split_yaml_kv(line: str) -> tuple[str, str] | None:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == ":" and (idx + 1 == len(line) or line[idx + 1].isspace()):
                key = str(_parse_yaml_scalar(line[:idx]) or "").strip()
                val = line[idx + 1 :].strip()
                return (key, val) if key else None
    return None


def parse_scion_context_yaml(text: str) -> dict[str, Any]:
    """Parse the nested mapping subset used by ``~/.scion/context.yaml``."""
    root: dict[str, Any] = {}
    # stack of (indent, mapping)
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.lstrip("\ufeff").splitlines():
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()
        if stripped.startswith("- "):
            # Skip YAML sequence items (not used for hubs.<name>.transport)
            continue
        kv = _split_yaml_kv(stripped)
        if kv is None:
            continue
        key, val_str = kv
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not val_str:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_yaml_scalar(val_str)
    return root


def _explicit_path_error(var: str, path: Path, exc: BaseException | None = None) -> str:
    """Error text for an explicitly configured path override that cannot be used."""
    if exc is None or isinstance(exc, FileNotFoundError):
        problem = "does not exist"
    else:
        problem = f"cannot be read: {exc}"
    return (
        f"SCION_HUB_IAP_ERROR: `{var}` ({str(path)!r}) {problem}. Remediation: point "
        f"`{var}` to an existing readable file, unset it, or run `oase-bridge iap-login`."
    )


def is_transport_error(exc: BaseException) -> bool:
    """Return True when ``exc`` reports an IAP / transport-auth failure from this module."""
    text = str(exc)
    return any(
        marker in text
        for marker in ("SCION_HUB_IAP_ERROR", "SCION_TRANSPORT_", "SCION_IAP_")
    )


def load_context_hub_transport(
    hub_url: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Look up ``hubs.<name>.transport`` in ``~/.scion/context.yaml`` for ``hub_url``."""
    env_map = os.environ if env is None else env
    ctx_path = scion_context_path(env_map)
    explicit = bool((env_map.get(ENV_CONTEXT_PATH) or "").strip())
    if explicit:
        # An explicitly configured context file must exist and be readable: fail closed
        # naming the variable instead of silently running without transport auth.
        try:
            _check_regular_no_symlink(ctx_path, what=ENV_CONTEXT_PATH)
            ctx_text = ctx_path.read_text(encoding="utf-8-sig")
        except PermissionError as exc:
            if is_transport_error(exc):
                raise
            raise RuntimeError(
                _explicit_path_error(ENV_CONTEXT_PATH, ctx_path, exc)
            ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                _explicit_path_error(ENV_CONTEXT_PATH, ctx_path, exc)
            ) from exc
    else:
        try:
            if not ctx_path.is_file() or ctx_path.is_symlink():
                return None
            ctx_text = ctx_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return None
    parsed = parse_scion_context_yaml(ctx_text)
    hubs = parsed.get("hubs")
    if not isinstance(hubs, dict):
        return None

    target_origin = normalize_origin(hub_url)
    active_name = str(
        parsed.get("current_hub")
        or parsed.get("currentHub")
        or parsed.get("active_hub")
        or parsed.get("default_hub")
        or ""
    ).strip()

    matched_name = ""
    matched_entry: dict[str, Any] | None = None
    for name, entry in hubs.items():
        if not isinstance(entry, dict):
            continue
        ep = str(
            entry.get("endpoint")
            or entry.get("url")
            or entry.get("hub_endpoint")
            or entry.get("hubEndpoint")
            or ""
        ).strip()
        if target_origin and normalize_origin(ep) == target_origin:
            matched_name = str(name)
            matched_entry = entry
            break
    if (
        matched_entry is None
        and active_name
        and isinstance(hubs.get(active_name), dict)
    ):
        candidate = hubs[active_name]
        ep = str(
            candidate.get("endpoint")
            or candidate.get("url")
            or candidate.get("hub_endpoint")
            or candidate.get("hubEndpoint")
            or ""
        ).strip()
        if not ep or not target_origin or normalize_origin(ep) == target_origin:
            matched_name = active_name
            matched_entry = candidate
    if matched_entry is None:
        return None

    transport = matched_entry.get("transport")
    if not isinstance(transport, dict):
        return None
    raw_mode = transport.get("mode")
    mode = _normalize_mode(
        "" if raw_mode is None else str(raw_mode),
        source=f"{ctx_path} hubs.{matched_name}.transport.mode",
    )
    if not mode:
        return None
    return {
        "hub_name": matched_name,
        "mode": mode,
        "audience": str(transport.get("audience") or "").strip(),
        "token_file": str(
            transport.get("token_file") or transport.get("tokenFile") or ""
        ).strip(),
        "source": f"context_yaml:{ctx_path}#hubs.{matched_name}.transport",
    }


# ---------------------------------------------------------------------------
# Stored & env user-identity OAuth refresh credentials (programmaticClients)
# ---------------------------------------------------------------------------


def _load_iap_credentials_store(path: Path) -> dict[str, Any]:
    try:
        exists = path.exists() or path.is_symlink()
    except PermissionError as exc:
        raise PermissionError(
            _explicit_path_error(ENV_IAP_CREDENTIALS_PATH, path, exc)
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            _explicit_path_error(ENV_IAP_CREDENTIALS_PATH, path, exc)
        ) from exc
    if not exists:
        return {"version": 1, "hubs": {}}
    _check_regular_no_symlink(path, what=ENV_IAP_CREDENTIALS_PATH)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(
            f"SCION_IAP_CREDENTIALS_INVALID: cannot read/parse {ENV_IAP_CREDENTIALS_PATH} ({path}): {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise ValueError(
            f"SCION_IAP_CREDENTIALS_INVALID: expected JSON object in {path}"
        )
    hubs = loaded.get("hubs")
    if not isinstance(hubs, dict):
        loaded["hubs"] = {}
    return loaded


def _save_iap_credentials_store(path: Path, data: Mapping[str, Any]) -> None:
    if path.is_symlink():
        raise PermissionError(
            f"SCION_TRANSPORT_SYMLINK_FORBIDDEN: refusing to write credentials to symlink {path}."
        )
    _fw.write_private_json(path, data, migrate_legacy_oase_parent=True)


def _find_stored_iap_entry(
    hub_url: str, env: Mapping[str, str]
) -> tuple[Path, str, dict[str, Any]] | None:
    path = iap_credentials_path(env)
    explicit = bool((env.get(ENV_IAP_CREDENTIALS_PATH) or "").strip())
    try:
        exists = path.exists() or path.is_symlink()
    except OSError as exc:
        if explicit:
            raise RuntimeError(
                _explicit_path_error(ENV_IAP_CREDENTIALS_PATH, path, exc)
            ) from exc
        return None
    if not exists:
        if explicit:
            # Explicit override pointing at a missing (or unreachable) file: fail closed.
            # `oase-bridge iap-login` creates the file through _load_iap_credentials_store.
            raise RuntimeError(_explicit_path_error(ENV_IAP_CREDENTIALS_PATH, path))
        return None
    store = _load_iap_credentials_store(path)
    hubs = store.get("hubs") or {}
    if not isinstance(hubs, dict):
        return None
    norm_hub = hub_url.strip().rstrip("/")
    target_origin = normalize_origin(hub_url)
    if norm_hub and isinstance(hubs.get(norm_hub), dict):
        return path, norm_hub, dict(hubs[norm_hub])
    if target_origin and isinstance(hubs.get(target_origin), dict):
        return path, target_origin, dict(hubs[target_origin])
    if target_origin:
        for key, entry in hubs.items():
            if key in ("*", "default") or not isinstance(entry, dict):
                continue
            if normalize_origin(key) == target_origin:
                return path, key, dict(entry)
    for fallback_key in ("*", "default"):
        if isinstance(hubs.get(fallback_key), dict):
            return path, fallback_key, dict(hubs[fallback_key])
    return None


def exchange_oauth_refresh_token(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    token_url: str = GOOGLE_TOKEN_URL,
    urlopen: Callable[..., Any] = _default_oauth_urlopen,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Mint a fresh Google OIDC ID token using a Desktop OAuth refresh token."""
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    eff_timeout = _timeouts.get("auth_token_s") if timeout is None else timeout
    try:
        with urlopen(req, timeout=eff_timeout) as resp:
            raw = resp.read(1 << 20).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        err_desc = _summarize_oauth_error(err_body)
        raise RuntimeError(
            f"SCION_IAP_OAUTH_REFRESH_FAILED: Google OAuth token refresh failed with HTTP {exc.code}"
            f"{f' ({err_desc})' if err_desc else ''}. "
            "Remediation: run `oase-bridge iap-login` to re-authenticate."
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"SCION_IAP_OAUTH_REFRESH_FAILED: network error contacting Google OAuth token endpoint: "
            f"{getattr(exc, 'reason', None) or exc}. "
            "Remediation: verify HTTPS access to `oauth2.googleapis.com` (add it to Allowed domains in Science Workbench)."
        ) from exc

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            "SCION_IAP_OAUTH_REFRESH_FAILED: OAuth token endpoint returned non-JSON response."
        ) from exc
    if not isinstance(parsed, dict) or not str(parsed.get("id_token") or "").strip():
        raise RuntimeError(
            "SCION_IAP_OAUTH_REFRESH_FAILED: OAuth token response did not contain `id_token`. "
            "Remediation: re-run `oase-bridge iap-login` (ensure scopes include `openid email`)."
        )
    return parsed


def _summarize_oauth_error(raw_body: str) -> str:
    try:
        obj = json.loads(raw_body)
        if isinstance(obj, dict):
            code = str(obj.get("error") or "").strip()
            desc = str(obj.get("error_description") or "").strip()
            if code and desc:
                return f"{code}: {desc}"
            return code or desc
    except ValueError:
        pass
    return ""


def _verified_mirror_token_file(mirror_token_file: str, expected_token: str) -> str:
    """Return ``mirror_token_file`` only when confirmed on disk to hold ``expected_token``."""
    raw = str(mirror_token_file or "").strip()
    if not raw:
        return ""
    try:
        existing_tok, _ = read_token_file(raw)
        if existing_tok == expected_token:
            return raw
    except (OSError, ValueError):
        pass
    try:
        write_private_token_file(raw, expected_token)
        return raw
    except OSError:
        return ""


def _resolve_oauth_refresh_token(
    *,
    hub_url: str,
    mode: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    source: str,
    store_path: Path | None = None,
    store_key: str = "",
    cached_id_token: str = "",
    cached_exp: float | None = None,
    cached_email: str = "",
    mirror_token_file: str = "",
    urlopen: Callable[..., Any] = _default_oauth_urlopen,
    now_wall: Callable[[], float] = time.time,
) -> TransportResolution:
    now = now_wall()
    key_prefix = f"oauth:{store_key or normalize_origin(hub_url)}:{client_id}"
    rt_digest = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()[:16]
    mem_key = f"{key_prefix}:{rt_digest}"

    with _STATE_LOCK:
        # 1. Check in-memory cache first
        mem = _MEMORY_TOKEN_CACHE.get(mem_key)
        if mem is not None:
            m_tok, m_exp, m_email, m_mirror = mem
            if m_exp is not None and m_exp > now + REFRESH_BUFFER_S:
                effective_mirror = (
                    m_mirror if (m_mirror and m_mirror == mirror_token_file) else ""
                )
                return TransportResolution(
                    active=True,
                    mode=mode,
                    header_name=TRANSPORT_HEADER_BY_MODE[mode],
                    token=m_tok,
                    source=source,
                    audience=client_id,
                    email=m_email,
                    expires_at=m_exp,
                    token_file=effective_mirror,
                )

        # 2. Check on-disk cached id_token if present and fresh
        if cached_id_token:
            clean_cached = _validate_token_value(
                cached_id_token,
                source=(
                    f"{store_path}[{store_key}].id_token"
                    if store_path is not None and store_key
                    else source
                ),
            )
            eff_exp = (
                cached_exp
                if cached_exp is not None
                else jwt_expiry_timestamp(clean_cached)
            )
            if eff_exp is not None and eff_exp > now + REFRESH_BUFFER_S:
                claims = parse_jwt_claims(clean_cached)
                email = str(claims.get("email") or cached_email or "").strip()
                effective_mirror = _verified_mirror_token_file(
                    mirror_token_file, clean_cached
                )
                _MEMORY_TOKEN_CACHE[mem_key] = (
                    clean_cached,
                    eff_exp,
                    email,
                    effective_mirror,
                )
                return TransportResolution(
                    active=True,
                    mode=mode,
                    header_name=TRANSPORT_HEADER_BY_MODE[mode],
                    token=clean_cached,
                    source=source,
                    audience=client_id,
                    email=email,
                    expires_at=eff_exp,
                    token_file=effective_mirror,
                )

        # 3. Mint fresh ID token via refresh_token
        resp = exchange_oauth_refresh_token(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            urlopen=urlopen,
        )
        new_id_token = _validate_token_value(
            str(resp["id_token"]), source="oauth2.googleapis.com"
        )
        exp_ts = jwt_expiry_timestamp(new_id_token)
        if exp_ts is None:
            expires_in = resp.get("expires_in", 3600)
            if isinstance(expires_in, bool):
                exp_ts = now + 3600.0
            else:
                try:
                    exp_ts = now + max(60, int(expires_in))
                except (TypeError, ValueError):
                    exp_ts = now + 3600.0
        claims = parse_jwt_claims(new_id_token)
        email = str(claims.get("email") or cached_email or "").strip()
        new_refresh = str(resp.get("refresh_token") or refresh_token).strip()

        effective_mirror = ""
        if mirror_token_file:
            try:
                write_private_token_file(mirror_token_file, new_id_token)
                effective_mirror = mirror_token_file
            except OSError:
                pass

        _MEMORY_TOKEN_CACHE[mem_key] = (new_id_token, exp_ts, email, effective_mirror)

        persisted_new_refresh = False
        if store_path is not None and store_key:
            try:
                store = _load_iap_credentials_store(store_path)
                hubs = store.setdefault("hubs", {})
                entry = dict(hubs.get(store_key) or {})
                preserved_mode = str(entry.get("mode") or "").strip() or mode
                entry.update(
                    {
                        "mode": preserved_mode,
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "refresh_token": new_refresh,
                        "id_token": new_id_token,
                        "expires_at": _iso_from_ts(exp_ts),
                        "email": email,
                        "updated_at": _iso_from_ts(now),
                    }
                )
                hubs[store_key] = entry
                _save_iap_credentials_store(store_path, store)
                persisted_new_refresh = True
            except OSError:
                pass
        if persisted_new_refresh and new_refresh != refresh_token:
            new_rt_digest = hashlib.sha256(new_refresh.encode("utf-8")).hexdigest()[:16]
            _MEMORY_TOKEN_CACHE[f"{key_prefix}:{new_rt_digest}"] = (
                new_id_token,
                exp_ts,
                email,
                effective_mirror,
            )

        return TransportResolution(
            active=True,
            mode=mode,
            header_name=TRANSPORT_HEADER_BY_MODE[mode],
            token=new_id_token,
            source=source,
            audience=client_id,
            email=email,
            expires_at=exp_ts,
            token_file=effective_mirror,
        )


# ---------------------------------------------------------------------------
# ADC / GCE metadata OIDC minting (for context.yaml / SCION_TRANSPORT_AUDIENCE)
# ---------------------------------------------------------------------------


def _adc_is_file(p: Path, *, origin: str) -> bool:
    """``Path.is_file()`` that reports an inaccessible location naming ``origin``."""
    try:
        return p.is_file()
    except OSError as exc:
        raise RuntimeError(
            f"SCION_HUB_IAP_ERROR: cannot access Application Default Credentials file "
            f"{str(p)!r} (from `{origin}`): {exc}. Remediation: fix its permissions, "
            f"correct or unset `{origin}`, or run `oase-bridge iap-login`."
        ) from exc


def _adc_file_path(env: Mapping[str, str]) -> Path | None:
    gac = (env.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if gac:
        p = Path(gac).expanduser()
        if not _adc_is_file(p, origin="GOOGLE_APPLICATION_CREDENTIALS"):
            raise RuntimeError(
                f"SCION_HUB_IAP_ERROR: `GOOGLE_APPLICATION_CREDENTIALS` ({gac!r}) does not "
                "exist or is not a regular file. Remediation: point "
                "`GOOGLE_APPLICATION_CREDENTIALS` to a valid ADC JSON file, unset it, or "
                "run `oase-bridge iap-login`."
            )
        return p
    cloudsdk_cfg = (env.get("CLOUDSDK_CONFIG") or "").strip()
    adc_name = "application_default_credentials.json"
    candidates: list[tuple[Path, str]] = []
    if cloudsdk_cfg:
        candidates.append(
            (Path(cloudsdk_cfg).expanduser() / adc_name, "CLOUDSDK_CONFIG")
        )
    else:
        if _is_windows():
            appdata = (env.get("APPDATA") or "").strip()
            if appdata:
                candidates.append((Path(appdata) / "gcloud" / adc_name, "APPDATA"))
        candidates.append(
            (Path(_home_dir(env)) / ".config" / "gcloud" / adc_name, "HOME")
        )
    for cand, origin in candidates:
        if _adc_is_file(cand, origin=origin):
            return cand
    return None


def _read_adc_file(adc_path: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Read and parse an ADC JSON file, failing closed on unreadable, corrupt, or non-object files."""
    if (env.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip():
        origin = "`GOOGLE_APPLICATION_CREDENTIALS`"
        remedy = "fix or unset `GOOGLE_APPLICATION_CREDENTIALS`, or run `oase-bridge iap-login`."
    elif (env.get("CLOUDSDK_CONFIG") or "").strip():
        origin = "`CLOUDSDK_CONFIG`"
        remedy = "fix or unset `CLOUDSDK_CONFIG`, or run `oase-bridge iap-login`."
    else:
        origin = "Application Default Credentials"
        remedy = "re-run `gcloud auth application-default login` or run `oase-bridge iap-login`."
    try:
        raw = adc_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(
            f"SCION_HUB_IAP_ERROR: cannot read/parse {origin} file {str(adc_path)!r}: {exc}. "
            f"Remediation: {remedy}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"SCION_HUB_IAP_ERROR: {origin} file {str(adc_path)!r} must contain a JSON object. "
            f"Remediation: {remedy}"
        )
    return data


def _resolve_gcloud_bin(env: Mapping[str, str]) -> str | None:
    """Resolve the gcloud executable (honors ``GCLOUD_BIN``, ``~/.local/bin``, and ``gcloud.cmd`` on Windows)."""
    explicit = (env.get("GCLOUD_BIN") or "").strip()
    raw_path = env["PATH"] if "PATH" in env else os.environ.get("PATH", "")
    local_bin = os.path.join(_home_dir(env), ".local", "bin")
    parts = [p for p in str(raw_path or "").split(os.pathsep) if p]
    if local_bin and local_bin not in parts:
        parts.insert(0, local_bin)
    search_path = os.pathsep.join(parts)
    if explicit:
        return shutil.which(explicit, path=search_path)
    return shutil.which("gcloud", path=search_path)


def _mint_oidc_via_adc_or_metadata(
    *,
    audience: str,
    mode: str,
    source: str,
    env: Mapping[str, str],
    now_wall: Callable[[], float] = time.time,
    metadata_urlopen: Callable[..., Any] = _default_metadata_urlopen,
) -> TransportResolution:
    now = now_wall()
    adc_path = _adc_file_path(env)
    gcloud_override = (env.get("GCLOUD_BIN") or "").strip()
    # Include the ADC file's mtime and size so replacing it in place (for example
    # switching the impersonated service account) does not keep serving the old token.
    adc_sig = ""
    if adc_path is not None:
        try:
            adc_st = adc_path.stat()
            adc_sig = f"{adc_st.st_mtime_ns}:{adc_st.st_size}"
        except OSError:
            adc_sig = ""
    mem_key = f"adc_meta:{mode}:{audience}:{adc_path or ''}:{adc_sig}:{gcloud_override}"
    with _STATE_LOCK:
        mem = _MEMORY_TOKEN_CACHE.get(mem_key)
        if mem is not None:
            m_tok, m_exp, m_email, _m_mirror = mem
            if m_exp is not None and m_exp > now + REFRESH_BUFFER_S:
                return TransportResolution(
                    active=True,
                    mode=mode,
                    header_name=TRANSPORT_HEADER_BY_MODE[mode],
                    token=m_tok,
                    source=source,
                    audience=audience,
                    email=m_email,
                    expires_at=m_exp,
                )

        if adc_path is not None:
            adc_data = _read_adc_file(adc_path, env)
            adc_type = str(adc_data.get("type") or "").strip()
            if adc_type == "authorized_user":
                raise RuntimeError(
                    "SCION_HUB_IAP_ERROR: Application Default Credentials at "
                    f"{adc_path} are plain `authorized_user` credentials, which cannot mint "
                    f"audience-scoped Google OIDC ID tokens for IAP audience {audience!r}. "
                    "Remediation: run `oase-bridge iap-login` (recommended — preserves your user "
                    "identity via a Desktop OAuth client allowlisted in IAP `programmaticClients`), "
                    "or configure service-account impersonation "
                    "(`gcloud auth application-default login --impersonate-service-account=<SA>` or "
                    "`SCION_TRANSPORT_TOKEN_FILE`)."
                )
            gcloud_bin = _resolve_gcloud_bin(env)
            if gcloud_bin is None:
                if gcloud_override:
                    raise RuntimeError(
                        f"SCION_HUB_IAP_ERROR: `GCLOUD_BIN` ({gcloud_override!r}) was not found or "
                        f"is not executable while minting an OIDC transport token for audience "
                        f"{audience!r}. Remediation: point `GCLOUD_BIN` to a valid `gcloud` "
                        "executable (e.g. `gcloud.cmd` on Windows), unset it, or run `oase-bridge iap-login`."
                    )
                raise RuntimeError(
                    "SCION_HUB_IAP_ERROR: `gcloud` CLI is not installed to mint an OIDC transport token "
                    f"for audience {audience!r}. Remediation: run `oase-bridge iap-login`, set "
                    "`SCION_TRANSPORT_TOKEN_FILE`, or install `gcloud`."
                )
            cmd = [
                gcloud_bin,
                "auth",
                "print-identity-token",
                f"--audiences={audience}",
            ]
            if adc_type == "impersonated_service_account":
                impersonation_url = str(
                    adc_data.get("service_account_impersonation_url") or ""
                )
                # Extract SA email from .../serviceAccounts/<email>:generateAccessToken
                sa_email = ""
                if "/serviceAccounts/" in impersonation_url:
                    sa_part = impersonation_url.split("/serviceAccounts/", 1)[1]
                    sa_email = sa_part.split(":", 1)[0].strip()
                if sa_email:
                    cmd.append(f"--impersonate-service-account={sa_email}")
                    cmd.append("--include-email")
            proc_env = dict(env)
            if (
                adc_type == "service_account"
                and "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in proc_env
            ):
                proc_env["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = str(adc_path)
            try:
                proc = subprocess.run(
                    cmd,
                    env=proc_env,
                    capture_output=True,
                    text=True,
                    timeout=_timeouts.get("auth_token_s"),
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(
                    f"SCION_HUB_IAP_ERROR: could not invoke `gcloud` ({gcloud_bin!r}) to mint an "
                    f"OIDC transport token for audience {audience!r}: {exc}. "
                    "Remediation: check `GCLOUD_BIN`, run `oase-bridge iap-login`, or set "
                    "`SCION_TRANSPORT_TOKEN_FILE`."
                ) from exc
            if proc.returncode != 0 or not proc.stdout.strip():
                sa_hint = (
                    " (for service-account JSON keys, ensure `gcloud auth activate-service-account` "
                    "or `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE` is configured)"
                    if adc_type == "service_account"
                    else ""
                )
                raise RuntimeError(
                    f"SCION_HUB_IAP_ERROR: failed to mint OIDC transport token via `gcloud` "
                    f"(exit {proc.returncode}): {proc.stderr.strip()}{sa_hint}. "
                    "Remediation: run `oase-bridge iap-login` or set `SCION_TRANSPORT_TOKEN_FILE`."
                )
            tok = _validate_token_value(
                proc.stdout, source="gcloud auth print-identity-token"
            )
            raw_exp = jwt_expiry_timestamp(tok)
            exp_ts = (now + 3600.0) if raw_exp is None else raw_exp
            email = str(parse_jwt_claims(tok).get("email") or "").strip()
            _MEMORY_TOKEN_CACHE[mem_key] = (tok, exp_ts, email, "")
            return TransportResolution(
                active=True,
                mode=mode,
                header_name=TRANSPORT_HEADER_BY_MODE[mode],
                token=tok,
                source=f"{source}:adc",
                audience=audience,
                email=email,
                expires_at=exp_ts,
            )

        # Fallback: GCE metadata server (only when no ADC file is configured)
        meta_url = (
            f"{GCE_METADATA_IDENTITY_URL}?"
            f"{urllib.parse.urlencode({'audience': audience, 'format': 'full'})}"
        )
        req = urllib.request.Request(
            meta_url,
            headers={"Metadata-Flavor": "Google"},
            method="GET",
        )
        try:
            with metadata_urlopen(req, timeout=5.0) as resp:
                raw_tok = resp.read(65536).decode("utf-8-sig", errors="replace").strip()
        except Exception as exc:
            raise RuntimeError(
                f"SCION_HUB_IAP_ERROR: transport mode {mode!r} is configured for audience {audience!r} "
                f"({source}), but no transport token source is available (no token file, no OAuth "
                f"refresh credentials, no service-account ADC, and GCE metadata server unreachable: {exc}). "
                "Remediation: run `oase-bridge iap-login` or set `SCION_TRANSPORT_TOKEN_FILE`."
            ) from exc
        if not raw_tok:
            raise RuntimeError(
                f"SCION_HUB_IAP_ERROR: GCE metadata server returned an empty identity token for audience {audience!r}."
            )
        tok = _validate_token_value(raw_tok, source="gce_metadata")
        raw_exp = jwt_expiry_timestamp(tok)
        exp_ts = (now + 3600.0) if raw_exp is None else raw_exp
        email = str(parse_jwt_claims(tok).get("email") or "").strip()
        _MEMORY_TOKEN_CACHE[mem_key] = (tok, exp_ts, email, "")
        return TransportResolution(
            active=True,
            mode=mode,
            header_name=TRANSPORT_HEADER_BY_MODE[mode],
            token=tok,
            source=f"{source}:gce_metadata",
            audience=audience,
            email=email,
            expires_at=exp_ts,
        )


# ---------------------------------------------------------------------------
# Primary transport resolver
# ---------------------------------------------------------------------------


def _select_freshest_token(
    file_tok: tuple[str, float | None] | None,
    env_tok: tuple[str, float | None] | None,
    *,
    file_source: str = "env:SCION_TRANSPORT_TOKEN_FILE",
) -> tuple[str, float | None, str]:
    """Select between token-file and env-var tokens (later expiry wins, matching scion)."""
    if file_tok and not env_tok:
        return file_tok[0], file_tok[1], file_source
    if env_tok and not file_tok:
        return env_tok[0], env_tok[1], "env:SCION_TRANSPORT_TOKEN"
    assert file_tok is not None and env_tok is not None
    f_val, f_exp = file_tok
    e_val, e_exp = env_tok
    if e_exp is not None and (f_exp is None or e_exp > f_exp):
        return e_val, e_exp, "env:SCION_TRANSPORT_TOKEN"
    return f_val, f_exp, file_source


def _is_matching_stored_iap_login(
    stored: tuple[Path, str, dict[str, Any]] | None,
    *,
    env_cid: str,
    env_csec: str,
    env_rtok: str,
) -> bool:
    """Return True when partial env client ID/secret matches a complete stored iap-login entry."""
    if env_rtok or not env_cid or stored is None:
        return False
    _path, _key, entry = stored
    st_cid = str(entry.get("client_id") or "").strip()
    st_csec = str(entry.get("client_secret") or "").strip()
    st_rtok = str(entry.get("refresh_token") or "").strip()
    if not (st_cid and st_csec and st_rtok):
        return False
    if st_cid != env_cid:
        return False
    if env_csec and st_csec != env_csec:
        return False
    return True


def is_transport_configured(
    hub_url: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when any IAP / Cloud Run transport auth source or override is configured."""
    env_map = os.environ if env is None else env
    raw_mode = (env_map.get(ENV_TRANSPORT_MODE) or "").strip().lower()
    if raw_mode == "none":
        return False
    if raw_mode:
        return True
    if (
        (env_map.get(ENV_IAP_CLIENT_ID) or "").strip()
        or (env_map.get(ENV_IAP_CLIENT_SECRET) or "").strip()
        or (env_map.get(ENV_IAP_REFRESH_TOKEN) or "").strip()
    ):
        return True
    try:
        if _find_stored_iap_entry(hub_url, env_map) is not None:
            return True
    except Exception:
        return True
    try:
        if load_context_hub_transport(hub_url, env_map) is not None:
            return True
    except Exception:
        return True
    return False


def resolve_transport_for_url(
    url: str,
    env: Mapping[str, str] | None = None,
    *,
    oauth_urlopen: Callable[..., Any] | None = None,
    metadata_urlopen: Callable[..., Any] | None = None,
    now_wall: Callable[[], float] = time.time,
    mint_from_audience: bool = True,
) -> TransportResolution:
    """Resolve outer transport-layer credentials for a Hub request URL.

    With ``mint_from_audience=False`` the audience tier is validated but no token is
    minted: the result is active with an empty ``token``. Use this when delegating to
    the ``scion`` CLI, which mints its own token from the same audience settings.
    """
    parsed = urllib.parse.urlsplit(str(url or ""))
    host = (parsed.hostname or "").lower()
    if (
        (parsed.scheme or "").lower() != "https"
        or not host
        or host in _EXCLUDED_TRANSPORT_HOSTS
    ):
        return TransportResolution(active=False)

    eff_oauth_urlopen = (
        _default_oauth_urlopen if oauth_urlopen is None else oauth_urlopen
    )
    eff_metadata_urlopen = (
        _default_metadata_urlopen if metadata_urlopen is None else metadata_urlopen
    )

    env_map = os.environ if env is None else env
    raw_env_mode = (env_map.get(ENV_TRANSPORT_MODE) or "").strip().lower()
    if raw_env_mode == "none":
        return TransportResolution(active=False)
    env_mode = _normalize_mode(raw_env_mode, source=f"env:{ENV_TRANSPORT_MODE}")

    ctx_cfg = load_context_hub_transport(url, env_map)
    ctx_mode = ctx_cfg["mode"] if ctx_cfg else ""
    effective_mode = env_mode or ctx_mode

    token_file_raw = (env_map.get(ENV_TRANSPORT_TOKEN_FILE) or "").strip()
    token_file_source = f"env:{ENV_TRANSPORT_TOKEN_FILE}"
    if not token_file_raw and ctx_cfg and ctx_cfg.get("token_file"):
        token_file_raw = ctx_cfg["token_file"]
        token_file_source = ctx_cfg["source"]
    env_token_raw = (env_map.get(ENV_TRANSPORT_TOKEN) or "").strip()

    # 1. Explicit SCION_TRANSPORT_TOKEN_FILE / SCION_TRANSPORT_TOKEN (always wins when mode active)
    if (token_file_raw or env_token_raw) and effective_mode:
        file_pair: tuple[str, float | None] | None = None
        env_pair: tuple[str, float | None] | None = None
        file_err: Exception | None = None
        if token_file_raw:
            try:
                file_pair = read_token_file(token_file_raw, now_wall=now_wall)
            except FileNotFoundError as exc:
                file_err = exc
        if env_token_raw:
            clean_env_tok = _validate_token_value(
                env_token_raw, source=f"env:{ENV_TRANSPORT_TOKEN}"
            )
            env_pair = (clean_env_tok, jwt_expiry_timestamp(clean_env_tok))
        if file_pair is None and env_pair is None:
            if file_err is not None:
                raise file_err
            return TransportResolution(active=False)
        chosen_tok, chosen_exp, chosen_src = _select_freshest_token(
            file_pair, env_pair, file_source=token_file_source
        )
        claims = parse_jwt_claims(chosen_tok)
        return TransportResolution(
            active=True,
            mode=effective_mode,
            header_name=TRANSPORT_HEADER_BY_MODE[effective_mode],
            token=chosen_tok,
            source=chosen_src,
            audience=str(claims.get("aud") or ""),
            email=str(claims.get("email") or ""),
            expires_at=chosen_exp,
            token_file=token_file_raw if chosen_src == token_file_source else "",
        )

    # 2a. User-identity OAuth refresh credentials via env (headless / Science Workbench)
    env_cid = (env_map.get(ENV_IAP_CLIENT_ID) or "").strip()
    env_csec = (env_map.get(ENV_IAP_CLIENT_SECRET) or "").strip()
    env_rtok = (env_map.get(ENV_IAP_REFRESH_TOKEN) or "").strip()
    stored = _find_stored_iap_entry(url, env_map)
    if env_cid or env_csec or env_rtok:
        if env_cid and env_csec and env_rtok:
            oauth_mode = effective_mode or "iap"
            return _resolve_oauth_refresh_token(
                hub_url=url,
                mode=oauth_mode,
                client_id=env_cid,
                client_secret=env_csec,
                refresh_token=env_rtok,
                source="env:SCION_IAP_REFRESH_TOKEN",
                urlopen=eff_oauth_urlopen,
                now_wall=now_wall,
            )
        if not _is_matching_stored_iap_login(
            stored, env_cid=env_cid, env_csec=env_csec, env_rtok=env_rtok
        ):
            raise ValueError(
                "SCION_TRANSPORT_CONFIG_ERROR: incomplete IAP OAuth env configuration; "
                "set all three of SCION_IAP_CLIENT_ID, SCION_IAP_CLIENT_SECRET, and "
                "SCION_IAP_REFRESH_TOKEN (or run `oase-bridge iap-login` for this client / unset them)."
            )

    # 2b. User-identity OAuth refresh credentials via `oase-bridge iap-login` store
    if stored is not None:
        store_path, store_key, entry = stored
        st_cid = str(entry.get("client_id") or "").strip()
        st_csec = str(entry.get("client_secret") or "").strip()
        st_rtok = str(entry.get("refresh_token") or "").strip()
        raw_entry_mode = entry.get("mode")
        st_mode = (
            effective_mode
            or _normalize_mode(
                "iap"
                if raw_entry_mode is None or raw_entry_mode == ""
                else str(raw_entry_mode),
                source=f"{store_path}[{store_key}].mode",
            )
            or "iap"
        )
        if st_cid and st_csec and st_rtok:
            return _resolve_oauth_refresh_token(
                hub_url=url,
                mode=st_mode,
                client_id=st_cid,
                client_secret=st_csec,
                refresh_token=st_rtok,
                source=f"iap_oauth:{store_path}",
                store_path=store_path,
                store_key=store_key,
                cached_id_token=str(entry.get("id_token") or "").strip(),
                cached_exp=_parse_iso_ts(entry.get("expires_at")),
                cached_email=str(entry.get("email") or "").strip(),
                mirror_token_file=str(entry.get("token_file") or "").strip(),
                urlopen=eff_oauth_urlopen,
                now_wall=now_wall,
            )
        raise ValueError(
            f"SCION_IAP_CREDENTIALS_INVALID: stored IAP credentials in {store_path} "
            f"[{store_key}] are incomplete; re-run `oase-bridge iap-login`."
        )

    # 3. SCION_TRANSPORT_AUDIENCE or ~/.scion/context.yaml audience -> ADC / GCE metadata
    audience = (env_map.get(ENV_TRANSPORT_AUDIENCE) or "").strip()
    aud_source = f"env:{ENV_TRANSPORT_AUDIENCE}"
    if not audience and ctx_cfg and ctx_cfg.get("audience"):
        audience = ctx_cfg["audience"]
        aud_source = ctx_cfg["source"]
    if not audience and effective_mode == "cloudrun_invoker":
        audience = normalize_origin(url)
        aud_source = f"env:{ENV_TRANSPORT_MODE}"

    if effective_mode and audience:
        if not mint_from_audience:
            # Validate ADC file, authorized_user guard, and explicit GCLOUD_BIN fail-closed
            # without spawning gcloud or contacting GCE metadata.
            adc_path = _adc_file_path(env_map)
            if adc_path is not None:
                adc_data = _read_adc_file(adc_path, env_map)
                if str(adc_data.get("type") or "").strip() == "authorized_user":
                    raise RuntimeError(
                        "SCION_HUB_IAP_ERROR: Application Default Credentials at "
                        f"{adc_path} are plain `authorized_user` credentials, which cannot mint "
                        f"audience-scoped Google OIDC ID tokens for IAP audience {audience!r}. "
                        "Remediation: run `oase-bridge iap-login` (recommended — preserves your user "
                        "identity via a Desktop OAuth client allowlisted in IAP `programmaticClients`), "
                        "or configure service-account impersonation "
                        "(`gcloud auth application-default login --impersonate-service-account=<SA>` or "
                        "`SCION_TRANSPORT_TOKEN_FILE`)."
                    )
                gcloud_override = (env_map.get("GCLOUD_BIN") or "").strip()
                if gcloud_override and _resolve_gcloud_bin(env_map) is None:
                    raise RuntimeError(
                        f"SCION_HUB_IAP_ERROR: `GCLOUD_BIN` ({gcloud_override!r}) was not found or "
                        f"is not executable while minting an OIDC transport token for audience "
                        f"{audience!r}. Remediation: point `GCLOUD_BIN` to a valid `gcloud` "
                        "executable (e.g. `gcloud.cmd` on Windows), unset it, or run `oase-bridge iap-login`."
                    )
            return TransportResolution(
                active=True,
                mode=effective_mode,
                header_name=TRANSPORT_HEADER_BY_MODE[effective_mode],
                source=aud_source,
                audience=audience,
            )
        return _mint_oidc_via_adc_or_metadata(
            audience=audience,
            mode=effective_mode,
            source=aud_source,
            env=env_map,
            now_wall=now_wall,
            metadata_urlopen=eff_metadata_urlopen,
        )

    if effective_mode:
        raise RuntimeError(
            f"SCION_HUB_IAP_ERROR: {ENV_TRANSPORT_MODE}={effective_mode!r} is set, but no transport "
            "credential source is configured. Remediation: run `oase-bridge iap-login`, set "
            "`SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN`, or set `SCION_TRANSPORT_AUDIENCE`."
        )

    return TransportResolution(active=False)


# ---------------------------------------------------------------------------
# IAP rejection detection & actionable error formatting
# ---------------------------------------------------------------------------


def detect_iap_response(
    status: int | None,
    headers: Mapping[str, str] | None,
    body: str | None,
) -> IapRejection | None:
    """Detect whether an HTTP response originated from Google Cloud IAP."""
    if status is None:
        return None
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    body_text = str(body or "")

    # Signal 1: Explicit IAP response header
    iap_hdr = hdrs.get("x-goog-iap-generated-response", "").strip().lower()
    if iap_hdr and iap_hdr not in ("false", "0"):
        if status in (301, 302, 303, 307, 308) or status >= 400:
            loc_origin = _redirect_origin_if_accounts_google(hdrs.get("location", ""))
            return IapRejection(
                reason="X-Goog-IAP-Generated-Response",
                redirect_origin=loc_origin,
                status=int(status),
            )

    # Signal 2: Plain-text IAP credential rejection on 401/403
    if status in (401, 403) and "invalid iap credentials" in body_text[:1024].lower():
        return IapRejection(
            reason="Invalid IAP credentials",
            status=int(status),
        )

    # Signal 3: Redirect to accounts.google.com (never expose query string)
    if status in (301, 302, 303, 307, 308):
        loc_origin = _redirect_origin_if_accounts_google(hdrs.get("location", ""))
        if loc_origin:
            return IapRejection(
                reason=f"redirect to {loc_origin}",
                redirect_origin=loc_origin,
                status=int(status),
            )

    return None


def _redirect_origin_if_accounts_google(location: str) -> str:
    raw = str(location or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host == "accounts.google.com" or host.endswith(".accounts.google.com"):
        scheme = (parsed.scheme or "https").lower()
        return f"{scheme}://{host}"
    return ""


def format_iap_error(
    url: str,
    method: str,
    rejection: IapRejection,
    *,
    body: str = "",
    transport_sent: bool = False,
    transport_mode: str = "",
    transport_source: str = "",
) -> str:
    """Format an actionable, secret-free error message for an IAP rejection."""
    snippet = " ".join(str(body or "")[:240].split())
    detail = f" ({rejection.reason})"
    if (
        snippet
        and rejection.reason != "Invalid IAP credentials"
        and not snippet.lstrip().startswith("<")
    ):
        detail = f" ({rejection.reason}: {snippet})"
    elif snippet and "invalid iap credentials" in snippet.lower():
        detail = f" ({snippet})"

    if transport_sent:
        src_desc = f"mode={transport_mode or 'iap'}"
        if transport_source:
            src_desc += f", source={transport_source}"
        return (
            f"SCION_HUB_IAP_ERROR: Identity-Aware Proxy (IAP) rejected the transport token on "
            f"{method} {url} with HTTP {rejection.status}{detail} [{src_desc}]. "
            "Remediation: refresh your IAP credential (`oase-bridge iap-login` or update "
            "`SCION_TRANSPORT_TOKEN_FILE`), verify the OAuth client ID is allowlisted in IAP "
            "`accessSettings.oauthSettings.programmaticClients` (or matches the IAP OAuth client ID "
            "for service-account impersonation), and verify the caller has "
            "`roles/iap.httpsResourceAccessor`. "
            f"Docs: {IAP_DOCS_URL} and {SCION_IAP_DOCS_URL}"
        )

    return (
        f"SCION_HUB_IAP_ERROR: Hub {url} appears to be behind Identity-Aware Proxy (IAP) "
        f"({method} returned HTTP {rejection.status}{detail}), and no IAP transport credential was sent. "
        "Remediation: configure IAP transport — either run `oase-bridge iap-login` with a Desktop "
        "OAuth client allowlisted in IAP `accessSettings.oauthSettings.programmaticClients` "
        "(recommended, preserves your user identity), or export `SCION_TRANSPORT_MODE=iap` with "
        "`SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN` (see surface-bridge README "
        '"IAP-Protected Hub" section). '
        f"Docs: {IAP_DOCS_URL} and {SCION_IAP_DOCS_URL}"
    )


# ---------------------------------------------------------------------------
# Diagnostics for `oase-bridge doctor`
# ---------------------------------------------------------------------------


def describe_transport_status(
    hub_url: str,
    env: Mapping[str, str] | None = None,
    *,
    now_wall: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Return a secret-free diagnostic summary of IAP / Cloud Run transport config."""
    env_map = os.environ if env is None else env
    raw_mode = (env_map.get(ENV_TRANSPORT_MODE) or "").strip().lower()
    if raw_mode == "none":
        return {"configured": False, "mode": "none", "ok": True}

    summary: dict[str, Any] = {"configured": False, "ok": True}
    try:
        env_mode = _normalize_mode(raw_mode, source=f"env:{ENV_TRANSPORT_MODE}")
    except ValueError as exc:
        return {"configured": True, "ok": False, "error": str(exc)}

    ctx_cfg = None
    try:
        ctx_cfg = load_context_hub_transport(hub_url, env_map)
    except Exception as exc:
        return {"configured": True, "ok": False, "error": str(exc)}

    effective_mode = env_mode or (ctx_cfg["mode"] if ctx_cfg else "")
    token_file = (env_map.get(ENV_TRANSPORT_TOKEN_FILE) or "").strip()
    token_file_source = f"env:{ENV_TRANSPORT_TOKEN_FILE}"
    if not token_file and ctx_cfg and ctx_cfg.get("token_file"):
        token_file = ctx_cfg["token_file"]
        token_file_source = ctx_cfg["source"]
    env_token = (env_map.get(ENV_TRANSPORT_TOKEN) or "").strip()

    now = now_wall()

    if (token_file or env_token) and effective_mode:
        summary["configured"] = True
        summary["mode"] = effective_mode
        summary["header"] = TRANSPORT_HEADER_BY_MODE[effective_mode]
        file_pair: tuple[str, float | None] | None = None
        env_pair: tuple[str, float | None] | None = None
        file_err: Exception | None = None
        if token_file:
            try:
                file_pair = read_token_file(token_file, now_wall=now_wall)
            except FileNotFoundError as exc:
                file_err = exc
            except Exception as exc:
                summary["ok"] = False
                summary["error"] = str(exc)
                return summary
        if env_token:
            try:
                clean_env_tok = _validate_token_value(
                    env_token, source=f"env:{ENV_TRANSPORT_TOKEN}"
                )
            except ValueError as exc:
                summary["ok"] = False
                summary["error"] = str(exc)
                return summary
            env_pair = (clean_env_tok, jwt_expiry_timestamp(clean_env_tok))
        if file_pair is None and env_pair is None:
            summary["ok"] = False
            summary["error"] = str(file_err or "Missing transport token.")
            return summary
        chosen_tok, chosen_exp, chosen_src = _select_freshest_token(
            file_pair, env_pair, file_source=token_file_source
        )
        if chosen_src == token_file_source and token_file:
            summary["token_file"] = token_file
        claims = parse_jwt_claims(chosen_tok)
        summary["source"] = chosen_src
        summary["email"] = claims.get("email") or None
        summary["audience"] = claims.get("aud") or None
        summary["expires_at"] = _iso_from_ts(chosen_exp)
        if chosen_exp is not None and chosen_exp <= now:
            summary["ok"] = False
            summary["expired"] = True
            summary["error"] = (
                f"Transport token ({chosen_src}) expired at {_iso_from_ts(chosen_exp)}."
            )
        else:
            summary["expired"] = False
        return summary

    # Stored `oase-bridge iap-login` credentials lookup (shared with env partial check)
    try:
        stored = _find_stored_iap_entry(hub_url, env_map)
    except Exception as exc:
        return {"configured": True, "ok": False, "error": str(exc)}

    # Env OAuth refresh credentials
    env_cid = (env_map.get(ENV_IAP_CLIENT_ID) or "").strip()
    env_csec = (env_map.get(ENV_IAP_CLIENT_SECRET) or "").strip()
    env_rtok = (env_map.get(ENV_IAP_REFRESH_TOKEN) or "").strip()
    if env_cid or env_csec or env_rtok:
        if env_cid and env_csec and env_rtok:
            summary["configured"] = True
            summary["mode"] = effective_mode or "iap"
            summary["header"] = TRANSPORT_HEADER_BY_MODE[summary["mode"]]
            summary["source"] = "env:SCION_IAP_REFRESH_TOKEN"
            summary["client_id"] = env_cid
            summary["auto_refresh"] = True
            return summary
        if not _is_matching_stored_iap_login(
            stored, env_cid=env_cid, env_csec=env_csec, env_rtok=env_rtok
        ):
            summary["configured"] = True
            summary["mode"] = effective_mode or "iap"
            summary["header"] = TRANSPORT_HEADER_BY_MODE[summary["mode"]]
            summary["source"] = "env:SCION_IAP_REFRESH_TOKEN"
            summary["client_id"] = env_cid or None
            summary["auto_refresh"] = False
            summary["ok"] = False
            summary["error"] = (
                "SCION_TRANSPORT_CONFIG_ERROR: incomplete IAP OAuth env configuration; "
                "set all three of SCION_IAP_CLIENT_ID, SCION_IAP_CLIENT_SECRET, and "
                "SCION_IAP_REFRESH_TOKEN (or run `oase-bridge iap-login` for this client / unset them)."
            )
            return summary

    # Stored `oase-bridge iap-login` credentials
    if stored is not None:
        store_path, store_key, entry = stored
        raw_entry_mode = entry.get("mode")
        try:
            mode = (
                effective_mode
                or _normalize_mode(
                    "iap"
                    if raw_entry_mode is None or raw_entry_mode == ""
                    else str(raw_entry_mode),
                    source=f"{store_path}[{store_key}].mode",
                )
                or "iap"
            )
        except ValueError as exc:
            return {"configured": True, "ok": False, "error": str(exc)}
        summary["configured"] = True
        summary["mode"] = mode
        summary["header"] = TRANSPORT_HEADER_BY_MODE[mode]
        summary["source"] = f"iap_oauth:{store_path}"
        summary["hub_key"] = store_key
        summary["client_id"] = entry.get("client_id") or None
        summary["email"] = entry.get("email") or None
        summary["cached_id_token_expires_at"] = entry.get("expires_at") or None
        summary["auto_refresh"] = bool(
            str(entry.get("client_id") or "").strip()
            and str(entry.get("client_secret") or "").strip()
            and str(entry.get("refresh_token") or "").strip()
        )
        if not summary["auto_refresh"]:
            summary["ok"] = False
            summary["error"] = (
                f"Stored IAP credentials in {store_path} are incomplete; re-run `oase-bridge iap-login`."
            )
        else:
            cached_tok = str(entry.get("id_token") or "").strip()
            if cached_tok:
                try:
                    _validate_token_value(
                        cached_tok, source=f"{store_path}[{store_key}].id_token"
                    )
                except ValueError as exc:
                    summary["ok"] = False
                    summary["error"] = str(exc)
        return summary

    # context.yaml / SCION_TRANSPORT_AUDIENCE
    audience = (env_map.get(ENV_TRANSPORT_AUDIENCE) or "").strip()
    if not audience and ctx_cfg:
        audience = ctx_cfg.get("audience", "")
    if effective_mode:
        summary["configured"] = True
        summary["mode"] = effective_mode
        summary["header"] = TRANSPORT_HEADER_BY_MODE[effective_mode]
        summary["source"] = (
            ctx_cfg["source"] if ctx_cfg else f"env:{ENV_TRANSPORT_MODE}"
        )
        summary["audience"] = audience or None
        if not audience and effective_mode == "iap":
            summary["ok"] = False
            summary["error"] = (
                "SCION_TRANSPORT_MODE=iap is set without a token file, token, OAuth login, or audience."
            )
        elif audience or effective_mode == "cloudrun_invoker":
            try:
                adc_path = _adc_file_path(env_map)
            except RuntimeError as exc:
                summary["ok"] = False
                summary["error"] = str(exc)
                return summary
            if adc_path is not None:
                try:
                    adc_data = _read_adc_file(adc_path, env_map)
                except RuntimeError as exc:
                    summary["ok"] = False
                    summary["error"] = str(exc)
                    return summary
                if str(adc_data.get("type") or "").strip() == "authorized_user":
                    summary["ok"] = False
                    summary["error"] = (
                        f"Plain authorized_user ADC at {adc_path} cannot mint audience-scoped "
                        f"OIDC tokens for {audience or normalize_origin(hub_url)!r}; "
                        "run `oase-bridge iap-login` or use service-account impersonation."
                    )
                elif _resolve_gcloud_bin(env_map) is None:
                    gcloud_override = (env_map.get("GCLOUD_BIN") or "").strip()
                    summary["ok"] = False
                    if gcloud_override:
                        summary["error"] = (
                            f"`GCLOUD_BIN` ({gcloud_override!r}) was not found or is not "
                            "executable while minting an OIDC transport token; point "
                            "`GCLOUD_BIN` to a valid `gcloud` executable (e.g. `gcloud.cmd` "
                            "on Windows), unset it, or run `oase-bridge iap-login`."
                        )
                    else:
                        summary["error"] = (
                            "`gcloud` CLI is not installed to mint an OIDC transport token "
                            f"for {audience or normalize_origin(hub_url)!r}; install `gcloud`, "
                            "run `oase-bridge iap-login`, or set `SCION_TRANSPORT_TOKEN_FILE`."
                        )
        return summary

    return summary


# ---------------------------------------------------------------------------
# Loopback PKCE OAuth login (`oase-bridge iap-login`)
# ---------------------------------------------------------------------------


def load_desktop_client_secrets(path: str | Path) -> tuple[str, str]:
    """Load ``(client_id, client_secret)`` from a Google Cloud Desktop OAuth JSON file."""
    p = Path(path).expanduser()
    _check_regular_no_symlink(p, what="client_secrets_file")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Cannot read OAuth client secrets file {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid OAuth client secrets JSON in {p}")
    section = data.get("installed") or data.get("web") or data
    if not isinstance(section, dict):
        raise ValueError(f"Invalid OAuth client secrets structure in {p}")
    cid = str(section.get("client_id") or "").strip()
    csec = str(section.get("client_secret") or "").strip()
    if not cid or not csec:
        raise ValueError(
            f"OAuth client secrets file {p} must contain non-empty `client_id` and `client_secret`."
        )
    return cid, csec


def _pkce_pair() -> tuple[str, str]:
    verifier = (
        base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    )
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def exchange_oauth_auth_code(
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    code_verifier: str,
    token_url: str = GOOGLE_TOKEN_URL,
    urlopen: Callable[..., Any] = _default_oauth_urlopen,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth 2.0 authorization code + PKCE verifier for ID & refresh tokens."""
    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    eff_timeout = _timeouts.get("auth_token_s") if timeout is None else timeout
    try:
        with urlopen(req, timeout=eff_timeout) as resp:
            raw = resp.read(1 << 20).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        desc = _summarize_oauth_error(err_body)
        raise RuntimeError(
            f"SCION_IAP_OAUTH_LOGIN_FAILED: Google OAuth code exchange failed with HTTP {exc.code}"
            f"{f' ({desc})' if desc else ''}."
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"SCION_IAP_OAUTH_LOGIN_FAILED: network error contacting {token_url}: "
            f"{getattr(exc, 'reason', None) or exc}"
        ) from exc

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            "SCION_IAP_OAUTH_LOGIN_FAILED: OAuth token endpoint returned non-JSON response."
        ) from exc
    if not isinstance(parsed, dict) or not str(parsed.get("id_token") or "").strip():
        raise RuntimeError(
            "SCION_IAP_OAUTH_LOGIN_FAILED: OAuth response missing `id_token`."
        )
    if not str(parsed.get("refresh_token") or "").strip():
        raise RuntimeError(
            "SCION_IAP_OAUTH_LOGIN_FAILED: OAuth response missing `refresh_token`. "
            "Ensure the OAuth client is a Desktop app client and approve the consent prompt."
        )
    return parsed


def run_interactive_iap_login(
    *,
    hub_url: str,
    client_id: str,
    client_secret: str,
    port: int = 0,
    open_browser: bool = True,
    timeout_s: float = 180.0,
    credentials_file: str | Path | None = None,
    write_token_file_path: str | None = None,
    auth_url_base: str = GOOGLE_AUTH_URL,
    token_url: str = GOOGLE_TOKEN_URL,
    urlopen: Callable[..., Any] = _default_oauth_urlopen,
    browser_opener: Callable[[str], Any] = webbrowser.open,
    announce: Callable[[str], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run loopback PKCE authorization-code flow and store ``0600`` IAP credentials."""
    clean_hub = hub_url.strip().rstrip("/")
    if not clean_hub:
        raise ValueError("hub_url is required for `oase-bridge iap-login`.")
    target_origin = normalize_origin(clean_hub)
    store_key = target_origin or clean_hub
    if not client_id.strip() or not client_secret.strip():
        raise ValueError("Both `client_id` and `client_secret` are required.")

    if credentials_file is not None:
        cred_override = str(credentials_file).strip()
        if not cred_override:
            raise ValueError(
                "`credentials_file` must be a non-empty file path when specified."
            )
        cred_path = Path(cred_override).expanduser()
    else:
        cred_path = iap_credentials_path(env)
    # Fail fast before opening the loopback server or browser if store is invalid/symlinked.
    _load_iap_credentials_store(cred_path)

    clean_mirror = ""
    if write_token_file_path is not None:
        clean_mirror = str(write_token_file_path).strip()
        if not clean_mirror:
            raise ValueError(
                "`write_token_file_path` must be a non-empty file path when specified."
            )
        mirror_p = Path(clean_mirror).expanduser()
        if mirror_p.is_symlink():
            raise PermissionError(
                f"SCION_TRANSPORT_SYMLINK_FORBIDDEN: refusing to write token to symlink {mirror_p}."
            )
        if mirror_p.is_dir():
            raise ValueError(
                f"SCION_TRANSPORT_INVALID_FILE: write_token_file_path ({mirror_p}) must be a regular file."
            )

    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    result_box: dict[str, str] = {}
    callback_lock = threading.Lock()
    done_event = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        timeout = 5.0

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path not in ("/", "/callback"):
                self.send_response(404)
                self.end_headers()
                return
            with callback_lock:
                if done_event.is_set():
                    body = (
                        b"<html><body><h2>OASE IAP sign-in already completed</h2>"
                        b"<p>You may close this tab and return to your terminal.</p>"
                        b"</body></html>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                qs = urllib.parse.parse_qs(parsed.query)
                err = (qs.get("error") or [""])[0]
                got_state = (qs.get("state") or [""])[0]
                code = (qs.get("code") or [""])[0]

                # Verify state first; reject stray/untrusted requests without aborting pending login.
                if not got_state or not secrets.compare_digest(got_state, state):
                    body = (
                        b"<html><body><h2>IAP sign-in rejected</h2>"
                        b"<p>Invalid or missing OAuth state parameter.</p></body></html>"
                    )
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if err:
                    result_box["error"] = err
                    body = (
                        "<html><body><h2>IAP sign-in failed</h2>"
                        f"<p>{html.escape(err)}</p>"
                        "<p>You may close this tab.</p></body></html>"
                    ).encode()
                    self.send_response(400)
                elif not code:
                    result_box["error"] = "missing_authorization_code"
                    body = (
                        b"<html><body><h2>IAP sign-in failed</h2>"
                        b"<p>Missing OAuth authorization code.</p></body></html>"
                    )
                    self.send_response(400)
                else:
                    result_box["code"] = code
                    body = (
                        b"<html><body><h2>OASE IAP authorization received</h2>"
                        b"<p>Authorization code received. Completing sign-in in your terminal "
                        b"&mdash; you may close this tab.</p>"
                        b"</body></html>"
                    )
                    self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done_event.set()

    httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), _CallbackHandler)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    bound_port = httpd.server_address[1]
    redirect_uri = f"http://127.0.0.1:{bound_port}/callback"

    auth_params = urllib.parse.urlencode(
        {
            "client_id": client_id.strip(),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    auth_url = f"{auth_url_base}?{auth_params}"

    server_thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    server_thread.start()
    try:
        if announce is not None:
            announce(f"Open this URL in your browser to sign in for IAP:\n  {auth_url}")
        if open_browser:
            try:
                browser_opener(auth_url)
            except Exception:
                pass
        if not done_event.wait(timeout=max(1.0, float(timeout_s))):
            raise TimeoutError(
                f"SCION_IAP_OAUTH_LOGIN_TIMEOUT: timed out after {timeout_s:.0f}s waiting for "
                f"OAuth callback on {redirect_uri}."
            )
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=2.0)

    if result_box.get("error"):
        raise RuntimeError(
            f"SCION_IAP_OAUTH_LOGIN_FAILED: OAuth provider returned error: {result_box['error']}"
        )

    tok_resp = exchange_oauth_auth_code(
        code=result_box["code"],
        redirect_uri=redirect_uri,
        client_id=client_id.strip(),
        client_secret=client_secret.strip(),
        code_verifier=verifier,
        token_url=token_url,
        urlopen=urlopen,
    )
    id_token = _validate_token_value(
        str(tok_resp["id_token"]), source="oauth2.googleapis.com"
    )
    refresh_token = str(tok_resp["refresh_token"]).strip()
    now_ts = time.time()
    exp_ts = jwt_expiry_timestamp(id_token)
    if exp_ts is None:
        raw_exp_in = tok_resp.get("expires_in", 3600)
        if isinstance(raw_exp_in, bool):
            exp_ts = now_ts + 3600.0
        else:
            try:
                exp_ts = now_ts + max(60, int(raw_exp_in))
            except (TypeError, ValueError):
                exp_ts = now_ts + 3600.0
    claims = parse_jwt_claims(id_token)
    email = str(claims.get("email") or "").strip()

    store = _load_iap_credentials_store(cred_path)
    hubs = store.setdefault("hubs", {})
    entry: dict[str, Any] = {
        "mode": "iap",
        "client_id": client_id.strip(),
        "client_secret": client_secret.strip(),
        "refresh_token": refresh_token,
        "id_token": id_token,
        "expires_at": _iso_from_ts(exp_ts),
        "email": email,
        "updated_at": _iso_from_ts(now_ts),
    }
    if clean_mirror:
        written = write_private_token_file(clean_mirror, id_token)
        entry["token_file"] = str(written)
    if target_origin:
        for existing_key in [
            k
            for k in hubs
            if k not in ("*", "default") and normalize_origin(k) == target_origin
        ]:
            hubs.pop(existing_key, None)
    hubs[store_key] = entry
    _save_iap_credentials_store(cred_path, store)
    reset_caches()

    out: dict[str, Any] = {
        "status": "ok",
        "hub_url": clean_hub,
        "mode": "iap",
        "header": TRANSPORT_HEADER_BY_MODE["iap"],
        "client_id": client_id.strip(),
        "email": email or None,
        "expires_at": _iso_from_ts(exp_ts),
        "credentials_path": str(cred_path),
    }
    if clean_mirror:
        out["token_file"] = entry["token_file"]
    return out


__all__ = [
    "ENV_CONTEXT_PATH",
    "ENV_IAP_CLIENT_ID",
    "ENV_IAP_CLIENT_SECRET",
    "ENV_IAP_CREDENTIALS_PATH",
    "ENV_IAP_REFRESH_TOKEN",
    "ENV_TRANSPORT_AUDIENCE",
    "ENV_TRANSPORT_MODE",
    "ENV_TRANSPORT_TOKEN",
    "ENV_TRANSPORT_TOKEN_FILE",
    "GCE_METADATA_IDENTITY_URL",
    "GOOGLE_AUTH_URL",
    "GOOGLE_TOKEN_URL",
    "IAP_DOCS_URL",
    "SCION_IAP_DOCS_URL",
    "TRANSPORT_HEADER_BY_MODE",
    "VALID_TRANSPORT_MODES",
    "IapRejection",
    "TransportResolution",
    "describe_transport_status",
    "detect_iap_response",
    "exchange_oauth_auth_code",
    "exchange_oauth_refresh_token",
    "format_iap_error",
    "iap_credentials_path",
    "is_transport_configured",
    "is_transport_error",
    "jwt_expiry_timestamp",
    "load_context_hub_transport",
    "load_desktop_client_secrets",
    "normalize_origin",
    "parse_jwt_claims",
    "parse_scion_context_yaml",
    "read_token_file",
    "reset_caches",
    "resolve_transport_for_url",
    "run_interactive_iap_login",
    "scion_context_path",
    "write_private_token_file",
]
