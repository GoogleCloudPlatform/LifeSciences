#!/bin/sh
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

# Deploy or update a FoldRun Cloud Run service/job provisioned by Terraform.
# Preserves Terraform-managed IAM, IAP, VPC/Shared VPC, and service account settings.
#
# Usage:
#   sh scripts/ci/deploy-cloudrun.sh <viewer|analysis>
#
# Environment variables:
#   PROJECT_ID, REGION, BUCKET_NAME (required when target is selected)
#   AR_REPO (default: foldrun-repo) — or REGISTRY override
#   BUILD_TARGET             Comma-separated target list (default: all)
#   IMAGE_TAG                Container image tag (default: latest)
#   MODEL_ENDPOINT_LOCATION  Gemini endpoint location for analysis job (default: global)
#   VIEWER_SERVICE_NAME      Override viewer service name (default: foldrun-viewer)
#   ANALYSIS_JOB_NAME        Override analysis job name (default: foldrun-analysis-job)

set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 <viewer|analysis>" >&2
    exit 1
fi

TARGET="$1"
SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"

# shellcheck source=versions.sh
. "${SCRIPT_DIR}/versions.sh"
# shellcheck source=common.sh
. "${SCRIPT_DIR}/common.sh"

case "$TARGET" in
    viewer|analysis) ;;
    *)
        echo "ERROR: Unknown Cloud Run target '${TARGET}' (expected 'viewer' or 'analysis')." >&2
        exit 1
        ;;
esac

_build_target="${BUILD_TARGET:-all}"
if ! target_selected "$TARGET" "$_build_target"; then
    echo "Skipping ${TARGET} deploy (BUILD_TARGET=${_build_target})"
    exit 0
fi

require_env PROJECT_ID REGION BUCKET_NAME
_registry="$(resolve_registry)"

case "$TARGET" in
    viewer)
        gcloud run deploy "${VIEWER_SERVICE_NAME:-foldrun-viewer}" \
            --quiet \
            --project="${PROJECT_ID}" \
            --image="${_registry}/foldrun-viewer:${IMAGE_TAG}" \
            --region="${REGION}" \
            --set-env-vars="PROJECT_ID=${PROJECT_ID},BUCKET_NAME=${BUCKET_NAME},REGION=${REGION}"
        ;;
    analysis)
        _model_loc="${MODEL_ENDPOINT_LOCATION:-global}"
        gcloud run jobs update "${ANALYSIS_JOB_NAME:-foldrun-analysis-job}" \
            --quiet \
            --project="${PROJECT_ID}" \
            --image="${_registry}/foldrun-analysis-job:${IMAGE_TAG}" \
            --region="${REGION}" \
            --set-env-vars="GCS_BUCKET=${BUCKET_NAME},GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${_model_loc},GOOGLE_GENAI_USE_ENTERPRISE=1,PIPELINE_JOB_LOCATION=${REGION}" \
            --cpu=2 \
            --memory=8Gi \
            --max-retries=0
        ;;
esac
