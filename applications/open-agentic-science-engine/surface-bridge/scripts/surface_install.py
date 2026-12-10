#!/usr/bin/env python3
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

"""Surface-aware skill, rule, MCP server, and Agent Registry sync for OASE.

Supported public agent harnesses:
  antigravity   ~/.gemini/config/{skills,rules,mcp_config.json}  (symlinks or copy; legacy fallback: ~/.gemini/antigravity)
  gemini_agent  <workspace>/{skills,rules,.gemini-agent/bin,.gemini-agent/mcp_servers.json,.gemini-agent/policies.jsonl} (copies)
  workbench     $OASE_WORKBENCH_SKILLS_DIR or /workspace/skills or /home/sandbox/skills (copies)

Ownership rules:
  * Only entries recorded in `.oase_install_manifest.json` (or byte-identical copies /
    matching symlinks) are ever replaced or removed.
  * Same-named user entries not owned by this installer are never overwritten; they
    are reported as UNMANAGED_NAME_CONFLICT and mark the target FAILED.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

MANIFEST_NAME = ".oase_install_manifest.json"
SURFACES = ("antigravity", "gemini_agent", "workbench")
WORKBENCH_DEFAULT_DIRS: tuple[Path, ...] = (
    Path("/workspace/skills"),
    Path("/home/sandbox/skills"),
)
WORKBENCH_GCS_ARTIFACTS_DIR = Path("/workspace/artifacts/gcs/artifacts")

STATUS_OK = "OK"
STATUS_FAILED = "FAILED"
STATUS_UNCONFIGURED = "UNCONFIGURED"
STATUS_DRY_RUN = "DRY_RUN"

SCION_MCP_REL = Path("tools") / "scion_mcp_server.py"
SCION_MCP_DESCRIPTION = (
    "OASE (Open Agentic Science Engine) Scion Hub connector "
    "(Scion Hub REST + WebDAV + bounded A2A messaging)"
)

_FALLBACK_SCION_ALLOWED_MCP_TOOLS: tuple[str, ...] = (
    "hub_status",
    "list_projects",
    "list_agents",
    "agent_logs",
    "list_conversations",
    "get_messages",
    "dav_list",
    "dav_read",
    "decision_log",
    "dde_finding",
    "send_message",
    "request_work_order",
    "start_agent",
    "create_project",
    "bootstrap_campaign",
    "open_oase_mission_control",
    "oase_mission_snapshot",
    "oase_mission_action",
)


def _derive_scion_allowed_mcp_tools() -> tuple[str, ...]:
    try:
        from tools.mcp_server.tool_schemas import SCION_TOOL_NAMES

        if SCION_TOOL_NAMES:
            return tuple(SCION_TOOL_NAMES)
    except Exception:
        pass
    return _FALLBACK_SCION_ALLOWED_MCP_TOOLS


SCION_ALLOWED_MCP_TOOLS: tuple[str, ...] = _derive_scion_allowed_mcp_tools()


@dataclass
class Target:
    surface: str
    skills_dir: Path | None
    agents_dir: Path | None
    mode: str  # "symlink" or "copy"
    note: str = ""


@dataclass
class TargetResult:
    surface: str
    status: str
    skills_dir: str | None = None
    agents_dir: str | None = None
    installed_skills: int = 0
    installed_agents: int = 0
    pruned: list[str] = field(default_factory=list)
    unmanaged: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    mcp_server: str | None = None
    mcp_config: str | None = None
    errors: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def gemini_agent_workspace() -> Path:
    """Resolve the Gemini Agent workspace directory."""
    explicit = os.environ.get("OASE_GEMINI_AGENT_WORKSPACE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    ws_env = os.environ.get("WORKSPACE_DIR", "").strip()
    if ws_env and (Path(ws_env) / ".gemini-agent").is_dir():
        return Path(ws_env)
    return Path.home() / "gemini-agent-workspace"


def _default_home_dir() -> Path | None:
    try:
        return Path.home()
    except RuntimeError:
        env_home = os.environ.get("HOME", "").strip()
        return Path(env_home) if env_home else None


def _expand_home_relative(raw: str, home: Path | None, env_name: str) -> Path:
    if raw == "~" or raw.startswith(("~/", "~\\")):
        if home is None:
            base = _default_home_dir()
            if base is None:
                raise ValueError(
                    f"{env_name}={raw!r} could not expand home directory '~'"
                )
        else:
            base = home
        if raw == "~":
            return base
        rel = raw[2:].lstrip("/\\")
        if not rel:
            return base
        rel_path = Path(rel)
        if (
            rel_path.is_absolute()
            or rel_path.drive
            or (len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha())
        ):
            raise ValueError(
                f"{env_name}={raw!r} contains an absolute or drive-prefixed path after '~/'"
            )
        return base / rel_path
    if raw.startswith("~"):
        sep_idx = min(
            (i for i in (raw.find("/"), raw.find("\\")) if i != -1),
            default=len(raw),
        )
        tilde_user = raw[:sep_idx]
        try:
            user_home = Path(tilde_user).expanduser()
            expanded = Path(raw).expanduser()
        except RuntimeError as exc:
            raise ValueError(
                f"{env_name}={raw!r} could not expand home directory '~': {exc}"
            ) from exc
        if str(expanded).startswith("~") or str(user_home).startswith("~"):
            raise ValueError(f"{env_name}={raw!r} could not expand home directory '~'")
        if os.name == "nt":
            try:
                is_dir = user_home.is_dir()
            except OSError as exc:
                raise ValueError(f"{env_name}={raw!r}: {exc}") from exc
            if not is_dir:
                raise ValueError(
                    f"{env_name}={raw!r} could not resolve home directory for {tilde_user!r}"
                )
        return expanded
    return Path(raw)


def antigravity_home(home: Path | None = None) -> Path:
    """Resolve the Antigravity global configuration directory.

    Precedence:
      1. ``$OASE_ANTIGRAVITY_HOME`` (stripped and ``~``-expanded) if non-empty.
      2. ``~/.gemini/config`` if that directory exists.
      3. Legacy ``~/.gemini/antigravity`` if that directory exists.
      4. ``~/.gemini/config`` otherwise.
    """
    env = os.environ.get("OASE_ANTIGRAVITY_HOME", "").strip()
    if env:
        p = _expand_home_relative(env, home, "OASE_ANTIGRAVITY_HOME")
        try:
            lst = os.lstat(p)
        except FileNotFoundError:
            return p
        except OSError as exc:
            raise ValueError(f"OASE_ANTIGRAVITY_HOME={env!r}: {exc}") from exc
        if stat.S_ISLNK(lst.st_mode):
            try:
                st = os.stat(p)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError) or exc.errno == errno.ELOOP:
                    raise ValueError(
                        f"OASE_ANTIGRAVITY_HOME={env!r} points to a broken symlink ({p})"
                    ) from exc
                raise ValueError(f"OASE_ANTIGRAVITY_HOME={env!r}: {exc}") from exc
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(
                    f"OASE_ANTIGRAVITY_HOME={env!r} points to an existing non-directory ({p})"
                )
        elif not stat.S_ISDIR(lst.st_mode):
            raise ValueError(
                f"OASE_ANTIGRAVITY_HOME={env!r} points to an existing non-directory ({p})"
            )
        return p
    base = _default_home_dir() if home is None else home
    if base is None:
        raise ValueError(
            "cannot determine home directory for Antigravity; set OASE_ANTIGRAVITY_HOME"
        )
    config_dir = base / ".gemini" / "config"
    legacy_dir = base / ".gemini" / "antigravity"
    try:
        if config_dir.is_dir():
            return config_dir
        if legacy_dir.is_dir():
            return legacy_dir
    except OSError as exc:
        raise ValueError(
            f"cannot inspect Antigravity config directory under {base / '.gemini'}: {exc}"
        ) from exc
    return config_dir


def workbench_skills_dir() -> Path | None:
    """Resolve the Science Workbench skills directory (explicit env or mounted dir)."""
    sk = os.environ.get("OASE_WORKBENCH_SKILLS_DIR")
    if sk:
        return Path(sk)
    for cand in WORKBENCH_DEFAULT_DIRS:
        p = Path(cand)
        if p.is_dir():
            return p
    return None


def workbench_artifacts_dir() -> Path | None:
    """Resolve persistent GCS-mounted artifacts directory inside Science Workbench."""
    env = os.environ.get("OASE_WORKBENCH_ARTIFACTS_DIR")
    if env:
        return Path(env)
    if WORKBENCH_GCS_ARTIFACTS_DIR.is_dir():
        return WORKBENCH_GCS_ARTIFACTS_DIR
    return None


def resolve_target(surface: str) -> Target:
    if surface == "antigravity":
        ag_home = antigravity_home()
        mode = (
            "copy"
            if (os.environ.get("OASE_ANTIGRAVITY_COPY") or "").strip() == "1"
            else "symlink"
        )
        return Target(
            "antigravity",
            ag_home / "skills",
            ag_home / "agents",
            mode,
            note=f"Antigravity global skills/rules ({ag_home}) + mcp_config.json",
        )
    if surface == "gemini_agent":
        ws = gemini_agent_workspace()
        return Target(
            "gemini_agent",
            ws / "skills",
            None,
            "copy",
            note="Gemini Agent workspace skills, rules, standalone MCP server, and tool policy",
        )
    if surface == "workbench":
        sk_path = workbench_skills_dir()
        ag = os.environ.get("OASE_WORKBENCH_AGENTS_DIR")
        ag_path = (
            Path(ag)
            if ag
            else (
                sk_path.parent / "agents"
                if sk_path and (sk_path.parent / "agents").is_dir()
                else None
            )
        )
        note = ""
        if sk_path is None:
            note = (
                "set OASE_WORKBENCH_SKILLS_DIR (or run inside Science Workbench where "
                "/workspace/skills or /home/sandbox/skills is mounted, or use "
                "--publish-agent-registry --workbench-project <GCP_PROJECT_ID>)"
            )
        elif sk_path == Path("/workspace/skills"):
            note = (
                "Science Workbench (/workspace/skills; for fleet-wide persistence use "
                "--publish-agent-registry --workbench-project <GCP_PROJECT_ID>)"
            )
        elif sk_path == Path("/home/sandbox/skills"):
            note = "Science Workbench (/home/sandbox/skills sandbox)"
        return Target("workbench", sk_path, ag_path, "copy", note=note)
    raise ValueError(f"unknown surface {surface!r}; expected one of {SURFACES}")


def detect_surfaces() -> list[str]:
    """Return agent harnesses detected on this host."""
    found = []
    if os.environ.get("OASE_ANTIGRAVITY_HOME", "").strip():
        found.append("antigravity")
    else:
        try:
            if antigravity_home().is_dir():
                found.append("antigravity")
        except (ValueError, OSError):
            pass
    try:
        if (gemini_agent_workspace() / ".gemini-agent").is_dir():
            found.append("gemini_agent")
    except (RuntimeError, OSError):
        pass
    if workbench_skills_dir() is not None:
        found.append("workbench")
    return found


def _read_manifest(d: Path) -> dict[str, list[str]]:
    p = d / MANIFEST_NAME
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {"entries": list(data.get("entries", []))}


def _write_manifest(d: Path, entries: Sequence[str], repo_root: Path) -> None:
    payload = {
        "installed_by": "oase-surface-bridge scripts/install_oase.py",
        "repo_root": str(repo_root),
        "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "entries": sorted(entries),
    }
    tmp = d / (MANIFEST_NAME + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, d / MANIFEST_NAME)


def _make_writable(p: Path) -> None:
    if p.is_symlink():
        return
    if p.is_dir():
        for root, _dirs, files in os.walk(p):
            os.chmod(root, os.stat(root).st_mode | stat.S_IWUSR | stat.S_IXUSR)
            for f in files:
                fp = os.path.join(root, f)
                if not os.path.islink(fp):
                    os.chmod(fp, os.stat(fp).st_mode | stat.S_IWUSR)
    elif p.exists():
        os.chmod(p, os.stat(p).st_mode | stat.S_IWUSR)


def _remove(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        _make_writable(p)
        shutil.rmtree(p)


def _kebab_skill_name(name: str) -> str:
    return name.strip().replace("_", "-").lower()


def _normalize_skill_frontmatter(dst: Path) -> None:
    sk = dst / "SKILL.md"
    if not (dst.is_dir() and not dst.is_symlink() and sk.is_file()):
        return
    try:
        raw = sk.read_text(encoding="utf-8")
    except OSError:
        return
    if not raw.startswith("---\n"):
        return
    end = raw.find("\n---\n", 4)
    if end == -1:
        return
    fm = raw[4:end]
    new_fm, count = re.subn(
        r"(?m)^name:\s*\S+\s*$",
        f"name: {dst.name}",
        fm,
        count=1,
    )
    if count and new_fm != fm:
        sk.write_text("---\n" + new_fm + raw[end:], encoding="utf-8")


_WINERROR_PRIVILEGE_NOT_HELD = 1314


def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _is_symlink_unavailable(exc: OSError) -> bool:
    """Return True when symlink creation is blocked by OS privilege or filesystem support."""
    if getattr(exc, "winerror", None) == _WINERROR_PRIVILEGE_NOT_HELD:
        return True
    return exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP)


def _copy_entry(src: Path, dst: Path, *, copy_links: bool = False) -> None:
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            symlinks=copy_links,
            ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", ".pytest_cache", "*.egg-info"
            ),
        )
        _make_writable(dst)
        _normalize_skill_frontmatter(dst)
    else:
        shutil.copy2(src, dst)
        _make_writable(dst)


def _place(src: Path, dst: Path, mode: str) -> None:
    if dst.is_symlink() or dst.exists():
        _remove(dst)
    if mode == "symlink":
        try:
            os.symlink(src, dst)
            return
        except OSError as exc:
            if not _is_symlink_unavailable(exc):
                raise
            # Windows without Developer Mode / Administrator privileges (WinError 1314)
            # or filesystems without symlink support: fall back to a writable copy.
            _copy_entry(src, dst, copy_links=False)
            return
    _copy_entry(src, dst, copy_links=(mode == "copy_links"))


_TREE_IGNORE_DIRS = {"__pycache__", ".pytest_cache"}


def _tree_digest(p: Path) -> dict[str, bytes]:
    if p.is_file():
        return {"": p.read_bytes()}
    out: dict[str, bytes] = {}
    for root, dirs, files in os.walk(p, followlinks=False):
        dirs[:] = [d for d in dirs if d not in _TREE_IGNORE_DIRS]
        for f in files:
            if f.endswith(".pyc"):
                continue
            fp = Path(root) / f
            out[fp.relative_to(p).as_posix()] = (
                b"symlink:" + os.readlink(fp).encode()
                if fp.is_symlink()
                else fp.read_bytes()
            )
    return out


def _owned(name: str, src: Path, dst: Path, mode: str, previous: set) -> bool:
    if not (dst.is_symlink() or dst.exists()):
        return True
    if name in previous:
        return True
    try:
        if dst.is_symlink():
            return mode == "symlink" and dst.resolve() == src.resolve()
        if src.is_dir() != dst.is_dir():
            return False
        return _tree_digest(src) == _tree_digest(dst)
    except OSError:
        return False


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_json_dict(cfg_path: Path) -> dict:
    """Load a JSON object from ``cfg_path``, treating missing or empty files as ``{}``."""
    try:
        lst = os.lstat(cfg_path)
    except FileNotFoundError:
        return {}
    if stat.S_ISLNK(lst.st_mode):
        try:
            st = os.stat(cfg_path)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or exc.errno == errno.ELOOP:
                raise ValueError(
                    f"{cfg_path}: broken symlink; refusing to overwrite"
                ) from exc
            raise
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f"{cfg_path}: expected a regular JSON file, got non-file path"
            )
    elif not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"{cfg_path}: expected a regular JSON file, got non-file path")
    raw = cfg_path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{cfg_path}: expected JSON object, got {type(data).__name__}")
    return data


def _upsert_servers_list(
    cfg_path: Path, command: str, *, _data: dict | None = None
) -> None:
    data = _load_json_dict(cfg_path) if _data is None else _data
    servers = data.get("servers")
    if not isinstance(servers, list):
        servers = []
    entry = {
        "name": "scion",
        "command": command,
        "args": [],
        "description": SCION_MCP_DESCRIPTION,
        "enabled": True,
    }
    replaced = False
    new_servers = []
    for item in servers:
        if isinstance(item, dict) and item.get("name") == "scion":
            if not replaced:
                new_servers.append(entry)
                replaced = True
        else:
            new_servers.append(item)
    if not replaced:
        new_servers.append(entry)
    data["servers"] = new_servers
    _atomic_write_json(cfg_path, data)


def _upsert_mcp_servers_map(
    cfg_path: Path, command: str, args: list[str], *, _data: dict | None = None
) -> None:
    data = _load_json_dict(cfg_path) if _data is None else _data
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
    mcp_servers["scion"] = {
        "command": command,
        "args": list(args),
        "env": {"PYTHONUNBUFFERED": "1"},
    }
    data["mcpServers"] = mcp_servers
    _atomic_write_json(cfg_path, data)


def _stage_scicore_pkg(repo_root: Path, bin_dir: Path) -> None:
    """Copy `scicore` (including static assets) into `<bin_dir>/scicore_pkg/scicore`."""
    src_pkg = repo_root / "scicore"
    if not src_pkg.is_dir():
        try:
            import scicore as _scicore_mod

            cand_pkg = Path(_scicore_mod.__file__).resolve().parent
            if cand_pkg.is_dir():
                src_pkg = cand_pkg
        except Exception:
            pass
    if not src_pkg.is_dir():
        raise ValueError(f"missing scicore package directory: {src_pkg}")
    dst_pkg = bin_dir / "scicore_pkg" / "scicore"
    dst_pkg.parent.mkdir(parents=True, exist_ok=True)
    _place(src_pkg, dst_pkg, "copy")


def _stage_tools_pkg(repo_root: Path, bin_dir: Path) -> None:
    """Copy `tools` (including `tools/mcp_server/`) into `<bin_dir>/tools` for standalone binaries."""
    src_tools = repo_root / "tools"
    if not src_tools.is_dir():
        raise ValueError(f"missing tools package directory: {src_tools}")
    dst_tools = bin_dir / "tools"
    dst_tools.parent.mkdir(parents=True, exist_ok=True)
    _place(src_tools, dst_tools, "copy")


def upsert_gemini_agent_scion_policy(
    ws: Path,
    tool_names: Sequence[str] = SCION_ALLOWED_MCP_TOOLS,
) -> Path:
    """Idempotently register `allowed_mcp_tools.scion` in `<ws>/.gemini-agent/policies.jsonl`."""
    agent_cfg_dir = ws / ".gemini-agent"
    agent_cfg_dir.mkdir(parents=True, exist_ok=True)
    pol_path = agent_cfg_dir / "policies.jsonl"
    raw_lines = (
        pol_path.read_text(encoding="utf-8").splitlines() if pol_path.is_file() else []
    )
    parsed_lines: list[str] = []
    updated_call_mcp = False
    clean_tools = [str(t) for t in tool_names]

    for ln in raw_lines:
        s = ln.strip()
        if not s:
            continue
        obj = json.loads(s)
        if (
            isinstance(obj, dict)
            and obj.get("canonical_tool_name") == "call_mcp_tool"
            and not updated_call_mcp
        ):
            allowed = obj.get("allowed_mcp_tools")
            if not isinstance(allowed, dict):
                allowed = {}
            allowed["scion"] = clean_tools
            obj["allowed_mcp_tools"] = allowed
            parsed_lines.append(json.dumps(obj))
            updated_call_mcp = True
        else:
            parsed_lines.append(s)

    if not updated_call_mcp:
        parsed_lines.append(
            json.dumps(
                {
                    "canonical_tool_name": "call_mcp_tool",
                    "allowed_mcp_tools": {"scion": clean_tools},
                }
            )
        )

    new_text = "\n".join(parsed_lines) + "\n"
    if not pol_path.is_file() or pol_path.read_text(encoding="utf-8") != new_text:
        tmp = pol_path.with_name(pol_path.name + ".tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, pol_path)
    return pol_path


def _sync_mcp(surface: str, repo_root: Path, result: TargetResult) -> None:
    src_script = repo_root / SCION_MCP_REL
    if not src_script.is_file():
        result.errors.append(f"missing Scion MCP server script: {src_script}")
        return
    try:
        if surface == "gemini_agent":
            ws = gemini_agent_workspace()
            dst_bin = ws / ".gemini-agent" / "bin" / "scion_mcp_server"
            dst_bin.parent.mkdir(parents=True, exist_ok=True)
            _place(src_script, dst_bin, "copy")
            os.chmod(dst_bin, 0o700)
            _stage_scicore_pkg(repo_root, dst_bin.parent)
            _stage_tools_pkg(repo_root, dst_bin.parent)
            cfg_path = ws / ".gemini-agent" / "mcp_servers.json"
            _upsert_servers_list(cfg_path, str(dst_bin))
            upsert_gemini_agent_scion_policy(ws)
            result.mcp_server = str(dst_bin)
            result.mcp_config = str(cfg_path)
        elif surface == "antigravity":
            ag_home = antigravity_home()
            cfg_path = ag_home / "mcp_config.json"
            py_cmd = sys.executable if _is_windows() else "python3"
            if os.environ.get("OASE_ANTIGRAVITY_COPY", "").strip() == "1":
                dst_bin = ag_home / "bin" / "scion_mcp_server"
                dst_bin.parent.mkdir(parents=True, exist_ok=True)
                _place(src_script, dst_bin, "copy")
                os.chmod(dst_bin, 0o700)
                _stage_scicore_pkg(repo_root, dst_bin.parent)
                _stage_tools_pkg(repo_root, dst_bin.parent)
                _upsert_mcp_servers_map(cfg_path, py_cmd, [str(dst_bin)])
                result.mcp_server = str(dst_bin)
            else:
                _upsert_mcp_servers_map(cfg_path, py_cmd, [str(src_script)])
                result.mcp_server = str(src_script)
            result.mcp_config = str(cfg_path)
        elif surface == "workbench" and result.skills_dir:
            wb_skills = Path(result.skills_dir)
            dst_bin = wb_skills.parent / "bin" / "scion_mcp_server"
            dst_bin.parent.mkdir(parents=True, exist_ok=True)
            _place(src_script, dst_bin, "copy")
            os.chmod(dst_bin, 0o700)
            _stage_scicore_pkg(repo_root, dst_bin.parent)
            _stage_tools_pkg(repo_root, dst_bin.parent)
            result.mcp_server = str(dst_bin)
            wb_mcp = os.environ.get("OASE_WORKBENCH_MCP_CONFIG", "").strip()
            if wb_mcp:
                cfg_path = Path(wb_mcp)
                existing = _load_json_dict(cfg_path)
                if isinstance(existing.get("servers"), list):
                    _upsert_servers_list(cfg_path, str(dst_bin), _data=existing)
                else:
                    _upsert_mcp_servers_map(cfg_path, str(dst_bin), [], _data=existing)
                result.mcp_config = str(cfg_path)
    except (OSError, ValueError) as e:
        result.errors.append(f"mcp ({surface}): {e}")


# ---------------------------------------------------------------------------
# Google Cloud Agent Registry Skill Publisher (Science Workbench)
# ---------------------------------------------------------------------------

DEFAULT_AGENT_REGISTRY_ENDPOINT = "https://agentregistry.googleapis.com/v1alpha"
_REGISTRY_SKILL_ID_RE = re.compile(r"^[a-z]+(-[a-z]+)*$")
_REGISTRY_SKILL_ID_MIN, _REGISTRY_SKILL_ID_MAX = 4, 64
_DIGIT_WORDS = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
)
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_REVISION_POLLS = 30

HttpFunc = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict]]


def registry_skill_id(name: str) -> str:
    """Deterministic Agent Registry skill ID (`[a-z-]`, 4-64 chars)."""
    k = _kebab_skill_name(name)
    out = re.sub(r"[0-9]", lambda m: "-" + _DIGIT_WORDS[int(m.group())] + "-", k)
    out = re.sub(r"-+", "-", out).strip("-")
    if not (
        _REGISTRY_SKILL_ID_MIN <= len(out) <= _REGISTRY_SKILL_ID_MAX
        and _REGISTRY_SKILL_ID_RE.match(out)
    ):
        raise ValueError(
            f"AGENT_REGISTRY_SKILL_ID_INVALID: skill {name!r} normalises to {out!r}, "
            f"which is not {_REGISTRY_SKILL_ID_MIN}-{_REGISTRY_SKILL_ID_MAX} characters of [a-z-]."
        )
    return out


def _check_registry_endpoint(ep: str) -> str | None:
    u = urllib.parse.urlparse(ep)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host.endswith(".googleapis.com"):
        return (
            f"AGENT_REGISTRY_ENDPOINT_REFUSED: {ep!r} is not an https://*.googleapis.com "
            f"endpoint (default {DEFAULT_AGENT_REGISTRY_ENDPOINT})."
        )
    return None


@dataclass
class AgentRegistryResult:
    project_id: str
    location: str
    endpoint: str
    status: str
    published: list[str] = field(default_factory=list)
    would_publish: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    revisions: dict[str, str] = field(default_factory=dict)
    workbench_skill_revisions_flag: str = ""
    iam_binding_command: str = ""
    manifest_path: str = ""
    dry_run: bool = False
    capability_state: str = "SCAFFOLDING_ONLY"
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _extract_and_normalize_frontmatter(raw: str, skill_id: str) -> tuple[str, str]:
    desc = f"OASE skill {skill_id}"
    if not raw.startswith("---\n"):
        return raw, desc
    end = raw.find("\n---\n", 4)
    if end == -1:
        return raw, desc
    fm = raw[4:end]
    new_fm, _ = re.subn(r"(?m)^name:\s*\S+\s*$", f"name: {skill_id}", fm, count=1)
    m_desc = re.search(r"(?m)^description:\s*(.+)$", new_fm)
    if m_desc:
        cand = m_desc.group(1).strip().strip("'\"")
        if cand and cand not in (">", ">-", "|", "|-"):
            desc = cand[:500]
    return "---\n" + new_fm + raw[end:], desc


def build_skill_zip(skill_id: str, src_dir: Path) -> tuple[bytes, str, str]:
    """Build a deterministic ZIP archive for a single Agent Registry skill."""
    if not (
        _REGISTRY_SKILL_ID_MIN <= len(skill_id) <= _REGISTRY_SKILL_ID_MAX
        and _REGISTRY_SKILL_ID_RE.match(skill_id)
    ):
        raise ValueError(
            f"AGENT_REGISTRY_SKILL_ID_INVALID: {skill_id!r} is not 4-64 characters of [a-z-]"
        )
    if src_dir.is_symlink():
        raise ValueError(
            f"SKILL_ZIP_SYMLINK_FORBIDDEN: skill directory {src_dir} must not be a symlink"
        )
    if not (src_dir.is_dir() and (src_dir / "SKILL.md").is_file()):
        raise ValueError(f"Skill directory {src_dir} is missing SKILL.md")
    if (src_dir / "SKILL.md").is_symlink():
        raise ValueError(
            f"SKILL_ZIP_SYMLINK_FORBIDDEN: {src_dir / 'SKILL.md'} must not be a symlink"
        )

    resolved_src = src_dir.resolve()
    files: list[tuple[str, Path]] = []
    for root, dirs, filenames in os.walk(src_dir, followlinks=False):
        root_p = Path(root)
        safe_dirs: list[str] = []
        for d in sorted(dirs):
            if d in ("__pycache__", ".git", ".pytest_cache", ".ruff_cache"):
                continue
            dpath = root_p / d
            if dpath.is_symlink():
                raise ValueError(
                    f"SKILL_ZIP_SYMLINK_FORBIDDEN: symlinked directory {dpath} rejected"
                )
            safe_dirs.append(d)
        dirs[:] = safe_dirs
        for fn in sorted(filenames):
            if fn.endswith(".pyc") or fn in (".DS_Store", MANIFEST_NAME):
                continue
            full = root_p / fn
            if full.is_symlink():
                raise ValueError(
                    f"SKILL_ZIP_SYMLINK_FORBIDDEN: symlinked file {full} rejected"
                )
            resolved_full = full.resolve()
            if not resolved_full.is_relative_to(resolved_src):
                raise ValueError(
                    f"SKILL_ZIP_PATH_ESCAPE: {full} resolves outside {resolved_src}"
                )
            if full.is_file():
                files.append((full.relative_to(src_dir).as_posix(), full))
    files.sort(key=lambda item: item[0])

    buf = io.BytesIO()
    description = f"OASE skill {skill_id}"
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, full in files:
            data = full.read_bytes()
            if rel == "SKILL.md":
                norm_text, description = _extract_and_normalize_frontmatter(
                    data.decode("utf-8"), skill_id
                )
                data = norm_text.encode("utf-8")
            zi = zipfile.ZipInfo(filename=rel, date_time=_FIXED_ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            is_exec = bool(full.stat().st_mode & stat.S_IXUSR)
            zi.external_attr = (0o755 if is_exec else 0o644) << 16
            zf.writestr(zi, data)

    zip_bytes = buf.getvalue()
    return zip_bytes, hashlib.sha256(zip_bytes).hexdigest(), description


def _host_search_path() -> str:
    """Return host PATH with `~/.local/bin` prepended using `os.pathsep`."""
    raw_path = os.environ.get("PATH")
    default_path = os.pathsep.join(("/usr/bin", "/bin"))
    local_bin = str(Path.home() / ".local" / "bin")
    parts = [
        p
        for p in (raw_path if raw_path is not None else default_path).split(os.pathsep)
        if p
    ]
    if local_bin not in parts:
        parts.insert(0, local_bin)
    return os.pathsep.join(parts)


def _gcloud_bin() -> str:
    """Resolve the gcloud executable (handles `gcloud.cmd` on Windows)."""
    explicit = os.environ.get("GCLOUD_BIN", "").strip()
    search_path = _host_search_path()
    if explicit:
        return shutil.which(explicit, path=search_path) or explicit
    return shutil.which("gcloud", path=search_path) or "gcloud"


def _get_adc_bearer_token() -> str:
    explicit = os.environ.get("OASE_AGENT_REGISTRY_TOKEN", "").strip()
    if explicit:
        return explicit
    gcloud_override = os.environ.get("GCLOUD_BIN", "").strip()
    try:
        proc = subprocess.run(
            [_gcloud_bin(), "auth", "application-default", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        remediation = (
            f"Remediation: check `GCLOUD_BIN` ({gcloud_override!r}) points to a valid "
            "`gcloud` executable (e.g. `gcloud.cmd` on Windows) or unset it."
            if gcloud_override
            else "Remediation: run `gcloud auth application-default login`."
        )
        raise RuntimeError(
            f"AGENT_REGISTRY_AUTH_FAILED: could not invoke gcloud for ADC token: {exc}. "
            f"{remediation}"
        ) from exc
    tok = proc.stdout.strip()
    if proc.returncode != 0 or not tok:
        raise RuntimeError(
            f"AGENT_REGISTRY_AUTH_FAILED: gcloud exited {proc.returncode}: {proc.stderr.strip()}. "
            "Remediation: run `gcloud auth application-default login`."
        )
    return tok


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse automatic redirects so GCP ADC bearer tokens are never leaked cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _default_registry_http(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict]:
    ep_err = _check_registry_endpoint(url)
    if ep_err:
        raise ValueError(ep_err)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=300) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            parsed = (
                json.loads(raw)
                if raw.strip()
                else {"error": {"message": str(exc.reason)}}
            )
        except ValueError:
            parsed = {"error": {"message": raw[:400] or str(exc.reason)}}
        return exc.code, parsed
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeError(
            f"AGENT_REGISTRY_NETWORK_ERROR: {method} {url}: {exc}"
        ) from exc


def _is_2xx(code: int) -> bool:
    return 200 <= int(code) < 300


class _RegistryError(RuntimeError):
    pass


def _call(
    http_fn: HttpFunc,
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict | None,
    what: str,
) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    code, data = http_fn(method, url, headers, body)
    if not _is_2xx(code):
        raise _RegistryError(
            f"{what} HTTP {code}: {method} {url}: {json.dumps(data)[:300]}"
        )
    return code, (data if isinstance(data, dict) else {})


def _resolve_operation(
    endpoint: str,
    data: dict,
    headers: dict[str, str],
    http_fn: HttpFunc,
    what: str,
    max_polls: int = 30,
    poll_interval_s: float = 2.0,
) -> dict:
    name = str(data.get("name", ""))
    if "/operations/" not in name:
        return data.get("response", data) if data.get("done") else data
    op = data
    url = (
        name
        if name.startswith("http")
        else f"{endpoint.rstrip('/')}/{name.lstrip('/')}"
    )
    ep_err = _check_registry_endpoint(url)
    if ep_err:
        raise _RegistryError(ep_err)
    for i in range(max_polls + 1):
        if op.get("done") is True:
            if "error" in op:
                raise _RegistryError(
                    f"{what} operation {name} failed: {json.dumps(op['error'])[:300]}"
                )
            resp = op.get("response")
            if not isinstance(resp, dict):
                raise _RegistryError(
                    f"{what} operation {name} completed without a response"
                )
            return resp
        if i == max_polls:
            break
        if i and poll_interval_s > 0:
            time.sleep(poll_interval_s)
        _, op = _call(http_fn, "GET", url, headers, None, f"{what} (poll {name})")
    raise _RegistryError(
        f"AGENT_REGISTRY_LRO_TIMEOUT: {what} operation {name} not done after {max_polls} polls"
    )


def _publish_one(
    ep: str,
    parent: str,
    skill_id: str,
    description: str,
    zip_bytes: bytes,
    headers: dict[str, str],
    http: HttpFunc,
    poll_interval_s: float,
) -> tuple[str, dict[str, int]]:
    observed: dict[str, int] = {}
    skill_name = f"{parent}/skills/{skill_id}"
    skill_url = f"{ep}/{skill_name}"
    code, _ = http("GET", skill_url, headers, None)
    observed["skills.get"] = code
    if code == 404:
        c, data = _call(
            http,
            "POST",
            f"{ep}/{parent}/skills?skillId={urllib.parse.quote(skill_id, safe='')}",
            headers,
            {
                "displayName": skill_id[:128],
                "description": description[:2048],
                "type": "SIMPLE",
                "targetState": "TARGET_STATE_DRAFT",
            },
            f"skills.create {skill_id}",
        )
        observed["skills.create"] = c
        if not data:
            raise _RegistryError(
                f"skills.create {skill_id} HTTP {c} returned no operation or resource"
            )
        _resolve_operation(
            ep,
            data,
            headers,
            http,
            f"skills.create {skill_id}",
            poll_interval_s=poll_interval_s,
        )
    elif not _is_2xx(code):
        raise _RegistryError(f"skills.get {skill_id} HTTP {code}: GET {skill_url}")

    c, data = _call(
        http,
        "POST",
        f"{skill_url}/revisions",
        headers,
        {
            "archiveUploadSource": {
                "archiveContent": base64.b64encode(zip_bytes).decode("ascii")
            }
        },
        f"skills.revisions.create {skill_id}",
    )
    observed["skills.revisions.create"] = c
    rev = _resolve_operation(
        ep,
        data,
        headers,
        http,
        f"skills.revisions.create {skill_id}",
        poll_interval_s=poll_interval_s,
    )
    rev_name = str(rev.get("name", ""))
    if not rev_name.startswith(f"{skill_name}/revisions/"):
        raise _RegistryError(
            f"AGENT_REGISTRY_REVISION_UNCONFIRMED: skills.revisions.create {skill_id} "
            f"returned no revision name under {skill_name}/revisions/"
        )
    state = rev.get("state")
    for i in range(_REVISION_POLLS):
        if state == "ACTIVE":
            break
        if state == "FAILED":
            raise _RegistryError(
                f"AGENT_REGISTRY_REVISION_FAILED: {rev_name} failed to compile or ingest"
            )
        if i and poll_interval_s > 0:
            time.sleep(poll_interval_s)
        _, r = _call(
            http,
            "GET",
            f"{ep}/{rev_name}",
            headers,
            None,
            f"skills.revisions.get {skill_id}",
        )
        state = r.get("state")
    if state != "ACTIVE":
        raise _RegistryError(
            f"AGENT_REGISTRY_REVISION_NOT_ACTIVE: {rev_name} state={state!r}"
        )

    c, data = _call(
        http,
        "PATCH",
        f"{skill_url}?updateMask=description,targetState,defaultRevision",
        headers,
        {
            "description": description[:2048],
            "targetState": "TARGET_STATE_ACTIVE",
            "defaultRevision": rev_name,
        },
        f"skills.patch(activate) {skill_id}",
    )
    observed["skills.patch"] = c
    _resolve_operation(
        ep,
        data,
        headers,
        http,
        f"skills.patch(activate) {skill_id}",
        poll_interval_s=poll_interval_s,
    )
    return rev_name, observed


def _trusted_previous(loaded: dict) -> dict[str, dict]:
    if loaded.get("dry_run") is not False or not isinstance(loaded.get("skills"), dict):
        return {}
    out = {}
    for sid, e in loaded["skills"].items():
        obs = e.get("observed_http") if isinstance(e, dict) else None
        if (
            isinstance(obs, dict)
            and obs.get("skills.revisions.create")
            and obs.get("skills.patch")
            and all(_is_2xx(v) for k, v in obs.items() if k != "skills.get")
            and "/revisions/" in str(e.get("default_revision", ""))
        ):
            out[sid] = e
    return out


_GCP_SINGLE_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def publish_agent_registry(
    project_id: str,
    stage_root: Path,
    *,
    location: str = "global",
    endpoint: str | None = None,
    manifest_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    http_fn: HttpFunc | None = None,
    token_fn: Callable[[], str] | None = None,
    poll_interval_s: float = 2.0,
) -> AgentRegistryResult:
    """Publish staged skills under `stage_root/skills/` to Google Cloud Agent Registry."""
    proj = (project_id or os.environ.get("OASE_WORKBENCH_GCP_PROJECT", "")).strip()
    loc = (location or "").strip()
    ep = (
        endpoint
        or os.environ.get("OASE_AGENT_REGISTRY_ENDPOINT")
        or DEFAULT_AGENT_REGISTRY_ENDPOINT
    ).rstrip("/")
    proj_valid = bool(proj and _GCP_SINGLE_SEGMENT_RE.match(proj))
    loc_valid = bool(loc and _GCP_SINGLE_SEGMENT_RE.match(loc))
    cfg_dir = (Path.home() / ".config" / "oase").resolve()
    m_path = manifest_path or (
        cfg_dir / f"oase_agent_registry_{proj if proj_valid else 'unset'}.json"
    )
    iam_cmd = (
        f"gcloud projects add-iam-policy-binding {proj if proj_valid else '<PROJECT_ID>'} "
        '--member="principalSet://agents.global.org-<ORG_ID>.system.id.goog/'
        'attribute.platformContainer/<AGENT_ID>" '
        '--role="roles/agentregistry.viewer"'
    )
    res = AgentRegistryResult(
        project_id=proj,
        location=loc,
        endpoint=ep,
        status=STATUS_OK,
        iam_binding_command=iam_cmd,
        manifest_path=str(m_path),
        dry_run=dry_run,
    )

    def fail(msg: str) -> AgentRegistryResult:
        res.status = STATUS_FAILED
        res.errors.append(msg)
        return res

    if not proj:
        return fail(
            "AGENT_REGISTRY_PROJECT_REQUIRED: pass --workbench-project <GCP_PROJECT_ID> "
            "or set OASE_WORKBENCH_GCP_PROJECT"
        )
    if not proj_valid:
        return fail(
            f"AGENT_REGISTRY_PROJECT_INVALID: {proj!r} must match [a-z0-9][a-z0-9-]{{0,62}}"
        )
    if not loc_valid:
        return fail(
            f"AGENT_REGISTRY_LOCATION_INVALID: {loc!r} must match [a-z0-9][a-z0-9-]{{0,62}}"
        )
    bad_ep = _check_registry_endpoint(ep)
    if bad_ep:
        return fail(bad_ep)

    skills_root = stage_root / "skills"
    if not skills_root.is_dir():
        return fail(f"no skills directory under {stage_root}")

    merged_skills: dict[str, Path] = {}
    origin: dict[str, str] = {}
    for d in sorted(skills_root.iterdir()):
        if not (d.is_dir() and (d / "SKILL.md").is_file()):
            continue
        rid = registry_skill_id(d.name)
        merged_skills[rid] = d
        origin[rid] = d.name
    if not merged_skills:
        return fail(f"no skills/*/SKILL.md under {stage_root}")

    prev_skills: dict[str, dict] = {}
    if m_path.is_file():
        try:
            prev_skills = _trusted_previous(
                json.loads(m_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError) as exc:
            return fail(f"manifest {m_path}: {exc}")

    archives: dict[str, tuple[bytes, str, str]] = {}
    for skill_id, skill_path in sorted(merged_skills.items()):
        try:
            archives[skill_id] = build_skill_zip(skill_id, skill_path)
        except (OSError, ValueError) as exc:
            res.errors.append(f"zip {skill_id}: {exc}")
    if res.errors:
        res.status = STATUS_FAILED
        return res

    def unchanged(sid: str) -> bool:
        e = prev_skills.get(sid, {})
        return (
            not force
            and e.get("sha256") == archives[sid][1]
            and e.get("target_state") == "TARGET_STATE_ACTIVE"
            and bool(e.get("revision_id"))
        )

    if dry_run:
        for sid in sorted(archives):
            (res.unchanged if unchanged(sid) else res.would_publish).append(sid)
        res.status = STATUS_DRY_RUN
        return res

    http = http_fn or _default_registry_http
    headers: dict[str, str] = {"Content-Type": "application/json"}
    try:
        tok = (token_fn or _get_adc_bearer_token)()
        headers["Authorization"] = f"Bearer {tok}"
    except Exception as exc:
        return fail(str(exc))

    parent = f"projects/{proj}/locations/{loc}"
    new_manifest_skills: dict[str, dict] = {}
    for skill_id in sorted(archives):
        zip_bytes, sha256_hex, description = archives[skill_id]
        if unchanged(skill_id):
            res.unchanged.append(skill_id)
            res.revisions[skill_id] = str(prev_skills[skill_id]["revision_id"])
            new_manifest_skills[skill_id] = prev_skills[skill_id]
            continue
        try:
            rev_full, observed = _publish_one(
                ep,
                parent,
                skill_id,
                description,
                zip_bytes,
                headers,
                http,
                poll_interval_s,
            )
        except Exception as exc:
            res.errors.append(f"publish {skill_id}: {exc}")
            continue
        rev_id = rev_full.rsplit("/", 1)[-1]
        res.published.append(skill_id)
        res.revisions[skill_id] = rev_id
        new_manifest_skills[skill_id] = {
            "local_name": origin[skill_id],
            "sha256": sha256_hex,
            "default_revision": rev_full,
            "revision_id": rev_id,
            "target_state": "TARGET_STATE_ACTIVE",
            "observed_http": observed,
        }

    res.workbench_skill_revisions_flag = ",".join(
        f"{sid}@{rev}" for sid, rev in sorted(res.revisions.items())
    )
    if res.errors:
        res.status = STATUS_FAILED
        return res

    try:
        _atomic_write_json(
            m_path,
            {
                "project_id": proj,
                "location": loc,
                "endpoint": ep,
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "dry_run": False,
                "workbench_skill_revisions_flag": res.workbench_skill_revisions_flag,
                "skills": new_manifest_skills,
            },
        )
    except OSError as exc:
        res.status = STATUS_FAILED
        res.errors.append(f"write manifest {m_path}: {exc}")
    return res


def print_registry_result(r: AgentRegistryResult) -> None:
    mode_tag = " (DRY-RUN: no calls made, nothing published)" if r.dry_run else ""
    print(f"\n--- GCP Agent Registry Skill Publisher{mode_tag} ---")
    print(
        f"[{r.status}] project={r.project_id} location={r.location} "
        f"published={len(r.published)} unchanged={len(r.unchanged)}"
        + (f" would_publish={len(r.would_publish)}" if r.dry_run else "")
        + f" capability={r.capability_state}"
    )
    print(f"    manifest: {r.manifest_path}")
    if r.workbench_skill_revisions_flag:
        print(f"    Workbench skill-revisions flag: {r.workbench_skill_revisions_flag}")
    print(f"    IAM binding: {r.iam_binding_command}")
    for e in r.errors:
        print(f"    ERROR {e}")


ESCALATION_REQUIRED = "ESCALATION_REQUIRED"
EXIT_ESCALATION = 3


def needs_escalation(errors: Sequence[str]) -> bool:
    return any("Read-only file system" in e or "Errno 30" in e for e in errors)


def write_hint(errors: Sequence[str]) -> str:
    if needs_escalation(errors):
        return (
            f"{ESCALATION_REQUIRED}: install targets are mounted read-only; "
            "re-run with write access to the target harness configuration directory."
        )
    if any("Permission denied" in e or "Errno 13" in e for e in errors):
        return "permission denied: check ownership of the directory named above"
    return "see the errors above"


def print_results(results: Sequence[TargetResult]) -> None:
    print("\n--- Surface Install Summary ---")
    for r in results:
        print(
            f"[{r.status}] {r.surface}: skills={r.installed_skills} "
            f"skills_dir={r.skills_dir}"
        )
        if r.mcp_server:
            print(
                f"    scion MCP server: {r.mcp_server}"
                + (f" (config: {r.mcp_config})" if r.mcp_config else "")
            )
        if r.note:
            print(f"    note: {r.note}")
        for e in r.errors:
            print(f"    ERROR {e}")
        if r.errors:
            print(f"    FIX: {write_hint(r.errors)}")
