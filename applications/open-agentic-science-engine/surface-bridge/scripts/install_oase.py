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

"""OASE (Open Agentic Science Engine) Multi-Surface Installer.

Provisions what a user needs to connect external agent harnesses to an OASE
deployment running on Scion Hub:
  1. Antigravity (`antigravity`)   — `~/.gemini/config/{skills/scion,rules,mcp_config.json}` (legacy fallback: `~/.gemini/antigravity`)
  2. Gemini Agent (`gemini_agent`) — `<workspace>/{skills/scion,rules,.gemini-agent/bin,.gemini-agent/mcp_servers.json,.gemini-agent/policies.jsonl}`
  3. Science Workbench (`workbench`) — `<workbench_skills>/scion` (with embedded stdlib runtime),
     `../bin/{scion_mcp_server,oase-bridge}`, `../workflows/oase-drug-discovery.md`, plus optional
     Google Cloud Agent Registry single-skill publishing.

Also optionally downloads SHA-256-verified official `GoogleCloudPlatform/scion`
CLI release binaries (`--ensure-scion-cli`) without modifying Scion.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scicore import platform_config  # noqa: E402
from scicore.timeouts import get as _get_timeout  # noqa: E402
from scripts import surface_install as si  # noqa: E402
from tools import oase_cli, oase_inbound_relay, scion_mcp_server  # noqa: E402

UPSTREAM_SCION_GITHUB_REPO = "GoogleCloudPlatform/scion"

OASE_SKILL_NAME = "scion"
OASE_RULE_FILENAME = "oase-surface-governance.md"
WORKBENCH_WORKFLOW_FILENAME = "oase-drug-discovery-workflow.md"
WORKBENCH_GUIDE_FILENAME = "WORKBENCH_ONBOARDING.md"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_surface_asset_dir(repo_root: Path, subdir: str) -> Path:
    """Resolve `skills/`, `rules/`, or `workbench/` from checkout root or installed wheel data."""
    checkout_dir = repo_root / subdir
    if checkout_dir.is_dir():
        return checkout_dir
    bundled_dir = Path(platform_config.__file__).resolve().parent / f"_bundled_{subdir}"
    if bundled_dir.is_dir():
        return bundled_dir
    return checkout_dir


def _stage_self_contained_skill_dir(repo_root: Path, dst_skill_dir: Path) -> None:
    """Copy `skills/scion` to `dst_skill_dir` and embed a self-contained stdlib `runtime/`."""
    src_skill = _resolve_surface_asset_dir(repo_root, "skills") / OASE_SKILL_NAME
    if not (src_skill.is_dir() and (src_skill / "SKILL.md").is_file()):
        raise ValueError(f"missing OASE skill directory: {src_skill}")
    si._place(src_skill, dst_skill_dir, "copy")
    runtime_dir = dst_skill_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    for mod_name in ("scion_mcp_server.py", "oase_cli.py", "oase_inbound_relay.py"):
        src_mod = repo_root / "tools" / mod_name
        if src_mod.is_file():
            dst_mod = runtime_dir / mod_name
            shutil.copy2(src_mod, dst_mod)
            os.chmod(dst_mod, 0o700)
    si._stage_tools_pkg(repo_root, runtime_dir)
    si._stage_scicore_pkg(repo_root, runtime_dir)
    si._make_writable(dst_skill_dir)


def _sync_additive_entry(
    dst_dir: Path,
    entry_name: str,
    src_path: Path,
    *,
    mode: str,
    repo_root: Path,
    embed_runtime: bool = False,
) -> tuple[bool, list[str]]:
    """Install `entry_name` into `dst_dir` while preserving all existing entries."""
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        previous = set(si._read_manifest(dst_dir).get("entries", []))
    except (OSError, ValueError) as exc:
        return False, [f"{dst_dir}: {exc}"]

    target_path = dst_dir / entry_name
    owned = si._owned(entry_name, src_path, target_path, mode, previous)
    if (
        not owned
        and embed_runtime
        and target_path.is_dir()
        and not target_path.is_symlink()
    ):
        if (target_path / "runtime" / "oase_cli.py").is_file():
            owned = True
    if not owned:
        return False, [
            f"UNMANAGED_NAME_CONFLICT: {target_path} exists, was not installed by oase-surface-bridge, "
            f"and differs from {src_path}; move '{target_path}' aside and re-run."
        ]

    try:
        if embed_runtime and mode == "copy":
            _stage_self_contained_skill_dir(repo_root, target_path)
        else:
            si._place(src_path, target_path, mode)
        merged_entries = sorted(previous | {entry_name})
        si._write_manifest(dst_dir, merged_entries, repo_root)
    except OSError as exc:
        return False, [f"{target_path}: {exc}"]

    return True, []


def sync_oase_surface(surface: str, repo_root: Path) -> si.TargetResult:
    """Provision the OASE `scion` skill, governance rule, MCP server, and Workbench assets."""
    if surface not in si.SURFACES:
        raise ValueError(f"unknown surface {surface!r}; expected one of {si.SURFACES}")
    try:
        t = si.resolve_target(surface)
    except ValueError as exc:
        return si.TargetResult(surface, si.STATUS_FAILED, errors=[str(exc)])
    res = si.TargetResult(
        surface,
        si.STATUS_OK,
        str(t.skills_dir) if t.skills_dir else None,
        None,
        note=t.note,
    )
    if t.skills_dir is None:
        res.status = si.STATUS_UNCONFIGURED
        return res

    src_skill = _resolve_surface_asset_dir(repo_root, "skills") / OASE_SKILL_NAME
    if not (src_skill.is_dir() and (src_skill / "SKILL.md").is_file()):
        res.status = si.STATUS_FAILED
        res.errors.append(
            f"missing skills/{OASE_SKILL_NAME}/SKILL.md under {repo_root}"
        )
        return res

    embed_rt = t.mode == "copy"
    ok, errs = _sync_additive_entry(
        t.skills_dir,
        OASE_SKILL_NAME,
        src_skill,
        mode=t.mode,
        repo_root=repo_root,
        embed_runtime=embed_rt,
    )
    if ok:
        res.installed_skills = 1
    else:
        res.errors.extend(errs)

    src_rule = _resolve_surface_asset_dir(repo_root, "rules") / OASE_RULE_FILENAME
    if src_rule.is_file() and not res.errors:
        rule_dst_dir: Path | None = None
        rule_mode = t.mode
        if surface == "antigravity":
            rule_dst_dir = si.antigravity_home() / "rules"
        elif surface == "gemini_agent":
            rule_dst_dir = si.gemini_agent_workspace() / "rules"
            rule_mode = "copy"
        if rule_dst_dir is not None:
            _, rule_errs = _sync_additive_entry(
                rule_dst_dir,
                OASE_RULE_FILENAME,
                src_rule,
                mode=rule_mode,
                repo_root=repo_root,
            )
            res.errors.extend(rule_errs)

    if not res.errors:
        si._sync_mcp(surface, repo_root, res)

    if surface == "workbench" and res.skills_dir and not res.errors:
        wb_skills = Path(res.skills_dir)
        wb_bin_dir = wb_skills.parent / "bin"
        try:
            wb_bin_dir.mkdir(parents=True, exist_ok=True)
            si._stage_tools_pkg(repo_root, wb_bin_dir)
            si._stage_scicore_pkg(repo_root, wb_bin_dir)
            for bin_name, src_rel in (
                ("oase-bridge", Path("tools") / "oase_cli.py"),
                ("oase_inbound_relay", Path("tools") / "oase_inbound_relay.py"),
            ):
                src_b = repo_root / src_rel
                if src_b.is_file():
                    dst_b = wb_bin_dir / bin_name
                    si._place(src_b, dst_b, "copy")
                    os.chmod(dst_b, 0o700)
            wb_wf_dir = wb_skills.parent / "workflows"
            wb_wf_dir.mkdir(parents=True, exist_ok=True)
            wb_assets_dir = _resolve_surface_asset_dir(repo_root, "workbench")
            src_wf = wb_assets_dir / WORKBENCH_WORKFLOW_FILENAME
            if src_wf.is_file():
                si._place(src_wf, wb_wf_dir / "oase-drug-discovery.md", "copy")
            src_guide = wb_assets_dir / WORKBENCH_GUIDE_FILENAME
            if src_guide.is_file():
                si._place(src_guide, wb_wf_dir / WORKBENCH_GUIDE_FILENAME, "copy")
            wb_art = si.workbench_artifacts_dir()
            if wb_art is not None:
                (wb_art / "oase_workspace").mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            res.errors.append(f"workbench OASE assets: {exc}")

    if res.errors:
        res.status = si.STATUS_FAILED
    return res


def _windows_cmd_wrapper(python_exe: str, script_path: Path) -> str:
    """Build a Windows `.cmd` shim invoking `python_exe` on `script_path`."""
    py_s = str(python_exe)
    sc_s = str(script_path)
    for label, value in (("python executable", py_s), ("script path", sc_s)):
        if any(ch in value for ch in ('"', "\r", "\n")):
            raise ValueError(f"unsupported character in {label}: {value!r}")
    py_escaped = py_s.replace("%", "%%")
    sc_escaped = sc_s.replace("%", "%%")
    return f'@echo off\r\n"{py_escaped}" "{sc_escaped}" %*\r\n'


def install_local_bin_links(
    repo_root: Path, *, local_bin: Path | None = None
) -> tuple[dict[str, str], list[str]]:
    """Install `~/.local/bin/{oase-bridge,scion-mcp-server}` entrypoints.

    On POSIX systems, creates symlinks when the source script is executable (falling
    back to a `#!/bin/sh` wrapper if symlinks are unsupported or non-executable).
    On Windows, writes `.cmd` shims (`oase-bridge.cmd`, `scion-mcp-server.cmd`) so
    entrypoints are runnable in CMD/PowerShell without Developer Mode or Administrator rights.
    """
    bin_dir = (
        Path(local_bin) if local_bin is not None else (Path.home() / ".local" / "bin")
    )
    written: dict[str, str] = {}
    errors: list[str] = []

    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return written, [f"local_bin {bin_dir}: {exc}"]

    is_win = si._is_windows()
    for name, rel in (
        ("oase-bridge", Path("tools") / "oase_cli.py"),
        ("scion-mcp-server", Path("tools") / "scion_mcp_server.py"),
    ):
        src = (repo_root / rel).resolve()
        dst = bin_dir / (f"{name}.cmd" if is_win else name)
        try:
            if not src.is_file():
                raise FileNotFoundError(f"missing source entrypoint: {src}")
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            if is_win:
                wrapper = _windows_cmd_wrapper(sys.executable, src)
                fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(wrapper)
            else:
                linked = False
                if os.access(src, os.X_OK):
                    try:
                        os.symlink(src, dst)
                        linked = True
                    except OSError as exc:
                        if not si._is_symlink_unavailable(exc):
                            raise
                if not linked:
                    wrapper = (
                        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
                        f'{shlex.quote(str(src))} "$@"\n'
                    )
                    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(wrapper)
            written[name] = str(dst)
        except (OSError, ValueError) as exc:
            kind = "wrapper" if is_win else "symlink"
            errors.append(f"{name} {kind} {dst}: {exc}")

    return written, errors


# ---------------------------------------------------------------------------
# Optional Official Scion Go CLI Release Downloader (`--ensure-scion-cli`)
# ---------------------------------------------------------------------------


def _platform_scion_asset_name(
    sys_name: str | None = None, machine: str | None = None
) -> str:
    os_raw = (sys_name or platform.system()).lower()
    arch_raw = (machine or platform.machine()).lower()
    os_map = {"linux": "linux", "darwin": "darwin"}
    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    if os_raw not in os_map or arch_raw not in arch_map:
        raise ValueError(
            f"SCION_PLATFORM_UNSUPPORTED: unsupported OS/arch ({os_raw}/{arch_raw}) "
            "for prebuilt Scion binary."
        )
    return f"scion-{os_map[os_raw]}-{arch_map[arch_raw]}.tar.gz"


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse `SHA256SUMS` lines (`<64-hex>  <filename>`) into `{filename: sha256_lower}`."""
    out: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            fname = parts[1].lstrip("*./")
            out[fname] = parts[0].lower()
    return out


