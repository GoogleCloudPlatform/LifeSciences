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

"""Session bindings, project/program resolution, XML/URL guards, and local path confinement."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import stat
import sys
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tools.mcp_server._path_bootstrap import (
    is_safe_env_scicore_dir as _is_safe_env_scicore_dir,
)
from tools.mcp_server._path_bootstrap import (
    sys_path_insert_index_before_site as _sys_path_insert_index_before_site,
)

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_TOOLS_DIR = os.path.dirname(_PKG_DIR)
_REPO_ROOT = os.path.dirname(_TOOLS_DIR)


def _env_seconds(var: str, default: float) -> float | None:
    """Read `OASE_TIMEOUT_*` (same names as scicore.timeouts); 0/none/unlimited = no limit."""
    raw = (os.environ.get(var) or "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "none", "unlimited", "inf", "forever"):
        return None
    val = float(raw)
    if val < 0:
        raise ValueError(f"{var}={raw!r} must be >= 0 (0 = no limit)")
    return val


#: One call to the OASE Hub / a scion CLI round trip (service_call_s). A Hub
#: readback of a work order or agent log under load takes minutes, not 30 s.
SERVICE_CALL_S = _env_seconds("OASE_TIMEOUT_SERVICE_CALL_S", 600.0)
#: A local file/socket wait (scicore.timeouts local_service_s; this file runs standalone).
LOCAL_SERVICE_S = _env_seconds("OASE_TIMEOUT_LOCAL_SERVICE_S", 60.0)
#: Minting a token with gcloud ADC (auth_token_s).
AUTH_TOKEN_S = _env_seconds("OASE_TIMEOUT_AUTH_TOKEN_S", 120.0)

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "scion"
SERVER_VERSION = "1.0.0"
MISSION_CONTROL_RESOURCE_URI = "ui://oase/mission-control.html"
MISSION_CONTROL_MIME_TYPE = "text/html;profile=mcp-app"
VALID_GATE_DECISIONS: tuple[str, ...] = ("APPROVE", "REVISE", "DEFER")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SAFE_SESSION_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_RUN_FILE_RE = re.compile(r"-r(\d+)-run(\d+)\.json$")


def _is_safe_project_id(project_id: str) -> bool:
    return bool(_SAFE_PROJECT_ID_RE.match(project_id) and ".." not in project_id)


def _sanitize_local_token(raw: str, *, what: str) -> str:
    cleaned = (raw or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.startswith(".")
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ".." in cleaned
    ):
        raise ValueError(f"Invalid {what}: {raw!r}")
    safe = _SAFE_SESSION_RE.sub("_", cleaned)
    if not safe or safe in (".", "..") or safe.startswith(".") or ".." in safe:
        raise ValueError(f"Invalid {what}: {raw!r}")
    return safe


# Per-chat-session project bindings (ONE_PROJECT_PER_CHAT_SESSION).
# Keyed by session_id -> {"session_id", "project_id", "project_name", "project_ref", "program_slug", "bound_at"}.
# Multiple chat sessions can run concurrently in the same process or across processes,
# while each individual chat session is locked to at most one Scion Hub project.
_SESSION_BINDINGS_LOCK = threading.RLock()
_SESSION_BINDINGS: dict[str, dict[str, Any]] = {}
_SESSION_BINDINGS_STAT: dict[str, tuple[int, int, int, int, int, int]] = {}
# Non-None sentinel for legacy disk-backed bindings so cross-process deletion still evicts
# the in-memory cache while `bind_session_project` migrates writes to the canonical hashed path.
_LEGACY_DISK_STAT: tuple[int, int, int, int, int, int] = (-1, -1, -1, -1, -1, -1)


def _session_stat_key(st: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode, st.st_uid)


_RESOLVED_PROJECT_NAMES: dict[str, str] = {}
_PROJECTS_LIST_CACHE_TTL_S = 60.0
_PROJECTS_LIST_CACHE_LOCK = threading.Lock()
_PROJECTS_LIST_CACHE: dict[str, Any] = {
    "fetched_at": 0.0,
    "hub_url": "",
    "id_map": {},
}
_SESSION_RAW_IO_CACHE_LOCK = threading.Lock()
_SESSION_RAW_IO_CACHE: OrderedDict[tuple[str, int, int], list[tuple[str, str]]] = (
    OrderedDict()
)
_PROJECT_CTRL_FLAVOR_LOCK = threading.Lock()
_PROJECT_CTRL_FLAVOR_CACHE: dict[tuple[str, str], str] = {}
INBOUND_SESSION_STALE_AFTER_S = 86400.0
_XML_FORBIDDEN_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CLI_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _safe_parse_xml(xml_text: str, *, max_bytes: int = 10 * 1024 * 1024) -> ET.Element:
    """Parse XML safely while rejecting DTD/ENTITY declarations and oversized payloads."""
    if not isinstance(xml_text, str):
        raise ValueError("XML payload must be a string")
    raw_bytes = xml_text.encode("utf-8", errors="replace")
    if len(raw_bytes) > max_bytes:
        raise ValueError(
            f"XML payload ({len(raw_bytes)} bytes) exceeds {max_bytes}-byte safety ceiling"
        )
    if _XML_FORBIDDEN_DECL_RE.search(xml_text):
        raise ValueError("XML DTD/ENTITY declarations are forbidden")

    def _forbid_dtd(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("XML DTD/ENTITY declarations are forbidden")

    parser = ET.XMLParser()
    expat = getattr(parser, "parser", None)
    if expat is not None:
        expat.StartDoctypeDeclHandler = _forbid_dtd
        expat.EntityDeclHandler = _forbid_dtd
        expat.UnparsedEntityDeclHandler = _forbid_dtd
        expat.ExternalEntityRefHandler = _forbid_dtd
    parser.feed(xml_text)
    return parser.close()


def _validate_cli_identifier(value: str, *, what: str) -> str:
    """Validate a CLI identifier argument against option injection (leading `-`) and control chars."""
    clean = str(value or "").strip()
    if (
        not clean
        or clean.startswith("-")
        or "\x00" in clean
        or ".." in clean
        or any(ord(c) < 32 or ord(c) == 127 for c in clean)
        or not _CLI_IDENT_RE.match(clean)
    ):
        raise ValueError(
            f"Invalid {what} {value!r}: must not start with '-' or contain traversal/whitespace/control characters."
        )
    return clean


def _validate_git_url(url: str) -> str:
    """Validate `git_url` against option injection and unsafe URL schemes."""
    clean = str(url or "").strip()
    if (
        not clean
        or clean.startswith("-")
        or "\x00" in clean
        or any(c.isspace() for c in clean)
    ):
        raise ValueError(f"Invalid git_url {url!r}: unsafe characters or leading '-'.")
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme not in ("https", "ssh") or not parsed.netloc:
        raise ValueError(
            f"Invalid git_url {url!r}: only https:// and ssh:// repository URLs are permitted."
        )
    return clean


def _validate_gateway_url(url: str) -> str:
    """Validate inbound wakeup gateway URL (HTTPS, or loopback-only HTTP)."""
    clean = str(url or "").strip().rstrip("/")
    if not clean or any(c.isspace() for c in clean):
        raise ValueError(f"Invalid gateway URL {url!r}")
    parsed = urllib.parse.urlsplit(clean)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError(
            f"Invalid gateway URL {url!r}: expected http:// (loopback only) or https://"
        )
    if (
        parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "?" in clean
        or "#" in clean
        or "@" in parsed.netloc
    ):
        raise ValueError(
            f"Invalid gateway URL {url!r}: userinfo, query, and fragment are forbidden"
        )
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing non-loopback plaintext HTTP gateway URL {url!r}; use https:// or loopback."
        )
    return clean


def _dav_staged_cache_dir() -> Path:
    """Private `0700` user cache directory for staged WebDAV files."""
    override = os.environ.get("OASE_DAV_STAGED_DIR", "").strip()
    base = (
        Path(override).expanduser()
        if override
        else (Path(_home_dir()) / ".cache" / "oase" / "dav_staged")
    )
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(base, 0o700)
    return base.resolve()


def _allowed_local_root_pairs(*extra_roots: Path) -> list[tuple[Path, Path]]:
    """Return ``(expanded_unresolved, resolved)`` pairs for allowed local roots."""
    home = Path(_home_dir())
    raw_roots: list[Path] = []
    explicit = os.environ.get("OASE_ALLOWED_LOCAL_ROOT", "").strip()
    if explicit:
        for entry in explicit.split(os.pathsep):
            entry_s = entry.strip()
            if entry_s:
                raw_roots.append(Path(entry_s).expanduser())
    explicit_export_dir = os.environ.get("OASE_MISSION_EXPORT_DIR", "").strip()
    if explicit_export_dir:
        raw_roots.append(Path(explicit_export_dir).expanduser())
    for default_dir in (
        home / ".cache" / "oase",
        home / ".cache" / "sciarchitect",
        home / ".local" / "share" / "oase-mission-pane",
        home / ".scion" / "mcp-projects",
    ):
        raw_roots.append(default_dir)
    for r in extra_roots:
        raw_roots.append(Path(r).expanduser())
    pairs: list[tuple[Path, Path]] = []
    for r in raw_roots:
        r_abs = r if r.is_absolute() else (Path.cwd() / r)
        pairs.append((r_abs, r_abs.resolve()))
    return pairs


def _allowed_local_roots(*extra_roots: Path) -> list[Path]:
    """Allowed host filesystem roots for MCP-supplied local path parameters."""
    return [resolved for _, resolved in _allowed_local_root_pairs(*extra_roots)]


def _resolve_allowed_local_path(
    raw_path: str,
    *,
    what: str,
    extra_roots: Sequence[Path] = (),
    must_exist: bool = False,
) -> Path:
    """Resolve an MCP-supplied local path and enforce containment within allowed user roots."""
    clean = str(raw_path or "").strip()
    if not clean or "\x00" in clean:
        raise ValueError(f"Invalid {what}: empty path or NUL byte")
    raw_p = Path(clean).expanduser()
    if raw_p.is_symlink():
        raise ValueError(
            f"LOCAL_PATH_SYMLINK_FORBIDDEN: {what} ({raw_path!r}) must not be a symlink."
        )
    anchored = raw_p if raw_p.is_absolute() else (Path.cwd() / raw_p)
    allowed_pairs = _allowed_local_root_pairs(*extra_roots)
    # Check intermediate components along the unresolved path BEFORE calling
    # .resolve(), skipping only trusted OS/configured-root ancestor prefixes
    # (e.g. /var -> /private/var on macOS).
    root_ancestors: set[Path] = set()
    for r_raw, r_res in allowed_pairs:
        root_ancestors.add(r_raw)
        root_ancestors.update(r_raw.parents)
        root_ancestors.add(r_res)
        root_ancestors.update(r_res.parents)
    cur = Path(anchored.anchor) if anchored.anchor else Path(".")
    walk_parts = anchored.parts[1:] if anchored.anchor else anchored.parts
    for part in walk_parts:
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if cur not in root_ancestors and cur.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: {what} traverses symlink at {cur}."
            )
    resolved = anchored.resolve()
    allowed = [r_res for _, r_res in allowed_pairs]
    matched_root: Path | None = None
    for root in allowed:
        if resolved == root or resolved.is_relative_to(root):
            matched_root = root
            break
    if matched_root is None:
        allowed_preview = ", ".join(str(r) for r in allowed)
        raise ValueError(
            f"LOCAL_PATH_OUTSIDE_ALLOWED_ROOT: {what} ({resolved}) is outside allowed local roots "
            f"[{allowed_preview}]. Set OASE_ALLOWED_LOCAL_ROOT to authorize a specific workspace directory."
        )
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"{what} does not exist: {resolved}")
    return resolved


class OaseInitiationInputRequiredError(ValueError):
    """Raised when required OASE project/campaign initiation objects are missing; carries an A2UI card."""

    def __init__(
        self,
        message: str,
        *,
        missing_required_fields: list[dict[str, Any]],
        a2ui_card: dict[str, Any],
        a2ui_html: str,
        a2ui_markdown: str,
        session_id: str | None = None,
        out_html: str | None = None,
    ) -> None:
        super().__init__(message)
        self.missing_required_fields = list(missing_required_fields)
        self.a2ui_card = a2ui_card
        self.a2ui_html = a2ui_html
        self.a2ui_markdown = a2ui_markdown
        self.session_id = session_id
        self.out_html = out_html

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": "A2UI_INPUT_REQUIRED",
            "error": f"ERROR: {self}",
            "session_id": self.session_id,
            "missing_required_fields": self.missing_required_fields,
            "a2ui_card": self.a2ui_card,
            "a2ui_html": self.a2ui_html,
            "a2ui_markdown": self.a2ui_markdown,
            "out_html": self.out_html,
        }


def _home_dir() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def _hub_url() -> str:
    """The OASE Hub URL from `scicore.platform_config`; raises if none is configured."""
    return _scicore_module("platform_config").oase_hub_url()


def _safe_hub_url() -> str | None:
    try:
        return _hub_url()
    except Exception:
        return None


def _scion_cwd(home: str) -> str:
    explicit = os.environ.get("SCION_CWD")
    if explicit and os.path.isdir(explicit):
        return explicit
    return home


def _ensure_project_scion_dir(home: str, project_id: str) -> str:
    """Materializes an isolated `.scion/settings.yaml` directory for `project_id`.

    Avoids both local shadow-workspace cross-project leakage and `scion-cli`'s 5-second
    `resolveHubProjectRef` double-RPC timeout when `-g <uuid>` is passed directly.
    """
    clean_pid = (project_id or "").strip()
    if not _is_safe_project_id(clean_pid):
        raise ValueError(f"Invalid Scion project_id: {project_id!r}")
    root_dir = Path(home, ".scion", "mcp-projects").resolve()
    proj_path = (root_dir / clean_pid).resolve()
    if proj_path == root_dir or not proj_path.is_relative_to(root_dir):
        raise ValueError(
            f"Invalid Scion project directory resolution for {project_id!r}"
        )
    proj_dir = str(proj_path)
    scion_dir = os.path.join(proj_dir, ".scion")
    os.makedirs(scion_dir, exist_ok=True)
    settings_file = os.path.join(scion_dir, "settings.yaml")
    hub_url = _hub_url()

    def _yaml_scalar(val: str) -> str:
        if re.fullmatch(r"[A-Za-z0-9._-]+", val) and val.lower() not in (
            "true",
            "false",
            "null",
            "yes",
            "no",
            "on",
            "off",
        ):
            return val
        return json.dumps(val)

    pid_yaml = _yaml_scalar(clean_pid)
    hub_yaml = json.dumps(hub_url)
    desired = (
        'schema_version: "1"\n'
        f"project_id: {pid_yaml}\n"
        "hub:\n"
        "  enabled: true\n"
        "  linked: true\n"
        f"  endpoint: {hub_yaml}\n"
        f"  project_id: {pid_yaml}\n"
    )
    need_write = True
    if os.path.exists(settings_file):
        try:
            with open(settings_file, encoding="utf-8") as f:
                if f.read() == desired:
                    need_write = False
        except OSError:
            need_write = True
    if need_write:
        with open(settings_file, "w", encoding="utf-8") as f:
            f.write(desired)
    return proj_dir


_RAW_IO_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]{6,}")


def _infer_session_id_from_db(args: dict[str, Any] | None = None) -> str | None:
    """Best-effort read-only attribution of a stdio MCP call when `OASE_SESSION_DB_PATH` is configured.

    Caches the trailing `raw_llm_io` snapshot by `(abs_db_path, st_mtime_ns, pid)` so repeated
    tool calls do not rescan SQLite when the database file has not changed.
    """
    db_path = (
        os.environ.get("OASE_SESSION_DB_PATH")
        or os.environ.get("SCION_RAW_IO_DB")
        or ""
    ).strip()
    if not db_path:
        return None
    db_path = os.path.expanduser(db_path)
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    if not os.path.isfile(db_path):
        return None
    tokens: list[str] = []
    if isinstance(args, dict):
        for v in args.values():
            if isinstance(v, str):
                tokens.extend(_RAW_IO_TOKEN_RE.findall(v))
    tokens = sorted(set(tokens), key=len, reverse=True)[:3]
    if not tokens:
        return None

    cache_key = (os.path.abspath(db_path), int(st.st_mtime_ns), os.getpid())
    rows: list[tuple[str, str]] | None = None
    with _SESSION_RAW_IO_CACHE_LOCK:
        cached_rows = _SESSION_RAW_IO_CACHE.get(cache_key)
        if cached_rows is not None:
            _SESSION_RAW_IO_CACHE.move_to_end(cache_key)
            rows = cached_rows

    if rows is None:
        try:
            import sqlite3

            con = sqlite3.connect(
                f"file:{db_path}?mode=ro",
                uri=True,
                timeout=LOCAL_SERVICE_S if LOCAL_SERVICE_S is not None else 60.0,
            )
            try:
                fetched = con.execute(
                    "SELECT session_id, payload FROM raw_llm_io WHERE id > "
                    "(SELECT COALESCE(MAX(id), 0) FROM raw_llm_io) - 250 AND direction = 'response' "
                    "AND timestamp > ? ORDER BY id DESC",
                    (time.time() - 300.0,),
                ).fetchall()
            finally:
                con.close()
            rows = [(str(r[0] or ""), str(r[1] or "")) for r in fetched]
            with _SESSION_RAW_IO_CACHE_LOCK:
                _SESSION_RAW_IO_CACHE[cache_key] = rows
                _SESSION_RAW_IO_CACHE.move_to_end(cache_key)
                while len(_SESSION_RAW_IO_CACHE) > 4:
                    _SESSION_RAW_IO_CACHE.popitem(last=False)
        except Exception:
            return None

    for sid, payload in rows:
        text = payload or ""
        if not sid or '"scion"' not in text:
            continue
        if not tokens or all(t in text for t in tokens):
            return f"session_{sid}"
    return None


def _resolve_session_id(args: dict[str, Any] | None = None) -> str:
    """Resolves the active chat session identifier for per-session project locking."""
    if isinstance(args, dict):
        for key in ("session_id", "_session_id"):
            val = str(args.get(key) or "").strip()
            if val:
                return val
    for env_key in (
        "SCION_SESSION_ID",
        "OASE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "GEMINI_AGENT_SESSION_ID",
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    inferred = _infer_session_id_from_db(args)
    if inferred:
        return inferred
    return f"stdio-pid-{os.getpid()}"


def _oase_config_subdir(env_var: str, default_subdir: str) -> str | None:
    """Resolve an operator-private OASE config subdirectory (``none``/``0``/``false``/``off`` disables)."""
    explicit = os.environ.get(env_var, "").strip()
    if explicit.lower() in ("none", "0", "false", "off"):
        return None
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_home = os.path.expanduser(xdg) if xdg else os.path.join(_home_dir(), ".config")
    return os.path.abspath(os.path.join(cfg_home, "oase", default_subdir))


def _session_state_dir() -> str | None:
    return _oase_config_subdir("SCION_SESSION_STATE_DIR", "sessions")


def _legacy_session_file_stem(session_id: str) -> str | None:
    """Pre-hash legacy filename stem (``<safe_sid>``), or ``None`` if unsafe or colliding with ``.relay``."""
    try:
        safe = _sanitize_local_token(session_id, what="session_id")
    except ValueError:
        return None
    if not safe or safe.startswith(".") or safe.endswith(".relay"):
        return None
    return safe


def _session_file_stem(session_id: str) -> str:
    """Collision-free filename stem for *session_id* (prevents separator and '.relay' collisions)."""
    safe = _sanitize_local_token(session_id, what="session_id")
    cleaned = session_id.strip()
    prefix = safe.strip("._")[:48] or "session"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}--{digest}"


def _session_state_file(session_id: str, *, create_dir: bool = False) -> str | None:
    state_dir = _session_state_dir()
    if not state_dir:
        return None
    root = Path(os.path.abspath(os.path.expanduser(state_dir)))
    if create_dir:
        fw = _scicore_module("figure_waiver")
        try:
            with fw.pinned_dir(
                root,
                create=True,
                mode=0o700,
                require_private_leaf=True,
                migrate_legacy_oase_parent=True,
            ):
                pass
        except OSError as exc:
            raise ValueError(
                f"Untrusted or symlinked session state directory {root}: {exc}"
            ) from None
    else:
        try:
            lst = os.lstat(root)
        except OSError:
            return None
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return None
    stem = _session_file_stem(session_id)
    target = root / f"{stem}.json"
    if target.parent != root:
        raise ValueError(f"Invalid session_id path: {session_id!r}")
    return str(target)


def _session_relay_file(session_id: str, *, create_dir: bool = False) -> str | None:
    """Dedicated per-session inbound relay cursor/ledger file (`<sid>.relay.json`)."""
    sfile = _session_state_file(session_id, create_dir=create_dir)
    if not sfile:
        return None
    if sfile.endswith(".json"):
        return sfile[: -len(".json")] + ".relay.json"
    return sfile + ".relay.json"


def _unlink_regular_in_pinned_dir(
    dir_fd: int | None, pinned_root: Path, fname: str, euid: int | None
) -> None:
    try:
        if dir_fd is not None:
            st = os.stat(fname, dir_fd=dir_fd, follow_symlinks=False)
        else:
            st = os.lstat(pinned_root / fname)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode):
        return
    if euid is not None and st.st_uid not in (0, euid):
        return
    try:
        if dir_fd is not None:
            os.unlink(fname, dir_fd=dir_fd)
        else:
            os.unlink(pinned_root / fname)
    except OSError:
        pass


def _unlink_session_state_files(
    state_dir: str,
    *,
    stem: str | None = None,
    legacy_stem: str | None = None,
    expected_session_id: str | None = None,
) -> None:
    """Unlink regular session JSON files inside a pinned, owner-verified state directory."""
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    fw = _scicore_module("figure_waiver")
    try:
        with fw.pinned_dir(
            state_dir,
            create=False,
            require_private_leaf=True,
            migrate_legacy_oase_parent=True,
        ) as (dir_fd, pinned_root):
            if stem is not None:
                targets: Sequence[str] = (f"{stem}.json", f"{stem}.relay.json")
            else:
                entries = (
                    os.listdir(dir_fd)
                    if dir_fd is not None
                    else os.listdir(pinned_root)
                )
                targets = [
                    fname
                    for fname in entries
                    if not fname.startswith(".") and fname.endswith(".json")
                ]
            for fname in targets:
                _unlink_regular_in_pinned_dir(dir_fd, pinned_root, fname, euid)
            # For single-session resets, clean up legacy `<safe_sid>.json`/`.relay.json`
            # ONLY when the file's recorded `session_id` matches `expected_session_id`.
            if legacy_stem and legacy_stem != stem and expected_session_id:
                for legacy_fname in (
                    f"{legacy_stem}.json",
                    f"{legacy_stem}.relay.json",
                ):
                    loaded, _st = fw.read_json_from_pinned_dir(
                        dir_fd, legacy_fname, dir_path=pinned_root
                    )
                    if (
                        isinstance(loaded, dict)
                        and str(loaded.get("session_id") or "").strip()
                        == expected_session_id
                    ):
                        _unlink_regular_in_pinned_dir(
                            dir_fd, pinned_root, legacy_fname, euid
                        )
    except OSError:
        pass


def reset_session_bindings(session_id: str | None = None) -> None:
    """Clears in-memory (and state-dir) chat session project bindings."""
    with _SESSION_BINDINGS_LOCK:
        state_dir = _session_state_dir()
        if session_id is None:
            _SESSION_BINDINGS.clear()
            _SESSION_BINDINGS_STAT.clear()
            _RESOLVED_PROJECT_NAMES.clear()
            with _PROJECTS_LIST_CACHE_LOCK:
                _PROJECTS_LIST_CACHE["fetched_at"] = 0.0
                _PROJECTS_LIST_CACHE["hub_url"] = ""
                _PROJECTS_LIST_CACHE["id_map"] = {}
            with _SESSION_RAW_IO_CACHE_LOCK:
                _SESSION_RAW_IO_CACHE.clear()
            with _PROJECT_CTRL_FLAVOR_LOCK:
                _PROJECT_CTRL_FLAVOR_CACHE.clear()
            if state_dir:
                _unlink_session_state_files(state_dir)
            return
        clean_sid = session_id.strip()
        _SESSION_BINDINGS.pop(session_id, None)
        _SESSION_BINDINGS_STAT.pop(session_id, None)
        if clean_sid != session_id:
            _SESSION_BINDINGS.pop(clean_sid, None)
            _SESSION_BINDINGS_STAT.pop(clean_sid, None)
        if not state_dir:
            return
        try:
            stem = _session_file_stem(clean_sid)
        except ValueError:
            return
        _unlink_session_state_files(
            state_dir,
            stem=stem,
            legacy_stem=_legacy_session_file_stem(clean_sid),
            expected_session_id=clean_sid,
        )


def get_session_binding(
    session_id: str | None = None,
    args: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Returns the bound project/program record for `session_id`, or `None` if unbound."""
    sid = (session_id or "").strip() or _resolve_session_id(args)
    with _SESSION_BINDINGS_LOCK:

        def _evict() -> None:
            _SESSION_BINDINGS.pop(sid, None)
            _SESSION_BINDINGS_STAT.pop(sid, None)

        state_dir = _session_state_dir()
        cached = _SESSION_BINDINGS.get(sid)
        cached_stat = _SESSION_BINDINGS_STAT.get(sid)
        if not state_dir:
            return dict(cached) if cached is not None else None

        try:
            canonical_stem = _session_file_stem(sid)
        except ValueError:
            _evict()
            return None
        canonical_fname = f"{canonical_stem}.json"
        candidates = [canonical_fname]
        legacy_stem = _legacy_session_file_stem(sid)
        if legacy_stem and legacy_stem != canonical_stem:
            candidates.append(f"{legacy_stem}.json")

        fw = _scicore_module("figure_waiver")
        root = Path(os.path.abspath(os.path.expanduser(state_dir)))
        dir_fd: int | None = None
        try:
            try:
                dir_fd, pinned_root = fw.open_pinned_dir(
                    root,
                    create=False,
                    require_private_leaf=True,
                    migrate_legacy_oase_parent=True,
                )
            except FileNotFoundError:
                if cached_stat is not None:
                    _evict()
                    return None
                return dict(cached) if cached is not None else None
            except OSError:
                _evict()
                return None

            euid = os.geteuid() if hasattr(os, "geteuid") else None
            found_any = False
            for cand_fname in candidates:
                is_canonical = cand_fname == canonical_fname
                try:
                    if dir_fd is not None:
                        lst = os.stat(cand_fname, dir_fd=dir_fd, follow_symlinks=False)
                    else:
                        lst = os.lstat(pinned_root / cand_fname)
                except FileNotFoundError:
                    continue
                except OSError:
                    _evict()
                    return None

                found_any = True
                if (
                    not stat.S_ISREG(lst.st_mode)
                    or (euid is not None and lst.st_uid not in (0, euid))
                    or (os.name == "posix" and (lst.st_mode & 0o022))
                ):
                    _evict()
                    return None

                disk_stat = _session_stat_key(lst)
                if is_canonical and cached is not None and cached_stat == disk_stat:
                    return dict(cached)

                loaded, st = fw.read_json_from_pinned_dir(
                    dir_fd, cand_fname, dir_path=pinned_root
                )
                if (
                    isinstance(loaded, dict)
                    and st is not None
                    and loaded.get("project_id")
                    and str(loaded.get("session_id") or "").strip() == sid
                ):
                    _SESSION_BINDINGS[sid] = dict(loaded)
                    _SESSION_BINDINGS_STAT[sid] = (
                        _session_stat_key(st) if is_canonical else _LEGACY_DISK_STAT
                    )
                    return dict(loaded)
                if is_canonical:
                    _evict()
                    return None

            if not found_any:
                if cached_stat is not None:
                    _evict()
                    return None
                return dict(cached) if cached is not None else None
            _evict()
            return None
        finally:
            if dir_fd is not None:
                os.close(dir_fd)


