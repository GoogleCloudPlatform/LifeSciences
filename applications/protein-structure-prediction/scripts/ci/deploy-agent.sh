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

# Deploy the FoldRun ADK agent to Agent Runtime via google-agents-cli.
#
# Usage:
#   bash scripts/ci/deploy-agent.sh
#
# Runs whenever any component or the agent itself is in BUILD_TARGET, unless
# SKIP_AGENT=true (or BUILD_TARGET selects only analysis).

set -euo pipefail

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
FOLDRUN_ROOT="$(CDPATH='' cd -- "${SCRIPT_DIR}/../.." && pwd)"

# shellcheck source=versions.sh
source "${SCRIPT_DIR}/versions.sh"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

_build_target="${BUILD_TARGET:-all}"
if ! agent_selected "$_build_target"; then
    if [[ "${SKIP_AGENT:-false}" == "true" ]]; then
        echo "Skipping agent deploy (SKIP_AGENT=true)"
    else
        echo "Skipping agent deploy (BUILD_TARGET=${_build_target})"
    fi
    exit 0
fi

require_env PROJECT_ID REGION BUCKET_NAME DATABASES_BUCKET NETWORK_ID AGENT_SA_EMAIL PIPELINES_SA_EMAIL
validate_hyperdisk_env

_registry="$(resolve_registry)"

cd "${FOLDRUN_ROOT}/foldrun-agent"

# Write deployment_metadata.json safely via json.dumps to target the existing engine.
AGENT_RUNTIME_ID="${AGENT_RUNTIME_ID:-}" python3 -c '
import json, os, pathlib
payload = {
    "remote_agent_runtime_id": os.environ["AGENT_RUNTIME_ID"],
    "deployment_target": "agent_runtime",
}
pathlib.Path("deployment_metadata.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
'

_eff_zone="${ZONE:-${REGION}-a}"
_af3_loc="${AF3_ENDPOINT_LOCATION:-$REGION}"
if [[ "$(to_lower_ascii "$_af3_loc")" == "global" || -z "$_af3_loc" ]]; then
    _af3_loc="$REGION"
fi

ENV_VARS_ARR=(
    "GOOGLE_GENAI_USE_ENTERPRISE=1"
    "GOOGLE_CLOUD_LOCATION=${MODEL_ENDPOINT_LOCATION:-global}"
    "GCP_PROJECT_ID=${PROJECT_ID}"
    "GCP_REGION=${REGION}"
    "GCP_ZONE=${_eff_zone}"
    "GCS_BUCKET_NAME=${BUCKET_NAME}"
    "GCS_DATABASES_BUCKET=${DATABASES_BUCKET}"
    "VPC_NETWORK=${NETWORK_ID}"
    "FOLDRUN_VIEWER_URL=${FOLDRUN_VIEWER_URL:-}"
    "ANALYSIS_JOB_NAME=${ANALYSIS_JOB_NAME:-foldrun-analysis-job}"
    "PIPELINES_SA_EMAIL=${PIPELINES_SA_EMAIL}"
    "BATCH_MSA_SA_EMAIL=${BATCH_MSA_SA_EMAIL:-batch-msa-sa@${PROJECT_ID}.iam.gserviceaccount.com}"
    "AF3_ENDPOINT=${AF3_ENDPOINT:-auto}"
    "AF3_MODEL_ID=${AF3_MODEL_ID:-auto}"
    "AF3_ENDPOINT_LOCATION=${_af3_loc}"
)

# For custom/immutable IMAGE_TAG values, only update component images included
# in BUILD_TARGET so --update-env-vars preserves existing tags for unbuilt models.
if [[ "${IMAGE_TAG}" == "latest" ]] || target_selected launcher "$_build_target"; then
    ENV_VARS_ARR+=("BATCH_LAUNCHER_IMAGE=${_registry}/batch-launcher:${IMAGE_TAG}")
fi
if [[ "${IMAGE_TAG}" == "latest" ]] || target_selected af2 "$_build_target"; then
    ENV_VARS_ARR+=("ALPHAFOLD_COMPONENTS_IMAGE=${_registry}/alphafold-components:${IMAGE_TAG}")
fi
if [[ "${IMAGE_TAG}" == "latest" ]] || target_selected of3 "$_build_target"; then
    ENV_VARS_ARR+=("OPENFOLD3_COMPONENTS_IMAGE=${_registry}/openfold3-components:${IMAGE_TAG}")
fi
if [[ "${IMAGE_TAG}" == "latest" ]] || target_selected boltz2 "$_build_target"; then
    ENV_VARS_ARR+=("BOLTZ2_COMPONENTS_IMAGE=${_registry}/boltz2-components:${IMAGE_TAG}")
fi
if [[ "${IMAGE_TAG}" == "latest" ]] || target_selected esmfold2 "$_build_target"; then
    ENV_VARS_ARR+=("ESMFOLD2_COMPONENTS_IMAGE=${_registry}/esmfold2-components:${IMAGE_TAG}")
fi

ENV_VARS="$(IFS=,; echo "${ENV_VARS_ARR[*]}")"
[[ -n "${SUBNET_ID:-}" ]] && ENV_VARS="${ENV_VARS},SUBNET_ID=${SUBNET_ID}"
[[ -n "${NETWORK_PROJECT_NUMBER:-}" ]] && ENV_VARS="${ENV_VARS},NETWORK_PROJECT_NUMBER=${NETWORK_PROJECT_NUMBER}"
[[ -n "${HYPERDISK_ML_DISK_NAME:-}" ]] && ENV_VARS="${ENV_VARS},HYPERDISK_ML_DISK_NAME=${HYPERDISK_ML_DISK_NAME}"
[[ -n "${HYPERDISK_ML_SIZE_GB:-}" ]] && ENV_VARS="${ENV_VARS},HYPERDISK_ML_SIZE_GB=${HYPERDISK_ML_SIZE_GB}"
[[ -n "${HYPERDISK_ML_THROUGHPUT_MBPS:-}" ]] && ENV_VARS="${ENV_VARS},HYPERDISK_ML_THROUGHPUT_MBPS=${HYPERDISK_ML_THROUGHPUT_MBPS}"
[[ -n "${ALLOW_DISKLESS_CORE_MODE:-}" ]] && ENV_VARS="${ENV_VARS},ALLOW_DISKLESS_CORE_MODE=${ALLOW_DISKLESS_CORE_MODE}"

uvx "google-agents-cli@${AGENTS_CLI_VERSION}" deploy \
    --project="${PROJECT_ID}" \
    --region="${REGION}" \
    --deployment-target=agent_runtime \
    --service-name="FoldRun_Agent" \
    --service-account="${AGENT_SA_EMAIL}" \
    --update-env-vars="${ENV_VARS}" \
    --no-confirm-project

A2A_URL="https://${REGION}-aiplatform.googleapis.com/reasoningEngines/v1/${AGENT_RUNTIME_ID:-}/api/a2a/foldrun_app"
echo ""
echo "A2A URL: ${A2A_URL}"
echo "A2A Agent Card: ${A2A_URL}/.well-known/agent-card.json"
