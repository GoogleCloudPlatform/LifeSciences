#!/bin/bash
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

# Deploy Unified Prediction Analyzer as Cloud Run Job

set -e

# Configuration
PROJECT_ID=${PROJECT_ID:-$(gcloud config get-value project)}
REGION=${REGION:-us-central1}
JOB_NAME=${JOB_NAME:-foldrun-analysis-job}
ARTIFACT_REGISTRY_REPO=${ARTIFACT_REGISTRY_REPO:-foldrun-repo}
VPC_NAME=${VPC_NAME:-foldrun-network}
SUBNET_NAME=${SUBNET_NAME:-${VPC_NAME}-subnet}
BUILD_SA_EMAIL=${BUILD_SA_EMAIL:-foldrun-build-sa@${PROJECT_ID}.iam.gserviceaccount.com}
_re_match_ascii() { local LC_ALL=C; [[ "$1" =~ $2 ]]; }

CLOUDBUILD_WORKER_POOL=${CLOUDBUILD_WORKER_POOL:-""}
CLOUDBUILD_REGION=${CLOUDBUILD_REGION:-""}
_explicit_cb_region="$CLOUDBUILD_REGION"
_region_re='^[a-z][a-z0-9-]*[a-z0-9]$'

if [[ -n "$CLOUDBUILD_WORKER_POOL" ]]; then
    _pool_id_re='^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'
    _pool_path_re='^projects/([a-zA-Z0-9][a-zA-Z0-9._:-]*)/locations/([a-z][a-z0-9-]*[a-z0-9])/workerPools/([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)$'
    if [[ "$CLOUDBUILD_WORKER_POOL" == */* ]]; then
        if _re_match_ascii "$CLOUDBUILD_WORKER_POOL" "$_pool_path_re"; then
            _pool_region="${BASH_REMATCH[2]}"
        else
            echo "ERROR: Invalid CLOUDBUILD_WORKER_POOL value: '$CLOUDBUILD_WORKER_POOL'" >&2
            echo "Expected 'projects/{project}/locations/{region}/workerPools/{workerPool}' or a short pool ID." >&2
            exit 1
        fi
        if [[ "$_pool_region" == "global" ]]; then
            echo "ERROR: Cloud Build private worker pools are regional and cannot use location 'global'." >&2
            exit 1
        fi
        if [[ -n "$_explicit_cb_region" && "$_explicit_cb_region" != "$_pool_region" ]]; then
            echo "ERROR: CLOUDBUILD_REGION ('$_explicit_cb_region') does not match worker pool region ('$_pool_region')." >&2
            exit 1
        fi
        CLOUDBUILD_REGION="$_pool_region"
    else
        if ! _re_match_ascii "$CLOUDBUILD_WORKER_POOL" "$_pool_id_re"; then
            echo "ERROR: Invalid worker pool ID: '$CLOUDBUILD_WORKER_POOL'" >&2
            echo "Pool IDs must be 1-63 lowercase ASCII alphanumeric characters or hyphens (starting and ending alphanumeric)." >&2
            exit 1
        fi
        if [[ -z "$PROJECT_ID" ]]; then
            echo "ERROR: PROJECT_ID must be set to expand short worker pool ID '$CLOUDBUILD_WORKER_POOL'." >&2
            exit 1
        fi
        CLOUDBUILD_REGION="${_explicit_cb_region:-$REGION}"
        _cb_region_lc="$(printf '%s' "$CLOUDBUILD_REGION" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
        if [[ "$_cb_region_lc" == "global" ]]; then
            echo "ERROR: Cloud Build private worker pools are regional and cannot use location 'global'." >&2
            exit 1
        fi
        if ! _re_match_ascii "$CLOUDBUILD_REGION" "$_region_re"; then
            echo "ERROR: Invalid Cloud Build region: '$CLOUDBUILD_REGION'" >&2
            exit 1
        fi
        CLOUDBUILD_WORKER_POOL="projects/${PROJECT_ID}/locations/${CLOUDBUILD_REGION}/workerPools/${CLOUDBUILD_WORKER_POOL}"
    fi
else
    CLOUDBUILD_REGION="${_explicit_cb_region:-$REGION}"
    if ! _re_match_ascii "$CLOUDBUILD_REGION" "$_region_re"; then
        echo "ERROR: Invalid Cloud Build region: '$CLOUDBUILD_REGION'" >&2
        exit 1
    fi
fi

# Artifact Registry image path
IMAGE_PATH="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REGISTRY_REPO}/${JOB_NAME}"

echo "================================================"
echo "Deploying Unified Analysis Job to Cloud Run"
echo "================================================"
echo "Project: $PROJECT_ID"
echo "Region: $REGION"
echo "Build Region: $CLOUDBUILD_REGION"
echo "Worker Pool: ${CLOUDBUILD_WORKER_POOL:-[Default Pool]}"
echo "Job: $JOB_NAME"
echo "Image: $IMAGE_PATH"
echo ""

# Check if gcloud is installed
if ! command -v gcloud &> /dev/null; then
    echo "Error: gcloud CLI not found. Please install Google Cloud SDK."
    exit 1
fi

# Check if project is set
if [ -z "$PROJECT_ID" ]; then
    echo "Error: PROJECT_ID not set. Set it with: export PROJECT_ID=your-project-id"
    exit 1
fi

# Navigate to applications/protein-structure-prediction root so shared foldrun-common is in context
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
FOLDRUN_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "${FOLDRUN_ROOT}"

echo "Step 1: Building container image..."
BUILD_ARGS=(
    --config src/foldrun-analysis-job/cloudbuild.yaml
    --project="$PROJECT_ID"
    --region="$CLOUDBUILD_REGION"
    --service-account="projects/${PROJECT_ID}/serviceAccounts/${BUILD_SA_EMAIL}"
    --substitutions="_IMAGE_PATH=${IMAGE_PATH}"
)
if [[ -n "$CLOUDBUILD_WORKER_POOL" ]]; then
    if [[ -n "${CLOUDBUILD_MACHINE_TYPE:-}" ]]; then
        echo "NOTE: CLOUDBUILD_MACHINE_TYPE is omitted when using a private worker pool; configure worker sizing on the pool."
    fi
    BUILD_ARGS+=(--worker-pool="$CLOUDBUILD_WORKER_POOL")
else
    BUILD_ARGS+=(--machine-type="${CLOUDBUILD_MACHINE_TYPE:-e2-highcpu-8}")
fi

gcloud builds submit "${BUILD_ARGS[@]}" .

echo ""
echo "Step 2: Creating/Updating Cloud Run Job..."

# Get bucket name from environment or use default
BUCKET_NAME=${GCS_BUCKET:-${PROJECT_ID}-foldrun-data}

# Create or update the job
gcloud run jobs deploy $JOB_NAME \
  --image $IMAGE_PATH \
  --region $REGION \
  --memory 8Gi \
  --cpu 2 \
  --max-retries 0 \
  --task-timeout 600 \
  --parallelism 25 \
  --tasks 25 \
  --service-account "foldrun-analysis-sa@${PROJECT_ID}.iam.gserviceaccount.com" \
  --network $VPC_NAME \
  --subnet $SUBNET_NAME \
  --vpc-egress all-traffic \
  --set-env-vars GCS_BUCKET=$BUCKET_NAME,PROJECT_ID=$PROJECT_ID,REGION=$REGION \
  --project $PROJECT_ID

echo ""
echo "================================================"
echo "Deployment Complete!"
echo "================================================"
echo "Job Name: $JOB_NAME"
echo "Region: $REGION"
echo "================================================"