def _detect_session_surface(session_id: str) -> str:
    """Detects whether `session_id` belongs to Gemini Agent, Antigravity, or CLI."""
    sid = (session_id or "").strip()
    if sid.startswith("session_") or os.environ.get("GEMINI_AGENT_SESSION_ID"):
        return "gemini_agent"
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    return "cli"


def bind_session_project(
    session_id: str,
    project_id: str,
    *,
    project_ref: str | None = None,
    project_name: str | None = None,
    program_slug: str | None = None,
    surface: str | None = None,
) -> dict[str, Any]:
    """Binds `session_id` to `project_id` (plus `project_name` and optional `program_slug`), failing closed on conflict."""
    sid = (session_id or "").strip() or _resolve_session_id()
    pid = (project_id or "").strip()
    if not pid:
        raise ValueError("`project_id` must be non-empty when binding a chat session.")
    with _SESSION_BINDINGS_LOCK:
        clean_slug = (program_slug or "").strip().strip("/") or None
        clean_name = (
            (project_name or "").strip().strip("/")
            or _RESOLVED_PROJECT_NAMES.get(pid)
            or (
                (project_ref or "").strip()
                if (project_ref and not _UUID_RE.match(str(project_ref).strip()))
                else ""
            )
            or clean_slug
            or None
        )
        detected_surface = (surface or "").strip() or _detect_session_surface(sid)
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

        existing = get_session_binding(sid)
        needs_disk_write = True
        if existing is not None:
            bound_pid = existing["project_id"]
            if bound_pid != pid:
                raise ValueError(
                    f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
                    f"{bound_pid!r} (name={existing.get('project_name') or existing.get('project_ref')!r}); "
                    f"refusing to switch to or access project {pid!r} (ref={project_name or project_ref or pid!r}) "
                    "in the same chat session. One project per chat session is enforced; start a new chat "
                    "session (or pass a distinct `session_id`) to work on another project concurrently."
                )
            bound_name = existing.get("project_name")
            bound_name_is_placeholder = (
                bool(bound_name)
                and str(bound_name).strip().lower() == str(bound_pid).lower()
            )
            if (
                bound_name
                and not bound_name_is_placeholder
                and project_name
                and str(project_name).strip().lower()
                not in (
                    str(bound_name).lower(),
                    str(existing.get("project_ref") or "").lower(),
                    str(bound_pid).lower(),
                )
            ):
                raise ValueError(
                    f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to project_name "
                    f"{bound_name!r} (project_id={bound_pid!r}); refusing to switch to project_name "
                    f"{project_name!r} in the same chat session."
                )
            bound_slug = existing.get("program_slug")
            if bound_slug and clean_slug and bound_slug != clean_slug:
                raise ValueError(
                    f"SESSION_PROGRAM_LOCKED: chat session {sid!r} (project {bound_pid!r}) is already bound "
                    f"to program {bound_slug!r}; refusing to bind a second program {clean_slug!r} in the "
                    "same chat session."
                )
            updated = dict(existing)
            changed = False
            if clean_slug and not updated.get("program_slug"):
                updated["program_slug"] = clean_slug
                changed = True
            if project_ref and not updated.get("project_ref"):
                updated["project_ref"] = project_ref
                changed = True
            if clean_name and (
                not updated.get("project_name")
                or updated.get("project_name") == bound_pid
            ):
                updated["project_name"] = clean_name
                changed = True
            if (
                not updated.get("surface") or updated.get("surface") == "cli"
            ) and detected_surface != updated.get("surface"):
                updated["surface"] = detected_surface
                changed = True
            if not updated.get("last_inbound_cursor_at"):
                updated["last_inbound_cursor_at"] = updated.get("bound_at") or now_iso
                changed = True
            if not isinstance(updated.get("delivered_message_ids"), list):
                updated["delivered_message_ids"] = []
                changed = True
            if changed:
                updated["updated_at"] = now_iso
            else:
                needs_disk_write = False
        else:
            updated = {
                "session_id": sid,
                "project_id": pid,
                "project_name": clean_name or project_ref or pid,
                "project_ref": project_ref or clean_name or pid,
                "program_slug": clean_slug,
                "surface": detected_surface,
                "bound_at": now_iso,
                "updated_at": now_iso,
                "last_inbound_cursor_at": now_iso,
                "delivered_message_ids": [],
            }

        if needs_disk_write or _SESSION_BINDINGS_STAT.get(sid) in (
            None,
            _LEGACY_DISK_STAT,
        ):
            sfile = _session_state_file(sid, create_dir=True)
            if sfile:
                try:  # Created 0600 (O_EXCL temp + rename), never chmod-ed after the fact
                    st = _scicore_module("figure_waiver").write_private_json(
                        sfile, updated
                    )
                except OSError as exc:
                    raise ValueError(
                        f"Failed to persist session binding at {sfile}: {exc}"
                    ) from None
                _SESSION_BINDINGS_STAT[sid] = _session_stat_key(st)
            _SESSION_BINDINGS[sid] = updated
        else:
            _SESSION_BINDINGS[sid] = updated
        return dict(updated)


