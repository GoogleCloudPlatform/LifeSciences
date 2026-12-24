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

"""Atomic private JSON, pinned directory walks, and private key-file helpers for the OASE Surface Bridge."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Union

try:
    import grp
    import pwd
except ImportError:  # pragma: no cover - non-POSIX
    grp = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

PathLike = Union[str, "os.PathLike[str]"]

_MAX_SYMLINK_HOPS = 8
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_LEGACY_OASE_MIGRATE_NAMES: frozenset[str] = frozenset({"oase"})
_STANDARD_XDG_ANCESTORS: frozenset[str] = frozenset(
    {".config", ".local", "share", ".cache"}
)
# CPython lists `os.rename` (not `os.replace`) in `os.supports_dir_fd`, even
# though both accept `src_dir_fd`/`dst_dir_fd` on POSIX platforms.
_POSIX_PINNED_DIR_SUPPORTED = (
    os.name == "posix"
    and os.open in getattr(os, "supports_dir_fd", ())
    and os.mkdir in getattr(os, "supports_dir_fd", ())
    and os.rename in getattr(os, "supports_dir_fd", ())
    and os.unlink in getattr(os, "supports_dir_fd", ())
    and os.stat in getattr(os, "supports_dir_fd", ())
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def canonical_json(obj: Any) -> str:
    """Serialize ``obj`` into deterministic compact JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _abs_no_resolve(path: PathLike) -> Path:
    """Return an absolute normalized path without dereferencing symlinks."""
    return Path(os.path.abspath(str(Path(os.fspath(path)).expanduser())))


def _allow_sticky_writable(
    *, is_leaf: bool, created_any: bool, require_private_leaf: bool
) -> bool:
    """Sticky writable dirs (e.g. /tmp) are permitted only for pre-existing ancestors or non-private leaves."""
    return ((not is_leaf) and (not created_any)) or (
        is_leaf and not require_private_leaf
    )


def _is_single_user_private_group(euid: int | None, gid: int) -> bool:
    """Return True when *gid* is *euid*'s single-member User Private Group."""
    if euid is None or pwd is None or grp is None:
        return False
    try:
        pw = pwd.getpwuid(euid)
        gr = grp.getgrgid(gid)
    except KeyError:
        return False
    return (
        gr.gr_gid == pw.pw_gid
        and gr.gr_name == pw.pw_name
        and set(gr.gr_mem) <= {pw.pw_name}
    )


def _validate_private_dir_stat(
    directory: Path | str,
    st: os.stat_result,
    euid: int | None,
    *,
    allow_sticky_writable: bool,
    allow_group_writable: bool = False,
) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Target path is not a directory: {directory}")
    if euid is not None and st.st_uid not in (0, euid):
        raise OSError(f"Target directory {directory} has untrusted owner.")
    if os.name == "posix" and (st.st_mode & 0o022):
        sticky_ok = allow_sticky_writable and bool(st.st_mode & stat.S_ISVTX)
        group_only_ok = (
            allow_group_writable
            and euid is not None
            and st.st_uid == euid
            and not (st.st_mode & 0o002)
            and _is_single_user_private_group(euid, st.st_gid)
        )
        if not (sticky_ok or group_only_ok):
            raise OSError(
                f"Target directory {directory} must not be group- or world-writable "
                f"(mode {stat.S_IMODE(st.st_mode):04o})."
            )


_TRUSTED_SUB_OS_SYMLINKS: frozenset[tuple[Path, str]] = frozenset(
    {
        (Path("/var"), "run"),
        (Path("/var"), "tmp"),
        (Path("/var"), "lock"),
    }
)


def _is_known_os_ancestor_symlink(parent: Path, name: str) -> bool:
    """Only top-level '/' mounts (e.g. macOS /var, /tmp) and /var/{run,tmp,lock} may be OS symlinks.

    Restricting by path prevents UID-0 symlinks inside /tmp, $HOME, or staging dirs
    from bypassing intermediate-symlink rejection when running as root in containers.
    """
    return parent == Path("/") or (parent, name) in _TRUSTED_SUB_OS_SYMLINKS


