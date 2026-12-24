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

"""Standalone OASE (Open Agentic Science Engine) Surface Bridge CLI (`oase-bridge`).

Provides a zero-third-party-dependency Python >= 3.13 CLI across Antigravity,
Gemini Agent, Science Workbench, and any MCP-compatible harness for:
- All 15 OASE Scion Hub operations (`status`, `projects`, `agents`, `logs`,
  `conversations`, `messages`, `dav-list`, `dav-read`, `decision-log`, `finding`,
  `request-work-order`, `message`, `start-agent`, `create-project`,
  `bootstrap-campaign`, `poll-inbound`)
- Interactive-free TOML configuration (`configure --hub-url ... --gcp-project ...`)
- User-identity IAP programmatic OAuth login (`iap-login --client-secrets-file ...`)
- Fail-closed preflight diagnostics (`doctor [--json] [--live]`)
- Inbound verbatim wakeup relay management (`relay install|check|once|run|render`)
- Multi-surface installer forwarding (`install ...`)
"""

from __future__ import annotations

import argparse
import errno
import getpass
import importlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)


def _load_path_bootstrap() -> Any:
    cached = sys.modules.get("tools.mcp_server._path_bootstrap") or sys.modules.get(
        "_oase_path_bootstrap"
    )
    if cached is not None:
        return cached
    for rel in (
        ("tools", "mcp_server", "_path_bootstrap.py"),
        ("mcp_server", "_path_bootstrap.py"),
    ):
        cand = os.path.join(_SCRIPT_DIR, *rel)
        if os.path.isfile(cand):
            spec = importlib.util.spec_from_file_location("_oase_path_bootstrap", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return sys.modules.setdefault("_oase_path_bootstrap", mod)
    return importlib.import_module("tools.mcp_server._path_bootstrap")


_PATH_BOOTSTRAP = _load_path_bootstrap()
_is_safe_env_scicore_dir = _PATH_BOOTSTRAP.is_safe_env_scicore_dir
_sys_path_insert_index_before_site = _PATH_BOOTSTRAP.sys_path_insert_index_before_site


def _bootstrap_bridge_sys_path() -> None:
    _PATH_BOOTSTRAP.bootstrap_bridge_sys_path(_SCRIPT_DIR, _REPO_ROOT)


_bootstrap_bridge_sys_path()

from scicore import iap_transport, platform_config  # noqa: E402
from tools import oase_inbound_relay, scion_mcp_server  # noqa: E402


def _write_private_file(path: Path, content: str) -> None:
    """Atomically write `content` to `path` with mode `0600` (`O_EXCL` temp + `os.replace`)."""
    platform_config.ensure_private_dir(path.parent)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise


_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _format_toml_key(key: str) -> str:
    return key if _TOML_BARE_KEY_RE.match(key) else json.dumps(key)


def _format_toml_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, float):
        import math

        if not math.isfinite(val):
            raise ValueError(f"Non-finite float cannot be serialized to TOML: {val!r}")
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_format_toml_scalar(x) for x in val) + "]"
    if isinstance(val, dict):
        items = ", ".join(
            f"{_format_toml_key(str(dk))} = {_format_toml_scalar(dv)}"
            for dk, dv in val.items()
            if dv is not None
        )
        return "{" + items + "}"
    return json.dumps(str(val))


def upsert_oase_config(
    *,
    hub_url: str | None = None,
    gcp_project: str | None = None,
    service_account: str | None = None,
    dav_inline_max_bytes: int | None = None,
    decision_log_latest_n: int | None = None,
    force: bool = False,
    config_file: Path | None = None,
) -> dict[str, Any]:
    """Atomically update `[oase]` in `~/.config/oase/config.toml` (`0600`), preserving other tables."""
    cfg_path = (
        Path(config_file) if config_file is not None else platform_config.config_path()
    )
    existing: dict[str, Any] = {}
    if cfg_path.exists():
        existing = dict(platform_config.read_config(cfg_path))
    oase_tbl = (
        dict(existing.get("oase") or {})
        if isinstance(existing.get("oase"), dict)
        else {}
    )
    updated_keys: list[str] = []
    skipped_existing: list[str] = []

    if hub_url is not None and str(hub_url).strip():
        clean_url = platform_config.validate_hub_url(
            str(hub_url).strip(),
            source="--hub-url",
            path=cfg_path,
        )
        if "hub_url" in oase_tbl and oase_tbl["hub_url"] != clean_url and not force:
            skipped_existing.append("hub_url")
        else:
            oase_tbl["hub_url"] = clean_url
            updated_keys.append("hub_url")

    if gcp_project is not None and str(gcp_project).strip():
        clean_proj = str(gcp_project).strip()
        if (
            "default_gcp_project" in oase_tbl
            and oase_tbl["default_gcp_project"] != clean_proj
            and not force
        ):
            skipped_existing.append("default_gcp_project")
        else:
            oase_tbl["default_gcp_project"] = clean_proj
            updated_keys.append("default_gcp_project")

    if service_account is not None and str(service_account).strip():
        clean_sa = str(service_account).strip()
        if "@" not in clean_sa:
            raise ValueError(
                f"Invalid --service-account email {clean_sa!r}: "
                "expected <name>@<project>.iam.gserviceaccount.com"
            )
        if (
            "default_service_account_email" in oase_tbl
            and oase_tbl["default_service_account_email"] != clean_sa
            and not force
        ):
            skipped_existing.append("default_service_account_email")
        else:
            oase_tbl["default_service_account_email"] = clean_sa
            updated_keys.append("default_service_account_email")

    if dav_inline_max_bytes is not None and not isinstance(dav_inline_max_bytes, bool):
        if dav_inline_max_bytes < 1024:
            raise ValueError("`dav_inline_max_bytes` must be >= 1024.")
        oase_tbl["dav_inline_max_bytes"] = int(dav_inline_max_bytes)
        updated_keys.append("dav_inline_max_bytes")

    if decision_log_latest_n is not None and not isinstance(
        decision_log_latest_n, bool
    ):
        if decision_log_latest_n < 1:
            raise ValueError("`decision_log_latest_n` must be >= 1.")
        oase_tbl["decision_log_latest_n"] = int(decision_log_latest_n)
        updated_keys.append("decision_log_latest_n")

    if updated_keys:
        raw_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        explicit_subtables: set[tuple[str, ...]] = set()
        if raw_text:
            for raw_line in raw_text.splitlines():
                is_hdr, path_parts, _is_arr = platform_config._parse_toml_header_info(
                    raw_line
                )
                if (
                    is_hdr
                    and path_parts
                    and len(path_parts) > 1
                    and path_parts[0] == "oase"
                ):
                    explicit_subtables.add(path_parts[1:])

        lines = ["[oase]"]

        def _emit_oase_mapping(
            prefix: tuple[str, ...], mapping: Mapping[str, Any]
        ) -> None:
            for k, v in mapping.items():
                if v is None:
                    continue
                key_path = (*prefix, str(k))
                if key_path in explicit_subtables:
                    continue
                has_nested_explicit = isinstance(v, dict) and any(
                    len(sub) > len(key_path) and sub[: len(key_path)] == key_path
                    for sub in explicit_subtables
                )
                if has_nested_explicit:
                    _emit_oase_mapping(key_path, v)
                    continue
                dotted_key = ".".join(_format_toml_key(part) for part in key_path)
                lines.append(f"{dotted_key} = {_format_toml_scalar(v)}")

        _emit_oase_mapping((), oase_tbl)
        new_block = "\n".join(lines) + "\n"
        if cfg_path.is_file():
            rendered = platform_config._replace_toml_section(
                raw_text, "oase", new_block
            )
        else:
            rendered = new_block
        import tomllib

        try:
            tomllib.loads(rendered)
        except ValueError as exc:
            raise platform_config._invalid(
                f"Rendered config.toml is invalid: {exc}", cfg_path
            ) from exc
        _write_private_file(cfg_path, rendered)
        platform_config.read_config(cfg_path)

    return {
        "config_path": str(cfg_path),
        "updated_keys": updated_keys,
        "skipped_existing_keys": skipped_existing,
        "oase": oase_tbl,
    }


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