def _scicore_module(name: str):
    """`scicore.<name>`, inserting verified env `SCION_SCICORE_PATH`, colocated `scicore_pkg`, or checkout `scicore` after stdlib."""
    full_name = f"scicore.{name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    candidates: list[str] = []
    env_scicore = os.environ.get("SCION_SCICORE_PATH", "").strip()
    if env_scicore:
        safe_env = _is_safe_env_scicore_dir(env_scicore)
        if safe_env:
            candidates.append(safe_env)
    candidates.extend(
        [
            os.path.join(_TOOLS_DIR, "scicore_pkg"),
            os.path.join(_REPO_ROOT, "scicore_pkg"),
            _REPO_ROOT,
            os.path.join(_REPO_ROOT, "packages", "scicore"),
        ]
    )
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "scicore", "__init__.py")):
            if cand not in sys.path:
                sys.path.insert(_sys_path_insert_index_before_site(), cand)
            break
    return importlib.import_module(full_name)


def _oase_client_module():
    """`scicore.oase_client`, with this checkout's `scicore` on `sys.path`."""
    return _scicore_module("oase_client")


_dde_client_module = _oase_client_module


def _economics_ledger():
    """Returns the process-wide `scicore.economics_ledger.default_economics_ledger()` singleton."""
    return _scicore_module("economics_ledger").default_economics_ledger()


