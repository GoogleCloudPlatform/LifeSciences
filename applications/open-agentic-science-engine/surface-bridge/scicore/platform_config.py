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

"""Platform endpoints read from configuration, never from code.

Capability: ``LOCAL_DETERMINISTIC`` (reads env and one TOML file; no network).

The OASE (Open Agentic Science Engine) Scion Hub URL is resolved in this order:

1. env ``SCION_HUB_URL``;
2. the user config file, table ``[oase]`` key ``hub_url``. The file is
   ``$OASE_CONFIG`` if set, else
   ``${XDG_CONFIG_HOME:-~/.config}/oase/config.toml``;
3. otherwise :class:`OaseHubNotConfigured`.

A malformed file or URL raises :class:`OaseHubConfigInvalid`; neither is
skipped in favour of a later source.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import tomllib as _toml
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scicore.numeric import is_integer, is_real_number
from scicore.provenance import CapabilityUnavailable

CAPABILITY = "oase_hub_config"
ENV_HUB_URL = "SCION_HUB_URL"
ENV_CONFIG_PATH = "OASE_CONFIG"
CONFIG_TABLE = "oase"
CONFIG_KEY = "hub_url"

ENV_COST_GATES = "OASE_COST_GATES"
ENV_COST_GATES_ENABLED = "OASE_COST_GATES_ENABLED"
COST_GATES_TABLE = "cost_gates"
COST_GATES_DEFAULT_ENABLED = False
_TRUTHY_TOGGLE = ("1", "true", "on", "yes", "enabled")
_FALSY_TOGGLE = ("0", "false", "off", "no", "disabled")


class PlatformConfigInvalid(CapabilityUnavailable):
    """A platform config file or environment toggle is malformed or invalid."""


class OaseHubNotConfigured(CapabilityUnavailable):
    """No source provides the OASE Hub URL."""


class OaseHubConfigInvalid(PlatformConfigInvalid):
    """A source provides an OASE Hub URL, or a config file, that cannot be used."""


def config_path(env: Mapping[str, str] | None = None) -> Path:
    """The user config file path (it may not exist). ``env`` defaults to ``os.environ``."""
    env = os.environ if env is None else env
    explicit = env.get(ENV_CONFIG_PATH, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = env.get("XDG_CONFIG_HOME", "").strip() or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return Path(base) / "oase" / "config.toml"


def config_snippet(url: str = "<hub url>") -> str:
    return f'[{CONFIG_TABLE}]\n{CONFIG_KEY} = "{url}"'


def _remedy(path: Path) -> str:
    return (
        f"Set env {ENV_HUB_URL}=<hub url>, or run `oase-bridge configure --hub-url <hub url>` "
        f"(writes {path}):\n{config_snippet()}\n"
        "Find the URL on the `Endpoint:` line of `scion hub status`."
    )


def _invalid(blocked_by: str, path: Path) -> OaseHubConfigInvalid:
    return OaseHubConfigInvalid(
        CAPABILITY,
        blocked_by=blocked_by,
        what_could_not_be_computed="the OASE Scion Hub URL",
        recommended_remedy=_remedy(path),
        register=False,
    )


def validate_hub_url(value: Any, *, source: str, path: Path | None = None) -> str:
    """Return ``value`` without a trailing slash if it is an https URL with a host; else raise."""
    p = path or config_path()
    if not isinstance(value, str) or not value.strip():
        raise _invalid(
            f"{source}: hub URL must be a non-empty string, got {value!r}", p
        )
    url = value.strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise _invalid(f"{source}: malformed hub URL {url!r}: {exc}", p) from exc
    if parts.scheme != "https":
        raise _invalid(f"{source}: hub URL {url!r} must use https", p)
    if not host:
        raise _invalid(f"{source}: hub URL {url!r} has no host", p)
    if (
        parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or any(c.isspace() for c in url)
    ):
        raise _invalid(
            f"{source}: hub URL {url!r} must not carry credentials, query, fragment or spaces",
            p,
        )
    return url.rstrip("/")


def read_config(path: Path) -> dict[str, Any]:
    """Parse ``path`` as TOML; any failure names the file."""
    if _toml is None:
        raise _invalid(
            f"cannot parse {path}: no TOML parser (Python >= 3.11 required)", path
        )
    try:
        with open(path, "rb") as fh:
            return _toml.load(fh)
    except OSError as exc:
        raise _invalid(f"cannot read config file {path}: {exc}", path) from exc
    except _toml.TOMLDecodeError as exc:
        raise _invalid(f"malformed TOML in config file {path}: {exc}", path) from exc


def oase_hub_url_with_source(
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """``(url, source)``; source is ``env:SCION_HUB_URL`` or ``file:<path>``."""
    env = os.environ if env is None else env
    path = config_path(env)
    given = env.get(ENV_HUB_URL, "").strip()
    if given:
        return validate_hub_url(
            given, source=f"env {ENV_HUB_URL}", path=path
        ), f"env:{ENV_HUB_URL}"
    lacking = f"{ENV_HUB_URL} unset and {path} does not exist"
    if path.exists():
        if not path.is_file():
            raise _invalid(f"config path {path} is not a file", path)
        table = read_config(path).get(CONFIG_TABLE)
        if table is not None and not isinstance(table, dict):
            raise _invalid(
                f"{path}: [{CONFIG_TABLE}] must be a table, got {type(table).__name__}",
                path,
            )
        if table is not None and CONFIG_KEY in table:
            src = f"{path} [{CONFIG_TABLE}] {CONFIG_KEY}"
            return validate_hub_url(
                table[CONFIG_KEY], source=src, path=path
            ), f"file:{path}"
        lacking = f"{ENV_HUB_URL} unset and {path} has no [{CONFIG_TABLE}] {CONFIG_KEY}"
    raise OaseHubNotConfigured(
        CAPABILITY,
        blocked_by=f"OASE Hub URL not configured: {lacking}",
        what_could_not_be_computed="the OASE Scion Hub URL",
        recommended_remedy=_remedy(path),
        register=False,
    )


def oase_hub_url(env: Mapping[str, str] | None = None) -> str:
    """The configured OASE Scion Hub URL (no trailing slash)."""
    return oase_hub_url_with_source(env)[0]


def oase_default_gcp_project(env: Mapping[str, str] | None = None) -> str:
    """Resolve the default GCP project ID from environment or ``[oase]`` config."""
    env = os.environ if env is None else env
    for key in (
        "SCION_GCP_PROJECT_ID",
        "OASE_GCP_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
        "GCP_PROJECT",
    ):
        val = env.get(key, "").strip()
        if val:
            return val
    path = config_path(env)
    if path.is_file():
        table = read_config(path).get(CONFIG_TABLE)
        if isinstance(table, dict):
            cfg_val = str(
                table.get("default_gcp_project") or table.get("gcp_project_id") or ""
            ).strip()
            if cfg_val:
                return cfg_val
    return ""


def oase_default_service_account_email(env: Mapping[str, str] | None = None) -> str:
    """Resolve the default Scion agent GCP service account email from env or ``[oase]`` config."""
    env = os.environ if env is None else env
    for key in ("SCION_SERVICE_ACCOUNT_EMAIL", "OASE_SERVICE_ACCOUNT_EMAIL"):
        explicit = env.get(key, "").strip()
        if explicit:
            return explicit
    path = config_path(env)
    if path.is_file():
        table = read_config(path).get(CONFIG_TABLE)
        if isinstance(table, dict):
            cfg_val = str(
                table.get("default_service_account_email")
                or table.get("service_account_email")
                or ""
            ).strip()
            if cfg_val:
                return cfg_val
    proj = oase_default_gcp_project(env)
    if proj:
        return f"oase-agent-sa@{proj}.iam.gserviceaccount.com"
    return ""


def _parse_toggle(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in _TRUTHY_TOGGLE:
        return True
    if s in _FALSY_TOGGLE:
        return False
    return None


def _cfg_invalid(blocked_by: str, path: Path) -> PlatformConfigInvalid:
    return PlatformConfigInvalid(
        "platform_config",
        blocked_by=blocked_by,
        what_could_not_be_computed="platform configuration and cost-gate settings",
        recommended_remedy=(
            f"Fix the syntax or toggle value in {path} (or unset invalid OASE_COST_GATES* env vars)."
        ),
        register=False,
    )


def _cost_gates_table(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = config_path(env)
    if not path.exists():
        return {}
    if not path.is_file():
        raise _cfg_invalid(f"config path {path} is not a regular file", path)
    cfg = read_config(path)
    if COST_GATES_TABLE not in cfg:
        return {}
    table = cfg.get(COST_GATES_TABLE)
    if not isinstance(table, dict):
        raise _cfg_invalid(
            f"{path}: [{COST_GATES_TABLE}] must be a TOML table, got {type(table).__name__}",
            path,
        )
    return dict(table)


def cost_gates_enabled_with_source(
    env: Mapping[str, str] | None = None,
    *,
    explicit: bool | None = None,
) -> tuple[bool, str]:
    """Return ``(enabled, source)`` for optional project-wide cost gates (default off)."""
    if explicit is not None:
        return bool(explicit), "arg:explicit"
    env_map = os.environ if env is None else env
    path = config_path(env_map)
    for key in (ENV_COST_GATES, ENV_COST_GATES_ENABLED):
        raw = env_map.get(key, "").strip()
        if raw:
            parsed = _parse_toggle(raw)
            if parsed is None:
                raise _cfg_invalid(
                    f"env {key}={raw!r} is not a valid cost-gate toggle "
                    f"(expected one of {_TRUTHY_TOGGLE + _FALSY_TOGGLE})",
                    path,
                )
            return parsed, f"env:{key}"
    table = _cost_gates_table(env_map)
    if "enabled" in table and table.get("enabled") is not None:
        parsed = _parse_toggle(table.get("enabled"))
        if parsed is None:
            raise _cfg_invalid(
                f"{path} [{COST_GATES_TABLE}].enabled={table.get('enabled')!r} "
                "must be a boolean or on/off toggle",
                path,
            )
        return parsed, f"file:{path}[{COST_GATES_TABLE}].enabled"
    if "state" in table and table.get("state") is not None:
        parsed = _parse_toggle(table.get("state"))
        if parsed is None:
            raise _cfg_invalid(
                f"{path} [{COST_GATES_TABLE}].state={table.get('state')!r} must be 'on' or 'off'",
                path,
            )
        return parsed, f"file:{path}[{COST_GATES_TABLE}].state"
    return COST_GATES_DEFAULT_ENABLED, "default:off"


def cost_gates_enabled(
    env: Mapping[str, str] | None = None,
    *,
    explicit: bool | None = None,
) -> bool:
    """Whether cost/budget gates are active. Defaults to ``False`` (``off``)."""
    return cost_gates_enabled_with_source(env, explicit=explicit)[0]


def cost_gate_thresholds(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return optional cost/budget thresholds (enforced only when cost gates are enabled)."""
    env_map = os.environ if env is None else env
    path = config_path(env_map)
    table = _cost_gates_table(env_map)

    def _opt_int(env_key: str, tbl_key: str) -> int | None:
        env_raw = env_map.get(env_key, "").strip()
        raw: Any = env_raw if env_raw else table.get(tbl_key)
        src = f"env {env_key}" if env_raw else f"{path} [{COST_GATES_TABLE}].{tbl_key}"
        if raw in (None, ""):
            return None
        if isinstance(raw, bool):
            raise _cfg_invalid(
                f"{src}={raw!r} must be a non-negative integer, not boolean", path
            )
        try:
            v = (
                int(raw)
                if isinstance(raw, str)
                else (int(raw) if is_integer(raw) else None)
            )
        except (TypeError, ValueError) as exc:
            raise _cfg_invalid(
                f"{src}={raw!r} must be a non-negative integer", path
            ) from exc
        if v is None or v < 0:
            raise _cfg_invalid(f"{src}={raw!r} must be a non-negative integer", path)
        return v

    def _opt_float(env_key: str, tbl_key: str) -> float | None:
        env_raw = env_map.get(env_key, "").strip()
        raw: Any = env_raw if env_raw else table.get(tbl_key)
        src = f"env {env_key}" if env_raw else f"{path} [{COST_GATES_TABLE}].{tbl_key}"
        if raw in (None, ""):
            return None
        if isinstance(raw, bool):
            raise _cfg_invalid(
                f"{src}={raw!r} must be a non-negative number, not boolean", path
            )
        try:
            v = (
                float(raw)
                if isinstance(raw, str)
                else (float(raw) if is_real_number(raw) else None)
            )
        except (TypeError, ValueError) as exc:
            raise _cfg_invalid(
                f"{src}={raw!r} must be a non-negative finite number", path
            ) from exc
        if v is None or not math.isfinite(v) or v < 0.0:
            raise _cfg_invalid(
                f"{src}={raw!r} must be a non-negative finite number", path
            )
        return v

    return {
        "gnomad_max_scan_bytes": _opt_int(
            "OASE_GNOMAD_MAX_SCAN_BYTES", "gnomad_max_scan_bytes"
        ),
        "patent_max_scan_bytes": _opt_int(
            "OASE_PATENT_MAX_SCAN_BYTES", "patent_max_scan_bytes"
        ),
        "endpoint_max_cost_usd": _opt_float(
            "OASE_ENDPOINT_MAX_COST_USD", "endpoint_max_cost_usd"
        ),
        "af3_max_predictions_per_run": _opt_int(
            "OASE_AF3_MAX_PREDICTIONS", "af3_max_predictions_per_run"
        ),
    }


