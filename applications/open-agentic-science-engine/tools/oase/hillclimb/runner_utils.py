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

"""Subprocess, hashing, URL sanitization, safe file I/O, and throwaway program utilities."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from .config import HillclimbConfig

_CTRL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f\u0085\u2028\u2029]")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")
_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$|^[0-9A-Fa-f:]+$")
_VALID_PATH_RE = re.compile(r"^[A-Za-z0-9._~/%-]*$")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Match any RFC 3986 scheme (bounded length + lookbehind to avoid O(N^2) restarts)
# and consume greedily up to the final '@' before '/' or whitespace.
_USERINFO_URL_RE = re.compile(
    r"(?<![a-zA-Z0-9])([a-zA-Z][a-zA-Z0-9+.-]{0,30}://)([^/\s]+)@"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)((?:proxy-)?authorization[\"']?\s*:\s*[\"']?(?:bearer|basic|token)\s+|bearer\s+)([^\s,;\"']+)"
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|api[_-]?key|apikey|key|password|passwd|secret|"
    r"client_secret|auth|auth_token|access_token|refresh_token|session_token)=)([^&\s#\"',;)\]}]+)"
)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)

SENSITIVE_SCION_ENV_VARS: tuple[str, ...] = (
    "SCION_HUB_URL",
    "SCION_HUB_ENDPOINT",
    "SCION_BEARER_TOKEN",
    "SCION_HUB_TOKEN",
    "SCION_TRANSPORT_TOKEN",
    "SCION_TRANSPORT_TOKEN_FILE",
    "SCION_IAP_CLIENT_SECRET",
    "SCION_IAP_REFRESH_TOKEN",
    "OASE_IAP_CREDENTIALS_PATH",
    "SCION_CREDENTIALS_PATH",
    "SCION_MCP_HTTP_TOKEN_FILE",
)
_SENSITIVE_SCION_ENV_VARS_UPPER = frozenset(v.upper() for v in SENSITIVE_SCION_ENV_VARS)


def strip_sensitive_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a shallow copy of *env* (or ``os.environ``) with Scion Hub secrets removed."""
    source = os.environ if env is None else env
    return {
        k: v
        for k, v in source.items()
        if k.upper() not in _SENSITIVE_SCION_ENV_VARS_UPPER
    }


def sanitize_hub_url(raw: str) -> tuple[str | None, str | None]:
    """Validate and sanitize a Scion Hub URL for HTTP(S) probing and persistence.

    Returns ``(clean_base_url, error_message)``. Enforces ``https`` for remote
    hosts (allowing ``http`` only for loopback), validates hostname, port
    (1..65535), and RFC 3986 path characters, and strips authority credentials,
    query parameters, and fragments. Error messages are static and never echo
    raw input substrings.
    """
    if not isinstance(raw, str) or not raw:
        return None, "Hub URL must be a non-empty string."
    if _CTRL_OR_SPACE_RE.search(raw):
        return None, "Hub URL contains whitespace or control characters."
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port  # Raises ValueError for non-numeric or >65535 ports.
    except ValueError:
        return None, "Invalid Hub URL or port."
    if port is not None and port < 1:
        return None, "Invalid Hub URL or port."
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None, "Hub URL scheme must be 'http' or 'https'."
    hostname = parts.hostname
    if not hostname or not _VALID_HOST_RE.match(hostname):
        return None, "Hub URL hostname is missing or contains invalid characters."
    if scheme == "http" and hostname.lower() not in _LOOPBACK_HOSTS:
        return None, "Hub URL must use 'https' for non-loopback hosts."
    clean_path = parts.path.rstrip("/")
    if not _VALID_PATH_RE.match(clean_path):
        return None, "Hub URL path contains invalid characters."
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    clean_url = urllib.parse.urlunsplit((scheme, netloc, clean_path, "", ""))
    return clean_url, None


def sanitize_text(text: str) -> str:
    """Redact credentials in embedded URLs, query parameters, and auth headers."""
    redacted = _USERINFO_URL_RE.sub(r"\1[REDACTED]@", text)
    redacted = _SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def sanitize_excerpt(text: str, max_len: int) -> str:
    """Redact credentials before stripping and truncating diagnostic text."""
    return sanitize_text(text).strip()[:max_len]