def install_scion_cli_from_release(
    dest_bin: Path,
    *,
    tag: str = "latest",
    github_repo: str = UPSTREAM_SCION_GITHUB_REPO,
    asset_name: str | None = None,
    http_get: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Download and SHA-256-verify an official `GoogleCloudPlatform/scion` release tarball."""
    target_asset = asset_name or _platform_scion_asset_name()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(github_repo or "")):
        raise ValueError(
            f"SCION_INVALID_GITHUB_REPO: invalid github_repo {github_repo!r}; expected 'owner/repo'."
        )
    max_meta_bytes = 2 * 1024 * 1024  # 2 MiB ceiling for release metadata & SHA256SUMS
    max_binary_bytes = (
        200 * 1024 * 1024
    )  # 200 MiB ceiling for archive & extracted binary

    def _validate_https_url(url: str) -> str:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(
                f"SCION_UNSAFE_DOWNLOAD_URL: refusing non-HTTPS URL {url!r}"
            )
        return url

    class _SafeReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
        """Never redirect authenticated requests; require HTTPS on public asset redirects."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if req.has_header("Authorization") or any(
                k.lower() == "authorization" for k, _ in req.header_items()
            ):
                return None
            _validate_https_url(newurl)
            new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
            if new_req is not None:
                new_req.remove_header("Authorization")
            return new_req

    _safe_opener = urllib.request.build_opener(_SafeReleaseRedirectHandler())

    def _default_get(url: str, *, max_bytes: int = max_binary_bytes) -> bytes:
        _validate_https_url(url)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "oase-surface-bridge/1.0",
        }
        gh_tok = (
            os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        ).strip()
        if gh_tok and url.startswith("https://api.github.com/"):
            headers["Authorization"] = f"Bearer {gh_tok}"
        req = urllib.request.Request(url, headers=headers)
        with _safe_opener.open(req, timeout=_get_timeout("service_call_s")) as resp:
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise RuntimeError(
                    f"SCION_DOWNLOAD_TOO_LARGE: response from {url} exceeded {max_bytes} bytes."
                )
            return data

    def _fetch(url: str, *, max_bytes: int) -> bytes:
        _validate_https_url(url)
        if http_get is not None:
            data = http_get(url)
            if len(data) > max_bytes:
                raise RuntimeError(
                    f"SCION_DOWNLOAD_TOO_LARGE: response from {url} exceeded {max_bytes} bytes."
                )
            return data
        return _default_get(url, max_bytes=max_bytes)

    clean_tag = str(tag or "latest").strip()
    api_path = (
        "latest"
        if clean_tag == "latest"
        else f"tags/{urllib.parse.quote(clean_tag, safe='')}"
    )
    rel_url = f"https://api.github.com/repos/{github_repo}/releases/{api_path}"
    try:
        rel_meta = json.loads(_fetch(rel_url, max_bytes=max_meta_bytes).decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"SCION_RELEASE_METADATA_FAILED: could not fetch {rel_url}: {exc}. "
            "Note: `scion` Go binary is optional — `scion_mcp_server` and `oase-bridge` "
            "already run in pure Python over Hub REST."
        ) from exc

    resolved_tag = str(rel_meta.get("tag_name") or clean_tag)
    assets = {
        str(a.get("name")): str(a.get("browser_download_url"))
        for a in (rel_meta.get("assets") or [])
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    }
    if target_asset not in assets:
        raise RuntimeError(
            f"SCION_RELEASE_ASSET_MISSING: release {resolved_tag!r} has no asset "
            f"{target_asset!r} (found: {sorted(assets)})."
        )
    if "SHA256SUMS" not in assets:
        raise RuntimeError(
            f"SCION_CHECKSUMS_MISSING: release {resolved_tag!r} has no `SHA256SUMS` asset; "
            "refusing unverified binary download."
        )
    _validate_https_url(assets["SHA256SUMS"])
    _validate_https_url(assets[target_asset])

    sums_map = parse_sha256sums(
        _fetch(assets["SHA256SUMS"], max_bytes=max_meta_bytes).decode(
            "utf-8", errors="replace"
        )
    )
    expected_sha = sums_map.get(target_asset)
    if not expected_sha:
        raise RuntimeError(
            f"SCION_CHECKSUM_ENTRY_MISSING: `SHA256SUMS` in {resolved_tag!r} "
            f"has no entry for {target_asset!r}."
        )

    archive_bytes = _fetch(assets[target_asset], max_bytes=max_binary_bytes)
    actual_sha = _sha256_bytes(archive_bytes)
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"SCION_CHECKSUM_MISMATCH: {target_asset} SHA-256 {actual_sha} != expected {expected_sha}; "
            "refusing install."
        )

    with tempfile.TemporaryDirectory(prefix="oase_scion_bin_") as tmpd:
        tar_path = Path(tmpd) / target_asset
        tar_path.write_bytes(archive_bytes)
        with tarfile.open(tar_path, mode="r:gz") as tf:
            scion_member = next(
                (
                    m
                    for m in tf.getmembers()
                    if m.isfile() and Path(m.name).name == "scion"
                ),
                None,
            )
            if scion_member is None:
                raise RuntimeError(
                    f"SCION_ARCHIVE_INVALID: no `scion` binary inside {target_asset}."
                )
            if scion_member.size > max_binary_bytes:
                raise RuntimeError(
                    f"SCION_ARCHIVE_TOO_LARGE: `scion` member ({scion_member.size} bytes) exceeds {max_binary_bytes}-byte limit."
                )
            extracted = tf.extractfile(scion_member)
            if extracted is None:
                raise RuntimeError(
                    f"SCION_ARCHIVE_INVALID: could not read `scion` member from {target_asset}."
                )
            bin_bytes = extracted.read(max_binary_bytes + 1)
            if len(bin_bytes) > max_binary_bytes:
                raise RuntimeError(
                    f"SCION_ARCHIVE_TOO_LARGE: extracted `scion` binary exceeds {max_binary_bytes}-byte limit."
                )

    dest_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest_bin.with_name(dest_bin.name + ".tmp")
    tmp_dest.write_bytes(bin_bytes)
    os.chmod(tmp_dest, 0o700)
    os.replace(tmp_dest, dest_bin)
    return {
        "installed": True,
        "source": "github_release",
        "tag": resolved_tag,
        "asset": target_asset,
        "sha256": actual_sha,
        "binary_path": str(dest_bin),
    }