def _collect_local_staged_drafts(args: dict[str, Any]) -> list[dict[str, Any]]:
    """Returns local `DraftStagingReceipt` records when a staging directory is configured and exists.

    Fail-closed: caller-supplied `staging_dir` / `campaign_dir` arguments are enforced through
    `_resolve_allowed_local_path()`; returns `[]` if no staging directory is configured or present.
    """
    raw_staging = str(args.get("staging_dir") or "").strip()
    raw_campaign = str(args.get("campaign_dir") or "").strip()
    staging_path: Path | None = None
    if raw_staging:
        staging_path = _resolve_allowed_local_path(raw_staging, what="staging_dir")
    elif raw_campaign:
        cdir = _resolve_allowed_local_path(raw_campaign, what="campaign_dir")
        cand = cdir / "staged_drafts"
        if cand.is_symlink():
            raise ValueError(
                f"LOCAL_PATH_SYMLINK_FORBIDDEN: staged_drafts ({cand}) must not be a symlink."
            )
        staging_path = cand
    else:
        env_dir = os.environ.get("OASE_DRAFT_STAGING_DIR", "").strip()
        if env_dir:
            staging_path = _scicore_module("figure_waiver")._abs_no_resolve(env_dir)
    if staging_path is None:
        return []
    ds_mod = _scicore_module("draft_staging")
    return ds_mod.list_staged_drafts(str(staging_path))