def sanitize_obj(obj: Any) -> Any:
    """Recursively apply :func:`sanitize_text` to all strings inside dicts/lists."""
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, list):
        return [sanitize_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(sanitize_obj(v) for v in obj)
    if isinstance(obj, dict):
        return {
            (sanitize_text(k) if isinstance(k, str) else k): sanitize_obj(v)
            for k, v in obj.items()
        }
    return obj


def sanitize_markdown_inline(text: str) -> str:
    """Sanitize untrusted diagnostic text for safe single-line Markdown rendering.

    Redacts credentials, strips ASCII/Unicode control and line-separator chars,
    collapses whitespace/newlines to single spaces, and replaces backticks so
    untrusted text cannot inject Markdown headings, list items, or code spans.
    """
    cleaned = sanitize_text(text)
    cleaned = _CTRL_CHARS_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned.replace("`", "'")


def check_no_symlink_components(base_dir: Path, rel_path: Path) -> str | None:
    """Return an error reason if *rel_path* or any intermediate component is a symlink."""
    cur = base_dir
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            return f"symlink component rejected: {part}"
    return None


_PY_IMPORTABLE_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".pth",
)


def _walk_python_package_no_symlinks(pkg_dir: Path, root_dir: Path) -> str | None:
    """Recursively walk a regular package directory, rejecting symlinked subdirs or Python files."""
    walk_errors: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        walk_errors.append(
            f"unreadable directory under PYTHONPATH ({exc.filename or pkg_dir}): {exc}"
        )

    for root_str, dirnames, filenames in os.walk(
        pkg_dir, followlinks=False, onerror=_on_walk_error
    ):
        root_path = Path(root_str)
        # Dot-prefixed directories (e.g., .venv, .pytest_cache, .git) cannot be
        # imported as Python packages or subpackages; prune before symlink checks.
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for dname in list(dirnames):
            dpath = root_path / dname
            try:
                is_sym = dpath.is_symlink()
            except OSError as exc:
                rel_d = dpath.relative_to(root_dir).as_posix()
                return f"unreadable directory under PYTHONPATH ({rel_d}): {exc}"
            if is_sym:
                rel_d = dpath.relative_to(root_dir).as_posix()
                return f"symlinked directory under PYTHONPATH rejected: {rel_d}"
        for fname in filenames:
            if not fname.lower().endswith(_PY_IMPORTABLE_SUFFIXES):
                continue
            fpath = root_path / fname
            try:
                is_sym = fpath.is_symlink()
            except OSError as exc:
                rel_f = fpath.relative_to(root_dir).as_posix()
                return f"unreadable file under PYTHONPATH ({rel_f}): {exc}"
            if is_sym:
                rel_f = fpath.relative_to(root_dir).as_posix()
                return f"symlinked file under PYTHONPATH rejected: {rel_f}"
    if walk_errors:
        return walk_errors[0]
    return None


def check_pythonpath_dir_entries_no_symlinks(root_dir: Path) -> str | None:
    """Reject symlinked *root_dir*, direct symlinked Python entries, or symlinked modules in subpackages.

    Skips non-importable hidden entries (starting with ``.``, e.g. ``.git``,
    ``.venv``, ``.pytest_cache``). Walks ``__pycache__`` and all identifier-named
    subdirectories without ``pyvenv.cfg`` exemptions. Fails closed on unreadable
    directories.
    """
    if root_dir.is_symlink():
        return f"symlink PYTHONPATH directory rejected: {root_dir}"
    if not root_dir.is_dir():
        return None
    try:
        entries = list(os.scandir(root_dir))
    except OSError as exc:
        return f"unreadable PYTHONPATH directory ({root_dir}): {exc}"
    for entry in entries:
        name = entry.name
        if name.startswith("."):
            continue
        try:
            if entry.is_symlink():
                lower = name.lower()
                is_importable = (
                    lower.endswith(_PY_IMPORTABLE_SUFFIXES)
                    or name.isidentifier()
                    or entry.is_dir(follow_symlinks=True)
                )
                if is_importable:
                    return f"symlinked PYTHONPATH entry rejected: {root_dir / name}"
                continue
            if entry.is_dir(follow_symlinks=False) and name.isidentifier():
                sub_err = _walk_python_package_no_symlinks(root_dir / name, root_dir)
                if sub_err is not None:
                    return sub_err
        except OSError as exc:
            return f"unsafe PYTHONPATH entry ({root_dir / name}): {exc}"
    return None


