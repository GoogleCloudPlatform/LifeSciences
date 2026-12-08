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

"""Configuration resolution for OASE hill-climbing verification.

Reads all installation paths, binaries, and optional Scion Hub endpoints from
explicit CLI flags, environment variables, or a user-supplied TOML config file.
Never hardcodes Hub URLs, project UUIDs, service accounts, or model names.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib

from ..core.paths import is_safe_to_open
from .runner_utils import (
    check_pythonpath_tree_no_symlinks,
    safe_read_text,
    strip_sensitive_env,
    validate_no_symlink_ancestors,
)


def detect_oase_repo(start: Path | None = None) -> Path | None:
    """Locate the enclosing OASE repository root from ``__file__`` or *start*."""
    origin = (start or Path(__file__)).resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / ".oase-repo").is_file() or (
            (candidate / "tools" / "oase").is_dir()
            and (candidate / "templates").is_dir()
        ):
            return candidate
    return None


@dataclass
class HillclimbConfig:
    """Resolved target configuration for an OASE installation verification run."""

    oase_repo_path: Path | None = None
    oase_cli_cmd: list[str] = field(default_factory=list)
    oase_python_bin: Path | None = None
    scion_hub_url: str | None = None
    state_dir: Path = field(default_factory=lambda: Path.cwd() / ".oase-hillclimb")
    include_live_network: bool = False
    strict_upstream: bool = False
    command_timeout_seconds: int = 60

    def resolved_oase_cmd(self) -> list[str]:
        """Return the argv prefix used to invoke the oase CLI."""
        if self.oase_cli_cmd:
            return list(self.oase_cli_cmd)
        if self.oase_python_bin is not None:
            # Explicit python override must not silently fall back to ambient PATH `oase`.
            # Pass -P so commands invoked without project_dir do not prepend CWD to sys.path.
            return [str(self.oase_python_bin), "-P", "-m", "oase.cli"]
        oase_bin = shutil.which("oase")
        if oase_bin:
            return [oase_bin]
        return []

    def resolved_env(self, *, include_repo_pythonpath: bool = False) -> dict[str, str]:
        """Build a clean environment dict for oase subprocess invocations.

        Only injects ``<oase_repo_path>/tools`` onto ``PYTHONPATH`` when
        *include_repo_pythonpath* is ``True`` (for repo-local probes such as
        ``T0-03``, ``T1-05``, ``T1-07``, or ``python -P -m oase.cli`` fallback
        invocations), so installed ``oase`` console scripts exercise their real
        virtualenv installation rather than being masked by ``PYTHONPATH``.
        """
        # Never forward Scion Hub URL/tokens/IAP secrets or ambient PYTHONPATH
        # into unrelated child subprocesses; T3-03 reads cfg.scion_hub_url in-process.
        env = strip_sensitive_env()
        env.pop("PYTHONPATH", None)
        env["PYTHONSAFEPATH"] = "1"
        env.setdefault("OASE_NO_DIRTY_WARNING", "1")
        if include_repo_pythonpath and self.oase_repo_path:
            sym_err = check_pythonpath_tree_no_symlinks(self.oase_repo_path)
            if sym_err is not None:
                raise OSError(
                    f"Refusing symlink in OASE repo PYTHONPATH target: {sym_err}"
                )
            tools_dir = self.oase_repo_path / "tools"
            if tools_dir.is_dir():
                env["PYTHONPATH"] = str(tools_dir)
        return env


def _load_toml(path: Path, *, required: bool) -> dict[str, Any]:
    if not path.exists():
        if required:
            raise ValueError(f"Config file not found: {path}")
        return {}
    if not is_safe_to_open(path) or not path.is_file():
        raise ValueError(f"Config path must be a regular non-symlink file: {path}")
    try:
        raw_text = safe_read_text(path, max_bytes=1 * 1024 * 1024)
        data = tomllib.loads(raw_text)
    except (tomllib.TOMLDecodeError, OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"Failed to parse TOML config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"TOML config {path} must decode to a table.")
    return data


def _require_optional_str(
    cli_val: str | None,
    env_var: str,
    section: dict[str, Any],
    toml_key: str,
    flag_name: str,
) -> str | None:
    """Resolve CLI > env > TOML with fail-closed validation on empty/non-string inputs."""
    if cli_val is not None:
        if not cli_val.strip():
            raise ValueError(f"{flag_name} must not be empty.")
        return cli_val.strip()
    env_val = os.environ.get(env_var)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    toml_val = section.get(toml_key)
    if toml_val is not None:
        if not isinstance(toml_val, str) or not toml_val.strip():
            raise ValueError(
                f"Config key {toml_key!r} must be a non-empty string, got {toml_val!r}."
            )
        return toml_val.strip()
    return None


def _safe_expanduser(raw: str) -> Path:
    """Expand ``~`` in *raw*, converting missing-HOME ``RuntimeError`` into ``ValueError``."""
    try:
        return Path(raw).expanduser()
    except RuntimeError as exc:
        raise ValueError(
            f"Cannot expand '~' in path {raw!r} without HOME set: {exc}"
        ) from exc


def _resolve_executable_override(raw: str) -> Path:
    """Resolve an executable override without dereferencing virtualenv symlinks.

    Bare command names (no path separator and not starting with ``~``) resolve
    via ``shutil.which``; explicit relative or absolute paths are converted to
    un-dereferenced absolute paths so they remain valid when subprocesses run
    with ``cwd=project_dir``.
    """
    has_sep = (
        os.sep in raw
        or (os.altsep is not None and os.altsep in raw)
        or raw.startswith("~")
    )
    if not has_sep:
        found = shutil.which(raw)
        if found:
            return Path(found).absolute()
        return Path(raw)
    return _safe_expanduser(raw).absolute()


_OASE_CORE_MODULES = (
    "click",
    "yaml",
    "requests",
    "jinja2",
    "mistune",
    "numpy",
    "zstandard",
)


def _current_python_has_oase_deps() -> bool:
    """Return True if ``sys.executable`` can import OASE's core CLI startup dependencies."""
    return all(importlib.util.find_spec(mod) is not None for mod in _OASE_CORE_MODULES)


