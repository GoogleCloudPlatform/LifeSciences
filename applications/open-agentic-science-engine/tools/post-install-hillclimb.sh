#!/usr/bin/env bash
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

# Post-install hill-climbing gate for new OASE installations.
# Run right after `tools/install.sh` (and `source <tools-home>/env.sh`).
#
# Usage:
#   ./tools/post-install-hillclimb.sh [--live] [--strict-upstream]
#
# Optional environment overrides:
#   OASE_REPO_PATH           Path to applications/open-agentic-science-engine
#   OASE_PYTHON_BIN          Python interpreter with OASE dependencies
#   OASE_CLI_BIN             Path to oase CLI executable
#   SCION_HUB_URL            Optional Scion Hub URL for /healthz verification
#   OASE_HILLCLIMB_STATE_DIR Output directory (default: ${PWD}/.oase-hillclimb)

set -uo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)" || exit 2
[ -n "${SCRIPT_DIR}" ] || exit 2
DEFAULT_REPO_PATH="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)" || exit 2
[ -n "${DEFAULT_REPO_PATH}" ] || exit 2

HAS_CONFIG_FLAG=0
for arg in "$@"; do
  case "${arg}" in
    --config|--config=*) HAS_CONFIG_FLAG=1 ;;
  esac
done

ARGS=(climb)

if [ -n "${OASE_HILLCLIMB_STATE_DIR:-}" ]; then
  ARGS+=(--state-dir "${OASE_HILLCLIMB_STATE_DIR}")
fi
if [ -n "${OASE_REPO_PATH:-}" ]; then
  ARGS+=(--oase-repo "${OASE_REPO_PATH}")
elif [ "${HAS_CONFIG_FLAG}" -eq 0 ]; then
  ARGS+=(--oase-repo "${DEFAULT_REPO_PATH}")
fi

if [ -n "${OASE_PYTHON_BIN:-}" ]; then
  ARGS+=(--oase-python "${OASE_PYTHON_BIN}")
fi
if [ -n "${OASE_CLI_BIN:-}" ]; then
  ARGS+=(--oase-bin "${OASE_CLI_BIN}")
fi
if [ -n "${SCION_HUB_URL:-}" ]; then
  # Pass via environment (never argv) so any embedded credentials stay out of ps.
  export SCION_HUB_URL
fi

ARGS+=("$@")

if command -v oase >/dev/null 2>&1 && env -u PYTHONPATH PYTHONSAFEPATH=1 oase hillclimb --help >/dev/null 2>&1; then
  exec env -u PYTHONPATH PYTHONSAFEPATH=1 oase hillclimb "${ARGS[@]}"
elif command -v oase-hillclimb >/dev/null 2>&1 && env -u PYTHONPATH PYTHONSAFEPATH=1 oase-hillclimb --help >/dev/null 2>&1; then
  exec env -u PYTHONPATH PYTHONSAFEPATH=1 oase-hillclimb "${ARGS[@]}"
else
  PYTHONPATH="${SCRIPT_DIR}" exec python3 -P -m oase.hillclimb.cli "${ARGS[@]}"
fi