def cost_gate_status(
    env: Mapping[str, str] | None = None,
    *,
    explicit: bool | None = None,
) -> dict[str, Any]:
    """Return structured status of project-wide cost gates (default: ``off``)."""
    enabled, source = cost_gates_enabled_with_source(env, explicit=explicit)
    return {
        "enabled": enabled,
        "state": "on" if enabled else "off",
        "default": "off",
        "source": source,
        "policy": "ENFORCED_WHEN_THRESHOLD_SET" if enabled else "LOGGED_NOT_GATED",
        "config_path": str(config_path(env)),
        "thresholds": cost_gate_thresholds(env),
    }


def _parse_toml_header_info(
    line: str,
) -> tuple[bool, tuple[str, ...] | None, bool]:
    """Return ``(is_header, key_path_tuple, is_array_of_tables)`` for a TOML line.

    Validates the header with ``tomllib`` so inline ``#`` comments, whitespace
    inside ``[ table ]``, quoted keys, and ``[[array_of_tables]]`` are parsed
    per TOML 1.0, while multiline array continuation lines such as ``[3, 4]``
    are rejected cleanly as non-headers.
    """
    s = line.strip()
    if not s.startswith("["):
        return False, None, False
    in_quote: str | None = None
    escaped = False
    cut = len(s)
    for idx, ch in enumerate(s):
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
            elif ch == "#":
                cut = idx
                break
    hdr = s[:cut].strip()
    is_array = hdr.startswith("[[") and hdr.endswith("]]")
    is_table = (not is_array) and hdr.startswith("[") and hdr.endswith("]")
    if not (is_array or is_table):
        return False, None, False
    if _toml is None:
        inner = hdr[2:-2] if is_array else hdr[1:-1]
        parts = tuple(p.strip() for p in inner.split(".") if p.strip())
        return bool(parts), (parts or None), is_array
    try:
        parsed = _toml.loads(hdr)
    except ValueError:
        return False, None, False
    if not isinstance(parsed, dict) or len(parsed) != 1:
        return False, None, False
    path_parts: list[str] = []
    cur: Any = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        k, v = next(iter(cur.items()))
        path_parts.append(str(k))
        if isinstance(v, list) and len(v) == 1 and isinstance(v[0], dict) and not v[0]:
            break
        cur = v
    if not path_parts:
        return False, None, False
    return True, tuple(path_parts), is_array


