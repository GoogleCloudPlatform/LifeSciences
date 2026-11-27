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

"""Centralized timeout configuration for the OASE Surface Bridge.

Capability: ``LOCAL_DETERMINISTIC`` (reads env and the user config file; no network).

Resolution for ``get(kind)``, first match wins:
1. env ``OASE_TIMEOUT_<KIND>`` (e.g. ``OASE_TIMEOUT_SERVICE_CALL_S=600``);
2. the user config file (``$OASE_CONFIG`` or
   ``${XDG_CONFIG_HOME:-~/.config}/oase/config.toml``), table ``[timeouts]``;
3. :data:`DEFAULTS`.

``0``, ``none``, ``unlimited``, or ``inf`` mean no limit (``None``).
"""

from __future__ import annotations

import math
import os
import tomllib as _toml
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CONFIG_TABLE = "timeouts"
ENV_PREFIX = "OASE_TIMEOUT_"

DEFAULTS: dict[str, float | None] = {
    "operation_s": None,
    "model_predict_s": 3600.0,
    "model_warmup_s": 7200.0,
    "llm_call_s": 1800.0,
    "registry_read_s": 300.0,
    "service_call_s": 600.0,
    "probe_s": 60.0,
    "connect_s": 60.0,
    "auth_token_s": 120.0,
    "local_tool_s": 300.0,
    "local_service_s": 60.0,
}

FLOORS: dict[str, float] = {
    "model_predict_s": 1800.0,
    "llm_call_s": 1800.0,
    "registry_read_s": 120.0,
    "service_call_s": 120.0,
}

_UNLIMITED = {"0", "none", "unlimited", "inf", "infinite", "forever"}


def parse_seconds(raw: Any, *, source: str) -> float | None:
    """Parse ``raw`` as seconds, or ``None`` for no limit. Raises ValueError on invalid input."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(
            f"{source}: a time limit must be a number of seconds, got {raw!r}"
        )
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        text = str(raw).strip().lower()
        if text in _UNLIMITED:
            return None
        try:
            val = float(text)
        except ValueError as exc:
            raise ValueError(
                f"{source}: {raw!r} is not a number of seconds "
                "(use 0/none/unlimited for no limit)"
            ) from exc
    if math.isnan(val) or val < 0:
        raise ValueError(f"{source}: {raw!r} must be >= 0 (0 = no limit)")
    if val == 0 or math.isinf(val):
        return None
    return val


def config_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    explicit = env.get("OASE_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = env.get("XDG_CONFIG_HOME", "").strip() or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return Path(base) / "oase" / "config.toml"


def _config_table(env: Mapping[str, str]) -> tuple[dict[str, Any], str]:
    path = config_path(env)
    if not path.is_file() or _toml is None:
        return {}, str(path)
    with open(path, "rb") as fh:
        data = _toml.load(fh)
    table = data.get(CONFIG_TABLE) or {}
    if not isinstance(table, dict):
        raise ValueError(f"{path}: [{CONFIG_TABLE}] must be a table")
    return table, str(path)


def resolve(
    kind: str, env: Mapping[str, str] | None = None
) -> tuple[float | None, str]:
    """Return ``(seconds or None, source)`` for ``kind``."""
    if kind not in DEFAULTS:
        raise KeyError(f"unknown time-limit kind {kind!r}; known: {sorted(DEFAULTS)}")
    env = os.environ if env is None else env
    var = ENV_PREFIX + kind.upper()
    raw = env.get(var)
    if raw is not None and raw.strip() != "":
        return parse_seconds(raw, source=f"env {var}"), f"env {var}"
    table, path = _config_table(env)
    if kind in table:
        return (
            parse_seconds(table[kind], source=f"{path} [{CONFIG_TABLE}] {kind}"),
            f"{path} [{CONFIG_TABLE}] {kind}",
        )
    return DEFAULTS[kind], "default"


def get(kind: str, env: Mapping[str, str] | None = None) -> float | None:
    """Return seconds for ``kind``, or ``None`` for no limit."""
    return resolve(kind, env)[0]


def table(env: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Return every kind with its resolved value and source."""
    out = {}
    for kind in DEFAULTS:
        val, src = resolve(kind, env)
        out[kind] = {"seconds": val, "source": src, "default": DEFAULTS[kind]}
    return out


def config_snippet() -> str:
    lines = [f"[{CONFIG_TABLE}]", "# seconds; 0 = no limit"]
    for kind, val in DEFAULTS.items():
        lines.append(f"{kind} = {0 if val is None else int(val)}")
    return "\n".join(lines)
