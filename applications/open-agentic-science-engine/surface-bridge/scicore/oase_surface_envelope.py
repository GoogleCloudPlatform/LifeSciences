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

"""Compatibility facade for OASE surface envelopes, Mission Control snapshots, and A2UI v0.9 UI.

Implementation lives in:
- :mod:`scicore.surface_envelope` (envelopes & grounding sanitizer)
- :mod:`scicore.mission_snapshot` (Mission Control snapshot assembly)
- :mod:`scicore.mission_a2ui` (A2UI v0.9 builder & static ``assets/mission_control.html`` loader)
"""

from __future__ import annotations

from scicore.mission_a2ui import (
    build_a2ui_v09_mission_control,
    render_mission_control_mcp_app_html,
)
from scicore.mission_snapshot import build_mission_control_snapshot
from scicore.surface_envelope import (
    OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA,
    OASE_SURFACE_ENVELOPE_SCHEMA,
    ROSTER_STATES,
    build_oase_surface_envelope,
    compute_verbatim_sha256,
    sanitize_human_view,
)

__all__ = [
    "OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA",
    "OASE_SURFACE_ENVELOPE_SCHEMA",
    "ROSTER_STATES",
    "build_a2ui_v09_mission_control",
    "build_mission_control_snapshot",
    "build_oase_surface_envelope",
    "compute_verbatim_sha256",
    "render_mission_control_mcp_app_html",
    "sanitize_human_view",
]
