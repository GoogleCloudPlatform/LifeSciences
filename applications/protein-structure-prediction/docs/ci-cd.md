# CI/CD Portability Guide

All container build, Cloud Run update, Agent Runtime deployment, and Gemini Enterprise registration logic lives in small, runner-agnostic scripts under `scripts/ci/` instead of inline CI YAML. [`cloudbuild.yaml`](../cloudbuild.yaml) is a thin declarative wrapper around these scripts, so forks can adapt to **GitHub Actions**, **GitLab CI**, **Jenkins**, **Azure DevOps**, or **local Docker** with minimal changes.

## 1. Script Reference (`scripts/ci/`)

| Script | Shell | Purpose |
|---|---|---|
| [`versions.sh`](../scripts/ci/versions.sh) | POSIX `sh` | Single source of truth for pinned defaults (`AGENTS_CLI_VERSION`, `AF2_VERSION`, `OF3_VERSION`, `IMAGE_TAG`, `CACHE_TAG`). |
| [`common.sh`](../scripts/ci/common.sh) | POSIX `sh` | Shared helpers (`require_env`, `to_lower_ascii`, `target_selected`, `agent_selected`, `resolve_registry`). |
| [`build-image.sh`](../scripts/ci/build-image.sh) | POSIX `sh` | Build (and optionally push) one container image (`viewer`, `analysis`, `launcher`, `af2`, `of3`, `boltz2`, `esmfold2`) with BuildKit inline registry layer caching. |
| [`deploy-cloudrun.sh`](../scripts/ci/deploy-cloudrun.sh) | POSIX `sh` | Update Terraform-provisioned Cloud Run service (`viewer`) or job (`analysis`) without drifting memory, IAP, or VPC settings. |
| [`deploy-agent.sh`](../scripts/ci/deploy-agent.sh) | Portable `bash` | Write `deployment_metadata.json` and deploy `foldrun-agent` to Agent Runtime via `uvx google-agents-cli`. |
| [`register-agent.sh`](../scripts/ci/register-agent.sh) | Portable `bash` | Optionally publish the deployed Agent Runtime to Gemini Enterprise when `GEMINI_ENTERPRISE_APP_ID` is set. |

`build-image.sh` and `deploy-cloudrun.sh` avoid Bash-specific syntax so they run inside minimal container images such as Alpine `docker:29-cli`, `google-cloud-cli`, `ubuntu-latest`, and macOS `/bin/sh`.

## 2. Environment Variable Contract

