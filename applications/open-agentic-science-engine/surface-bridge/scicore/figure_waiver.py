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

"""Atomic private JSON and local state file helpers for the OASE Surface Bridge."""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Union

PathLike = Union[str, "os.PathLike[str]"]


def canonical_json(obj: Any) -> str:
    """Serialize ``obj`` into deterministic compact JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def write_private_json(path: PathLike, obj: Mapping[str, Any]) -> None:
    """Atomically write ``obj`` as 0600 JSON (creating parent directories with 0700)."""
    resolved = str(Path(os.fspath(path)).expanduser().resolve())
    os.makedirs(os.path.dirname(resolved), mode=0o700, exist_ok=True)
    tmp = f"{resolved}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True)
        os.replace(tmp, resolved)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