def check_pythonpath_tree_no_symlinks(repo_path: Path) -> str | None:
    """Validate ``<repo>/tools`` and the full ``<repo>/tools/oase/`` package tree against symlinks."""
    tools_dir = repo_path / "tools"
    dir_err = check_pythonpath_dir_entries_no_symlinks(tools_dir)
    if dir_err is not None:
        return dir_err
    oase_pkg = tools_dir / "oase"
    if oase_pkg.is_symlink():
        return f"symlinked package rejected: {oase_pkg}"
    if not oase_pkg.is_dir():
        return None
    walk_errors: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        walk_errors.append(
            f"unreadable directory under tools/oase ({exc.filename or oase_pkg}): {exc}"
        )

    for root_str, dirnames, filenames in os.walk(
        oase_pkg, followlinks=False, onerror=_on_walk_error
    ):
        root_path = Path(root_str)
        for dname in list(dirnames):
            dpath = root_path / dname
            if dpath.is_symlink():
                rel_d = dpath.relative_to(repo_path).as_posix()
                return f"symlinked directory under tools/oase rejected: {rel_d}"
        for fname in filenames:
            fpath = root_path / fname
            if fpath.is_symlink():
                rel_f = fpath.relative_to(repo_path).as_posix()
                return f"symlinked file under tools/oase rejected: {rel_f}"
    if walk_errors:
        return walk_errors[0]
    return None


def _darwin_root_symlinks() -> frozenset[Path]:
    """Return macOS root OS symlinks (``/tmp -> /private/tmp``, ``/var -> /private/var``)."""
    if sys.platform == "darwin":
        return frozenset({Path("/tmp"), Path("/var")})
    return frozenset()


def _trusted_base_ancestors() -> set[Path]:
    """Return trusted OS/environment base dirs and their ancestors (e.g. macOS /var -> /private/var)."""
    roots: list[Path] = list(_darwin_root_symlinks())
    for getter in (Path.cwd, lambda: Path(tempfile.gettempdir())):
        try:
            roots.append(getter())
        except OSError:
            continue
    try:
        roots.append(Path.home())
    except RuntimeError:
        pass
    ancestors: set[Path] = set()
    for r in roots:
        ancestors.add(r)
        ancestors.update(r.parents)
        try:
            res = r.resolve()
        except OSError:
            continue
        ancestors.add(res)
        ancestors.update(res.parents)
    return ancestors


def validate_no_symlink_ancestors(path: Path, *, label: str = "directory") -> None:
    """Fail closed with ``OSError`` if *path* contains ``..`` or traverses any symlink.

    Walks unresolved components below trusted OS/base ancestor prefixes
    (``cwd``, ``home``, ``tempfile.gettempdir()``, and macOS ``/tmp``/``/var``),
    preserving macOS ``/var -> /private/var`` and ``/tmp -> /private/tmp``
    compatibility while rejecting any symlink underneath them.
    """
    if ".." in path.parts:
        raise OSError(f"Refusing parent traversal ('..') in {label}: {path}")
    darwin_roots = _darwin_root_symlinks()
    if path not in darwin_roots and path.is_symlink():
        raise OSError(f"Refusing symlink {label}: {path}")
    anchored = path if path.is_absolute() else (Path.cwd() / path)
    ancestors = _trusted_base_ancestors()
    cur = Path(anchored.anchor) if anchored.anchor else Path(".")
    walk_parts = anchored.parts[1:] if anchored.anchor else anchored.parts
    for part in walk_parts:
        if part == ".":
            continue
        cur = cur / part
        if cur not in ancestors and cur.is_symlink():
            raise OSError(
                f"Refusing {label} traversing symlink component ({cur}): {path}"
            )