def _parse_toml_section_header(line: str) -> tuple[bool, str | None]:
    """Return ``(is_any_header, normalized_table_name_or_None)``.

    Handles inline ``#`` comments, whitespace inside ``[ table ]``, and
    ``[[array_of_tables]]`` headers so array-of-tables blocks terminate a
    preceding section without ever matching a standard ``[table]`` name.
    """
    is_hdr, path_parts, is_array = _parse_toml_header_info(line)
    if not is_hdr:
        return False, None
    if is_array or not path_parts:
        return True, None
    return True, ".".join(path_parts)


def _replace_toml_section(raw_text: str, section: str, new_block: str) -> str:
    target_norm = ".".join(p.strip() for p in section.split("."))
    out_lines: list[str] = []
    in_target = False
    replaced = False
    for line in raw_text.splitlines(keepends=True):
        is_hdr, tbl_name = _parse_toml_section_header(line)
        if is_hdr:
            if tbl_name == target_norm:
                if not replaced:
                    if out_lines and not out_lines[-1].endswith("\n"):
                        out_lines.append("\n")
                    out_lines.append(new_block)
                    replaced = True
                in_target = True
                continue
            in_target = False
        if not in_target:
            out_lines.append(line)
    if not replaced:
        sep = "" if (not raw_text or raw_text.endswith("\n")) else "\n"
        prefix = f"{raw_text}{sep}\n" if raw_text.strip() else ""
        return f"{prefix}{new_block}"
    return "".join(out_lines)


