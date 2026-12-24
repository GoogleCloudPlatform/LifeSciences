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

"""Stdlib-only ``sys.path`` bootstrap and ``SCION_SCICORE_PATH`` validation for Surface Bridge."""

from __future__ import annotations

import os
import stat
import sys
import sysconfig
from pathlib import Path

_TRUSTED_SUB_OS_SYMLINKS: frozenset[tuple[Path, str]] = frozenset(
    {
        (Path("/var"), "run"),
        (Path("/var"), "tmp"),
        (Path("/var"), "lock"),
    }
)


def _is_known_os_ancestor_symlink(anc: Path) -> bool:
    return anc.parent == Path("/") or (anc.parent, anc.name) in _TRUSTED_SUB_OS_SYMLINKS


def _is_trusted_ancestor_dir(anc: Path, euid: int | None) -> bool:
    try:
        anc_lst = os.lstat(anc)
    except OSError:
        return False
    if stat.S_ISLNK(anc_lst.st_mode):
        if (
            euid is None
            or anc_lst.st_uid != 0
            or not _is_known_os_ancestor_symlink(anc)
        ):
            return False
        try:
            anc_st = os.stat(anc)
        except OSError:
            return False
    else:
        anc_st = anc_lst
    if not stat.S_ISDIR(anc_st.st_mode):
        return False
    if euid is not None and anc_st.st_uid not in (0, euid):
        return False
    if (
        os.name == "posix"
        and (anc_st.st_mode & 0o022)
        and not (anc_st.st_mode & stat.S_ISVTX)
    ):
        return False
    return True


def _is_safe_regular_or_dir_stat(
    st: os.stat_result, euid: int | None, *, expect_dir: bool | None = None
) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return False
    if expect_dir is True and not stat.S_ISDIR(st.st_mode):
        return False
    if expect_dir is False and not stat.S_ISREG(st.st_mode):
        return False
    if expect_dir is None and not (
        stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)
    ):
        return False
    if euid is not None and st.st_uid not in (0, euid):
        return False
    if os.name == "posix" and (st.st_mode & 0o022):
        return False
    return True


def _is_safe_tree(root_dir: Path, euid: int | None) -> bool:
    """Recursively validate all files and subdirectories under *root_dir* without following symlinks."""
    stack = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        return False
                    if not _is_safe_regular_or_dir_stat(st, euid):
                        return False
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            return False
    return True


def is_safe_env_scicore_dir(raw_path: str) -> str | None:
    """Validate an explicit ``SCION_SCICORE_PATH`` override before adding it to ``sys.path``."""
    expanded = os.path.expanduser(raw_path).rstrip("/\\")
    if not expanded or not os.path.isabs(expanded):
        return None
    normalized = os.path.normpath(expanded)
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    target_path = Path(normalized)

    # Validate every logical ancestor and every resolved ancestor of realpath(normalized).
    real_normalized = os.path.realpath(normalized)
    real_target = Path(real_normalized)
    for anc in (*target_path.parents, *real_target.parents):
        if not _is_trusted_ancestor_dir(anc, euid):
            return None

    pkg_dir = target_path / "scicore"
    init_file = pkg_dir / "__init__.py"
    for candidate, expect_dir in (
        (target_path, True),
        (pkg_dir, True),
        (init_file, False),
    ):
        try:
            st = os.lstat(candidate)
        except OSError:
            return None
        if not _is_safe_regular_or_dir_stat(st, euid, expect_dir=expect_dir):
            return None

    # Validate every module, bytecode cache, and subpackage inside `scicore/` without following symlinks.
    if not _is_safe_tree(pkg_dir, euid):
        return None

    # Reject symlinked, untrusted-owner, or group/world-writable entries inside target_path,
    # recursively validating every importable subdirectory (including PEP 420 namespace packages).
    try:
        with os.scandir(target_path) as it:
            for entry in it:
                if entry.name == "scicore":
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    return None
                if not _is_safe_regular_or_dir_stat(st, euid):
                    return None
                if stat.S_ISDIR(st.st_mode) and (
                    entry.name.isidentifier() or entry.name == "__pycache__"
                ):
                    if not _is_safe_tree(Path(entry.path), euid):
                        return None
    except OSError:
        return None

    return real_normalized