def _resolve_trusted_ancestor_symlink(
    cur_fd: int,
    cur_prefix: Path,
    part: str,
    remaining_parts: list[str],
    euid: int | None,
) -> Path | None:
    """If *part* is a root-owned OS symlink (e.g. macOS /var -> /private/var), return the redirected path."""
    if (
        euid is None
        or not _is_known_os_ancestor_symlink(cur_prefix, part)
        or os.readlink not in getattr(os, "supports_dir_fd", ())
    ):
        return None
    try:
        lst = os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
    except OSError:
        return None
    if not (stat.S_ISLNK(lst.st_mode) and lst.st_uid == 0):
        return None
    link_target = os.readlink(part, dir_fd=cur_fd)
    resolved_prefix = Path(os.path.normpath(os.path.join(str(cur_prefix), link_target)))
    return resolved_prefix.joinpath(*remaining_parts)


def _is_migratable_legacy_dir(
    part: str,
    st: os.stat_result,
    euid: int | None,
    migrate_legacy_dir_names: frozenset[str],
    *,
    remaining_hops: int = 0,
) -> bool:
    """Return True for single-member UPG 0775 (never shared-group or 0777) opted-in legacy dirs near the leaf."""
    max_hops = 1 if part == "oase" else 2
    return (
        part in migrate_legacy_dir_names
        and remaining_hops <= max_hops
        and os.name == "posix"
        and stat.S_ISDIR(st.st_mode)
        and euid is not None
        and st.st_uid == euid
        and not (st.st_mode & stat.S_ISVTX)
        and bool(st.st_mode & 0o020)
        and not (st.st_mode & 0o002)
        and _is_single_user_private_group(euid, st.st_gid)
    )


def _walk_pinned_dir_fd(
    abs_dir: Path,
    *,
    create: bool,
    mode: int,
    require_private_leaf: bool,
    migrate_legacy_dir_names: frozenset[str] = frozenset(),
    allow_group_writable: bool = False,
    symlink_depth: int = 0,
) -> int:
    """Component-by-component POSIX ``dir_fd`` walk with ``O_NOFOLLOW`` and per-hop ``fstat`` validation."""
    if symlink_depth > _MAX_SYMLINK_HOPS:
        raise OSError(f"Too many symlink hops while resolving {abs_dir}")
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    dir_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    )
    parts = [p for p in abs_dir.parts if p not in ("", "/")]
    cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NONBLOCK", 0))
    cur_prefix = Path("/")
    created_any = False
    try:
        _validate_private_dir_stat(
            cur_prefix,
            os.fstat(cur_fd),
            euid,
            allow_sticky_writable=bool(parts) or not require_private_leaf,
        )
        for idx, part in enumerate(parts):
            is_leaf = idx == len(parts) - 1
            next_prefix = cur_prefix / part
            created_this = False
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise FileNotFoundError(str(next_prefix)) from None
                try:
                    os.mkdir(part, mode, dir_fd=cur_fd)
                    created_this = True
                    created_any = True
                except FileExistsError:
                    pass
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno not in (
                    errno.ELOOP,
                    errno.ENOTDIR,
                    getattr(errno, "EMLINK", -1),
                ):
                    raise
                redirected = (
                    _resolve_trusted_ancestor_symlink(
                        cur_fd, cur_prefix, part, parts[idx + 1 :], euid
                    )
                    if (not created_any and (not is_leaf or not require_private_leaf))
                    else None
                )
                if redirected is None:
                    raise OSError(
                        f"Refusing symlink or non-directory component: {next_prefix}"
                    ) from None
                os.close(cur_fd)
                cur_fd = -1
                return _walk_pinned_dir_fd(
                    redirected,
                    create=create,
                    mode=mode,
                    require_private_leaf=require_private_leaf,
                    migrate_legacy_dir_names=migrate_legacy_dir_names,
                    allow_group_writable=allow_group_writable,
                    symlink_depth=symlink_depth + 1,
                )

            try:
                st = os.fstat(next_fd)
                if created_this and hasattr(os, "fchmod"):
                    os.fchmod(next_fd, mode)
                    st = os.fstat(next_fd)
                elif _is_migratable_legacy_dir(
                    part,
                    st,
                    euid,
                    migrate_legacy_dir_names,
                    remaining_hops=len(parts) - 1 - idx,
                ) and hasattr(os, "fchmod"):
                    os.fchmod(next_fd, 0o700)
                    st = os.fstat(next_fd)
                allow_upg_ancestor = (
                    not is_leaf
                    and not created_any
                    and part in _STANDARD_XDG_ANCESTORS
                    and euid is not None
                    and st.st_uid == euid
                    and _is_single_user_private_group(euid, st.st_gid)
                )
                _validate_private_dir_stat(
                    next_prefix,
                    st,
                    euid,
                    allow_sticky_writable=_allow_sticky_writable(
                        is_leaf=is_leaf,
                        created_any=created_any,
                        require_private_leaf=require_private_leaf,
                    ),
                    allow_group_writable=allow_group_writable or allow_upg_ancestor,
                )
            except BaseException:
                os.close(next_fd)
                raise

            os.close(cur_fd)
            cur_fd = next_fd
            cur_prefix = next_prefix

        out_fd = cur_fd
        cur_fd = -1
        return out_fd
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


