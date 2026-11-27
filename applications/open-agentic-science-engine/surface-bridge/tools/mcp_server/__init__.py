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

"""Modular implementation package for the OASE Scion MCP server (`tools/scion_mcp_server.py`)."""

from __future__ import annotations

import sys
from typing import Any


def facade_override(name: str, default_obj: Any) -> Any | None:
    """Return a monkeypatched attribute from ``tools.scion_mcp_server`` when overridden."""
    facade = sys.modules.get("tools.scion_mcp_server")
    if facade is not None:
        current = getattr(facade, name, default_obj)
        if current is not default_obj:
            return current
    return None