def _collect_site_dirs() -> set[str]:
    site_mod = sys.modules.get("site")
    if site_mod is None:
        return set()
    site_dirs: set[str] = set()
    for getter_name in ("getsitepackages", "getusersitepackages"):
        getter = getattr(site_mod, getter_name, None)
        if not callable(getter):
            continue
        try:
            val = getter()
        except Exception:
            continue
        items = (
            [val]
            if isinstance(val, str)
            else list(val)
            if isinstance(val, (list, tuple))
            else []
        )
        for item in items:
            if isinstance(item, str) and item:
                site_dirs.add(os.path.realpath(item))
    return site_dirs


def _collect_stdlib_dirs() -> set[str]:
    """Collect pure-Python and C-extension (``lib-dynload``) stdlib roots, including base venv prefixes."""
    stdlib_dirs = {
        os.path.realpath(os.path.dirname(mod_file))
        for mod in (os, stat)
        if (mod_file := getattr(mod, "__file__", None))
    }

    def _add_stdlib_paths(sc_paths: dict[str, str]) -> None:
        for key in ("stdlib", "platstdlib"):
            val = sc_paths.get(key)
            if isinstance(val, str) and val:
                stdlib_dirs.add(os.path.realpath(val))
                stdlib_dirs.add(os.path.realpath(os.path.join(val, "lib-dynload")))

    # Inside a venv, sysconfig.get_paths() can point `platstdlib` at the venv root while
    # `lib-dynload` lives under the base interpreter (`sys.base_prefix` / `sys.base_exec_prefix`).
    base_overrides: dict[str, str] = {}
    if base_prefix := getattr(sys, "base_prefix", ""):
        base_overrides["base"] = base_prefix
        base_overrides["installed_base"] = base_prefix
    if base_exec_prefix := getattr(sys, "base_exec_prefix", ""):
        base_overrides["platbase"] = base_exec_prefix
        base_overrides["installed_platbase"] = base_exec_prefix

    var_sets: tuple[dict[str, str] | None, ...] = (
        (None, dict(base_overrides)) if base_overrides else (None,)
    )
    for sc_vars in var_sets:
        try:
            sc_paths = (
                sysconfig.get_paths()
                if sc_vars is None
                else sysconfig.get_paths(vars=sc_vars)
            )
        except Exception:
            continue
        if isinstance(sc_paths, dict):
            _add_stdlib_paths(sc_paths)
    return stdlib_dirs


def sys_path_insert_index_before_site() -> int:
    """Return the first ``sys.path`` index belonging to site-packages, strictly after stdlib."""
    stdlib_dirs = _collect_stdlib_dirs()
    site_dirs = _collect_site_dirs()

    last_stdlib_idx = -1
    for idx, entry in enumerate(sys.path):
        if entry and os.path.realpath(entry) in stdlib_dirs:
            last_stdlib_idx = idx
    for idx, entry in enumerate(sys.path):
        if idx <= last_stdlib_idx or not entry:
            continue
        real = os.path.realpath(entry)
        base = os.path.basename(real.rstrip("/\\"))
        if real in site_dirs or base in ("site-packages", "dist-packages"):
            return idx
    return len(sys.path)


def bootstrap_bridge_sys_path(script_dir: str, repo_root: str) -> None:
    """Insert verified local ``scicore``/``tools`` roots after stdlib and before site-packages."""
    candidates: list[str] = []

    env_scicore = os.environ.get("SCION_SCICORE_PATH", "").strip()
    if env_scicore:
        safe_env = is_safe_env_scicore_dir(env_scicore)
        if safe_env:
            candidates.append(safe_env)

    # Standalone staged layout: `<bin_dir>/scicore_pkg/scicore` + `<bin_dir>/tools/mcp_server`.
    staged_scicore = os.path.join(script_dir, "scicore_pkg")
    has_staged_scicore = os.path.isfile(
        os.path.join(staged_scicore, "scicore", "__init__.py")
    )
    has_staged_tools = os.path.isfile(
        os.path.join(script_dir, "tools", "mcp_server", "__init__.py")
    )
    if has_staged_scicore:
        candidates.append(staged_scicore)
    if has_staged_tools:
        candidates.append(script_dir)

    # Checkout layout: only fall back to parent directory when not running from a complete staged layout.
    if (
        not (has_staged_scicore and has_staged_tools)
        and os.path.isfile(os.path.join(repo_root, "scicore", "__init__.py"))
        and os.path.isfile(
            os.path.join(repo_root, "tools", "mcp_server", "__init__.py")
        )
    ):
        candidates.append(repo_root)

    insert_at = sys_path_insert_index_before_site()
    for cand in candidates:
        if cand not in sys.path:
            sys.path.insert(insert_at, cand)
            insert_at += 1