_MAX_SHEBANG_BYTES = 4096


def _probe_shebang_python(bin_path: Path) -> Path | None:
    """Inspect a wrapper script's ``#!`` shebang for an explicit absolute Python path."""
    try:
        with bin_path.open("rb") as fh:
            first_line = fh.readline(_MAX_SHEBANG_BYTES + 1)
    except OSError:
        return None
    if (
        not first_line.startswith(b"#!")
        or b"\x00" in first_line
        or len(first_line) > _MAX_SHEBANG_BYTES
    ):
        return None
    try:
        decoded = first_line[2:].decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts = decoded.strip().split()
    if not parts:
        return None
    interp = Path(parts[0])
    if (
        not interp.is_absolute()
        or ".." in interp.parts
        or not interp.name.lower().startswith("python")
    ):
        return None
    try:
        if interp.is_file() and (os.name == "nt" or os.access(interp, os.X_OK)):
            return interp.absolute()
    except (OSError, ValueError):
        return None
    return None


def _probe_sibling_python(bin_path: Path) -> Path | None:
    """Locate a Python interpreter for an existing ``oase`` executable.

    Inspects an explicit absolute Python ``#!`` shebang in *bin_path* first (so
    symlinked or shim scripts in shared directories like ``/usr/local/bin`` or
    ``~/.local/bin`` resolve their target virtualenv interpreter rather than a
    neighboring system Python), then falls back to sibling ``python3``/``python``
    binaries in ``bin_path.parent`` (for shell wrappers or Windows ``.exe``
    launchers). Fails closed unless *bin_path* is an absolute path to an existing
    executable file so an unresolved bare command name or nonexistent path can
    never probe CWD or a shared parent directory. Preserves virtualenv symlinks
    (uses ``.absolute()``, never ``.resolve()``) so CPython discovers
    ``pyvenv.cfg``.
    """
    if not bin_path.is_absolute() or not bin_path.is_file():
        return None
    if os.name != "nt" and not os.access(bin_path, os.X_OK):
        return None
    shebang_py = _probe_shebang_python(bin_path)
    if shebang_py is not None:
        return shebang_py
    candidates = (
        ("python.exe", "python3.exe", "python3", "python")
        if os.name == "nt"
        else ("python3", "python")
    )
    parent = bin_path.parent
    for name in candidates:
        cand = parent / name
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand.absolute()
    return None


