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
import stat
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
SIGNOFF_ROLES_TABLE = "signoff_roles"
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


def _cfg_invalid(
    blocked_by: str,
    path: Path,
    *,
    what: str = "platform configuration and cost-gate settings",
    remedy: str | None = None,
) -> PlatformConfigInvalid:
    return PlatformConfigInvalid(
        "platform_config",
        blocked_by=blocked_by,
        what_could_not_be_computed=what,
        recommended_remedy=(
            remedy
            if remedy is not None
            else f"Fix the syntax or toggle value in {path} (or unset invalid OASE_COST_GATES* env vars)."
        ),
        register=False,
    )


def _signoff_roles_invalid(blocked_by: str, path: Path) -> PlatformConfigInvalid:
    return _cfg_invalid(
        blocked_by,
        path,
        what="[signoff_roles] sign-off role mappings",
        remedy=(
            f"Ensure {path} and its directory chain are user-owned, not symlinks, "
            f"not group/world-writable (chmod 700 {path.parent} && chmod 600 {path}), "
            f"and contain valid [{SIGNOFF_ROLES_TABLE}] entries."
        ),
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


def normalize_role_principal(raw: str) -> str:
    s = str(raw or "").strip()
    if s.lower().startswith("user:"):
        s = s[5:].strip()
    return s.lower()


_MAX_SIGNOFF_CONFIG_BYTES = 1_048_576


def _validate_dir_stat(
    directory: Path,
    st: os.stat_result,
    expected_uid: int,
    cfg_path: Path,
    *,
    label: str,
) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise _signoff_roles_invalid(
            f"ancestor path {directory} is not a directory", cfg_path
        )
    if st.st_uid not in (expected_uid, 0):
        raise _signoff_roles_invalid(
            f"{label} {directory} must be owned by the current user or root",
            cfg_path,
        )
    if (st.st_mode & 0o022) and not (st.st_mode & stat.S_ISVTX):
        raise _signoff_roles_invalid(
            f"{label} {directory} must not be group- or world-writable "
            f"(mode {oct(stat.S_IMODE(st.st_mode))})",
            cfg_path,
        )


def _validate_directory_chain(
    path: Path,
    parent_st: os.stat_result | None,
    expected_uid: int,
) -> None:
    """Verify *path.parent* (from its pinned FD) and all ancestor directories up to ``/``."""
    parent = path.parent
    if parent_st is not None:
        _validate_dir_stat(
            parent, parent_st, expected_uid, path, label="config directory"
        )
    for cur in parent.parents:
        try:
            anc_lst = os.lstat(cur)
        except OSError as exc:
            raise _signoff_roles_invalid(
                f"cannot stat ancestor directory {cur}: {exc}", path
            ) from exc
        if stat.S_ISLNK(anc_lst.st_mode):
            # Permit root-owned OS symlinks (e.g. macOS /var -> /private/var)
            # above path.parent, while verifying the resolved target directory.
            if anc_lst.st_uid != 0:
                raise _signoff_roles_invalid(
                    f"ancestor directory {cur} must not be a symlink", path
                )
            try:
                anc_st = os.stat(cur)
            except OSError as exc:
                raise _signoff_roles_invalid(
                    f"cannot stat ancestor directory target {cur}: {exc}", path
                ) from exc
        else:
            anc_st = anc_lst
        _validate_dir_stat(cur, anc_st, expected_uid, path, label="ancestor directory")


def _open_pinned_parent_dir(path: Path) -> tuple[int, os.stat_result]:
    dir_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        dir_fd = os.open(str(path.parent), dir_flags)
    except OSError as exc:
        try:
            p_lst = os.lstat(path.parent)
        except OSError:
            p_lst = None
        if p_lst is not None and (
            stat.S_ISLNK(p_lst.st_mode) or not stat.S_ISDIR(p_lst.st_mode)
        ):
            raise _signoff_roles_invalid(
                f"config directory {path.parent} must be a real directory (not a symlink)",
                path,
            ) from exc
        raise _signoff_roles_invalid(
            f"cannot open config directory {path.parent}: {exc}", path
        ) from exc
    try:
        parent_st = os.fstat(dir_fd)
    except OSError as exc:
        os.close(dir_fd)
        raise _signoff_roles_invalid(
            f"cannot open config directory {path.parent}: {exc}", path
        ) from exc
    if not stat.S_ISDIR(parent_st.st_mode):
        os.close(dir_fd)
        raise _signoff_roles_invalid(
            f"config directory {path.parent} must be a real directory (not a symlink)",
            path,
        )
    return dir_fd, parent_st


def _read_trusted_signoff_config(
    path: Path, expected_uid: int | None
) -> tuple[bytes, os.stat_result | None]:
    """Open *path* with ``O_NOFOLLOW`` (and pinned ``dir_fd`` when available) and read bounded bytes."""
    open_flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    use_dir_fd = expected_uid is not None and (
        os.open in getattr(os, "supports_dir_fd", ())
    )
    dir_fd = -1
    parent_st: os.stat_result | None = None
    fd = -1
    try:
        if use_dir_fd:
            dir_fd, parent_st = _open_pinned_parent_dir(path)
            try:
                fd = os.open(path.name, open_flags, dir_fd=dir_fd)
            except OSError as exc:
                raise _signoff_roles_invalid(
                    f"cannot open config file {path}: {exc}", path
                ) from exc
        else:
            try:
                fd = os.open(str(path), open_flags)
            except OSError as exc:
                raise _signoff_roles_invalid(
                    f"cannot open config file {path}: {exc}", path
                ) from exc

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _signoff_roles_invalid(
                f"config path {path} is not a regular file", path
            )
        if st.st_size > _MAX_SIGNOFF_CONFIG_BYTES:
            raise _signoff_roles_invalid(
                f"config file {path} exceeds maximum size of {_MAX_SIGNOFF_CONFIG_BYTES} bytes",
                path,
            )
        if expected_uid is not None:
            if st.st_uid != expected_uid:
                raise _signoff_roles_invalid(
                    f"config file {path} must be owned by the current user", path
                )
            if st.st_mode & 0o022:
                raise _signoff_roles_invalid(
                    f"config file {path} must not be group- or world-writable "
                    f"(mode {oct(stat.S_IMODE(st.st_mode))})",
                    path,
                )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(_MAX_SIGNOFF_CONFIG_BYTES + 1)
    except PlatformConfigInvalid:
        raise
    except OSError as exc:
        raise _signoff_roles_invalid(
            f"cannot read config file {path}: {exc}", path
        ) from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    if len(raw_bytes) > _MAX_SIGNOFF_CONFIG_BYTES:
        raise _signoff_roles_invalid(
            f"config file {path} exceeds maximum size of {_MAX_SIGNOFF_CONFIG_BYTES} bytes",
            path,
        )
    return raw_bytes, parent_st


def signoff_roles_for_principal(
    principal: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return operator-configured sign-off roles for *principal* from ``[signoff_roles]``.

    Reads ``$OASE_CONFIG`` (or ``${XDG_CONFIG_HOME:-~/.config}/oase/config.toml``)
    fail-closed: returns ``()`` only when the file or ``[signoff_roles]`` table
    is absent, and raises :class:`PlatformConfigInvalid` on symlinks, non-regular
    files, untrusted ownership or group/world-writable permissions (on the file or
    its directory chain when ``[signoff_roles]`` is present), oversized files, or
    malformed UTF-8/TOML entries.
    """
    target = normalize_role_principal(principal)
    if not target:
        return ()
    # Use abspath (not resolve) so symlink components remain intact for lstat/O_NOFOLLOW.
    path = Path(os.path.abspath(str(config_path(env))))
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise _signoff_roles_invalid(
            f"cannot stat config file {path}: {exc}", path
        ) from exc
    if stat.S_ISLNK(lst.st_mode):
        raise _signoff_roles_invalid(f"config path {path} must not be a symlink", path)
    if not stat.S_ISREG(lst.st_mode):
        raise _signoff_roles_invalid(f"config path {path} is not a regular file", path)

    get_uid = getattr(os, "geteuid", None) or getattr(os, "getuid", None)
    expected_uid: int | None = get_uid() if get_uid is not None else None
    raw_bytes, parent_st = _read_trusted_signoff_config(path, expected_uid)

    try:
        cfg = _toml.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, _toml.TOMLDecodeError) as exc:
        raise _signoff_roles_invalid(
            f"malformed TOML in config file {path}: {exc}", path
        ) from exc
    if SIGNOFF_ROLES_TABLE not in cfg:
        return ()
    # Enforce parent & ancestor directory ownership/permissions only when
    # [signoff_roles] is actually present so Hub-RBAC-only users with a legacy
    # 0775 ~/.config/oase directory are not broken.
    if expected_uid is not None:
        _validate_directory_chain(path, parent_st, expected_uid)
    table = cfg.get(SIGNOFF_ROLES_TABLE)
    if not isinstance(table, dict):
        raise _signoff_roles_invalid(
            f"{path}: [{SIGNOFF_ROLES_TABLE}] must be a TOML table, got {type(table).__name__}",
            path,
        )
    matched: list[str] = []
    seen_lower: set[str] = set()
    for raw_key, raw_val in table.items():
        if isinstance(raw_val, str):
            entries = [raw_val]
        elif isinstance(raw_val, list) and all(isinstance(v, str) for v in raw_val):
            entries = raw_val
        else:
            raise _signoff_roles_invalid(
                f"{path} [{SIGNOFF_ROLES_TABLE}] contains an invalid entry "
                "(expected a string or list of strings)",
                path,
            )
        if normalize_role_principal(str(raw_key)) != target:
            continue
        for item in entries:
            role = item.strip()
            if role and role.lower() not in seen_lower:
                seen_lower.add(role.lower())
                matched.append(role)
    return tuple(matched)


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


def _tighten_private_dir_mode(
    directory: Path, *, only_if_oase_and_permissive: bool
) -> None:
    try:
        st = os.lstat(directory)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode) or (st.st_mode & stat.S_ISVTX):
        return
    uid_ok = (not hasattr(os, "geteuid")) or st.st_uid == os.geteuid()
    if not uid_ok:
        return
    if only_if_oase_and_permissive and (
        directory.name != "oase" or not (st.st_mode & 0o077)
    ):
        return
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass


def ensure_private_dir(directory: Path) -> None:
    """Create *directory* and missing parents with ``0o700`` (tightening user-owned ``oase`` dirs)."""
    target = Path(os.path.abspath(str(directory)))
    missing: list[Path] = []
    cur = target
    while not cur.exists() and not cur.is_symlink():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    # Path.mkdir(parents=True, mode=0o700) does not propagate mode to missing
    # parent directories (leaving them 0775 under umask 0002), so chmod every
    # newly created directory from parent to leaf.
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not hasattr(os, "chmod"):
        return
    if missing:
        for created in reversed(missing):
            _tighten_private_dir_mode(created, only_if_oase_and_permissive=False)
    else:
        _tighten_private_dir_mode(target, only_if_oase_and_permissive=True)


def _atomic_write_private_text(path: Path, content: str) -> None:
    ensure_private_dir(path.parent)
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