def _atomic_write_private_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def set_cost_gates_enabled(
    enabled: bool,
    env: Mapping[str, str] | None = None,
    *,
    gnomad_max_scan_bytes: int | None = None,
    patent_max_scan_bytes: int | None = None,
    endpoint_max_cost_usd: float | None = None,
    af3_max_predictions_per_run: int | None = None,
) -> dict[str, Any]:
    """Persist ``[cost_gates] enabled = true|false`` in ``config.toml`` and return status."""
    path = config_path(env)
    existing_table = _cost_gates_table(env)
    merged: dict[str, Any] = dict(existing_table)
    merged["enabled"] = bool(enabled)
    for k, v in (
        ("gnomad_max_scan_bytes", gnomad_max_scan_bytes),
        ("patent_max_scan_bytes", patent_max_scan_bytes),
        ("af3_max_predictions_per_run", af3_max_predictions_per_run),
    ):
        if v is not None:
            if not is_integer(v) or int(v) < 0:
                raise _cfg_invalid(
                    f"[{COST_GATES_TABLE}].{k}={v!r} must be a non-negative integer",
                    path,
                )
            merged[k] = int(v)
    if endpoint_max_cost_usd is not None:
        if (
            not is_real_number(endpoint_max_cost_usd)
            or not math.isfinite(float(endpoint_max_cost_usd))
            or float(endpoint_max_cost_usd) < 0.0
        ):
            raise _cfg_invalid(
                f"[{COST_GATES_TABLE}].endpoint_max_cost_usd={endpoint_max_cost_usd!r} "
                "must be a non-negative finite number",
                path,
            )
        merged["endpoint_max_cost_usd"] = float(endpoint_max_cost_usd)

    lines = [f"[{COST_GATES_TABLE}]"]
    lines.append(f"enabled = {'true' if merged['enabled'] else 'false'}")
    for k, v in sorted(merged.items()):
        if k == "enabled" or v is None:
            continue
        if isinstance(v, bool):
            lines.append(f"{k} = {'true' if v else 'false'}")
        elif is_integer(v) or is_real_number(v):
            lines.append(f"{k} = {v}")
        else:
            lines.append(f"{k} = {json.dumps(str(v))}")
    new_block = "\n".join(lines) + "\n"

    if path.is_file():
        raw_text = path.read_text(encoding="utf-8")
        updated = _replace_toml_section(raw_text, COST_GATES_TABLE, new_block)
    else:
        updated = new_block
    try:
        _toml.loads(updated)
    except ValueError as exc:
        raise _cfg_invalid(f"rendered TOML is invalid: {exc}", path) from exc
    _atomic_write_private_text(path, updated)
    read_config(path)
    return cost_gate_status(env)