def _walk_pinned_dir_fallback(
    abs_dir: Path,
    *,
    create: bool,
    mode: int,
    require_private_leaf: bool,
    migrate_legacy_dir_names: frozenset[str] = frozenset(),
    allow_group_writable: bool = False,
) -> Path:
    """Non-``dir_fd`` component-by-component directory validation and creation fallback."""
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    parts = list(abs_dir.parts)
    if not parts:
        raise OSError(f"Invalid empty target directory: {abs_dir}")
    cur = Path(parts[0])
    created_any = False
    for idx, part in enumerate(parts[1:], start=1):
        is_leaf = idx == len(parts) - 1
        cur = cur / part
        created_this = False
        try:
            lst = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                raise FileNotFoundError(str(cur)) from None
            try:
                os.mkdir(cur, mode)
                created_this = True
                created_any = True
            except FileExistsError:
                pass
            lst = os.lstat(cur)
        if stat.S_ISLNK(lst.st_mode):
            if (
                created_any
                or (is_leaf and require_private_leaf)
                or euid is None
                or lst.st_uid != 0
                or not _is_known_os_ancestor_symlink(cur.parent, part)
            ):
                raise OSError(f"Refusing symlinked directory component: {cur}")
            st = os.stat(cur)
        else:
            st = lst
        if created_this and hasattr(os, "chmod"):
            os.chmod(cur, mode)
            st = os.lstat(cur)
        elif (
            not stat.S_ISLNK(lst.st_mode)
            and _is_migratable_legacy_dir(
                part,
                st,
                euid,
                migrate_legacy_dir_names,
                remaining_hops=len(parts) - 1 - idx,
            )
            and hasattr(os, "chmod")
        ):
            os.chmod(cur, 0o700)
            st = os.lstat(cur)
        allow_upg_ancestor = (
            not is_leaf
            and not created_any
            and part in _STANDARD_XDG_ANCESTORS
            and euid is not None
            and st.st_uid == euid
            and _is_single_user_private_group(euid, st.st_gid)
        )
        _validate_private_dir_stat(
            cur,
            st,
            euid,
            allow_sticky_writable=_allow_sticky_writable(
                is_leaf=is_leaf,
                created_any=created_any,
                require_private_leaf=require_private_leaf,
            ),
            allow_group_writable=allow_group_writable or allow_upg_ancestor,
        )
    return abs_dir


def open_pinned_dir(
    target_dir: PathLike,
    *,
    create: bool,
    mode: int = 0o700,
    require_private_leaf: bool = True,
    migrate_legacy_oase_parent: bool = False,
    migrate_legacy_dir_names: frozenset[str] = frozenset(),
    allow_group_writable: bool = False,
) -> tuple[int | None, Path]:
    """Validate (and optionally create) *target_dir* hop-by-hop without symlink TOCTOU, returning ``(dir_fd, abs_dir)``.

    ``migrate_legacy_oase_parent=True`` adds ``"oase"`` to ``migrate_legacy_dir_names``
    across both ancestor and leaf hops regardless of ``create``.
    ``allow_group_writable=True`` permits user-owned ``0775`` directories (never world-writable
    ``0o002``) for read-only user input/receipt opens under Linux User Private Groups.
    """
    if create and allow_group_writable:
        raise ValueError(
            "allow_group_writable=True is only permitted for read-only (create=False) opens."
        )
    abs_dir = _abs_no_resolve(target_dir)
    effective_migrate = (
        _LEGACY_OASE_MIGRATE_NAMES if migrate_legacy_oase_parent else frozenset()
    ) | frozenset(migrate_legacy_dir_names)
    if _POSIX_PINNED_DIR_SUPPORTED:
        dir_fd = _walk_pinned_dir_fd(
            abs_dir,
            create=create,
            mode=mode,
            require_private_leaf=require_private_leaf,
            migrate_legacy_dir_names=effective_migrate,
            allow_group_writable=allow_group_writable,
        )
        return dir_fd, abs_dir
    return None, _walk_pinned_dir_fallback(
        abs_dir,
        create=create,
        mode=mode,
        require_private_leaf=require_private_leaf,
        migrate_legacy_dir_names=effective_migrate,
        allow_group_writable=allow_group_writable,
    )