| Variable | Required By | Default | Notes |
|---|---|---|---|
| `PROJECT_ID` | All scripts | — | Target GCP project ID. |
| `REGION` | All scripts (except `register-agent.sh`) | — | Deployment GCP region (e.g., `us-central1`). |
| `AR_REPO` | `build-image`, `deploy-cloudrun`, `deploy-agent` | `foldrun-repo` | Artifact Registry Docker repository name (ignored if `REGISTRY` is set). |
| `REGISTRY` | `build-image`, `deploy-cloudrun`, `deploy-agent` | `${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}` | Optional full registry prefix override for custom/mirrored registries (e.g., `ghcr.io/my-org/foldrun`). |
| `BUILD_TARGET` | All scripts | `all` | Comma-separated targets: `all`, `viewer`, `analysis`, `launcher`, `af2`, `of3`, `boltz2`, `esmfold2`, `agent`. |
| `SKIP_AGENT` | `deploy-agent`, `register-agent` | `false` | Set to `true` to skip agent deploy/registration even when building non-analysis targets. |
| `IMAGE_TAG` | `build-image`, `deploy-cloudrun`, `deploy-agent` | `latest` | Tag to build, push, and reference (e.g., git SHA). For non-`latest` tags, `deploy-agent.sh` only updates `*_COMPONENTS_IMAGE` for model targets in `BUILD_TARGET` so `--update-env-vars` preserves existing tags for unbuilt models (run an initial deploy with `BUILD_TARGET=all`, and continue passing a non-`latest` `IMAGE_TAG` on subsequent partial or `agent`-only redeploys so the default `latest` does not overwrite pinned tags). |
| `CACHE_TAG` | `build-image` | `latest` | Registry tag used for `docker pull` / `--cache-from` layer cache warm-up. Because `build-image.sh` only pushes `:${IMAGE_TAG}`, pipelines using immutable SHA tags should also retag/push `:latest` (or another rolling `CACHE_TAG`, e.g., on `main`) to avoid cold or stale-cache builds. |
| `PUSH` | `build-image` | `true` | Set to `false` to build locally without pushing (in `deploy-all.sh --runner local`, also skips deploy steps). |
| `AF2_VERSION` | `build-image` (`af2`) | `versions.sh` | AlphaFold 2 git commit SHA passed as `--build-arg`. |
| `OF3_VERSION` | `build-image` (`of3`) | `versions.sh` | OpenFold 3 base image `tag[@digest]` passed as `--build-arg`. |
| `AGENTS_CLI_VERSION` | `deploy-agent`, `register-agent` | `versions.sh` | Pinned `google-agents-cli` version executed via `uvx`. |
| `BUCKET_NAME` | `deploy-cloudrun`, `deploy-agent` | — | Pipeline data GCS bucket (`{project}-foldrun-data`). |
| `MODEL_ENDPOINT_LOCATION` | `deploy-cloudrun` (`analysis`), `deploy-agent` | `global` | Gemini endpoint location (`GOOGLE_CLOUD_LOCATION`). |
| `DATABASES_BUCKET` | `deploy-agent` | — | Canonical genomic databases & model weights GCS bucket (`{project}-foldrun-gdbs`). |
| `NETWORK_ID` | `deploy-agent` | — | **Required.** VPC network full resource path (emitted as `VPC_NETWORK=${NETWORK_ID}`; e.g., `projects/${PROJECT_ID}/global/networks/foldrun-network` or Shared VPC host network). |
| `SUBNET_ID`, `NETWORK_PROJECT_NUMBER` | `deploy-agent` | `""` | Optional custom VPC / Shared VPC subnet path and host project number from Terraform outputs. |
| `HYPERDISK_ML_DISK_NAME` | `deploy-agent` | `""` | Optional explicit Zonal Hyperdisk ML disk pin (RFC-1035 lowercase name; auto-discovers active `READ_ONLY_MANY` disk in `ZONE` when empty). |
| `HYPERDISK_ML_SIZE_GB` | `deploy-agent` | `""` (`2000` default at runtime) | Optional Hyperdisk ML capacity override (`auto` or positive integer GiB). |
| `HYPERDISK_ML_THROUGHPUT_MBPS` | `deploy-agent` | `""` (`1200` default at runtime) | Optional Hyperdisk ML provisioned throughput override (positive integer MiB/s). |
| `ALLOW_DISKLESS_CORE_MODE` | `deploy-agent` | `""` (`false` default at runtime) | Optional opt-in (`true`/`false`/`1`/`0`/`yes`/`no`) to allow predictions without an active Hyperdisk ML disk (`$0/mo` weights-only core mode). |
| `ZONE` | `deploy-agent` | `${REGION}-a` | Default compute zone (also where Zonal Hyperdisk ML volumes are discovered). |
| `AGENT_SA_EMAIL` | `deploy-agent` | — | Agent Runtime service account email. |
| `PIPELINES_SA_EMAIL` | `deploy-agent` | — | Vertex AI Pipelines service account email. |
| `BATCH_MSA_SA_EMAIL` | `deploy-agent` | `batch-msa-sa@${PROJECT_ID}.iam.gserviceaccount.com` | Dedicated least-privilege service account for Cloud Batch MSA worker VMs. |
| `AGENT_RUNTIME_ID` | `deploy-agent`, `register-agent` | `""` (required for `register-agent`) | Full Reasoning Engine resource name from Terraform output `agent_runtime_id`. |
| `FOLDRUN_VIEWER_URL` | `deploy-agent` | `""` | Viewer Cloud Run URL (or custom domain). |
| `AF3_ENDPOINT`, `AF3_MODEL_ID`, `AF3_ENDPOINT_LOCATION` | `deploy-agent` | `auto`, `auto`, `${REGION}` | AlphaFold 3 Dedicated Endpoint settings (`global` falls back to `REGION`). |
| `GEMINI_ENTERPRISE_APP_ID` | `register-agent` | `""` | Optional Gemini Enterprise app ID; step skips when empty. |

> **Boltz-2 versioning:** `src/boltz2-components/Dockerfile` installs all Python packages from `requirements.lock` with `--require-hashes` (there is no `BOLTZ_VERSION` build-arg). Update `requirements.in` / `requirements.lock` to change Boltz-2 versions.

## 3. Running with Cloud Build or Locally (`deploy-all.sh`)

```bash
cd applications/protein-structure-prediction

# Default: Cloud Build default pool (--region, --machine-type=e2-highcpu-8, --disk-size=200GB)
./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build

# Cloud Build private worker pool (omits --machine-type / --disk-size; derives --region)
./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build \
  --worker-pool=projects/POOL_PROJECT/locations/us-central1/workerPools/YOUR_POOL

# Local / single-job CI runner (executes scripts/ci/*.sh directly, no Cloud Build API)
./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --runner=local --image-tag="$(git rev-parse --short HEAD)"

# Local dry-build of a single image without pushing or deploying
PUSH=false ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --runner=local --build-target viewer
```

Standalone scripts `src/foldrun-viewer/deploy.sh` and `src/foldrun-analysis-job/deploy.sh` are thin wrappers that delegate to `deploy-all.sh` (`viewer` defaults to `SKIP_AGENT=true`), inheriting all flags and environment variables above.

## 4. Reference Patterns for Other CI/CD Systems

The snippets below are illustrative starting points for forks to adapt to their own organization's action pins, runner sizing, and authentication policies (authenticate to Google Cloud via Workload Identity Federation rather than exported service account keys).

### GitHub Actions (parallel matrix build + deploy)