def resolve_config(
    *,
    config_file: Path | None = None,
    oase_repo: str | None = None,
    oase_bin: str | None = None,
    oase_python: str | None = None,
    hub_url: str | None = None,
    state_dir: str | None = None,
    live: bool = False,
    strict_upstream: bool = False,
    timeout: int = 60,
    auto_detect: bool = False,
) -> HillclimbConfig:
    """Resolve configuration with precedence: CLI flag > env var > TOML file."""
    file_cfg: dict[str, Any] = {}
    if config_file is not None:
        file_cfg = _load_toml(config_file, required=True)
    else:
        try:
            home_dir: Path | None = Path.home()
        except RuntimeError:
            home_dir = None
        if home_dir is not None:
            default_toml = home_dir / ".config" / "oase_hillclimb" / "config.toml"
            if default_toml.exists():
                file_cfg = _load_toml(default_toml, required=False)

    raw_section = file_cfg.get("oase", file_cfg)
    if not isinstance(raw_section, dict):
        raise ValueError("TOML config [oase] section must be a table.")
    section: dict[str, Any] = raw_section

    py_str = _require_optional_str(
        oase_python, "OASE_PYTHON_BIN", section, "python_bin", "--oase-python"
    )
    bin_str = _require_optional_str(
        oase_bin, "OASE_CLI_BIN", section, "cli_bin", "--oase-bin"
    )
    bin_path = _resolve_executable_override(bin_str) if bin_str else None

    repo_str = _require_optional_str(
        oase_repo, "OASE_REPO_PATH", section, "repo_path", "--oase-repo"
    )
    if repo_str:
        repo_path: Path | None = _safe_expanduser(repo_str).resolve()
    elif auto_detect and not py_str and not bin_str:
        repo_path = detect_oase_repo()
    else:
        repo_path = None

    # Preserve venv symlink path (never .resolve() a virtualenv bin/python symlink,
    # or CPython loses its pyvenv.cfg discovery). When --oase-bin is explicitly set
    # without --oase-python, prefer a sibling/shebang python in the target install
    # rather than binding Python probes to the caller's sys.executable. Under
    # auto_detect, prefer an installed `oase` binary on PATH first so T0-01 exercises
    # the real console script installed by tools/install.sh, falling back to
    # sys.executable only when it can import OASE's core startup modules.
    cli_cmd: list[str] = []
    if py_str:
        py_path: Path | None = _resolve_executable_override(py_str)
    elif bin_path is not None:
        py_path = _probe_sibling_python(bin_path)
    elif auto_detect:
        ambient_oase = shutil.which("oase")
        if ambient_oase:
            ambient_bin = Path(ambient_oase).absolute()
            cli_cmd = [str(ambient_bin)]
            py_path = _probe_sibling_python(ambient_bin)
        elif _current_python_has_oase_deps():
            py_path = Path(sys.executable).absolute()
        else:
            py_path = None
    else:
        py_path = None

    if bin_path is not None:
        cli_cmd = [str(bin_path)]
    elif not cli_cmd and py_path is not None:
        cli_cmd = [str(py_path), "-P", "-m", "oase.cli"]

    resolved_hub = _require_optional_str(
        hub_url, "SCION_HUB_URL", section, "hub_url", "--hub-url"
    )

    st_str = _require_optional_str(
        state_dir, "OASE_HILLCLIMB_STATE_DIR", section, "state_dir", "--state-dir"
    )
    raw_state = _safe_expanduser(st_str) if st_str else (Path.cwd() / ".oase-hillclimb")
    try:
        validate_no_symlink_ancestors(raw_state, label="state_dir")
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    # Keep un-dereferenced absolute path so downstream symlink checks still see the leaf.
    resolved_state = raw_state.absolute()

    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ValueError(f"--timeout must be positive, got {timeout}")

    return HillclimbConfig(
        oase_repo_path=repo_path,
        oase_cli_cmd=cli_cmd,
        oase_python_bin=py_path,
        scion_hub_url=resolved_hub,
        state_dir=resolved_state,
        include_live_network=live,
        strict_upstream=strict_upstream,
        command_timeout_seconds=timeout,
    )