def _populate_projects_cache(hub_url: str, data: Any) -> dict[str, str]:
    projects = (
        data.get("projects", data if isinstance(data, list) else [])
        if isinstance(data, (dict, list))
        else []
    )
    id_map: dict[str, str] = {}
    for p in projects:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        pid = str(p["id"]).strip()
        if not pid:
            continue
        id_map[pid.lower()] = pid
        slug = str(p.get("slug") or "").strip()
        name = str(p.get("name") or "").strip()
        if slug:
            id_map[slug.lower()] = pid
        if name:
            id_map[name.lower()] = pid
        pname = slug or name
        if pname:
            with _SESSION_BINDINGS_LOCK:
                _RESOLVED_PROJECT_NAMES[pid] = pname
    with _PROJECTS_LIST_CACHE_LOCK:
        _PROJECTS_LIST_CACHE["fetched_at"] = time.monotonic()
        _PROJECTS_LIST_CACHE["hub_url"] = hub_url
        _PROJECTS_LIST_CACHE["id_map"] = dict(id_map)
    return id_map


def _resolve_project_id(project_ref: str | None) -> str:
    """Resolves a project UUID, name, or slug to its Hub UUID (60-second TTL cache + live refresh on miss).

    Fails closed if `project_ref` is missing or empty — never defaults to any project.
    """
    if not project_ref or not str(project_ref).strip():
        raise ValueError(
            "`project_id` is required: pass a Scion Hub project UUID or `project_name` / slug "
            "(call `list_projects` to view accessible projects)."
        )
    ref = str(project_ref).strip()
    if _UUID_RE.match(ref):
        return ref

    hub_url = _hub_url()
    ref_low = ref.lower()
    now_mono = time.monotonic()
    with _PROJECTS_LIST_CACHE_LOCK:
        if (
            _PROJECTS_LIST_CACHE.get("hub_url") == hub_url
            and (now_mono - float(_PROJECTS_LIST_CACHE.get("fetched_at") or 0.0))
            <= _PROJECTS_LIST_CACHE_TTL_S
        ):
            cached_hit = (_PROJECTS_LIST_CACHE.get("id_map") or {}).get(ref_low)
            if cached_hit:
                return str(cached_hit)

    from tools.mcp_server.hub_dav import _sso_http

    raw = _sso_http(f"{hub_url}/api/v1/projects")
    data = json.loads(raw)
    id_map = _populate_projects_cache(hub_url, data)
    if ref_low in id_map:
        return id_map[ref_low]
    raise ValueError(
        f"Unknown OASE Scion project {ref!r}. Call `list_projects` to view valid project IDs/names."
    )


