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

"""OASE installation verification and iterative hill-climbing package.

Zero third-party runtime dependencies (Python 3.11+ standard library only) so
diagnostic probes can still execute via ``python3 -m oase.hillclimb.cli`` even
when the OASE virtual environment or Click installation is broken.
"""

from __future__ import annotations

from ..core.env import CLI_VERSION

__version__ = CLI_VERSION