@contextlib.contextmanager
def pinned_dir(
    target_dir: PathLike,
    *,
    create: bool,
    mode: int = 0o700,
    require_private_leaf: bool = True,
    migrate_legacy_oase_parent: bool = False,
    migrate_legacy_dir_names: frozenset[str] = frozenset(),
    allow_group_writable: bool = False,
) -> Iterator[tuple[int | None, Path]]:
    """Context manager wrapping :func:`open_pinned_dir` that always closes ``dir_fd``."""
    dir_fd, abs_dir = open_pinned_dir(
        target_dir,
        create=create,
        mode=mode,
        require_private_leaf=require_private_leaf,
        migrate_legacy_oase_parent=migrate_legacy_oase_parent,
        migrate_legacy_dir_names=migrate_legacy_dir_names,
        allow_group_writable=allow_group_writable,
    )
    try:
        yield dir_fd, abs_dir
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def _read_bytes_from_pinned_dir(
    dir_fd: int | None,
    name: str,
    *,
    dir_path: Path | None,
    max_bytes: int,
    forbidden_mode_bits: int,
    source: str,
) -> tuple[bytes, os.stat_result]:
    """Open *name* inside a pinned directory with ``O_NOFOLLOW | O_NONBLOCK`` and validate type, owner, mode, and size."""
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or "\x00" in name
        or "/" in name
        or "\\" in name
        or (os.sep and os.sep in name)
        or (os.altsep and os.altsep in name)
    ):
        raise OSError(f"Invalid filename component for pinned directory read: {name!r}")
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = -1
    try:
        try:
            if dir_fd is not None:
                fd = os.open(name, open_flags, dir_fd=dir_fd)
            else:
                if dir_path is None:
                    raise OSError("dir_path is required when dir_fd is None")
                full = dir_path / name
                if full.is_symlink():
                    raise OSError(f"Refusing symlinked file: {source}")
                fd = os.open(str(full), open_flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise OSError(f"Refusing symlinked file: {source}") from None
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{source} must be a regular file.")
        if euid is not None and st.st_uid not in (0, euid):
            raise OSError(f"{source} is not owned by the current user.")
        if os.name == "posix" and (st.st_mode & forbidden_mode_bits):
            expected_mode = "0600" if forbidden_mode_bits == 0o077 else "non-writable"
            raise OSError(
                f"{source} has overly permissive mode "
                f"{stat.S_IMODE(st.st_mode):04o}; expected {expected_mode}."
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise OSError(f"{source} exceeds maximum size of {max_bytes} bytes.")
    return raw, st


def read_private_file_bytes_from_pinned_dir(
    dir_fd: int | None,
    name: str,
    *,
    dir_path: Path | None = None,
    max_bytes: int = 4096,
    source: str | None = None,
) -> bytes:
    """Read a strictly private ``0600`` regular file relative to an already-pinned directory."""
    raw, _st = _read_bytes_from_pinned_dir(
        dir_fd,
        name,
        dir_path=dir_path,
        max_bytes=max_bytes,
        forbidden_mode_bits=0o077,
        source=source or name,
    )
    return raw


def read_private_file_bytes(
    path: PathLike,
    *,
    max_bytes: int = 4096,
    source: str | None = None,
    migrate_legacy_oase_parent: bool = False,
) -> bytes:
    """Read a strictly private ``0600`` regular file via a validated pinned parent directory."""
    abs_target = _abs_no_resolve(path)
    label = source or str(abs_target)
    with pinned_dir(
        abs_target.parent,
        create=False,
        require_private_leaf=True,
        migrate_legacy_oase_parent=migrate_legacy_oase_parent,
    ) as (opened_fd, parent):
        return read_private_file_bytes_from_pinned_dir(
            opened_fd,
            abs_target.name,
            dir_path=parent,
            max_bytes=max_bytes,
            source=label,
        )


def decode_secret_key_bytes(
    raw: bytes, *, min_bytes: int = 16, source: str = "signing key"
) -> bytes:
    """Decode a case-insensitive 64-hex ASCII key, ASCII passphrase, or verbatim raw binary key."""
    try:
        raw_ascii = raw.decode("ascii")
    except UnicodeDecodeError:
        raw_ascii = None
    if raw_ascii is not None:
        stripped = raw_ascii.strip()
        if _HEX64_RE.match(stripped.lower()):
            return bytes.fromhex(stripped)
        key_bytes = stripped.encode("ascii")
        if len(key_bytes) < min_bytes:
            raise ValueError(f"{source} must contain at least {min_bytes} raw bytes.")
        return key_bytes
    if len(raw) < min_bytes:
        raise ValueError(f"{source} must contain at least {min_bytes} raw bytes.")
    return raw


def read_json_from_pinned_dir(
    dir_fd: int | None,
    name: str,
    *,
    dir_path: Path | None = None,
    max_bytes: int = 262_144,
    strict: bool = False,
) -> tuple[dict[str, Any] | None, os.stat_result | None]:
    """Read a regular, trusted-owner, non-group/world-writable JSON object relative to a pinned directory."""
    try:
        raw, st = _read_bytes_from_pinned_dir(
            dir_fd,
            name,
            dir_path=dir_path,
            max_bytes=max_bytes,
            forbidden_mode_bits=0o022,
            source=name,
        )
        loaded = json.loads(raw.decode("utf-8"))
        if not isinstance(loaded, dict):
            if strict:
                raise ValueError(f"{name} is not a JSON object.")
            return None, None
        return loaded, st
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        if strict:
            raise
        return None, None


def read_private_json_bounded(
    path: PathLike,
    *,
    max_bytes: int = 262_144,
    strict: bool = False,
    migrate_legacy_oase_parent: bool = False,
) -> tuple[dict[str, Any] | None, os.stat_result | None]:
    """Open *path* via a validated pinned parent directory and read a bounded JSON object."""
    abs_target = _abs_no_resolve(path)
    try:
        with pinned_dir(
            abs_target.parent,
            create=False,
            require_private_leaf=True,
            migrate_legacy_oase_parent=migrate_legacy_oase_parent,
        ) as (dir_fd, parent):
            return read_json_from_pinned_dir(
                dir_fd,
                abs_target.name,
                dir_path=parent,
                max_bytes=max_bytes,
                strict=strict,
            )
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        if strict:
            raise
        return None, None


def write_private_json(
    path: PathLike,
    obj: Mapping[str, Any],
    *,
    migrate_legacy_oase_parent: bool = False,
) -> os.stat_result:
    """Atomically write ``obj`` as 0600 JSON (creating parent directories with 0700), refusing symlinks.

    Returns the ``fstat`` result of the newly written regular file.
    """
    abs_target = _abs_no_resolve(path)
    if abs_target.is_symlink():
        raise OSError(f"Refusing to overwrite symlink target: {abs_target}")

    euid = os.geteuid() if hasattr(os, "geteuid") else None
    dir_fd, parent = open_pinned_dir(
        abs_target.parent,
        create=True,
        mode=0o700,
        require_private_leaf=True,
        migrate_legacy_oase_parent=migrate_legacy_oase_parent,
    )
    target_name = abs_target.name
    tmp_name = f".{target_name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = parent / tmp_name
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    created_tmp = False

    def _check_existing_target() -> None:
        try:
            if dir_fd is not None:
                existing_st = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
            else:
                existing_st = os.lstat(abs_target)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(existing_st.st_mode):
            raise OSError(
                f"Refusing to overwrite symlink or non-regular target: {abs_target}"
            )
        if euid is not None and existing_st.st_uid not in (0, euid):
            raise OSError(
                f"Refusing to overwrite target owned by another user: {abs_target}"
            )

    written_stat: os.stat_result
    try:
        _check_existing_target()
        if dir_fd is not None:
            fd = os.open(tmp_name, open_flags, 0o600, dir_fd=dir_fd)
        else:
            fd = os.open(str(tmp_path), open_flags, 0o600)
        created_tmp = True
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            json.dump(obj, fh, indent=2, sort_keys=True)
            fh.flush()
            written_stat = os.fstat(fh.fileno())
        _check_existing_target()
        if dir_fd is not None:
            os.replace(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.replace(tmp_path, abs_target)
        created_tmp = False
        return written_stat
    except BaseException:
        if fd >= 0:
            os.close(fd)
        if created_tmp:
            try:
                if dir_fd is not None:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                else:
                    os.unlink(tmp_path)
            except OSError:
                pass
        raise
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def read_json(path: PathLike) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning ``None`` when the file is absent."""
    resolved = os.path.expanduser(os.fspath(path))
    try:
        with open(resolved, encoding="utf-8") as fh:
            obj = json.load(fh)
    except FileNotFoundError:
        return None
    if not isinstance(obj, dict):
        raise ValueError(f"{resolved} is not a JSON object.")
    return obj
