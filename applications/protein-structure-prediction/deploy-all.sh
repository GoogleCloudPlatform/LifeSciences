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

set -e

# ==============================================================================
# Usage
# ==============================================================================
usage() {
    echo "Usage: $0 [PROJECT_ID] [REGION] [--steps STEPS]"
    echo ""
    echo "Deploy the Protein Structure Prediction ecosystem (or specific steps)."
    echo ""
    echo "Arguments:"
    echo "  PROJECT_ID   GCP project (default: gcloud config)"
    echo "  REGION       GCP region (default: us-central1)"
    echo ""
    echo "Options:"
    echo "  --steps STEPS          Comma-separated list of steps to run:"
    echo "                           infra      - Enable APIs + Terraform (plus AF3 if --enable-af3)"
    echo "                           build      - Cloud Build (containers + Agent Runtime)"
    echo "                           data       - Download genomic databases to GCS + hydrate Zonal Hyperdisk ML"
    echo "                           hydrate    - Hydrate a versioned Zonal Hyperdisk ML disk from GCS (~5-15 min)"
    echo "                           convert    - MMseqs2 GPU index conversion to GCS (optional, requires data)"
    echo "                           all        - Run infra + build + data (no convert)"
  echo "  --enable-af3           Provision the AlphaFold 3 Model Garden Dedicated Endpoint"
  echo "                         (google/alphafold3@v3_0_4) and set 3,600s inference timeout."
  echo "  --af3-capacity-pool P  Target capacity pool for the AF3 endpoint: DWS (default),"
  echo "                         ANY_RESERVATION, NO_RESERVATION, or SPOT."
    echo "  --build-target TARGET  With --steps build: which components to rebuild (default: all)."
    echo "                           all            - rebuild everything (default)"
    echo "                           launcher       - batch-launcher + agent"
    echo "                           of3            - openfold3-components + agent"
    echo "                           af2            - alphafold-components + agent"
    echo "                           boltz2         - boltz2-components + agent"
    echo "                           esmfold2       - esmfold2-components + agent"
    echo "                           viewer         - foldrun-viewer + agent"
    echo "                           agent          - agent only (no container rebuilds)"
    echo "                           analysis       - foldrun-analysis-job Cloud Run Job"
    echo "                         Combine with commas: --build-target of3,viewer"
    echo "  --db DATABASE          With --steps data or convert: target a single database."
    echo "                   data options: bfd, small_bfd, mgnify, pdb70, pdb_mmcif,"
    echo "                                pdb_seqres, uniref30, uniref90, uniprot,"
    echo "                                alphafold_params, of3_params, of3_ccd, boltz2_cache,"
    echo "                                esmfold2_fast_cache, esmfold2_cache"
    echo "                   convert options: uniref90, mgnify, small_bfd"
    echo "  --force        With --steps data: re-download even if databases exist in GCS."
    echo "  --clean        Remove generated build artifacts (.egg-info, .venv, etc.)"
    echo "  --gemini-enterprise-app-id APP_ID"
    echo "                         App ID for Gemini Enterprise registration."
    echo "  --network NETWORK      Existing VPC network name (Shared VPC / custom VPC)."
    echo "  --subnet SUBNET        Existing subnetwork name (Shared VPC / custom VPC)."
    echo "  --network-project-id P Host project ID for Shared VPC (defaults to PROJECT_ID)."
    echo "  --worker-pool POOL     Cloud Build private worker pool (full resource path"
    echo "                         projects/PROJECT/locations/REGION/workerPools/POOL,"
    echo "                         or short pool ID in PROJECT_ID / REGION)."
    echo "  --runner RUNNER        Build/deploy runner: cloudbuild (default) or local"
    echo "                         (runs scripts/ci/*.sh directly without Cloud Build)."
    echo "  --skip-agent           With --steps build: skip Agent Runtime deploy and registration."
    echo "  --image-tag TAG        Container image tag to build and deploy (default: latest)."
    echo ""
    echo "Environment variables:"
    echo "  DOWNLOAD_MODE      Database download mode: reduced (default), full, or core (weights only)"
    echo "  ENABLE_AF3         Provision AlphaFold 3 Model Garden Endpoint in Terraform: true or false (default)"
    echo "  AF3_ENDPOINT_LOCATION  Region for AF3 Dedicated Endpoint (default: REGION, e.g. us-central1)"
    echo "  AF3_CAPACITY_POOL  Capacity pool for AF3 Endpoint: DWS (default), ANY_RESERVATION, NO_RESERVATION, or SPOT"
    echo "  AF3_USE_DWS        Use DWS FlexStart for AF3 Endpoint: true (default) or false"
    echo "  AF3_RESERVATION_AFFINITY_TYPE  GCE reservation affinity when AF3_USE_DWS=false (default: ANY_RESERVATION)"
    echo "  AF2_VERSION        AlphaFold2 git commit to build (default: scripts/ci/versions.sh)"
    echo "  FOLDRUN_VIEWER_URL Custom Viewer URL (defaults to Terraform output if available)"
    echo "  ENABLE_VIEWER_IAP  Enable IAP for the viewer: true (default) or false"
    echo "  OF3_VERSION        OpenFold3 image tag[@digest] (default: scripts/ci/versions.sh; requires OpenBind weights)"
    echo "  BUILD_RUNNER             Build runner: cloudbuild (default) or local"
    echo "  SKIP_AGENT               Skip agent deploy/registration during build: true or false (default)"
    echo "  IMAGE_TAG                Container image tag (default: latest)"
    echo "  CACHE_TAG                Registry cache tag for --runner local (default: latest)"
    echo "  PUSH                     With --runner local: push images & deploy (default: true; false = build only)"
    echo "  REGISTRY                 With --runner local: custom container registry prefix override"
    echo "  CLOUDBUILD_WORKER_POOL   Cloud Build private worker pool (same format as --worker-pool)"
    echo "  CLOUDBUILD_REGION        Cloud Build region (default: pool region if --worker-pool is set, else REGION)"
    echo "  CLOUDBUILD_MACHINE_TYPE  Default-pool worker machine type (default: e2-highcpu-8; omitted with worker pool)"
    echo "  CLOUDBUILD_DISK_SIZE     Default-pool worker disk size (default: 200GB; omitted with worker pool)"
    echo "  GEMINI_ENTERPRISE_APP_ID  Gemini Enterprise App ID (optional)"
    echo ""
    echo "  The following override the auto-detected naming conventions for"
    echo "  --steps build, --steps data, --steps convert, and --steps hydrate"
    echo "  (terraform not required if infra exists):"
    echo "  GCS_BUCKET                   Pipeline data bucket (default: PROJECT_ID-foldrun-data)"
    echo "  DATABASES_BUCKET             Canonical genomic databases bucket (default: PROJECT_ID-foldrun-gdbs)"
    echo "  AR_REPO                      Artifact Registry repo name (default: foldrun-repo)"
    echo "  NETWORK_ID                   VPC network full resource path (default: Terraform output or foldrun-network)"
    echo "  SUBNET_ID                    Optional VPC subnetwork path override"
    echo "  HYPERDISK_ML_DISK_NAME       Optional explicit Zonal Hyperdisk ML disk pin (default: auto-discover active)"
    echo "  HYPERDISK_ML_SIZE_GB         Hyperdisk ML capacity in GiB or 'auto' (default: 2000)"
    echo "  HYPERDISK_ML_THROUGHPUT_MBPS Hyperdisk ML provisioned throughput in MiB/s (default: 1200)"
    echo "  ALLOW_DISKLESS_CORE_MODE     Set to true to allow predictions without an active Hyperdisk ML disk (default: false)"
    echo "  AGENT_SA_EMAIL               Agent service account email"
    echo "  BUILD_SA_EMAIL               Cloud Build service account email"
    echo "  PIPELINES_SA_EMAIL           Gemini Platform Pipelines service account email"
    echo ""
    echo "Examples:"
    echo "  $0                                      # Full deploy (infra + build + data)"
    echo "  $0 my-project us-central1 --enable-af3  # Full deploy including AF3 Model Garden Endpoint"
    echo "  $0 --steps infra                        # Only run Terraform"
    echo "  $0 --steps build                        # Only run Cloud Build"
    echo "  $0 --steps data                         # Download genomic databases to GCS + auto-hydrate Hyperdisk ML"
    echo "  $0 --steps hydrate                      # Hydrate Zonal Hyperdisk ML from existing GCS databases (~5-15 min)"
    echo "  $0 --steps data --db uniref90           # Resubmit a single database download + rehydrate"
    echo "  $0 --steps convert                      # Convert all MMseqs2-indexable databases in GCS"
    echo "  $0 --steps convert --db mgnify          # Convert a single database in GCS"
    echo "  $0 --steps convert,hydrate              # Convert MMseqs2 indexes, wait, then hydrate Hyperdisk ML"
    echo "  $0 --steps data --force                 # Re-download even if GCS has the data"
    echo "  $0 --steps data,convert,hydrate                     # Download + convert + single Hyperdisk ML hydrate"
    echo "  $0 --steps infra,build                              # Terraform + Cloud Build (no data)"
    echo "  $0 --steps build --build-target of3                 # Rebuild only OF3 container + agent"
    echo "  $0 --steps build --build-target agent               # Redeploy agent only (fast)"
    echo "  $0 --steps build --build-target of3,viewer          # Rebuild OF3 + viewer + agent"
    echo "  $0 --steps build --build-target analysis            # Rebuild only the analysis job"
    echo "  $0 --steps build --worker-pool my-private-pool      # Build using a same-project private pool"
    echo "  $0 --steps build --worker-pool projects/POOL_PROJ/locations/us-central1/workerPools/POOL"
    echo "  $0 --steps build --build-target viewer --skip-agent # Rebuild and deploy viewer only"
    echo "  $0 --steps build --runner local --image-tag v1.0    # Build/deploy locally without Cloud Build"
    echo "  DOWNLOAD_MODE=full $0                               # Full deploy with all databases"
    exit 1
}