def _resolve_session_project_id(
    args: dict[str, Any],
    *,
    bind: bool = True,
    program_slug: str | None = None,
) -> str:
    """Resolves the target project UUID for the active chat session (`ONE_PROJECT_PER_CHAT_SESSION`).

    - Accepts `project_id` or `project_name` (or `project`).
    - If provided: resolves it to a UUID, verifies both `project_id` and `project_name` do not
      conflict with an existing binding for this chat session, and binds the session.
    - If omitted: returns the chat session's already-bound `project_id` (or `DDE_HUB_PROJECT_ID` /
      `OASE_PROJECT` if set in `os.environ`); otherwise fails closed with a clear error rather than
      falling back to a global default project.
    """
    sid = _resolve_session_id(args)
    existing = get_session_binding(sid)
    raw_id = args.get("project_id")
    raw_name = args.get("project_name") or args.get("project")
    clean_id = str(raw_id).strip() if raw_id is not None else ""
    clean_name = str(raw_name).strip() if raw_name is not None else ""
    clean_ref = clean_id or clean_name

    if clean_ref:
        bound_tokens: set[str] = set()
        if existing is not None:
            bound_pid = str(existing.get("project_id") or "").strip()
            bound_name = str(existing.get("project_name") or "").strip()
            bound_ref = str(existing.get("project_ref") or "").strip()
            with _SESSION_BINDINGS_LOCK:
                cached_pname = str(_RESOLVED_PROJECT_NAMES.get(bound_pid) or "").strip()
            bound_tokens = {
                tok.lower()
                for tok in (bound_pid, bound_name, bound_ref, cached_pname)
                if tok
            }
            if clean_name and bound_name and clean_name.lower() not in bound_tokens:
                raise ValueError(
                    f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
                    f"{bound_pid!r} (project_name={bound_name!r}); refusing to switch to or access "
                    f"project_name={clean_name!r} in the same chat session. "
                    "One project per chat session is enforced; start a new chat session (or pass a distinct "
                    "`session_id`) to work on another project concurrently."
                )
        if existing is not None and clean_ref.lower() in bound_tokens:
            resolved_id = existing["project_id"]
        else:
            resolved_id = _resolve_project_id(clean_ref)
        if existing is not None and existing["project_id"] != resolved_id:
            raise ValueError(
                f"SESSION_PROJECT_LOCKED: chat session {sid!r} is already bound to Scion Hub project "
                f"{existing['project_id']!r} (name={existing.get('project_name') or existing.get('project_ref')!r}); "
                f"refusing to switch to or access project {resolved_id!r} (ref={clean_ref!r}) in the same chat session. "
                "One project per chat session is enforced; start a new chat session (or pass a distinct "
                "`session_id`) to work on another project concurrently."
            )
        if bind:
            with _SESSION_BINDINGS_LOCK:
                resolved_cached_name = _RESOLVED_PROJECT_NAMES.get(resolved_id)
            bind_session_project(
                sid,
                resolved_id,
                project_ref=clean_ref,
                project_name=clean_name
                or (resolved_cached_name if not _UUID_RE.match(clean_ref) else None)
                or (clean_ref if not _UUID_RE.match(clean_ref) else None),
                program_slug=program_slug,
            )
        return resolved_id

    if existing is not None:
        if bind and program_slug:
            bind_session_project(sid, existing["project_id"], program_slug=program_slug)
        return existing["project_id"]

    env_ref = (
        os.environ.get("DDE_HUB_PROJECT_ID", "").strip()
        or os.environ.get("OASE_PROJECT", "").strip()
        or os.environ.get("OASE_PROJECT_NAME", "").strip()
    )
    if env_ref:
        resolved_id = _resolve_project_id(env_ref)
        if bind:
            with _SESSION_BINDINGS_LOCK:
                env_cached_name = _RESOLVED_PROJECT_NAMES.get(resolved_id)
            bind_session_project(
                sid,
                resolved_id,
                project_ref=env_ref,
                project_name=env_ref
                if not _UUID_RE.match(env_ref)
                else env_cached_name,
                program_slug=program_slug,
            )
        return resolved_id

    raise ValueError(
        f"`project_id` is required: chat session {sid!r} is not yet bound to a Scion Hub project. "
        "Pass `project_id` or `project_name` (UUID or project slug/name) to bind this chat session, "
        "or call `create_project` / `bootstrap_campaign(create_project=true)` first."
    )