def validate_safe_state_file(path: Path, *, label: str | None = None) -> None:
    """Fail closed if *path* is a symlink (including dangling) or an existing non-regular file."""
    desc = label or path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"Refusing symlink {desc}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing non-regular {desc}: {path}")


def validate_safe_state_dir(path: Path, *, label: str | None = None) -> None:
    """Fail closed if *path* is a symlink (including dangling) or an existing non-directory."""
    desc = label or path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"Refusing to access symlink {desc}: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Refusing non-directory {desc}: {path}")


def _ensure_safe_dir(directory: Path) -> None:
    validate_no_symlink_ancestors(directory, label="directory")
    directory.mkdir(parents=True, exist_ok=True)
    validate_no_symlink_ancestors(directory, label="directory")


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 *content* to *path*, refusing symlinks."""
    if ".." in path.parts:
        raise OSError(f"Refusing parent traversal ('..') in output path: {path}")
    _ensure_safe_dir(path.parent)
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlink: {path}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        if path.is_symlink():
            raise OSError(f"Refusing to overwrite symlink: {path}")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def append_line_nofollow(path: Path, line: str) -> None:
    """Append one UTF-8 line to *path* using ``O_NOFOLLOW | O_NONBLOCK`` and ``S_ISREG``."""
    if ".." in path.parts:
        raise OSError(f"Refusing parent traversal ('..') in append path: {path}")
    _ensure_safe_dir(path.parent)
    if path.is_symlink():
        raise OSError(f"Refusing to append to symlink: {path}")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
    fd = os.open(path, flags, 0o600)
    needs_leading_newline = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to append to non-regular file: {path}")
        if st.st_size > 0 and not line.startswith("\n"):
            os.lseek(fd, -1, os.SEEK_END)
            needs_leading_newline = os.read(fd, 1) != b"\n"
    except BaseException:
        os.close(fd)
        raise
    payload = (("\n" + line) if needs_leading_newline else line).encode("utf-8")
    with os.fdopen(fd, "ab") as fh:
        fh.write(payload)
        fh.flush()


def safe_read_bytes(path: Path, *, max_bytes: int = 10 * 1024 * 1024) -> bytes:
    """Read a regular non-symlink file with ``O_NOFOLLOW | O_NONBLOCK`` and size cap."""
    if path.is_symlink():
        raise OSError(f"Refusing to read symlink: {path}")
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to read non-regular file: {path}")
        if st.st_size > max_bytes:
            raise ValueError(
                f"File exceeds maximum allowed size ({max_bytes} bytes): {path}"
            )
    except BaseException:
        os.close(fd)
        raise
    chunks: list[bytes] = []
    total = 0
    with os.fdopen(fd, "rb") as fh:
        while True:
            chunk = fh.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"File exceeds maximum allowed size ({max_bytes} bytes): {path}"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def safe_read_text(path: Path, *, max_bytes: int = 10 * 1024 * 1024) -> str:
    """Read a regular non-symlink UTF-8 text file safely with size cap."""
    data = safe_read_bytes(path, max_bytes=max_bytes)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"File is not valid UTF-8 ({path}): {exc}") from exc


def safe_int(value: Any, default: int = -1) -> int:
    """Convert an untrusted JSON scalar to ``int``, rejecting booleans and malformed values."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


@contextlib.contextmanager
def state_dir_lock(state_dir: Path) -> Iterator[None]:
    """Acquire an exclusive lock on *state_dir* using ``O_NOFOLLOW | O_NONBLOCK`` + ``fcntl.flock``."""
    _ensure_safe_dir(state_dir)
    lock_path = state_dir / ".hillclimb.lock"
    if lock_path.is_symlink():
        raise OSError(f"Refusing symlink lock file: {lock_path}")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | _O_NOFOLLOW | _O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing non-regular lock file: {lock_path}")
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
        try:
            yield
        finally:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
    finally:
        os.close(fd)