# ==============================================================================
# Parse arguments
# ==============================================================================
STEPS="all"
BUILD_TARGET="all"
DB_NAME=""
FORCE_DATA=false
POSITIONAL_ARGS=()

while [[ $# -gt 0 ]]; do
    case $1 in
        --steps)
            STEPS="$2"
            shift 2
            ;;
        --enable-af3)
            export ENABLE_AF3="true"
            shift
            ;;
        --af3-capacity-pool)
            export AF3_CAPACITY_POOL="$2"
            shift 2
            ;;
        --build-target)
            if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
                echo "ERROR: --build-target requires a non-empty target list." >&2
                usage
            fi
            BUILD_TARGET="$2"
            shift 2
            ;;
        --build-target=*)
            BUILD_TARGET="${1#*=}"
            if [[ -z "$BUILD_TARGET" || "$BUILD_TARGET" == --* ]]; then
                echo "ERROR: --build-target requires a non-empty target list." >&2
                usage
            fi
            shift
            ;;
        --db)
            DB_NAME="$2"
            shift 2
            ;;
        --force)
            FORCE_DATA=true
            shift
            ;;
        --gemini-enterprise-app-id)
            GEMINI_ENTERPRISE_APP_ID="$2"
            shift 2
            ;;
        --network)
            NETWORK_NAME="$2"
            shift 2
            ;;
        --subnet)
            SUBNET_NAME="$2"
            shift 2
            ;;
        --network-project-id)
            NETWORK_PROJECT_ID="$2"
            shift 2
            ;;
        --worker-pool)
            if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
                echo "ERROR: --worker-pool requires a worker pool name or resource path." >&2
                usage
            fi
            CLOUDBUILD_WORKER_POOL="$2"
            shift 2
            ;;
        --worker-pool=*)
            CLOUDBUILD_WORKER_POOL="${1#*=}"
            if [[ -z "$CLOUDBUILD_WORKER_POOL" || "$CLOUDBUILD_WORKER_POOL" == --* ]]; then
                echo "ERROR: --worker-pool requires a worker pool name or resource path." >&2
                usage
            fi
            shift
            ;;
        --runner)
            if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
                echo "ERROR: --runner requires 'cloudbuild' or 'local'." >&2
                usage
            fi
            BUILD_RUNNER="$2"
            shift 2
            ;;
        --runner=*)
            BUILD_RUNNER="${1#*=}"
            if [[ -z "$BUILD_RUNNER" || "$BUILD_RUNNER" == --* ]]; then
                echo "ERROR: --runner requires 'cloudbuild' or 'local'." >&2
                usage
            fi
            shift
            ;;
        --skip-agent)
            SKIP_AGENT="true"
            shift
            ;;
        --image-tag)
            if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
                echo "ERROR: --image-tag requires a non-empty tag value." >&2
                usage
            fi
            IMAGE_TAG="$2"
            shift 2
            ;;
        --image-tag=*)
            IMAGE_TAG="${1#*=}"
            if [[ -z "$IMAGE_TAG" || "$IMAGE_TAG" == --* ]]; then
                echo "ERROR: --image-tag requires a non-empty tag value." >&2
                usage
            fi
            shift
            ;;
        --clean)
            echo "Cleaning generated build artifacts..."
            rm -rf foldrun-agent/.venv
            rm -rf foldrun-agent/*.egg-info
            rm -rf foldrun-agent/__pycache__
            find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
            find . -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
            find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
            echo "Done."
            exit 0
            ;;
        --help|-h)
            usage
            ;;
        -*)
            echo "ERROR: Unknown option: $1" >&2
            usage
            ;;
        *)
            POSITIONAL_ARGS+=("$1")
            shift
            ;;
    esac
done

# ==============================================================================
# Optional .env file support
# Load a .env file from the script directory if present. Only sets variables
# that are not already set in the environment, so explicit env var overrides
# and CI/CD injected values always take precedence.
# ==============================================================================
_SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CDPATH='' cd -- "$_SCRIPT_DIR"
if [[ -f "$_SCRIPT_DIR/.env" ]]; then
    echo "Loading configuration from $_SCRIPT_DIR/.env"
    while IFS='=' read -r key val; do
        # Skip comments, empty lines, and invalid identifiers
        [[ "$key" =~ ^[[:space:]]*# ]] && continue
        [[ -z "$key" ]] && continue
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        # Only set if not already in the environment
        [[ -z "${!key+x}" ]] && export "$key"="$val"
    done < "$_SCRIPT_DIR/.env"
fi

# ==============================================================================
# Configuration
# ==============================================================================
PROJECT_ID=${POSITIONAL_ARGS[0]:-$(gcloud config get-value project)}

if [[ -z "$PROJECT_ID" ]]; then
    echo "ERROR: PROJECT_ID not set. Pass PROJECT_ID or run: gcloud config set project <PROJECT_ID>" >&2
    exit 1
fi

if [[ "$PROJECT_ID" == "{self.config.project_id}" ]]; then
    echo "ERROR: You passed the literal string '{self.config.project_id}' as the project ID."
    echo "Please replace it with your actual GCP project ID (e.g., my-gcp-project)."
    exit 1
fi

# Load single-source-of-truth pinned defaults and portable ASCII helpers
# shellcheck source=scripts/ci/versions.sh
source "${_SCRIPT_DIR}/scripts/ci/versions.sh"
# shellcheck source=scripts/ci/common.sh
source "${_SCRIPT_DIR}/scripts/ci/common.sh"

REGION=${POSITIONAL_ARGS[1]:-"us-central1"}
ZONE=${ZONE:-"${REGION}-a"}
ENABLE_AF3=${ENABLE_AF3:-"false"}
AF3_ENDPOINT_LOCATION=${AF3_ENDPOINT_LOCATION:-""}
if [[ "$(to_lower_ascii "$AF3_ENDPOINT_LOCATION")" == "global" ]]; then
    AF3_ENDPOINT_LOCATION=""
fi
AF3_CAPACITY_POOL=${AF3_CAPACITY_POOL:-""}
AF3_RESERVATION_AFFINITY_TYPE=${AF3_RESERVATION_AFFINITY_TYPE:-"ANY_RESERVATION"}
if [[ -n "$AF3_CAPACITY_POOL" ]]; then
    case "$(to_lower_ascii "$AF3_CAPACITY_POOL")" in
        dws|dws_flex_start|flex_start)
            AF3_USE_DWS="true"
            ;;
        any_reservation|reservation|shared_reservation)
            AF3_USE_DWS="false"
            AF3_RESERVATION_AFFINITY_TYPE="ANY_RESERVATION"
            ;;
        no_reservation|on_demand|standard)
            AF3_USE_DWS="false"
            AF3_RESERVATION_AFFINITY_TYPE="NO_RESERVATION"
            ;;
        specific_reservation)
            AF3_USE_DWS="false"
            AF3_RESERVATION_AFFINITY_TYPE="SPECIFIC_RESERVATION"
            ;;
        spot)
            AF3_USE_DWS="false"
            ;;
    esac
fi
AF3_USE_DWS=${AF3_USE_DWS:-"true"}
DOWNLOAD_MODE=${DOWNLOAD_MODE:-"reduced"}
BUILD_RUNNER=${BUILD_RUNNER:-"cloudbuild"}
SKIP_AGENT=${SKIP_AGENT:-"false"}
ENABLE_VIEWER_IAP=${ENABLE_VIEWER_IAP:-"true"}
NETWORK_NAME=${NETWORK_NAME:-""}
SUBNET_NAME=${SUBNET_NAME:-""}
NETWORK_PROJECT_ID=${NETWORK_PROJECT_ID:-""}
NETWORK_PROJECT_NUMBER=${NETWORK_PROJECT_NUMBER:-""}
GEMINI_ENTERPRISE_APP_ID=${GEMINI_ENTERPRISE_APP_ID:-""}
_re_match_ascii() { local LC_ALL=C; [[ "$1" =~ $2 ]]; }

if [[ "$BUILD_TARGET" == *$'\n'* ]] || ! _re_match_ascii "$BUILD_TARGET" '^[a-z0-9]+(,[a-z0-9]+)*$'; then
    echo "ERROR: Invalid --build-target value: '$BUILD_TARGET'" >&2
    exit 1
fi
IFS=',' read -ra _bt_array <<< "$BUILD_TARGET"
for _bt in "${_bt_array[@]}"; do
    case "$_bt" in
        all|viewer|analysis|launcher|af2|of3|boltz2|esmfold2|agent) ;;
        *)
            echo "ERROR: Unknown --build-target token: '$_bt' (expected all, viewer, analysis, launcher, af2, of3, boltz2, esmfold2, or agent)." >&2
            exit 1
            ;;
    esac
done

case "$BUILD_RUNNER" in
    cloudbuild|local) ;;
    *)
        echo "ERROR: Invalid --runner / BUILD_RUNNER value: '$BUILD_RUNNER' (expected 'cloudbuild' or 'local')." >&2
        exit 1
        ;;
esac

case "$SKIP_AGENT" in
    true|false) ;;
    *)
        echo "ERROR: Invalid SKIP_AGENT value: '$SKIP_AGENT' (expected 'true' or 'false')." >&2
        exit 1
        ;;
esac

PUSH=${PUSH:-"true"}
case "$PUSH" in
    true|false) ;;
    *)
        echo "ERROR: Invalid PUSH value: '$PUSH' (expected 'true' or 'false')." >&2
        exit 1
        ;;
esac

_image_tag_re='^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$'
if ! _re_match_ascii "$IMAGE_TAG" "$_image_tag_re"; then
    echo "ERROR: Invalid --image-tag / IMAGE_TAG value: '$IMAGE_TAG'" >&2
    exit 1
fi
if ! _re_match_ascii "$CACHE_TAG" "$_image_tag_re"; then
    echo "ERROR: Invalid CACHE_TAG value: '$CACHE_TAG'" >&2
    exit 1
fi

validate_hyperdisk_env

CLOUDBUILD_WORKER_POOL=${CLOUDBUILD_WORKER_POOL:-""}
if [[ "$BUILD_RUNNER" == "local" && -n "$CLOUDBUILD_WORKER_POOL" ]]; then
    echo "ERROR: --worker-pool / CLOUDBUILD_WORKER_POOL cannot be combined with --runner local." >&2
    exit 1
fi
if [[ "$BUILD_RUNNER" == "cloudbuild" && "$PUSH" == "false" ]]; then
    echo "ERROR: PUSH=false is only supported with --runner local (Cloud Build always pushes and deploys)." >&2
    exit 1
fi
if [[ "$BUILD_RUNNER" == "cloudbuild" && -n "${REGISTRY:-}" ]]; then
    echo "ERROR: REGISTRY override is only supported with --runner local (Cloud Build uses AR_REPO in Artifact Registry)." >&2
    exit 1
fi
if [[ "$BUILD_RUNNER" == "cloudbuild" && "$CACHE_TAG" != "latest" ]]; then
    echo "NOTE: CACHE_TAG='$CACHE_TAG' is only used with --runner local; Cloud Build warms cache from ':latest'." >&2
fi
if [[ "$BUILD_RUNNER" == "cloudbuild" && -z "$CLOUDBUILD_WORKER_POOL" ]]; then
    if [[ -n "${CLOUDBUILD_DISK_SIZE:-}" ]] && \
       ! _re_match_ascii "$CLOUDBUILD_DISK_SIZE" '^[1-9][0-9]*([Gg][Ii]?[Bb]?|[Tt][Ii]?[Bb]?)?$'; then
        echo "ERROR: Invalid CLOUDBUILD_DISK_SIZE value: '$CLOUDBUILD_DISK_SIZE' (expected e.g. 200, 200GB, or 1TB)." >&2
        exit 1
    fi
    if [[ -n "${CLOUDBUILD_MACHINE_TYPE:-}" ]] && \
       { [[ "$CLOUDBUILD_MACHINE_TYPE" == *$'\n'* ]] || ! _re_match_ascii "$(to_lower_ascii "$CLOUDBUILD_MACHINE_TYPE")" '^[a-z][a-z0-9]*-[a-z]+-[1-9][0-9]*$|^[a-z][a-z0-9]*-(micro|small|medium)$'; }; then
        echo "ERROR: Invalid CLOUDBUILD_MACHINE_TYPE value: '$CLOUDBUILD_MACHINE_TYPE' (expected e.g. e2-highcpu-8)." >&2
        exit 1
    fi
fi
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
            echo "ERROR: Invalid --worker-pool / CLOUDBUILD_WORKER_POOL value: '$CLOUDBUILD_WORKER_POOL'" >&2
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
        CLOUDBUILD_REGION="${_explicit_cb_region:-$REGION}"
        if [[ "$(to_lower_ascii "$CLOUDBUILD_REGION")" == "global" ]]; then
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
ACTIVE_ACCOUNT=$(gcloud config get-value account 2>/dev/null || echo "")
DETECTED_DOMAIN=$(echo "$ACTIVE_ACCOUNT" | awk -F '@' '{print $2}')
IAP_ACCESS_DOMAIN=${IAP_ACCESS_DOMAIN:-$DETECTED_DOMAIN}
IAP_ACCESS_MEMBERS_JSON=${IAP_ACCESS_MEMBERS_JSON:-""}
if [[ "$IAP_ACCESS_DOMAIN" == "gmail.com" || "$IAP_ACCESS_DOMAIN" == "googlemail.com" ]]; then
    echo "NOTE: Consumer domain '$IAP_ACCESS_DOMAIN' cannot be used as a Google Cloud IAM domain principal."
    IAP_ACCESS_DOMAIN=""
    if [[ -z "$IAP_ACCESS_MEMBERS_JSON" && -n "$ACTIVE_ACCOUNT" ]]; then
        IAP_ACCESS_MEMBERS_JSON="[\"user:${ACTIVE_ACCOUNT}\"]"
    fi
elif [[ "$IAP_ACCESS_DOMAIN" == *.gserviceaccount.com ]]; then
    echo "NOTE: Service account domain '$IAP_ACCESS_DOMAIN' cannot be used as an IAP domain principal; skipping domain-wide IAP binding."
    IAP_ACCESS_DOMAIN=""
    if [[ -z "$IAP_ACCESS_MEMBERS_JSON" && -n "$ACTIVE_ACCOUNT" ]]; then
        IAP_ACCESS_MEMBERS_JSON="[\"serviceAccount:${ACTIVE_ACCOUNT}\"]"
    fi
fi
TERRAFORM_DIR="terraform"
BUCKET_NAME="${PROJECT_ID}-foldrun-data"

# Parse steps into flags
run_infra=false
run_build=false
run_data=false
run_convert=false
run_hydrate=false

if [[ "$STEPS" == "all" ]]; then
    run_infra=true
    run_build=true
    run_data=true
    # Note: convert is opt-in, and data auto-hydrates Zonal Hyperdisk ML
else
    IFS=',' read -ra STEP_ARRAY <<< "$STEPS"
    for step in "${STEP_ARRAY[@]}"; do
        case "$step" in
            infra)   run_infra=true ;;
            build)   run_build=true ;;
            data)    run_data=true ;;
            hydrate) run_hydrate=true ;;
            convert) run_convert=true ;;
            *)       echo "Unknown step: $step"; usage ;;
        esac
    done
fi

echo "================================================================================"
echo "Protein Structure Prediction Ecosystem Deployment"
echo "================================================================================"
echo "Project:       $PROJECT_ID"
echo "Region:        $REGION (Zone: $ZONE)"
echo "AF3 Endpoint:  $ENABLE_AF3 (Location: ${AF3_ENDPOINT_LOCATION:-$REGION}, Pool: ${AF3_CAPACITY_POOL:-$([[ "$AF3_USE_DWS" == "true" ]] && echo "DWS" || echo "$AF3_RESERVATION_AFFINITY_TYPE")})"
echo "Viewer IAP:    $ENABLE_VIEWER_IAP"
echo "IAP Domain:    $IAP_ACCESS_DOMAIN"
echo "Download Mode: $DOWNLOAD_MODE"
echo "Steps:         $STEPS"
echo "Build Target:  $BUILD_TARGET (Runner: $BUILD_RUNNER, Tag: $IMAGE_TAG, Skip Agent: $SKIP_AGENT)"
echo "Build Region:  $CLOUDBUILD_REGION"
echo "Worker Pool:   ${CLOUDBUILD_WORKER_POOL:-[Default Pool]}"
echo "Gemini Ent. App ID: ${GEMINI_ENTERPRISE_APP_ID:-[Not Set]}"
echo ""

# ==============================================================================
# Helper: Resolve deployment configuration for build and data steps.
#
# All FoldRun resources follow predictable naming conventions derived from
# PROJECT_ID — no terraform required for build/data steps run against an
# already-provisioned project.
#
# Priority (highest to lowest):
#   1. Environment variable overrides (for custom deployments or CI/CD)
#   2. Terraform outputs (if terraform is installed and state is accessible)
#   3. FoldRun naming conventions (PROJECT_ID-based defaults)
#
# This means `--steps build` and `--steps data` work without terraform
# installed, as long as infra was previously provisioned by `--steps infra`.
# ==============================================================================
extract_terraform_outputs() {
    # Apply naming-convention defaults first (no terraform needed).
    # Keep NETWORK_ID empty until after reading Terraform outputs so Shared VPC
    # network_id from Terraform state is never shadowed by the default VPC name.
    export GCS_BUCKET="${GCS_BUCKET:-${PROJECT_ID}-foldrun-data}"
    export AR_REPO="${AR_REPO:-foldrun-repo}"
    export AGENT_SA_EMAIL="${AGENT_SA_EMAIL:-foldrun-agent-sa@${PROJECT_ID}.iam.gserviceaccount.com}"
    export BUILD_SA_EMAIL="${BUILD_SA_EMAIL:-foldrun-build-sa@${PROJECT_ID}.iam.gserviceaccount.com}"
    export PIPELINES_SA_EMAIL="${PIPELINES_SA_EMAIL:-pipelines-sa@${PROJECT_ID}.iam.gserviceaccount.com}"
    export BATCH_MSA_SA_EMAIL="${BATCH_MSA_SA_EMAIL:-batch-msa-sa@${PROJECT_ID}.iam.gserviceaccount.com}"
    export DATABASES_BUCKET="${DATABASES_BUCKET:-${PROJECT_ID}-foldrun-gdbs}"
    export SUBNET_ID="${SUBNET_ID:-}"
    export NETWORK_ID="${NETWORK_ID:-${VPC_NETWORK:-}}"
    export NETWORK_PROJECT_NUMBER="${NETWORK_PROJECT_NUMBER:-}"
    export MODEL_ENDPOINT_LOCATION="${MODEL_ENDPOINT_LOCATION:-global}"
    export AF3_ENDPOINT_LOCATION="${AF3_ENDPOINT_LOCATION:-}"
    export TF_VIEWER_URL="${TF_VIEWER_URL:-}"
    export GEMINI_ENTERPRISE_APP_ID="${GEMINI_ENTERPRISE_APP_ID:-}"

    # If terraform is available, cross-check naming-convention defaults against
    # actual state outputs (important for Shared VPC and custom resource names).
    # Uses terraform output -json which is stable and safe to machine-parse —
    # no box-drawing chars or ANSI codes, returns {} cleanly on empty state.
    if command -v terraform &>/dev/null; then
        _tf_env=$(mktemp)
        (
            cd "$TERRAFORM_DIR" || exit 0
            export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token 2>/dev/null || true)
            cat <<EOF > backend.tf
terraform {
  backend "gcs" {
    bucket = "${PROJECT_ID}-tfstate-foldrun"
    prefix = "terraform/state/foldrun"
  }
}
EOF
            terraform init -reconfigure -input=false > /dev/null 2>&1 || exit 0
            # -json outputs a stable JSON object; empty state returns {}
            tf_json=$(terraform output -json 2>/dev/null) || tf_json="{}"
            # Extract each key if present and non-null in the JSON
            _tf() { echo "$tf_json" | python3 -c \
                "import json,sys; d=json.load(sys.stdin); v=d.get('$1',{}).get('value',''); print(v) if v else None" \
                2>/dev/null || true; }
            tf_sa=$(_tf agent_sa_email)
            if [[ -n "$tf_sa" ]] && [[ "$tf_sa" != *"@${PROJECT_ID}.iam.gserviceaccount.com" ]]; then
                echo "Terraform state belongs to another project ($tf_sa); using standard conventions for $PROJECT_ID" >&2
                exit 0
            fi
            v=$(_tf gcs_bucket_name);        if [[ -n "$v" ]]; then echo "GCS_BUCKET=$v"; fi
            v=$(_tf artifact_registry_repo); if [[ -n "$v" ]]; then echo "AR_REPO=$v"; fi
            v=$(_tf agent_sa_email);         if [[ -n "$v" ]]; then echo "AGENT_SA_EMAIL=$v"; fi
            v=$(_tf build_sa_email);         if [[ -n "$v" ]]; then echo "BUILD_SA_EMAIL=$v"; fi
            v=$(_tf pipelines_sa_email);     if [[ -n "$v" ]]; then echo "PIPELINES_SA_EMAIL=$v"; fi
            v=$(_tf batch_msa_sa_email);     if [[ -n "$v" ]]; then echo "BATCH_MSA_SA_EMAIL=$v"; fi
            v=$(_tf databases_bucket_name);  if [[ -n "$v" ]]; then echo "DATABASES_BUCKET=$v"; fi
            v=$(_tf subnet_id);              if [[ -n "$v" ]]; then echo "SUBNET_ID=$v"; fi
            v=$(_tf network_id);             if [[ -n "$v" ]]; then echo "NETWORK_ID=$v"; fi
            v=$(_tf network_project_number); if [[ -n "$v" ]]; then echo "NETWORK_PROJECT_NUMBER=$v"; fi
            v=$(_tf model_endpoint_location); if [[ -n "$v" ]]; then echo "MODEL_ENDPOINT_LOCATION=$v"; fi
            v=$(_tf af3_endpoint_location);  if [[ -n "$v" ]]; then echo "AF3_ENDPOINT_LOCATION=$v"; fi
            v=$(_tf foldrun_viewer_url);     if [[ -n "$v" ]]; then echo "TF_VIEWER_URL=$v"; fi
            v=$(_tf agent_runtime_id);       if [[ -n "$v" ]]; then echo "AGENT_RUNTIME_ID=$v"; fi
        ) > "$_tf_env" 2>/dev/null || true
        while IFS='=' read -r key val; do
            [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && export "$key"="${!key:-$val}"
        done < "$_tf_env"
        rm -f "$_tf_env"
    fi

    # Apply naming-convention default for VPC network AFTER reading Terraform outputs
    # so Shared VPC network_id is never shadowed.
    export NETWORK_ID="${NETWORK_ID:-projects/${PROJECT_ID}/global/networks/foldrun-network}"
    export VPC_NETWORK="${NETWORK_ID}"

    if [[ -z "${NETWORK_PROJECT_NUMBER:-}" ]] && [[ -n "${NETWORK_PROJECT_ID:-}" ]]; then
        export NETWORK_PROJECT_NUMBER=$(gcloud projects describe "$NETWORK_PROJECT_ID" --format='value(projectNumber)' 2>/dev/null || true)
    fi

    if [[ "$(to_lower_ascii "${AF3_ENDPOINT_LOCATION:-}")" == "global" ]] || [[ -z "${AF3_ENDPOINT_LOCATION:-}" ]]; then
        export AF3_ENDPOINT_LOCATION="$REGION"
    fi

    export FOLDRUN_VIEWER_URL="${FOLDRUN_VIEWER_URL:-$TF_VIEWER_URL}"
    if [[ -z "${FOLDRUN_VIEWER_URL:-}" ]]; then
        export FOLDRUN_VIEWER_URL=$(gcloud run services describe foldrun-viewer --region="$REGION" --project="$PROJECT_ID" --format="value(status.url)" 2>/dev/null || true)
    fi
    if [[ -z "${AGENT_RUNTIME_ID:-}" ]]; then
        _tok=$(gcloud auth print-access-token 2>/dev/null || true)
        if [[ -n "$_tok" ]]; then
            export AGENT_RUNTIME_ID=$(curl -s -H "Authorization: Bearer $_tok" "https://${REGION}-aiplatform.googleapis.com/v1/projects/${PROJECT_ID}/locations/${REGION}/reasoningEngines" | python3 -c "import json,sys; d=json.load(sys.stdin); engines=[e['name'] for e in d.get('reasoningEngines',[]) if e.get('displayName')=='FoldRun_Agent']; print(engines[0] if engines else '')" 2>/dev/null || true)
        fi
    fi

    echo "Configuration:"
    echo "  GCS_BUCKET=$GCS_BUCKET"
    echo "  AR_REPO=$AR_REPO"
    echo "  DATABASES_BUCKET=$DATABASES_BUCKET"
    echo "  AGENT_SA_EMAIL=$AGENT_SA_EMAIL"
    echo "  BUILD_SA_EMAIL=$BUILD_SA_EMAIL"
    echo "  PIPELINES_SA_EMAIL=$PIPELINES_SA_EMAIL"
    echo "  BATCH_MSA_SA_EMAIL=$BATCH_MSA_SA_EMAIL"
    echo "  SUBNET_ID=$SUBNET_ID"
    echo "  NETWORK_ID=$NETWORK_ID"
    echo "  NETWORK_PROJECT_NUMBER=$NETWORK_PROJECT_NUMBER"
    echo "  HYPERDISK_ML_DISK_NAME=${HYPERDISK_ML_DISK_NAME:-<auto-discover active>}"
    echo "  HYPERDISK_ML_SIZE_GB=${HYPERDISK_ML_SIZE_GB:-2000}"
    echo "  HYPERDISK_ML_THROUGHPUT_MBPS=${HYPERDISK_ML_THROUGHPUT_MBPS:-1200}"
    echo "  ALLOW_DISKLESS_CORE_MODE=${ALLOW_DISKLESS_CORE_MODE:-false}"
    echo "  MODEL_ENDPOINT_LOCATION=$MODEL_ENDPOINT_LOCATION"
    echo "  AF3_ENDPOINT_LOCATION=$AF3_ENDPOINT_LOCATION"
    echo "  FOLDRUN_VIEWER_URL=$FOLDRUN_VIEWER_URL"
    echo "  AGENT_RUNTIME_ID=$AGENT_RUNTIME_ID"
    echo "  GEMINI_ENTERPRISE_APP_ID=$GEMINI_ENTERPRISE_APP_ID"
}

# ==============================================================================
# Step: infra
# ==============================================================================
if $run_infra; then
    echo "Step 1: Ensuring foundational APIs are enabled..."
    gcloud services enable cloudresourcemanager.googleapis.com \
        serviceusage.googleapis.com \
        storage.googleapis.com \
        --project=$PROJECT_ID

    TF_STATE_BUCKET="${PROJECT_ID}-tfstate-foldrun"
    echo "Step 2: Configuring Terraform Remote State in GCS: gs://${TF_STATE_BUCKET}"

    if ! gcloud storage buckets describe gs://${TF_STATE_BUCKET} --project=$PROJECT_ID >/dev/null 2>&1; then
        echo "   Creating dedicated state bucket..."
        gcloud storage buckets create gs://${TF_STATE_BUCKET} \
            --project=$PROJECT_ID \
            --location=$REGION \
            --uniform-bucket-level-access
        gcloud storage buckets update gs://${TF_STATE_BUCKET} --versioning
    else
        echo "   State bucket already exists."
    fi

    cat <<EOF > ${TERRAFORM_DIR}/backend.tf
terraform {
  backend "gcs" {
    bucket = "${TF_STATE_BUCKET}"
    prefix = "terraform/state/foldrun"
  }
}
EOF

    echo "Step 3: Provisioning Infrastructure with Terraform"
    cd "$TERRAFORM_DIR"
    export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token 2>/dev/null || true)
    terraform init -reconfigure
    echo "Running terraform apply..."
    TF_VARS=(
        -var="project_id=${PROJECT_ID}"
        -var="region=${REGION}"
        -var="zone=${ZONE}"
        -var="bucket_name=${BUCKET_NAME}"
        -var="iap_access_domain=${IAP_ACCESS_DOMAIN}"
        -var="enable_viewer_iap=${ENABLE_VIEWER_IAP}"
        -var="enable_af3=${ENABLE_AF3}"
        -var="af3_endpoint_location=${AF3_ENDPOINT_LOCATION}"
        -var="af3_use_dws=${AF3_USE_DWS}"
        -var="af3_reservation_affinity_type=${AF3_RESERVATION_AFFINITY_TYPE}"
        -var="af3_capacity_pool=${AF3_CAPACITY_POOL}"
    )
    [[ -n "${IAP_ACCESS_MEMBERS_JSON:-}" ]] && TF_VARS+=(-var="iap_access_members=${IAP_ACCESS_MEMBERS_JSON}")
    [[ -n "${NETWORK_NAME:-}" ]] && TF_VARS+=(-var="network_name=${NETWORK_NAME}")
    [[ -n "${SUBNET_NAME:-}" ]] && TF_VARS+=(-var="subnet_name=${SUBNET_NAME}")
    [[ -n "${NETWORK_PROJECT_ID:-}" ]] && TF_VARS+=(-var="network_project_id=${NETWORK_PROJECT_ID}")
    [[ -n "${NETWORK_PROJECT_NUMBER:-}" ]] && TF_VARS+=(-var="network_project_number=${NETWORK_PROJECT_NUMBER}")

    terraform apply -auto-approve -input=false "${TF_VARS[@]}"
    cd ..
fi

# ==============================================================================
# Step: build
# ==============================================================================
if $run_build; then
    extract_terraform_outputs

    if [[ "$BUILD_RUNNER" == "local" ]]; then
        echo "Step 4: Building and Deploying Applications (Local Runner via scripts/ci/)"
        echo "  Build Target: ${BUILD_TARGET}"
        echo "  Image Tag:    ${IMAGE_TAG} (Cache Tag: ${CACHE_TAG})"
        echo "  Skip Agent:   ${SKIP_AGENT}"
        echo "  Push/Deploy:  ${PUSH:-true}"
        (
            export PROJECT_ID REGION ZONE AR_REPO DATABASES_BUCKET
            export AGENT_SA_EMAIL PIPELINES_SA_EMAIL BATCH_MSA_SA_EMAIL
            export NETWORK_ID SUBNET_ID NETWORK_PROJECT_NUMBER
            export MODEL_ENDPOINT_LOCATION AF3_ENDPOINT_LOCATION FOLDRUN_VIEWER_URL
            export AGENT_RUNTIME_ID GEMINI_ENTERPRISE_APP_ID
            export BUCKET_NAME="${GCS_BUCKET}"
            export AF3_ENDPOINT="${AF3_ENDPOINT:-auto}"
            export AF3_MODEL_ID="${AF3_MODEL_ID:-auto}"
            export HYPERDISK_ML_DISK_NAME="${HYPERDISK_ML_DISK_NAME:-}"
            export HYPERDISK_ML_SIZE_GB="${HYPERDISK_ML_SIZE_GB:-}"
            export HYPERDISK_ML_THROUGHPUT_MBPS="${HYPERDISK_ML_THROUGHPUT_MBPS:-}"
            export ALLOW_DISKLESS_CORE_MODE="${ALLOW_DISKLESS_CORE_MODE:-}"
            export BUILD_TARGET SKIP_AGENT IMAGE_TAG CACHE_TAG AF2_VERSION OF3_VERSION
            export PUSH="${PUSH:-true}"
            if [[ -n "${REGISTRY:-}" ]]; then
                export REGISTRY
            fi

            for _img_target in viewer analysis launcher af2 of3 boltz2 esmfold2; do
                sh "${_SCRIPT_DIR}/scripts/ci/build-image.sh" "$_img_target"
            done

            if [[ "${PUSH}" == "true" ]]; then
                sh "${_SCRIPT_DIR}/scripts/ci/deploy-cloudrun.sh" viewer
                sh "${_SCRIPT_DIR}/scripts/ci/deploy-cloudrun.sh" analysis
                bash "${_SCRIPT_DIR}/scripts/ci/deploy-agent.sh"
                bash "${_SCRIPT_DIR}/scripts/ci/register-agent.sh"
            else
                echo "NOTE: Skipping Cloud Run, Agent Runtime, and registration steps (PUSH=false)."
            fi
        )
    else
        echo "Step 4: Building and Deploying Applications (Cloud Build)"
        echo "Substitutions:"
        echo "  _REGION=${REGION}"
        echo "  _ZONE=${ZONE}"
        echo "  _BUCKET_NAME=${GCS_BUCKET}"
        echo "  _AR_REPO=${AR_REPO}"
        echo "  _AGENT_SA_EMAIL=${AGENT_SA_EMAIL}"
        echo "  _PIPELINES_SA_EMAIL=${PIPELINES_SA_EMAIL}"
        echo "  _BATCH_MSA_SA_EMAIL=${BATCH_MSA_SA_EMAIL}"
        echo "  _DATABASES_BUCKET=${DATABASES_BUCKET}"
        echo "  _NETWORK_ID=${NETWORK_ID}"
        echo "  _HYPERDISK_ML_DISK_NAME=${HYPERDISK_ML_DISK_NAME:-}"
        echo "  _HYPERDISK_ML_SIZE_GB=${HYPERDISK_ML_SIZE_GB:-}"
        echo "  _HYPERDISK_ML_THROUGHPUT_MBPS=${HYPERDISK_ML_THROUGHPUT_MBPS:-}"
        echo "  _ALLOW_DISKLESS_CORE_MODE=${ALLOW_DISKLESS_CORE_MODE:-}"
        echo "  _BUILD_TARGET=${BUILD_TARGET}"
        echo "  _SKIP_AGENT=${SKIP_AGENT}"
        echo "  _IMAGE_TAG=${IMAGE_TAG}"
        echo "  _MODEL_ENDPOINT_LOCATION=${MODEL_ENDPOINT_LOCATION}"
        echo "  _AF3_ENDPOINT_LOCATION=${AF3_ENDPOINT_LOCATION}"
        echo "  _AGENT_RUNTIME_ID=${AGENT_RUNTIME_ID}"
        echo "  _GEMINI_ENTERPRISE_APP_ID=${GEMINI_ENTERPRISE_APP_ID}"
        echo "Cloud Build:"
        echo "  Region:      ${CLOUDBUILD_REGION}"
        echo "  Worker Pool: ${CLOUDBUILD_WORKER_POOL:-[Default Pool]}"

        BUILD_ARGS=(
            --config cloudbuild.yaml
            --project="$PROJECT_ID"
            --region="$CLOUDBUILD_REGION"
            --substitutions="^;^_REGION=${REGION};_ZONE=${ZONE};_BUCKET_NAME=${GCS_BUCKET};_AR_REPO=${AR_REPO};_AGENT_SA_EMAIL=${AGENT_SA_EMAIL};_PIPELINES_SA_EMAIL=${PIPELINES_SA_EMAIL};_BATCH_MSA_SA_EMAIL=${BATCH_MSA_SA_EMAIL};_DATABASES_BUCKET=${DATABASES_BUCKET};_NETWORK_ID=${NETWORK_ID};_SUBNET_ID=${SUBNET_ID:-};_NETWORK_PROJECT_NUMBER=${NETWORK_PROJECT_NUMBER};_AF2_VERSION=${AF2_VERSION};_OF3_VERSION=${OF3_VERSION};_BUILD_TARGET=${BUILD_TARGET};_SKIP_AGENT=${SKIP_AGENT};_IMAGE_TAG=${IMAGE_TAG};_MODEL_ENDPOINT_LOCATION=${MODEL_ENDPOINT_LOCATION};_AF3_ENDPOINT_LOCATION=${AF3_ENDPOINT_LOCATION};_FOLDRUN_VIEWER_URL=${FOLDRUN_VIEWER_URL};_AGENT_RUNTIME_ID=${AGENT_RUNTIME_ID};_GEMINI_ENTERPRISE_APP_ID=${GEMINI_ENTERPRISE_APP_ID};_AF3_ENDPOINT=${AF3_ENDPOINT:-auto};_AF3_MODEL_ID=${AF3_MODEL_ID:-auto};_HYPERDISK_ML_DISK_NAME=${HYPERDISK_ML_DISK_NAME:-};_HYPERDISK_ML_SIZE_GB=${HYPERDISK_ML_SIZE_GB:-};_HYPERDISK_ML_THROUGHPUT_MBPS=${HYPERDISK_ML_THROUGHPUT_MBPS:-};_ALLOW_DISKLESS_CORE_MODE=${ALLOW_DISKLESS_CORE_MODE:-}"
            --service-account="projects/${PROJECT_ID}/serviceAccounts/${BUILD_SA_EMAIL}"
        )

        if [[ -n "$CLOUDBUILD_WORKER_POOL" ]]; then
            if [[ -n "${CLOUDBUILD_MACHINE_TYPE:-}" || -n "${CLOUDBUILD_DISK_SIZE:-}" ]]; then
                echo "NOTE: CLOUDBUILD_MACHINE_TYPE and CLOUDBUILD_DISK_SIZE are omitted when using a"
                echo "      private worker pool; configure worker sizing (>=8 vCPUs, >=200 GB disk) on the pool."
            fi
            BUILD_ARGS+=(--worker-pool="$CLOUDBUILD_WORKER_POOL")
        else
            _cb_machine_type="${CLOUDBUILD_MACHINE_TYPE:-e2-highcpu-8}"
            _cb_disk_size="${CLOUDBUILD_DISK_SIZE:-200GB}"
            if _re_match_ascii "$_cb_disk_size" '^[0-9]+$'; then
                _cb_disk_size="${_cb_disk_size}GB"
            fi
            BUILD_ARGS+=(
                --machine-type="$_cb_machine_type"
                --disk-size="$_cb_disk_size"
            )
        fi

        gcloud builds submit . "${BUILD_ARGS[@]}"
    fi
fi

# Shared environment exports for Python CLI invocations in foldrun-agent/
export_foldrun_agent_env() {
    export GCP_PROJECT_ID="$PROJECT_ID"
    export GCP_REGION="$REGION"
    export GCP_ZONE="${ZONE:-${REGION}-a}"
    export VPC_NETWORK="${NETWORK_ID}"
    export NETWORK_PROJECT_NUMBER="${NETWORK_PROJECT_NUMBER:-}"
    export SUBNET_ID="${SUBNET_ID:-}"
    export GCS_BUCKET_NAME="${GCS_BUCKET:-${PROJECT_ID}-foldrun-data}"
    export GCS_DATABASES_BUCKET="${DATABASES_BUCKET:-${GCS_BUCKET_NAME}}"
    export HYPERDISK_ML_DISK_NAME="${HYPERDISK_ML_DISK_NAME:-}"
    export HYPERDISK_ML_SIZE_GB="${HYPERDISK_ML_SIZE_GB:-}"
    export HYPERDISK_ML_THROUGHPUT_MBPS="${HYPERDISK_ML_THROUGHPUT_MBPS:-}"
    export ALLOW_DISKLESS_CORE_MODE="${ALLOW_DISKLESS_CORE_MODE:-}"
}

# ==============================================================================
# Step: data
# ==============================================================================
if $run_data; then
    extract_terraform_outputs

    echo "Step 5: Database Setup (GCS + Zonal Hyperdisk ML)"
    cd foldrun-agent
    export_foldrun_agent_env
    export ALPHAFOLD_COMPONENTS_IMAGE=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/alphafold-components:latest
    export OPENFOLD3_COMPONENTS_IMAGE=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/openfold3-components:latest
    export BOLTZ2_COMPONENTS_IMAGE=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/boltz2-components:latest
    export ESMFOLD2_COMPONENTS_IMAGE=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/esmfold2-components:latest
    export DOWNLOAD_MODE

    SETUP_ARGS=()
    if [[ -n "$DB_NAME" ]]; then
        SETUP_ARGS+=(--db "$DB_NAME")
    fi
    if $FORCE_DATA; then
        SETUP_ARGS+=(--force)
    fi
    # When --steps hydrate is also requested (e.g., --steps data,hydrate or
    # --steps data,convert,hydrate), suppress automatic hydration in data so
    # Hyperdisk ML is hydrated exactly once at the end.
    if $run_hydrate; then
        SETUP_ARGS+=(--no-hydrate)
    fi

    # If GCS_SOURCE_BUCKET is already set (e.g., from env), use it directly.
    # If a specific --db target is given, skip the menu and download from internet.
    if [[ -n "${GCS_SOURCE_BUCKET:-}" ]]; then
        echo "Restoring databases from GCS: gs://${GCS_SOURCE_BUCKET}/"
        uv run python scripts/setup_data.py ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"} --source-bucket "$GCS_SOURCE_BUCKET"
    elif [[ -n "$DB_NAME" ]]; then
        echo "Downloading $DB_NAME from internet..."
        uv run python scripts/setup_data.py ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"}
    else
        echo ""
        echo "================================================================================"
        echo "  Database Setup — Genetic databases are required for structure prediction."
        echo "================================================================================"
        echo ""
        echo "  Databases are stored in GCS (gs://${GCS_DATABASES_BUCKET}/) and hydrated"
        echo "  onto a versioned Zonal Hyperdisk ML (READ_ONLY_MANY) volume in ${GCP_ZONE}."
        echo "  Choose how to populate them:"
        echo ""
        echo "  1) Download from internet"
        echo "     - Fetches from upstream sources (UniProt, EBI, RCSB, AWS S3)"
        echo "     - Stages on ephemeral Cloud Batch scratch straight to GCS (2-4 hours)"
        echo "     - Automatically hydrates Zonal Hyperdisk ML once downloads complete"
        echo "     - Use this for: first-time setup with no existing GCS copy"
        echo ""
        echo "  2) Restore from a GCS bucket"
        echo "     - Copies from an existing GCS bucket (~10-15 min, internal GCP network)"
        echo "     - Can be this project's bucket (rehydrate Hyperdisk ML directly)"
        echo "       or another project's bucket (shared setup from a colleague)"
        echo "     - Cross-project: the source bucket owner must grant your Compute SA"
        echo "       roles/storage.objectViewer on their bucket"
        echo "     - Automatically hydrates Zonal Hyperdisk ML in ${GCP_ZONE}"
        echo "     - Use this for: fast setup, disaster recovery, team onboarding"
        echo ""
        echo "  3) Skip — set up databases later"
        echo "     - Run 'scripts/setup_data.py' or './deploy-all.sh ... --steps hydrate' later,"
        echo "       or set ALLOW_DISKLESS_CORE_MODE=true for weights-only core mode."
        echo ""
        read -p "  Choose [1/2/3]: " db_choice

        case "$db_choice" in
            2)
                echo ""
                echo "  Enter the GCS bucket name containing the genetic databases."
                echo "  Examples:"
                echo "    - Same project (rehydrate):  ${GCS_DATABASES_BUCKET:-$GCS_BUCKET}"
                echo "    - Another project (shared):  colleague-project-foldrun-gdbs"
                echo ""
                read -p "  Bucket name: " source_bucket
                if [[ -z "$source_bucket" ]]; then
                    echo "ERROR: No bucket name provided. Skipping database setup."
                else
                    echo ""
                    echo "Restoring from gs://${source_bucket}/ -> GCS + Zonal Hyperdisk ML"
                    if [[ "$source_bucket" != "${GCS_DATABASES_BUCKET:-$GCS_BUCKET}" ]]; then
                        echo "Will sync to gs://${GCS_DATABASES_BUCKET:-$GCS_BUCKET}/ before hydrating"
                    fi
                    uv run python scripts/setup_data.py ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"} --source-bucket "$source_bucket"
                fi
                ;;
            3)
                echo ""
                echo "Skipping database setup. Run manually later:"
                echo "  cd foldrun-agent && uv run python scripts/setup_data.py --models af2,of3"
                echo "  # Or hydrate directly from existing GCS databases:"
                echo "  $0 $PROJECT_ID $REGION --steps hydrate"
                ;;
            *)
                echo ""
                echo "Downloading from internet..."
                uv run python scripts/setup_data.py ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"}
                ;;
        esac
    fi
    cd ..
fi

# ==============================================================================
# Step: convert (MMseqs2 GPU index conversion — optional)
# ==============================================================================
if $run_convert; then
    extract_terraform_outputs

    echo "Step 6: MMseqs2 GPU Index Conversion (optional)"
    echo "  Machine: c4-highmem-32-lssd (248 GB RAM, 32 vCPUs; fallback: c4d-highmem-32-lssd / c3d-highmem-30-lssd)"
    echo "  Storage: Bundled Titanium SSD / NVMe RAID-0 scratch -> gs://${DATABASES_BUCKET}/"
    echo "  Index:   --split 1 (single-pass)"
    cd foldrun-agent
    export_foldrun_agent_env
    export ALPHAFOLD_COMPONENTS_IMAGE=${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/alphafold-components:latest

    CONVERT_DBS_CSV="${DB_NAME:-uniref90,mgnify,small_bfd}"
    WAIT_FOR_CONVERT="false"
    if $run_hydrate; then
        WAIT_FOR_CONVERT="true"
    fi

    echo "  Databases: ${CONVERT_DBS_CSV}"
    CONVERT_DBS_CSV="$CONVERT_DBS_CSV" WAIT_FOR_CONVERT="$WAIT_FOR_CONVERT" uv run python -c '
import json
import os
import sys
from foldrun_app.core.config import CoreConfig
from foldrun_app.core.download import submit_mmseqs2_conversions, wait_for_batch_jobs

config = CoreConfig()
target_dbs = [d.strip() for d in os.environ["CONVERT_DBS_CSV"].split(",") if d.strip()]
result = submit_mmseqs2_conversions(
    project_id=config.project_id,
    region=config.region,
    zone=config.zone,
    vpc_network=config.vpc_network,
    gcs_bucket=config.databases_bucket_name,
    databases=target_dbs,
    subnet_name=config.subnet_id or None,
)
print(json.dumps(result, indent=2))
jobs = result.get("jobs", [])
errors = [j for j in jobs if j.get("status") == "error"]
if result.get("status") == "error" or errors:
    msg = result.get("message") or "; ".join(
        "{}: {}".format(j.get("database_name"), j.get("message")) for j in errors
    )
    print(f"ERROR: MMseqs2 conversion submission failed: {msg}", file=sys.stderr)
    sys.exit(1)
job_names = [
    j["job_name"] for j in jobs if j.get("status") == "submitted" and j.get("job_name")
]
if os.environ.get("WAIT_FOR_CONVERT") == "true" and job_names:
    print(
        f"Waiting for {len(job_names)} MMseqs2 conversion job(s) to finish "
        "before hydrating Zonal Hyperdisk ML..."
    )
    wait_for_batch_jobs(job_names, project_id=config.project_id)
'
    if ! $run_hydrate; then
        echo ""
        echo "NOTE: After MMseqs2 conversion jobs finish writing indexes to gs://${GCS_DATABASES_BUCKET}/,"
        echo "      hydrate a fresh Zonal Hyperdisk ML disk with:"
        echo "        $0 $PROJECT_ID $REGION --steps hydrate"
    fi
    cd ..
fi

# ==============================================================================
# Step: hydrate (Blue/Green Zonal Hyperdisk ML hydration from GCS)
# ==============================================================================
if $run_hydrate; then
    extract_terraform_outputs

    # When hydrate follows data or convert in the same invocation, always
    # hydrate from this project's DATABASES_BUCKET (which holds all downloaded
    # databases and newly built MMseqs2 indexes) rather than an inherited
    # cross-project GCS_SOURCE_BUCKET env var.
    if $run_data || $run_convert; then
        _hydrate_source_bucket="${DATABASES_BUCKET}"
    else
        _hydrate_source_bucket="${GCS_SOURCE_BUCKET:-${DATABASES_BUCKET}}"
    fi

    if [[ "$(to_lower_ascii "${HYPERDISK_ML_SIZE_GB:-}")" == "auto" ]]; then
        _hydrate_size_display="auto (GCS + 20% headroom)"
    else
        _hydrate_size_display="${HYPERDISK_ML_SIZE_GB:-2000} GiB"
    fi

    echo "Step 7: Hydrating Zonal Hyperdisk ML (READ_ONLY_MANY)"
    echo "  Zone:          ${ZONE:-${REGION}-a}"
    echo "  Source Bucket: gs://${_hydrate_source_bucket}/"
    echo "  Size:          ${_hydrate_size_display}"
    echo "  Throughput:    ${HYPERDISK_ML_THROUGHPUT_MBPS:-1200} MiB/s"
    cd foldrun-agent
    export_foldrun_agent_env

    HYDRATE_ARGS=(--hydrate --source-bucket "${_hydrate_source_bucket}")
    if [[ -n "${HYPERDISK_ML_SIZE_GB:-}" ]]; then
        HYDRATE_ARGS+=(--size-gb "$HYPERDISK_ML_SIZE_GB")
    fi
    if [[ -n "${HYPERDISK_ML_THROUGHPUT_MBPS:-}" ]]; then
        HYDRATE_ARGS+=(--throughput-mbps "$HYPERDISK_ML_THROUGHPUT_MBPS")
    fi

    uv run python scripts/setup_data.py "${HYDRATE_ARGS[@]}"
    cd ..
fi

echo ""
echo "================================================================================"
echo "Deployment Complete!"
echo "================================================================================"