```yaml
# Adapt action SHAs, runner size (recommend >=8 vCPUs, >=200 GB disk for full builds),
# and repository variables (GCP_PROJECT_ID, GCP_REGION, WIF_PROVIDER, WIF_SERVICE_ACCOUNT, ...).
jobs:
  build:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
    strategy:
      fail-fast: false
      matrix:
        target: [viewer, analysis, launcher, af2, of3, boltz2, esmfold2]
    defaults:
      run:
        working-directory: applications/protein-structure-prediction
    steps:
      - uses: actions/checkout@<pinned-sha>
      - uses: google-github-actions/auth@<pinned-sha>
        with:
          workload_identity_provider: ${{ vars.WIF_PROVIDER }}
          service_account: ${{ vars.WIF_SERVICE_ACCOUNT }}
      - uses: google-github-actions/setup-gcloud@<pinned-sha>
      - run: gcloud auth configure-docker "${{ vars.GCP_REGION }}-docker.pkg.dev" --quiet
      - env:
          PROJECT_ID: ${{ vars.GCP_PROJECT_ID }}
          REGION: ${{ vars.GCP_REGION }}
          BUILD_TARGET: ${{ inputs.build_target || 'all' }}
          IMAGE_TAG: ${{ github.sha }}
          # Note: build-image.sh only pushes :${IMAGE_TAG}; also retag/push :latest
          # (or a rolling CACHE_TAG) on main to keep --cache-from warm across runs.
        run: sh scripts/ci/build-image.sh "${{ matrix.target }}"

  deploy:
    needs: build
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
    defaults:
      run:
        working-directory: applications/protein-structure-prediction
    steps:
      - uses: actions/checkout@<pinned-sha>
      - uses: google-github-actions/auth@<pinned-sha>
        with:
          workload_identity_provider: ${{ vars.WIF_PROVIDER }}
          service_account: ${{ vars.WIF_SERVICE_ACCOUNT }}
      - uses: google-github-actions/setup-gcloud@<pinned-sha>
      - uses: astral-sh/setup-uv@<pinned-sha>
        with:
          python-version: "3.13"
      - env:
          PROJECT_ID: ${{ vars.GCP_PROJECT_ID }}
          REGION: ${{ vars.GCP_REGION }}
          BUCKET_NAME: ${{ vars.GCS_BUCKET }}
          DATABASES_BUCKET: ${{ vars.DATABASES_BUCKET }}
          NETWORK_ID: ${{ vars.NETWORK_ID }}
          SUBNET_ID: ${{ vars.SUBNET_ID }}
          AGENT_SA_EMAIL: ${{ vars.AGENT_SA_EMAIL }}
          PIPELINES_SA_EMAIL: ${{ vars.PIPELINES_SA_EMAIL }}
          BATCH_MSA_SA_EMAIL: ${{ vars.BATCH_MSA_SA_EMAIL }}
          AGENT_RUNTIME_ID: ${{ vars.AGENT_RUNTIME_ID }}
          FOLDRUN_VIEWER_URL: ${{ vars.FOLDRUN_VIEWER_URL }}
          BUILD_TARGET: ${{ inputs.build_target || 'all' }}
          SKIP_AGENT: ${{ inputs.skip_agent || 'false' }}
          IMAGE_TAG: ${{ github.sha }}
        run: |
          sh scripts/ci/deploy-cloudrun.sh viewer
          sh scripts/ci/deploy-cloudrun.sh analysis
          bash scripts/ci/deploy-agent.sh
          bash scripts/ci/register-agent.sh
```

### GitLab CI / Jenkins / Generic Runners

Run the same commands sequentially in one job via `./deploy-all.sh "$PROJECT_ID" "$REGION" --steps build --runner=local`, or split into parallel jobs calling:

```sh
cd applications/protein-structure-prediction
sh scripts/ci/build-image.sh <target>          # viewer | analysis | launcher | af2 | of3 | boltz2 | esmfold2
sh scripts/ci/deploy-cloudrun.sh viewer
sh scripts/ci/deploy-cloudrun.sh analysis
bash scripts/ci/deploy-agent.sh
bash scripts/ci/register-agent.sh
```

## 5. Adding a New Container Image / Model

1. Add a `case` entry in [`scripts/ci/build-image.sh`](../scripts/ci/build-image.sh) mapping the target name to its image name, `Dockerfile`, and build context.
2. Add the target token to `agent_selected()` in [`scripts/ci/common.sh`](../scripts/ci/common.sh) and its conditional `<MODEL>_COMPONENTS_IMAGE` entry in [`scripts/ci/deploy-agent.sh`](../scripts/ci/deploy-agent.sh) (if it should trigger agent redeployment).
3. Add a thin `build-push-<target>-components` step to [`cloudbuild.yaml`](../cloudbuild.yaml) (and include it in `deploy-agent-runtime`'s `waitFor`), and add the target token to both the `--build-target` allowlist and the `--runner local` loop in [`deploy-all.sh`](../deploy-all.sh).
4. Add unit test coverage in [`foldrun-agent/tests/unit/test_cloudbuild.py`](../foldrun-agent/tests/unit/test_cloudbuild.py).