def _antigravity_home(home: Path | None = None) -> Path | None:
    """Resolve the Antigravity global configuration directory.

    Precedence:
      1. ``$OASE_ANTIGRAVITY_HOME`` (stripped and ``~``-expanded) if non-empty.
      2. ``<home>/.gemini/config`` if that directory exists.
      3. Legacy ``<home>/.gemini/antigravity`` if that directory exists.
      4. ``<home>/.gemini/config`` otherwise (or ``None`` if home cannot be determined).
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
        return None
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


def _safe_is_file(path: Path) -> tuple[bool, str | None]:
    try:
        return path.is_file(), None
    except OSError as exc:
        return False, f"{path}: {exc}"


def _safe_is_dir(path: Path) -> tuple[bool, str | None]:
    try:
        return path.is_dir(), None
    except OSError as exc:
        return False, f"{path}: {exc}"


def _inspect_mcp_config(path: Path) -> tuple[bool, str | None]:
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, f"{path}: {exc}"
    if stat.S_ISLNK(lst.st_mode):
        try:
            st = os.stat(path)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or exc.errno == errno.ELOOP:
                return False, f"{path}: broken symlink"
            return False, f"{path}: {exc}"
        if not stat.S_ISREG(st.st_mode):
            return False, f"{path}: expected a regular JSON file, got non-file path"
    elif not stat.S_ISREG(lst.st_mode):
        return False, f"{path}: expected a regular JSON file, got non-file path"
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        return False, f"{path}: {exc}"
    if not raw.strip():
        return False, None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return False, f"{path}: invalid JSON ({exc})"
    if not isinstance(data, dict):
        return False, f"{path}: expected JSON object, got {type(data).__name__}"
    if isinstance(data.get("mcpServers"), dict) and "scion" in data["mcpServers"]:
        return True, None
    if isinstance(data.get("servers"), list):
        has_scion = any(
            isinstance(s, dict) and s.get("name") == "scion" for s in data["servers"]
        )
        return has_scion, None
    return False, None


def _mcp_has_scion(path: Path) -> bool:
    return _inspect_mcp_config(path)[0]


def _gemini_agent_policy_allows_scion(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if (
                isinstance(obj, dict)
                and obj.get("canonical_tool_name") == "call_mcp_tool"
            ):
                allowed = obj.get("allowed_mcp_tools")
                if (
                    isinstance(allowed, dict)
                    and isinstance(allowed.get("scion"), list)
                    and allowed["scion"]
                ):
                    return True
    except (OSError, ValueError):
        return False
    return False


def run_oase_doctor(*, live: bool = False) -> dict[str, Any]:
    """Fail-closed OASE environment & surface readiness diagnostic."""
    home = Path(os.environ.get("HOME") or os.path.expanduser("~"))
    checks: list[dict[str, Any]] = []
    remediations: list[str] = []

    hub_url = ""
    hub_source = ""
    try:
        hub_url, hub_source = platform_config.oase_hub_url_with_source()
        checks.append(
            {
                "check": "oase_hub_url",
                "ok": True,
                "capability_state": "LOCAL_DETERMINISTIC",
                "hub_url": hub_url,
                "source": hub_source,
            }
        )
    except Exception as exc:
        checks.append(
            {
                "check": "oase_hub_url",
                "ok": False,
                "capability_state": "LOCAL_DETERMINISTIC",
                "error": str(exc),
            }
        )
        remediations.append(
            "Configure your OASE Scion Hub URL: `oase-bridge configure --hub-url https://<your-scion-hub-host>` "
            "(or set `SCION_HUB_URL`)."
        )

    try:
        gcp_proj = platform_config.oase_default_gcp_project()
        sa_email = platform_config.oase_default_service_account_email()
    except Exception:
        gcp_proj, sa_email = "", ""
    checks.append(
        {
            "check": "oase_project_creation_identity",
            "ok": True,
            "configured_for_create_project": bool(sa_email),
            "capability_state": "LIVE_OPERATIONAL",
            "default_gcp_project": gcp_proj or None,
            "default_service_account_email": sa_email or None,
            "note": (
                "Optional for reading existing projects and submitting work orders; required when calling "
                "`create_project` or `bootstrap_campaign --create-project`."
            ),
        }
    )

    has_bearer = bool(
        os.environ.get("SCION_BEARER_TOKEN", "").strip()
        or os.environ.get("SCION_HUB_TOKEN", "").strip()
    )
    cred_file = Path(scion_mcp_server._credentials_path(str(home)))
    has_cached_creds = cred_file.is_file()
    host_path = scion_mcp_server._ensure_host_env(require_hub_url=False).get("PATH")
    explicit_gcloud = os.environ.get("GCLOUD_BIN", "").strip()
    if explicit_gcloud:
        has_gcloud = shutil.which(explicit_gcloud, path=host_path) is not None
    else:
        has_gcloud = shutil.which("gcloud", path=host_path) is not None
    gcloud_override_invalid = bool(explicit_gcloud and not has_gcloud)
    iap_status = iap_transport.describe_transport_status(hub_url)
    iap_configured = bool(iap_status.get("configured"))
    iap_ok = bool(iap_status.get("ok", True))
    auth_ready = bool(
        (has_bearer or has_cached_creds or has_gcloud or iap_configured)
        and iap_ok
        and not gcloud_override_invalid
    )
    checks.append(
        {
            "check": "hub_transport_and_auth_prereqs",
            "ok": auth_ready,
            "capability_state": "LOCAL_DETERMINISTIC",
            "gcloud_present": has_gcloud,
            "scion_bearer_token_set": has_bearer,
            "cached_scion_credentials": has_cached_creds,
            "iap_transport": iap_status,
            "transport_mode": (
                f"{iap_status.get('mode')} ({iap_status.get('header')}) + "
                + (
                    "scion_cli + https"
                    if scion_mcp_server._has_scion_cli(str(home))
                    else "pure_python_hub_rest"
                )
                if iap_configured and iap_status.get("mode")
                else (
                    "scion_cli + https"
                    if scion_mcp_server._has_scion_cli(str(home))
                    else "pure_python_hub_rest (scion Go binary not required)"
                )
            ),
            **(
                {"error": str(iap_status["error"])}
                if (iap_configured and not iap_ok and iap_status.get("error"))
                else {}
            ),
        }
    )
    if gcloud_override_invalid:
        remediations.append(
            f"`GCLOUD_BIN` is set to {explicit_gcloud!r}, which was not found or is not "
            "executable. Point `GCLOUD_BIN` to a valid `gcloud` executable (e.g. `gcloud.cmd` "
            "on Windows) or unset it."
        )
    if iap_configured and not iap_ok:
        remediations.append(
            f"Fix IAP transport configuration ({iap_status.get('error', 'invalid IAP config')}): "
            "run `oase-bridge iap-login` or refresh `SCION_TRANSPORT_TOKEN_FILE`."
        )
    elif not gcloud_override_invalid and not auth_ready:
        remediations.append(
            "Configure Scion Hub authentication: for an IAP-protected Hub, run `oase-bridge iap-login` "
            "(or set `SCION_TRANSPORT_MODE=iap` + `SCION_TRANSPORT_TOKEN_FILE`); for a Hub reachable "
            "without IAP, run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN`."
        )

    surface_errors: list[str] = []
    ag_home: Path | None = None
    ag_probe_errors: list[str] = []
    try:
        ag_home = _antigravity_home()
    except ValueError as exc:
        ag_err = str(exc)
        ag_probe_errors.append(ag_err)
        surface_errors.append(ag_err)
        if os.environ.get("OASE_ANTIGRAVITY_HOME", "").strip():
            remediations.append(
                f"Fix `OASE_ANTIGRAVITY_HOME`: {ag_err}. "
                "Unset `OASE_ANTIGRAVITY_HOME` or point it to your Antigravity configuration directory."
            )
        else:
            remediations.append(
                f"Fix Antigravity config directory permissions: {ag_err}."
            )

    ga_ws = Path(
        os.environ.get("OASE_GEMINI_AGENT_WORKSPACE")
        or os.environ.get("WORKSPACE_DIR")
        or (home / "gemini-agent-workspace")
    )
    wb_dir_raw = os.environ.get("OASE_WORKBENCH_SKILLS_DIR", "").strip()
    wb_probe_errors: list[str] = []
    wb_skills: Path | None = None
    wb_detected = False
    if wb_dir_raw:
        wb_skills = Path(wb_dir_raw)
        wb_detected, wb_dir_err = _safe_is_dir(wb_skills)
        if wb_dir_err:
            wb_probe_errors.append(wb_dir_err)
            surface_errors.append(wb_dir_err)
            remediations.append(
                f"Fix Science Workbench directory permissions ({wb_dir_err})."
            )
    else:
        for cand in (Path("/workspace/skills"), Path("/home/sandbox/skills")):
            cand_ok, _ = _safe_is_dir(cand)
            if cand_ok:
                wb_skills = cand
                wb_detected = True
                break

    if ag_home is not None:
        ag_detected, ag_dir_err = _safe_is_dir(ag_home)
        if ag_dir_err:
            ag_probe_errors.append(ag_dir_err)
            surface_errors.append(ag_dir_err)
            remediations.append(
                f"Fix Antigravity config directory permissions: {ag_dir_err}."
            )
    else:
        ag_detected = False

    if ag_detected and ag_home is not None:
        ag_skill, ag_skill_err = _safe_is_file(
            ag_home / "skills" / "scion" / "SKILL.md"
        )
        ag_rule, ag_rule_err = _safe_is_file(
            ag_home / "rules" / "oase-surface-governance.md"
        )
        for err in (ag_skill_err, ag_rule_err):
            if err:
                ag_probe_errors.append(err)
                surface_errors.append(err)
                remediations.append(
                    f"Fix Antigravity config directory permissions ({err})."
                )
        ag_mcp_configured, ag_mcp_err = _inspect_mcp_config(ag_home / "mcp_config.json")
    else:
        ag_skill = False
        ag_rule = False
        ag_mcp_configured = False
        ag_mcp_err = None
    if ag_mcp_err:
        surface_errors.append(ag_mcp_err)
        remediations.append(f"Fix Antigravity MCP config ({ag_mcp_err}).")

    ga_probe_errors: list[str] = []
    ga_detected, ga_dir_err = _safe_is_dir(ga_ws / ".gemini-agent")
    if ga_dir_err:
        ga_probe_errors.append(ga_dir_err)
        surface_errors.append(ga_dir_err)
        remediations.append(f"Fix Gemini Agent workspace permissions ({ga_dir_err}).")
    if ga_detected:
        ga_skill, ga_skill_err = _safe_is_file(ga_ws / "skills" / "scion" / "SKILL.md")
        ga_scicore, ga_scicore_err = _safe_is_file(
            ga_ws / ".gemini-agent" / "bin" / "scicore_pkg" / "scicore" / "__init__.py"
        )
        ga_policy_path = ga_ws / ".gemini-agent" / "policies.jsonl"
        ga_policy_exists, ga_policy_err = _safe_is_file(ga_policy_path)
        for err in (ga_skill_err, ga_scicore_err, ga_policy_err):
            if err:
                ga_probe_errors.append(err)
                surface_errors.append(err)
                remediations.append(f"Fix Gemini Agent workspace permissions ({err}).")
        ga_mcp_configured, ga_mcp_err = _inspect_mcp_config(
            ga_ws / ".gemini-agent" / "mcp_servers.json"
        )
        ga_policy_allowlisted = (
            _gemini_agent_policy_allows_scion(ga_policy_path)
            if ga_policy_exists
            else False
        )
    else:
        ga_skill = False
        ga_scicore = False
        ga_mcp_configured = False
        ga_mcp_err = None
        ga_policy_allowlisted = False
    if ga_mcp_err:
        surface_errors.append(ga_mcp_err)
        remediations.append(f"Fix Gemini Agent MCP config ({ga_mcp_err}).")

    ag_report: dict[str, Any] = {
        "detected": ag_detected,
        "config_dir": str(ag_home) if ag_home is not None else None,
        "scion_skill": ag_skill,
        "mcp_configured": ag_mcp_configured,
        "governance_rule": ag_rule,
    }
    if ag_probe_errors:
        ag_report["error"] = "; ".join(ag_probe_errors)
    if ag_mcp_err:
        ag_report["mcp_config_error"] = ag_mcp_err

    ga_report: dict[str, Any] = {
        "detected": ga_detected,
        "scion_skill": ga_skill,
        "mcp_configured": ga_mcp_configured,
        "standalone_scicore_staged": ga_scicore,
        "cold_cache_policy_allowlisted": ga_policy_allowlisted,
    }
    if ga_probe_errors:
        ga_report["error"] = "; ".join(ga_probe_errors)
    if ga_mcp_err:
        ga_report["mcp_config_error"] = ga_mcp_err

    if wb_detected and wb_skills is not None:
        wb_skill, wb_skill_err = _safe_is_file(wb_skills / "scion" / "SKILL.md")
        wb_mcp_bin, wb_mcp_bin_err = _safe_is_file(
            wb_skills.parent / "bin" / "scion_mcp_server"
        )
        for err in (wb_skill_err, wb_mcp_bin_err):
            if err:
                wb_probe_errors.append(err)
                surface_errors.append(err)
                remediations.append(
                    f"Fix Science Workbench directory permissions ({err})."
                )
    else:
        wb_skill = False
        wb_mcp_bin = False

    wb_report: dict[str, Any] = {
        "detected": wb_detected,
        "skills_dir": str(wb_skills) if wb_skills is not None else None,
        "scion_skill": wb_skill,
        "standalone_mcp_bin": wb_mcp_bin,
    }
    wb_mcp_raw = os.environ.get("OASE_WORKBENCH_MCP_CONFIG", "").strip()
    if wb_mcp_raw:
        wb_mcp_configured, wb_mcp_err = _inspect_mcp_config(Path(wb_mcp_raw))
        wb_report["mcp_configured"] = wb_mcp_configured
        if wb_mcp_err:
            wb_report["mcp_config_error"] = wb_mcp_err
            surface_errors.append(wb_mcp_err)
            remediations.append(f"Fix Workbench MCP config ({wb_mcp_err}).")
    if wb_probe_errors:
        wb_report["error"] = "; ".join(wb_probe_errors)

    surfaces_report: dict[str, Any] = {
        "antigravity": ag_report,
        "gemini_agent": ga_report,
        "workbench": wb_report,
    }
    surfaces_check: dict[str, Any] = {
        "check": "surfaces",
        "ok": len(surface_errors) == 0,
        "capability_state": "LOCAL_DETERMINISTIC",
        "surfaces": surfaces_report,
    }
    if surface_errors:
        surfaces_check["error"] = "; ".join(surface_errors)
        surfaces_check["errors"] = surface_errors
    checks.append(surfaces_check)

    if live:
        if not hub_url:
            checks.append(
                {
                    "check": "live_hub_connectivity",
                    "ok": False,
                    "capability_state": "LIVE_OPERATIONAL",
                    "error": "Skipped live probe because `oase_hub_url` is not configured.",
                }
            )
        else:
            try:
                status_raw = scion_mcp_server._tool_hub_status({})
                projects_raw = scion_mcp_server._tool_list_projects({})
                projects_obj = json.loads(projects_raw)
                proj_items = (
                    projects_obj.get("projects", [])
                    if isinstance(projects_obj, dict)
                    else (projects_obj if isinstance(projects_obj, list) else [])
                )
                checks.append(
                    {
                        "check": "live_hub_connectivity",
                        "ok": True,
                        "capability_state": "LIVE_OPERATIONAL",
                        "accessible_projects_count": len(proj_items),
                        "hub_status": (
                            json.loads(status_raw)
                            if status_raw.strip().startswith("{")
                            else status_raw
                        ),
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "check": "live_hub_connectivity",
                        "ok": False,
                        "capability_state": "LIVE_OPERATIONAL",
                        "error": str(exc),
                    }
                )
                if iap_transport.is_transport_error(exc):
                    remediations.append(
                        "Live Scion Hub probe was blocked by Identity-Aware Proxy (IAP): "
                        "run `oase-bridge iap-login` (recommended, using a Desktop OAuth client "
                        "allowlisted in IAP `programmaticClients`) or set `SCION_TRANSPORT_MODE=iap` "
                        "with `SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN`."
                    )
                else:
                    remediations.append(
                        "Live Scion Hub probe failed: verify `gcloud auth application-default login`, "
                        "Science Workbench Allowed domains, `SCION_BEARER_TOKEN`, or IAP transport "
                        "(`oase-bridge iap-login`) if the Hub is behind IAP."
                    )

    failed_checks = [c["check"] for c in checks if not c.get("ok")]
    return {
        "healthy": len(failed_checks) == 0,
        "failed_checks": failed_checks,
        "capability_classification": {
            "hub_read_and_messaging": (
                "LIVE_OPERATIONAL"
                if (live and len(failed_checks) == 0)
                else "LOCAL_DETERMINISTIC"
            ),
            "hub_project_and_campaign_writes": "LIVE_OPERATIONAL",
            "agent_registry_publisher": "SCAFFOLDING_ONLY",
        },
        "checks": checks,
        "remediations": remediations,
    }


def _add_project_session_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--project",
        "--project-id",
        dest="project",
        default=None,
        help="Scion Hub project UUID or name/slug",
    )
    p.add_argument(
        "--project-name",
        default=None,
        help="OASE project name/slug bound to this session",
    )
    p.add_argument(
        "--session-id",
        default=None,
        help="Optional chat/surface session ID for one-project-per-session locking",
    )


def _register_oase_commands(subparsers: Any, *, include_admin: bool = True) -> None:
    subparsers.add_parser(
        "status", help="Verify OASE Scion Hub connectivity and authentication status"
    )
    subparsers.add_parser("projects", help="List accessible projects on OASE Scion Hub")

    ag_p = subparsers.add_parser(
        "agents", help="List agents and live runtime status in an OASE Scion project"
    )
    _add_project_session_args(ag_p)

    lg_p = subparsers.add_parser(
        "logs", help="Fetch recent agent.log output from a Scion agent"
    )
    lg_p.add_argument(
        "--agent",
        "--agent-name",
        dest="agent_name",
        required=True,
        help="Agent name/slug (e.g. science-program-lead, controller)",
    )
    lg_p.add_argument(
        "--tail",
        type=int,
        default=80,
        help="Number of trailing log lines (default: 80)",
    )
    _add_project_session_args(lg_p)

    cv_p = subparsers.add_parser("conversations", help="List Scion Hub conversations")
    _add_project_session_args(cv_p)

    ms_p = subparsers.add_parser(
        "messages", help="Read messages from OASE Scion agents or a conversation"
    )
    ms_p.add_argument(
        "--conversation-id", default=None, help="Optional conversation ID"
    )
    ms_p.add_argument(
        "--agent",
        "--agent-name",
        dest="agent_name",
        default=None,
        help="Optional agent name filter",
    )
    ms_p.add_argument(
        "--limit", type=int, default=25, help="Maximum messages to return (default: 25)"
    )
    _add_project_session_args(ms_p)

    dl_p = subparsers.add_parser(
        "dav-list",
        help="List files at a relative path in a project's /workspace over WebDAV",
    )
    dl_p.add_argument("--path", default="", help="Relative path inside /workspace")
    _add_project_session_args(dl_p)

    dr_p = subparsers.add_parser(
        "dav-read",
        help="Read a file (or TOC / section / line slice) from /workspace over WebDAV",
    )
    dr_p.add_argument(
        "--path", required=True, help="Relative file path inside /workspace"
    )
    dr_p.add_argument(
        "--toc-only",
        action="store_true",
        help="Return only Markdown headings TOC and SHA-256",
    )
    dr_p.add_argument(
        "--section",
        default=None,
        help="Extract matching Markdown heading section or .ndjson lines",
    )
    dr_p.add_argument("--start-line", type=int, default=None, help="1-based start line")
    dr_p.add_argument("--end-line", type=int, default=None, help="1-based end line")
    dr_p.add_argument(
        "--tail-lines",
        type=int,
        default=None,
        help="Number of lines from the end of the file",
    )
    dr_p.add_argument(
        "--max-chars", type=int, default=None, help="Character cap (>=64)"
    )
    dr_p.add_argument(
        "--save-to",
        default=None,
        help="Local path (or 'auto') to stage verbatim file",
    )
    _add_project_session_args(dr_p)

    dlog_p = subparsers.add_parser(
        "decision-log",
        help="Read latest DEC-### entries from a program's decision log",
    )
    dlog_p.add_argument(
        "--n", type=int, default=None, help="Number of latest entries (default: 5)"
    )
    dlog_p.add_argument(
        "--id",
        action="append",
        default=None,
        help="Specific entry ID (e.g. DEC-001, repeatable)",
    )
    dlog_p.add_argument(
        "--since", default=None, help="Filter entries dated on or after YYYY-MM-DD"
    )
    dlog_p.add_argument(
        "--include-text", action="store_true", help="Include verbatim entry text"
    )
    dlog_p.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format",
    )
    dlog_p.add_argument("--path", default=None, help="Override decision-log path")
    dlog_p.add_argument(
        "--program-slug", default=None, help="Program directory slug under /workspace"
    )
    _add_project_session_args(dlog_p)

    pi_p = subparsers.add_parser(
        "poll-inbound",
        help="Poll Scion Hub for new agent-initiated messages and relay verbatim wakeups",
    )
    pi_p.add_argument("--session-id", default=None, help="Optional session_id filter")

    fn_p = subparsers.add_parser(
        "finding",
        help="Fetch and validate the latest run record and finding for a work order",
    )
    fn_p.add_argument(
        "--work-order-id", required=True, help="Work order ID (e.g. WO-001)"
    )
    fn_p.add_argument(
        "--program-slug", default=None, help="Program directory slug under /workspace"
    )
    _add_project_session_args(fn_p)

    rwo_p = subparsers.add_parser(
        "request-work-order",
        help="Submit a structured decision-grade work-order request (<10 KB)",
    )
    rwo_p.add_argument(
        "--decision-question",
        required=True,
        help="Concrete scientific or program decision question",
    )
    rwo_p.add_argument(
        "--requested-role",
        required=True,
        help="Specialist OASE role (e.g. computational-biologist, structural-biologist, preclinical-toxicologist)",
    )
    rwo_p.add_argument(
        "--subject", required=True, help="Target gene, pathway, or molecular series"
    )
    rwo_p.add_argument(
        "--why-decision-grade",
        required=True,
        help="Why provenance-tracked OASE execution is required",
    )
    rwo_p.add_argument(
        "--recipient", default="science-program-lead", help="Coordinator agent slug"
    )
    rwo_p.add_argument(
        "--program-slug", default=None, help="Program directory slug under /workspace"
    )
    _add_project_session_args(rwo_p)

    msg_p = subparsers.add_parser(
        "message",
        help="Send a direct A2A message (<10 KB) to an agent in an OASE project",
    )
    msg_p.add_argument("--recipient", required=True, help="Target agent name/slug")
    msg_p.add_argument("--message", required=True, help="Message text (<10 KB)")
    _add_project_session_args(msg_p)

    sa_p = subparsers.add_parser(
        "start-agent", help="Start or resume a Scion agent in a project"
    )
    sa_p.add_argument(
        "--agent", "--agent-name", dest="agent_name", required=True, help="Agent slug"
    )
    sa_p.add_argument("--template", default="", help="Optional template name")
    sa_p.add_argument("--role", default="", help="Optional agent role")
    sa_p.add_argument("--prompt", default="", help="Optional initial task prompt")
    _add_project_session_args(sa_p)

    cp_p = subparsers.add_parser(
        "create-project",
        help="Create a new isolated OASE Scion Hub project and configure SA/templates",
    )
    cp_p.add_argument("--slug", default="", help="Project slug")
    cp_p.add_argument("--project-name", default="", help="Project name/slug")
    cp_p.add_argument("--name", default="", help="Human-readable display name")
    cp_p.add_argument(
        "--workspace-mode",
        default="shared-plain",
        choices=["shared-plain", "hub-managed"],
    )
    cp_p.add_argument("--git-url", default="", help="Optional Git repository URL")
    cp_p.add_argument(
        "--local-shadow-dir",
        default=None,
        help="Optional local directory for .scion/settings.yaml",
    )
    cp_p.add_argument(
        "--service-account",
        default=None,
        help="GCP service account email to register and assign",
    )
    cp_p.add_argument(
        "--gcp-project", default=None, help="GCP project ID for the service account"
    )
    cp_p.add_argument(
        "--harness-config",
        "--harness",
        dest="harness_config",
        default="claude",
        choices=["claude", "gemini-cli", "antigravity", "codex"],
    )
    cp_p.add_argument(
        "--model",
        default="large",
        help="Size alias (small, medium, large, extra-large) resolved by harness",
    )
    cp_p.add_argument(
        "--member",
        "--members",
        dest="members",
        action="append",
        default=None,
        help="Project member email(s)",
    )
    cp_p.add_argument(
        "--session-id", default=None, help="Optional chat/surface session ID"
    )
    cp_p.add_argument(
        "--out-html",
        default=None,
        help="Optional path to render A2UI project creation card HTML",
    )

    bc_p = subparsers.add_parser(
        "bootstrap-campaign",
        help="Bootstrap a new OASE drug discovery campaign via controller",
    )
    bc_p.add_argument(
        "--program-slug", default="", help="Program slug under /workspace/<slug>"
    )
    bc_p.add_argument(
        "--directive", default="", help="Decision-grade scientific objective"
    )
    bc_p.add_argument(
        "--gate-policy",
        default="manual",
        choices=["manual", "pre-authorized", "budget-gated", "strict", "advisory"],
    )
    bc_p.add_argument(
        "--seed-mode",
        default="hypex",
        choices=["hypex", "sciarchitect", "bring_your_own"],
    )
    bc_p.add_argument(
        "--stage-entry-point",
        default=None,
        choices=["stage0_hypex", "stage0_verification", "stage1_direct"],
    )
    bc_p.add_argument(
        "--seed-file",
        default=None,
        help="Path to campaign-seed.json when seed-mode is bring_your_own or sciarchitect",
    )
    bc_p.add_argument(
        "--sciarchitect-run-dir",
        default=None,
        help="Optional external tournament run directory to package as seed bundle",
    )
    bc_p.add_argument(
        "--target", default="", help="Optional target gene/protein symbol"
    )
    bc_p.add_argument("--indication", default="", help="Optional disease indication")
    bc_p.add_argument("--modality", default="", help="Optional therapeutic modality")
    bc_p.add_argument(
        "--project",
        "--project-id",
        dest="project",
        default=None,
        help="Existing Scion Hub project UUID or slug",
    )
    bc_p.add_argument(
        "--project-name", default=None, help="Project name/slug to create or attach"
    )
    bc_p.add_argument(
        "--create-project",
        action="store_true",
        help="Create a new dedicated Scion Hub project first",
    )
    bc_p.add_argument(
        "--local-shadow-dir",
        default=None,
        help="Optional local directory for .scion/settings.yaml",
    )
    bc_p.add_argument(
        "--service-account",
        default=None,
        help="GCP service account email to register and assign",
    )
    bc_p.add_argument(
        "--gcp-project", default=None, help="GCP project ID for the service account"
    )
    bc_p.add_argument(
        "--harness-config",
        "--harness",
        dest="harness_config",
        default="claude",
        choices=["claude", "gemini-cli", "antigravity", "codex"],
    )
    bc_p.add_argument(
        "--model",
        default="large",
        help="Size alias (small, medium, large, extra-large) resolved by harness",
    )
    bc_p.add_argument(
        "--member",
        "--members",
        dest="members",
        action="append",
        default=None,
        help="Project member email(s)",
    )
    bc_p.add_argument(
        "--session-id", default=None, help="Optional chat/surface session ID"
    )
    bc_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Render bootstrap card and canonical directive without starting agents",
    )
    bc_p.add_argument(
        "--out-html",
        default=None,
        help="Optional path to render A2UI bootstrap card HTML",
    )

    if not include_admin:
        return

    cfg_p = subparsers.add_parser(
        "configure", help="Configure [oase] in ~/.config/oase/config.toml"
    )
    cfg_p.add_argument("--hub-url", default=None, help="HTTPS OASE Scion Hub URL")
    cfg_p.add_argument(
        "--gcp-project",
        default=None,
        help="Default GCP project ID for Scion agent service accounts",
    )
    cfg_p.add_argument(
        "--service-account",
        default=None,
        help="Default Scion agent GCP service account email",
    )
    cfg_p.add_argument(
        "--dav-inline-max-bytes",
        type=int,
        default=None,
        help="Inline byte cap for WebDAV reads (>=1024)",
    )
    cfg_p.add_argument(
        "--decision-log-latest-n",
        type=int,
        default=None,
        help="Default entry count for decision-log (>=1)",
    )
    cfg_p.add_argument(
        "--cost-gates",
        choices=("on", "off"),
        default=None,
        help="Toggle [cost_gates] enabled (default: off)",
    )
    cfg_p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing [oase] values when they differ",
    )
    cfg_p.add_argument(
        "--show",
        action="store_true",
        help="Show resolved OASE configuration and sources",
    )

    doc_p = subparsers.add_parser(
        "doctor",
        help="Run fail-closed OASE preflight diagnostics across config, auth, and surfaces",
    )
    doc_p.add_argument("--json", action="store_true", help="Emit JSON report")
    doc_p.add_argument(
        "--live",
        action="store_true",
        help="Also execute live Hub status + project list probe",
    )

    iap_p = subparsers.add_parser(
        "iap-login",
        help=(
            "Sign in with a Desktop OAuth client allowlisted in IAP programmaticClients "
            "so requests authenticate to IAP as your user account"
        ),
    )
    iap_p.add_argument(
        "--hub-url",
        default=None,
        help="Target HTTPS Scion Hub URL (defaults to SCION_HUB_URL or config.toml)",
    )
    iap_p.add_argument(
        "--client-secrets-file",
        default=None,
        help="Path to Google Cloud Console Desktop OAuth client_secret_*.json file",
    )
    iap_p.add_argument(
        "--client-id",
        default=None,
        help="Desktop OAuth 2.0 client ID (or set SCION_IAP_CLIENT_ID)",
    )
    iap_p.add_argument(
        "--client-secret",
        default=None,
        help=(
            "Desktop OAuth 2.0 client secret (prefer --client-secrets-file, "
            "SCION_IAP_CLIENT_SECRET, or interactive prompt to keep secrets out of shell history)"
        ),
    )
    iap_p.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local loopback port for OAuth redirect (default: 0 for an ephemeral port)",
    )
    iap_p.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the Google sign-in URL instead of automatically launching a browser",
    )
    iap_p.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Seconds to wait for the OAuth loopback callback (default: 180)",
    )
    iap_p.add_argument(
        "--write-token-file",
        default=None,
        help=(
            "Optional path (e.g. ~/.scion/iap-transport-token) to also mirror the refreshed "
            "ID token with 0600 permissions for sharing with the `scion` CLI"
        ),
    )
    iap_p.add_argument(
        "--credentials-file",
        default=None,
        help="Optional override path for ~/.config/oase/iap_credentials.json",
    )
    iap_p.add_argument("--json", action="store_true", help="Emit JSON output")

    rel_p = subparsers.add_parser(
        "relay", help="Manage or run the inbound OASE verbatim wakeup relay"
    )
    rel_p.add_argument(
        "relay_action", choices=("install", "check", "render", "once", "run")
    )
    rel_p.add_argument(
        "--poll-seconds",
        type=float,
        default=15.0,
        help="Poll interval in seconds (default: 15)",
    )
    rel_p.add_argument("--session-id", default=None, help="Optional session_id filter")

    inst_p = subparsers.add_parser(
        "install",
        help="Run the OASE multi-surface installer (scripts/install_oase.py)",
    )
    inst_p.add_argument(
        "install_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to scripts/install_oase.py",
    )


def _dispatch_mcp_tool(tool_name: str, tool_args: dict[str, Any]) -> int:
    clean = {k: v for k, v in tool_args.items() if v is not None}
    res = scion_mcp_server.handle_tool_call(tool_name, clean)
    text = res["content"][0]["text"]
    if res.get("isError"):
        sys.stderr.write(text + "\n")
        return 2
    sys.stdout.write(text + "\n")
    return 0


def _dispatch_oase_subcommand(cmd: str, args: argparse.Namespace) -> int:
    if cmd == "status":
        return _dispatch_mcp_tool("hub_status", {})
    if cmd == "projects":
        return _dispatch_mcp_tool("list_projects", {})
    if cmd == "agents":
        return _dispatch_mcp_tool(
            "list_agents",
            {
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "logs":
        return _dispatch_mcp_tool(
            "agent_logs",
            {
                "agent_name": args.agent_name,
                "tail": args.tail,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "conversations":
        return _dispatch_mcp_tool(
            "list_conversations",
            {
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "messages":
        return _dispatch_mcp_tool(
            "get_messages",
            {
                "conversation_id": args.conversation_id,
                "agent_name": args.agent_name,
                "limit": args.limit,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "dav-list":
        return _dispatch_mcp_tool(
            "dav_list",
            {
                "path": args.path,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "dav-read":
        return _dispatch_mcp_tool(
            "dav_read",
            {
                "path": args.path,
                "toc_only": True if args.toc_only else None,
                "section": args.section,
                "start_line": args.start_line,
                "end_line": args.end_line,
                "tail_lines": args.tail_lines,
                "max_chars": args.max_chars,
                "save_to": args.save_to,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "decision-log":
        return _dispatch_mcp_tool(
            "decision_log",
            {
                "n": args.n,
                "ids": args.id,
                "since": args.since,
                "include_text": True if args.include_text else None,
                "format": args.format,
                "path": args.path,
                "program_slug": args.program_slug,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "poll-inbound":
        relayed = scion_mcp_server.poll_inbound_oase_messages(
            session_id=args.session_id
        )
        print(json.dumps({"events": relayed, "relayed_count": len(relayed)}, indent=2))
        return 0
    if cmd == "finding":
        return _dispatch_mcp_tool(
            "dde_finding",
            {
                "work_order_id": args.work_order_id,
                "program_slug": args.program_slug,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "request-work-order":
        return _dispatch_mcp_tool(
            "request_work_order",
            {
                "decision_question": args.decision_question,
                "requested_role": args.requested_role,
                "subject": args.subject,
                "why_decision_grade": args.why_decision_grade,
                "recipient": args.recipient,
                "program_slug": args.program_slug,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "message":
        return _dispatch_mcp_tool(
            "send_message",
            {
                "recipient": args.recipient,
                "message": args.message,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "start-agent":
        return _dispatch_mcp_tool(
            "start_agent",
            {
                "agent_name": args.agent_name,
                "template": args.template or None,
                "role": args.role or None,
                "prompt": args.prompt or None,
                "project_id": args.project,
                "project_name": args.project_name,
                "session_id": args.session_id,
            },
        )
    if cmd == "create-project":
        return _dispatch_mcp_tool(
            "create_project",
            {
                "slug": args.slug or None,
                "project_name": args.project_name or None,
                "name": args.name or None,
                "workspace_mode": args.workspace_mode,
                "git_url": args.git_url or None,
                "local_shadow_dir": args.local_shadow_dir,
                "service_account_email": args.service_account,
                "gcp_project_id": args.gcp_project,
                "default_harness_config": args.harness_config,
                "default_model": args.model,
                "members": args.members,
                "session_id": args.session_id,
                "out_html": args.out_html,
            },
        )
    if cmd == "bootstrap-campaign":
        return _dispatch_mcp_tool(
            "bootstrap_campaign",
            {
                "program_slug": args.program_slug or None,
                "program_directive": args.directive or None,
                "sponsor_gate_policy": args.gate_policy,
                "seed_mode": args.seed_mode,
                "stage_entry_point": args.stage_entry_point,
                "seed_file": args.seed_file,
                "sciarchitect_run_dir": args.sciarchitect_run_dir,
                "target": args.target or None,
                "indication": args.indication or None,
                "modality": args.modality or None,
                "project_id": args.project,
                "project_name": args.project_name,
                "create_project": True if args.create_project else None,
                "local_shadow_dir": args.local_shadow_dir,
                "service_account_email": args.service_account,
                "gcp_project_id": args.gcp_project,
                "default_harness_config": args.harness_config,
                "default_model": args.model,
                "members": args.members,
                "session_id": args.session_id,
                "dry_run": True if args.dry_run else None,
                "out_html": args.out_html,
            },
        )
    if cmd == "configure":
        res = upsert_oase_config(
            hub_url=args.hub_url,
            gcp_project=args.gcp_project,
            service_account=args.service_account,
            dav_inline_max_bytes=args.dav_inline_max_bytes,
            decision_log_latest_n=args.decision_log_latest_n,
            force=args.force,
        )
        if args.cost_gates is not None:
            res["cost_gates"] = platform_config.set_cost_gates_enabled(
                args.cost_gates == "on"
            )
        if args.show or not (res["updated_keys"] or args.cost_gates):
            hub_val: str | None = None
            hub_src: str | None = None
            try:
                hub_val, hub_src = platform_config.oase_hub_url_with_source()
            except Exception as exc:
                hub_src = f"unconfigured ({exc})"
            res["resolved"] = {
                "hub_url": hub_val,
                "hub_url_source": hub_src,
                "default_gcp_project": platform_config.oase_default_gcp_project()
                or None,
                "default_service_account_email": (
                    platform_config.oase_default_service_account_email() or None
                ),
                "iap_transport": iap_transport.describe_transport_status(hub_val or ""),
                "cost_gates": platform_config.cost_gate_status(),
            }
        print(json.dumps(res, indent=2))
        return 0
    if cmd == "iap-login":
        raw_hub = (args.hub_url or "").strip()
        if raw_hub:
            target_hub = platform_config.validate_hub_url(raw_hub, source="--hub-url")
        else:
            target_hub = platform_config.oase_hub_url()
        cid = (args.client_id or "").strip()
        csec = (args.client_secret or "").strip()
        if args.client_secrets_file:
            file_cid, file_csec = iap_transport.load_desktop_client_secrets(
                args.client_secrets_file
            )
            cid = cid or file_cid
            csec = csec or file_csec
        cid = cid or os.environ.get(iap_transport.ENV_IAP_CLIENT_ID, "").strip()
        csec = csec or os.environ.get(iap_transport.ENV_IAP_CLIENT_SECRET, "").strip()
        if not cid:
            raise ValueError(
                "Missing Desktop OAuth client ID. Pass --client-secrets-file <client_secret.json>, "
                "--client-id <ID>, or set SCION_IAP_CLIENT_ID."
            )
        if not csec:
            if sys.stdin.isatty():
                csec = getpass.getpass("OAuth client secret: ").strip()
            if not csec:
                raise ValueError(
                    "Missing Desktop OAuth client secret. Pass --client-secrets-file <client_secret.json> "
                    "or set SCION_IAP_CLIENT_SECRET."
                )
        res = iap_transport.run_interactive_iap_login(
            hub_url=target_hub,
            client_id=cid,
            client_secret=csec,
            port=args.port,
            open_browser=not args.no_browser,
            timeout_s=args.timeout,
            credentials_file=args.credentials_file,
            write_token_file_path=args.write_token_file,
            announce=lambda msg: print(msg, file=sys.stderr, flush=True),
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Signed in for IAP transport to {res['hub_url']}")
            if res.get("email"):
                print(f"  User:        {res['email']}")
            print(f"  Mode/Header: {res['mode']} ({res['header']})")
            print(f"  Client ID:   {res['client_id']}")
            print(f"  Credentials: {res['credentials_path']} (0600)")
            if res.get("token_file"):
                print(f"  Token file:  {res['token_file']} (0600)")
        return 0
    if cmd == "doctor":
        rep = run_oase_doctor(live=args.live)
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            state_str = "READY" if rep["healthy"] else "ACTION_REQUIRED"
            print(f"=== OASE Surface Bridge Doctor [{state_str}] ===")
            for c in rep["checks"]:
                mark = "PASS" if c.get("ok") else "FAIL"
                print(f"  [{mark}] {c['check']} ({c['capability_state']})")
                if c.get("hub_url"):
                    print(f"         hub_url: {c['hub_url']} ({c.get('source')})")
                if c.get("transport_mode"):
                    print(f"         transport: {c['transport_mode']}")
                iap_info = c.get("iap_transport")
                if isinstance(iap_info, dict) and iap_info.get("configured"):
                    src = iap_info.get("source") or iap_info.get("mode")
                    who = f", user={iap_info['email']}" if iap_info.get("email") else ""
                    print(f"         iap: source={src}{who}")
                if c.get("error"):
                    print(f"         error: {c['error']}")
            for rem in rep["remediations"]:
                print(f"  FIX: {rem}")
        return 0 if rep["healthy"] else 2
    if cmd == "relay":
        relay_argv = [args.relay_action, "--poll-seconds", str(args.poll_seconds)]
        if args.session_id:
            relay_argv.extend(["--session-id", args.session_id])
        return oase_inbound_relay.main(relay_argv)
    if cmd == "install":
        return _run_install_oase(list(args.install_args or []))
    sys.stderr.write(f"ERROR: unknown command {cmd!r}\n")
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=os.path.basename(sys.argv[0]) or "oase-bridge",
        description=(
            "OASE (Open Agentic Science Engine) Surface Bridge CLI for "
            "Antigravity, Gemini Agent, Science Workbench, and MCP harnesses."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _register_oase_commands(subparsers, include_admin=True)
    return parser


def _run_install_oase(fwd_args: Sequence[str]) -> int:
    fwd = list(fwd_args)
    if fwd and fwd[0] == "--":
        fwd = fwd[1:]
    inst_script = Path(_REPO_ROOT) / "scripts" / "install_oase.py"
    if inst_script.is_file():
        spec = importlib.util.spec_from_file_location("_install_oase_mod", inst_script)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return int(mod.main(fwd))
    try:
        pkg_mod = importlib.import_module("scripts.install_oase")
    except Exception as exc:
        sys.stderr.write(f"ERROR: unable to load scripts.install_oase: {exc}\n")
        return 2
    return int(pkg_mod.main(fwd))


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "install":
        return _run_install_oase(raw_argv[1:])
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        return _dispatch_oase_subcommand(args.command, args)
    except Exception as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