def _resolve_session_program_slug(args: dict[str, Any], project_id: str) -> str:
    """Resolves `program_slug` for the active chat session without defaulting to any hardcoded slug."""
    sid = _resolve_session_id(args)
    existing = get_session_binding(sid)
    explicit_slug = str(args.get("program_slug") or "").strip().strip("/")
    if explicit_slug:
        bind_session_project(sid, project_id, program_slug=explicit_slug)
        return explicit_slug

    if existing and existing.get("program_slug"):
        return str(existing["program_slug"])

    env_slug = os.environ.get("DDE_PROGRAM_SLUG", "").strip().strip(
        "/"
    ) or os.environ.get("OASE_PROGRAM_SLUG", "").strip().strip("/")
    if env_slug:
        bind_session_project(sid, project_id, program_slug=env_slug)
        return env_slug

    from tools.mcp_server.hub_dav import _tool_dav_read

    for lock_filename in (".oase-project-lock.json", ".dde-project-lock.json"):
        try:
            lock_raw = _tool_dav_read(
                {"project_id": project_id, "path": lock_filename, "session_id": sid}
            )
            lock_data = json.loads(lock_raw)
            if isinstance(lock_data, dict):
                lock_slug = (
                    str(
                        lock_data.get("bound_program_slug")
                        or lock_data.get("bound_program_dir")
                        or ""
                    )
                    .strip()
                    .strip("/")
                )
                if lock_slug.startswith("workspace/"):
                    lock_slug = lock_slug[len("workspace/") :].strip("/")
                if lock_slug:
                    bind_session_project(sid, project_id, program_slug=lock_slug)
                    return lock_slug
        except Exception:
            continue

    raise ValueError(
        f"`program_slug` is required for project {project_id!r} in chat session {sid!r}: "
        "pass `program_slug` explicitly (no global default program slug is assumed)."
    )
