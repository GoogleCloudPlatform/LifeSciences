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

# Optionally register the deployed FoldRun Agent Runtime with Gemini Enterprise.
#
# Usage:
#   bash scripts/ci/register-agent.sh
#
# Skips automatically when GEMINI_ENTERPRISE_APP_ID is empty or when the agent
# target is not selected (e.g. BUILD_TARGET=analysis or SKIP_AGENT=true).

set -euo pipefail

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
FOLDRUN_ROOT="$(CDPATH='' cd -- "${SCRIPT_DIR}/../.." && pwd)"

# shellcheck source=versions.sh
source "${SCRIPT_DIR}/versions.sh"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

_build_target="${BUILD_TARGET:-all}"
if ! agent_selected "$_build_target"; then
    echo "Skipping Gemini Enterprise registration (agent deploy skipped)."
    exit 0
fi

if [[ -z "${GEMINI_ENTERPRISE_APP_ID:-}" ]]; then
    echo "Skipping Gemini Enterprise registration (APP_ID not provided)."
    exit 0
fi

require_env PROJECT_ID AGENT_RUNTIME_ID

cd "${FOLDRUN_ROOT}/foldrun-agent"
export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"

uvx "google-agents-cli@${AGENTS_CLI_VERSION}" publish gemini-enterprise \
    --agent-runtime-id="${AGENT_RUNTIME_ID}" \
    --gemini-enterprise-app-id="${GEMINI_ENTERPRISE_APP_ID}" \
    --display-name="Protein Structure Prediction Agent" \
    --description="Agentic Protein Structure Prediction on Google Cloud" \
    --registration-type=adk \
    --project-id="${PROJECT_ID}"
