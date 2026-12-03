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

# Thin wrapper delegating to ../../deploy-all.sh to rebuild and deploy
# foldrun-viewer without redeploying the agent (unless SKIP_AGENT=false).
# Assumes the Cloud Run service was provisioned via `deploy-all.sh --steps infra`.

set -euo pipefail

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
FOLDRUN_ROOT="$(CDPATH='' cd -- "${SCRIPT_DIR}/../.." && pwd)"

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project)}"
if [[ -z "$PROJECT_ID" ]]; then
    echo "ERROR: PROJECT_ID not set. Set it with: export PROJECT_ID=your-project-id" >&2
    exit 1
fi
REGION="${REGION:-us-central1}"

if [[ -z "${GCS_BUCKET:-}" && -n "${BUCKET_NAME:-}" ]]; then
    export GCS_BUCKET="${BUCKET_NAME}"
fi
export SKIP_AGENT="${SKIP_AGENT:-true}"

exec "${FOLDRUN_ROOT}/deploy-all.sh" "${PROJECT_ID}" "${REGION}" --steps build --build-target viewer "$@"