def ensure_scion_cli_binary(
    *,
    tag: str = "latest",
    github_repo: str = UPSTREAM_SCION_GITHUB_REPO,
    local_bin: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Ensure an official `scion` CLI binary exists when `--ensure-scion-cli` is requested."""
    home = Path(os.environ.get("HOME") or os.path.expanduser("~"))
    bin_dir = Path(local_bin) if local_bin is not None else (home / ".local" / "bin")
    dest_bin = bin_dir / "scion"
    if not force and scion_mcp_server._has_scion_cli(str(home)):
        return {
            "installed": False,
            "already_present": True,
            "binary_path": scion_mcp_server._scion_bin(str(home)),
        }
    return install_scion_cli_from_release(dest_bin, tag=tag, github_repo=github_repo)


# ---------------------------------------------------------------------------
# Single-Skill GCP Agent Registry & Scion Agent Plugin Exporters
# ---------------------------------------------------------------------------


def publish_oase_skill_registry(
    project_id: str,
    repo_root: Path,
    *,
    location: str = "global",
    endpoint: str | None = None,
    manifest_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    http_fn: si.HttpFunc | None = None,
    token_fn: Callable[[], str] | None = None,
) -> si.AgentRegistryResult:
    """Publish the self-contained `scion` client skill to Google Cloud Agent Registry."""
    with tempfile.TemporaryDirectory(prefix="oase_registry_stage_") as tmpd:
        stage_root = Path(tmpd)
        _stage_self_contained_skill_dir(
            repo_root, stage_root / "skills" / OASE_SKILL_NAME
        )
        return si.publish_agent_registry(
            project_id,
            stage_root,
            location=location,
            endpoint=endpoint,
            manifest_path=manifest_path,
            force=force,
            dry_run=dry_run,
            http_fn=http_fn,
            token_fn=token_fn,
        )


def export_scion_plugin_bundle(repo_root: Path, out_dir: Path) -> dict[str, Any]:
    """Export a Scion Agent Plugins 1.0.0 bundle containing `skills/scion` + `runtime/`."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    _stage_self_contained_skill_dir(repo_root, out_dir / "skills" / OASE_SKILL_NAME)
    plugin_toml = (
        "[plugin]\n"
        'schema_version = "1.0.0"\n'
        'name = "oase-surface-bridge"\n'
        'version = "1.0.0"\n'
        'description = "OASE (Open Agentic Science Engine) Scion Hub connector skill & runtime"\n'
        'skills = ["skills/scion"]\n'
    )
    (out_dir / "plugin.toml").write_text(plugin_toml, encoding="utf-8")
    return {
        "plugin_dir": str(out_dir),
        "plugin_toml": str(out_dir / "plugin.toml"),
        "skill_dir": str(out_dir / "skills" / OASE_SKILL_NAME),
    }


def _auto_detect_hub_url_from_scion_cli() -> str | None:
    home = os.environ.get("HOME") or os.path.expanduser("~")
    if not scion_mcp_server._has_scion_cli(home):
        return None
    bin_path = scion_mcp_server._scion_bin(home)
    try:
        proc = subprocess.run(
            [bin_path, "hub", "status", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=_get_timeout("local_service_s"),
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, dict) and parsed.get("endpoint"):
                return str(parsed["endpoint"]).strip()
    except Exception:
        return None
    return None


def _quiet_selftest() -> int:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        return scion_mcp_server.run_self_test()


def run_oase_install(
    *,
    surfaces: Sequence[str] | None = None,
    hub_url: str | None = None,
    set_hub_url: bool = False,
    gcp_project: str | None = None,
    service_account: str | None = None,
    ensure_scion_cli: bool = False,
    scion_tag: str = "latest",
    install_relay: bool | None = None,
    workbench_project: str = "",
    publish_registry: bool = False,
    dry_run_registry: bool = False,
    force_publish: bool = False,
    registry_endpoint: str | None = None,
    registry_manifest: Path | None = None,
    export_scion_plugin_dir: Path | None = None,
    as_json: bool = False,
) -> int:
    """Execute the OASE multi-surface provisioning workflow."""
    errors: list[str] = []
    explicit_surfaces = list(surfaces) if surfaces else []
    target_surfaces = explicit_surfaces or si.detect_surfaces()

    def _log(msg: str) -> None:
        if not as_json:
            print(msg)

    _log("=" * 75)
    _log("OASE SURFACE BRIDGE: Multi-Surface Installer")
    _log("=" * 75)
    _log(f"Source Root:       {REPO_ROOT}")
    _log(f"Python Executable: {sys.executable}")

    bin_links, bin_errs = install_local_bin_links(REPO_ROOT)
    errors.extend(bin_errs)
    for bname, bpath in bin_links.items():
        _log(f"[OK] CLI link: {bname} -> {bpath}")

    effective_hub_url = (hub_url or "").strip() or os.environ.get(
        "SCION_HUB_URL", ""
    ).strip()
    if not effective_hub_url:
        try:
            platform_config.oase_hub_url()
        except Exception:
            detected_ep = _auto_detect_hub_url_from_scion_cli()
            if detected_ep:
                effective_hub_url = detected_ep

    config_summary: dict[str, Any] | None = None
    if effective_hub_url or gcp_project or service_account:
        try:
            config_summary = oase_cli.upsert_oase_config(
                hub_url=effective_hub_url or None,
                gcp_project=gcp_project,
                service_account=service_account,
                force=set_hub_url,
            )
            if config_summary["updated_keys"]:
                _log(
                    f"[OK] Updated [oase] config ({', '.join(config_summary['updated_keys'])}) "
                    f"in {config_summary['config_path']}"
                )
        except Exception as exc:
            errors.append(f"oase config: {exc}")

    scion_cli_info: dict[str, Any] | None = None
    if ensure_scion_cli:
        try:
            scion_cli_info = ensure_scion_cli_binary(tag=scion_tag)
            _log(f"[OK] Scion CLI binary: {scion_cli_info.get('binary_path')}")
        except Exception as exc:
            errors.append(f"ensure_scion_cli: {exc}")

    if not target_surfaces and not (
        publish_registry or dry_run_registry or export_scion_plugin_dir
    ):
        errors.append(
            "NO_SURFACE_FOUND: no ~/.gemini/config or ~/.gemini/antigravity (Antigravity), "
            "~/gemini-agent-workspace/.gemini-agent (Gemini Agent), or $OASE_WORKBENCH_SKILLS_DIR (Science Workbench)"
        )

    surface_results: list[si.TargetResult] = []
    for surf in target_surfaces:
        r = sync_oase_surface(surf, REPO_ROOT)
        surface_results.append(r)
        if r.status == si.STATUS_FAILED:
            errors.extend(f"surface {r.surface}: {e}" for e in r.errors)
        elif r.status == si.STATUS_UNCONFIGURED and r.surface in explicit_surfaces:
            errors.append(f"surface {r.surface}: UNCONFIGURED ({r.note})")

    if not as_json and surface_results:
        si.print_results(surface_results)

    registry_summary: dict[str, Any] | None = None
    if publish_registry or dry_run_registry or bool(workbench_project.strip()):
        reg_res = publish_oase_skill_registry(
            workbench_project.strip(),
            REPO_ROOT,
            endpoint=registry_endpoint,
            manifest_path=registry_manifest,
            force=force_publish,
            dry_run=dry_run_registry,
        )
        registry_summary = reg_res.as_dict()
        if not as_json:
            si.print_registry_result(reg_res)
        if reg_res.status not in (si.STATUS_OK, si.STATUS_DRY_RUN):
            errors.extend(f"agent_registry: {e}" for e in reg_res.errors)

    plugin_summary: dict[str, Any] | None = None
    if export_scion_plugin_dir is not None:
        try:
            plugin_summary = export_scion_plugin_bundle(
                REPO_ROOT, export_scion_plugin_dir
            )
            _log(
                f"[OK] Exported Scion Agent Plugin 1.0.0 bundle to {plugin_summary['plugin_dir']}"
            )
        except Exception as exc:
            errors.append(f"export_scion_plugin: {exc}")

    relay_summary: dict[str, Any] | None = None
    interactive_host_surfaces = {"antigravity", "gemini_agent"} & set(target_surfaces)
    should_try_relay = install_relay is True or (
        install_relay is None
        and bool(interactive_host_surfaces)
        and sys.platform.startswith("linux")
        and os.environ.get("CI") != "true"
    )
    if should_try_relay and not errors:
        relay_res = oase_inbound_relay.install_service(Path(sys.executable), REPO_ROOT)
        relay_summary = relay_res
        if relay_res.get("relay_ready"):
            _log(
                f"[OK] Inbound OASE verbatim wakeup relay ready ({relay_res.get('mode')})"
            )
        elif install_relay is True:
            errors.extend(
                f"inbound_relay: {e}" for e in (relay_res.get("errors") or [])
            )
        else:
            _log(
                "[INFO] Host user-systemd unavailable in this environment; run "
                "`oase-bridge poll-inbound` on demand or `oase-bridge relay install` on a systemd host."
            )

    selftest_rc = scion_mcp_server.run_self_test() if not as_json else _quiet_selftest()
    if selftest_rc != 0:
        errors.append(f"scion_mcp_server self-test exited {selftest_rc}")

    status = "OK" if not errors else "FAILED"
    payload = {
        "status": status,
        "source_root": str(REPO_ROOT),
        "surfaces": [r.surface for r in surface_results],
        "surface_results": [r.as_dict() for r in surface_results],
        "bin_links": bin_links,
        "config": config_summary,
        "scion_cli": scion_cli_info,
        "agent_registry": registry_summary,
        "scion_plugin": plugin_summary,
        "inbound_relay": relay_summary,
        "errors": errors,
    }
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    elif errors:
        print("\n" + "=" * 75)
        print(f"OASE INSTALL INCOMPLETE: {len(errors)} error(s)")
        for e in errors:
            print(f"   - {e}")
        print(f"   FIX: {si.write_hint(errors)}")
        print("=" * 75)
    else:
        print("\n" + "=" * 75)
        print("OASE SURFACE BRIDGE READY: `scion` MCP + `oase-bridge` CLI provisioned!")
        print("=" * 75)

    if errors:
        return si.EXIT_ESCALATION if si.needs_escalation(errors) else 2
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=(
            "Provision the OASE Surface Bridge (`scion` MCP server, `oase-bridge` CLI, "
            "client skill, and governance rule) across Antigravity, Gemini Agent, and Science Workbench."
        )
    )
    ap.add_argument(
        "--surface",
        action="append",
        choices=("antigravity", "gemini_agent", "workbench"),
        help="Target surface(s) to provision (repeatable; default: auto-detect present surfaces)",
    )
    ap.add_argument(
        "--hub-url",
        default=None,
        help="HTTPS OASE Scion Hub URL to record in ~/.config/oase/config.toml",
    )
    ap.add_argument(
        "--set-hub-url",
        "--force-config",
        dest="set_hub_url",
        action="store_true",
        help="Overwrite existing [oase] config values when arguments differ",
    )
    ap.add_argument(
        "--gcp-project",
        default=None,
        help="Default GCP project ID for Scion agent service accounts",
    )
    ap.add_argument(
        "--service-account",
        default=None,
        help="Default Scion agent GCP service account email",
    )
    ap.add_argument(
        "--ensure-scion-cli",
        action="store_true",
        help="Optionally download & SHA-256-verify the official `scion` CLI release binary into ~/.local/bin/scion",
    )
    ap.add_argument(
        "--scion-tag",
        default="latest",
        help="GitHub release tag for `--ensure-scion-cli` (default: latest)",
    )
    relay_grp = ap.add_mutually_exclusive_group()
    relay_grp.add_argument(
        "--install-relay",
        dest="install_relay",
        action="store_true",
        default=None,
        help="Require installing `oase-inbound-relay.service`",
    )
    relay_grp.add_argument(
        "--no-relay",
        dest="install_relay",
        action="store_false",
        help="Skip installing `oase-inbound-relay.service`",
    )
    ap.add_argument(
        "--workbench-project",
        "--project",
        dest="workbench_project",
        default="",
        help="Science Workbench GCP project ID for Google Cloud Agent Registry publishing",
    )
    ap.add_argument(
        "--publish-agent-registry",
        action="store_true",
        help="Publish the self-contained `scion` client skill to Google Cloud Agent Registry",
    )
    ap.add_argument(
        "--dry-run-registry",
        action="store_true",
        help="Build & hash the `scion` Agent Registry ZIP archive without network writes",
    )
    ap.add_argument(
        "--force-publish",
        action="store_true",
        help="Force new Agent Registry revision even if SHA-256 is unchanged",
    )
    ap.add_argument(
        "--registry-endpoint",
        default=None,
        help="Override Agent Registry https://*.googleapis.com endpoint",
    )
    ap.add_argument(
        "--registry-manifest",
        default=None,
        help="Override local manifest path for Agent Registry publish",
    )
    ap.add_argument(
        "--export-scion-plugin",
        default=None,
        help="Export a Scion Agent Plugins 1.0.0 bundle into DIR",
    )
    ap.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON output"
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    return run_oase_install(
        surfaces=args.surface,
        hub_url=args.hub_url,
        set_hub_url=args.set_hub_url,
        gcp_project=args.gcp_project,
        service_account=args.service_account,
        ensure_scion_cli=args.ensure_scion_cli,
        scion_tag=args.scion_tag,
        install_relay=args.install_relay,
        workbench_project=args.workbench_project,
        publish_registry=args.publish_agent_registry,
        dry_run_registry=args.dry_run_registry,
        force_publish=args.force_publish,
        registry_endpoint=args.registry_endpoint,
        registry_manifest=(
            Path(args.registry_manifest).expanduser()
            if args.registry_manifest
            else None
        ),
        export_scion_plugin_dir=(
            Path(args.export_scion_plugin).expanduser()
            if args.export_scion_plugin
            else None
        ),
        as_json=args.json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