def sha256_file_with_size(path: Path) -> tuple[str, int]:
    """Compute ``(sha256_hex, total_bytes_read)`` of a regular non-symlink file in one stream."""
    if path.is_symlink():
        raise OSError(f"Refusing to hash symlink: {path}")
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing to hash non-regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    h = hashlib.sha256()
    total_bytes = 0
    with os.fdopen(fd, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
            total_bytes += len(chunk)
    return h.hexdigest(), total_bytes


def sha256_file(path: Path) -> str:
    """Compute SHA-256 of a regular non-symlink file (``O_NOFOLLOW | O_NONBLOCK``)."""
    return sha256_file_with_size(path)[0]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class CmdOutput:
    """Structured result of a subprocess command invocation."""

    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    timed_out: bool = False

    def parse_json(self) -> Any | None:
        text = self.stdout.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            if text[-1] not in "}]":
                return None
            # Some CLI commands print leading diagnostic lines before JSON.
            # Use raw_decode at matching line-start offsets to avoid O(N^2) slicing.
            opening = "{" if text[-1] == "}" else "["
            decoder = json.JSONDecoder()
            pos = 0
            text_len = len(text)
            for line in text.splitlines(keepends=True):
                stripped = line.lstrip()
                if stripped.startswith(opening):
                    offset = pos + (len(line) - len(stripped))
                    try:
                        obj, end = decoder.raw_decode(text, offset)
                    except (json.JSONDecodeError, RecursionError):
                        pass
                    else:
                        if end == text_len:
                            return obj
                pos += len(line)
            return None


def _decode_stream(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def run_cmd(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 60,
) -> CmdOutput:
    """Run a subprocess cleanly without shell injection; never swallow timeouts."""
    t0 = time.monotonic()
    child_env = strip_sensitive_env(env)
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
            check=False,
        )
        return CmdOutput(
            argv=argv,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    except subprocess.TimeoutExpired as exc:
        return CmdOutput(
            argv=argv,
            returncode=124,
            stdout=_decode_stream(exc.stdout),
            stderr=_decode_stream(exc.stderr),
            duration_seconds=round(time.monotonic() - t0, 4),
            timed_out=True,
        )
    except FileNotFoundError as exc:
        return CmdOutput(
            argv=argv,
            returncode=127,
            stdout="",
            stderr=str(exc),
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    except OSError as exc:
        return CmdOutput(
            argv=argv,
            returncode=126,
            stdout="",
            stderr=str(exc),
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def run_oase(
    cfg: HillclimbConfig,
    args: list[str],
    *,
    project_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> CmdOutput:
    """Invoke the configured oase CLI with optional --project and env overrides."""
    base_cmd = cfg.resolved_oase_cmd()
    if not base_cmd:
        return CmdOutput(
            argv=["oase", *args],
            returncode=127,
            stdout="",
            stderr="oase CLI not found on PATH and --oase-bin/--oase-python not configured.",
            duration_seconds=0.0,
        )
    uses_module_fallback = len(base_cmd) >= 3 and base_cmd[-2:] == ["-m", "oase.cli"]
    try:
        env = cfg.resolved_env(include_repo_pythonpath=uses_module_fallback)
    except OSError as exc:
        return CmdOutput(
            argv=list(base_cmd),
            returncode=126,
            stdout="",
            stderr=str(exc),
            duration_seconds=0.0,
        )
    if project_dir is not None:
        env["OASE_PROJECT"] = str(project_dir)
    if extra_env:
        env.update(extra_env)

    argv = list(base_cmd)
    if project_dir is not None:
        argv.extend(["--project", str(project_dir)])
    argv.extend(args)
    return run_cmd(
        argv,
        env=env,
        cwd=project_dir,
        timeout=cfg.command_timeout_seconds if timeout is None else timeout,
    )


def init_throwaway_program(
    cfg: HillclimbConfig,
    parent_dir: Path,
    slug: str = "hc-throwaway",
) -> tuple[Path, CmdOutput]:
    """Initialize a fresh throwaway OASE program directory via ``oase init``."""
    prog_dir = parent_dir / slug
    res = run_oase(cfg, ["init", str(prog_dir)])
    return prog_dir, res
