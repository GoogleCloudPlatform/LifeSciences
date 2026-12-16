# Protein Structure Prediction Agent Deployment Guide

This guide covers infrastructure requirements, step-by-step deployment, validation,
and production access for the Protein Structure Prediction Agent. For a quick-start overview, see [README.md](README.md).

## 1. Infrastructure Requirements and Security

### Prerequisites

**Tools (install on your workstation):**
- [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) with `beta` component
- [Terraform](https://developer.hashicorp.com/terraform/install) (>= 1.0)
- [uv](https://docs.astral.sh/uv/getting-started/installation/) (Python package manager)

**GCP Project:**
- A project with billing enabled
- The deploying user needs `roles/owner` on the project (or the equivalent
  granular roles listed in the README)

**GPU Quota (check before starting):**

| Model | Minimum GPU | Recommended | Notes |
|-------|-------------|-------------|-------|
| **AlphaFold 3** | 1x NVIDIA L4 (`--msa-free`) | **1x NVIDIA H100 80GB (`a3-highgpu-1g`)** | Auto-detects GCE reservations; auto-falls back across `H100_80GB -> A100_80GB -> A100 -> L4`; scales to zero (`$0.00/hr`) after 20m idle |
| **AlphaFold 2** | 1x NVIDIA L4 | 1x NVIDIA A100 40GB | A100_80GB for >1,500 residues |
| **OpenFold 3** | 1x NVIDIA A100 40GB | 1x NVIDIA A100 80GB | Minimum 40 GB VRAM |
| **Boltz-2** | 1x NVIDIA L4 (explicit `gpu_type="L4"`, ≤1,000 tokens) | 1x NVIDIA A100 40GB / 80GB | `auto` selects A100 40GB (≤2,000 tokens) or A100 80GB (>2,000 tokens) |
| **ESMFold 2 / Fast** | 1x NVIDIA L4 (≤1,000 residues) | 1x NVIDIA A100 40GB / 80GB | `esmfold2_fast` skips MSA completely; `esmfold2` reuses cross-model GCS MSAs |

Check your quota on the [GPU quota page](https://console.cloud.google.com/iam-admin/quotas?filter=gpu).
Request increases early — approvals can take hours.

**AlphaFold 3 Model Garden Access & Endpoint APIs:**
AlphaFold 3 on Gemini platform Model Garden is gated behind a project-level allowlist (`google/alphafold3`). Before deploying or running AlphaFold 3 endpoints in a new project:
1. **Enable Gemini platform & Endpoint APIs** (if visiting Model Garden in the Console prior to running `./deploy-all.sh`):
   ```bash
   gcloud services enable aiplatform.googleapis.com compute.googleapis.com --project=YOUR_PROJECT_ID
   ```
   *(If opening **Gemini platform > Model Garden** or **Endpoints** in the Cloud Console on a fresh project, click **Enable Recommended APIs** when prompted.)*
2. **Submit the AlphaFold 3 Access Request:**
   - Navigate to the [AlphaFold 3 Model Garden Request Page](https://console.cloud.google.com/agent-platform/publishers/google/model-garden/alphafold3-request) for your project:
     `https://console.cloud.google.com/agent-platform/publishers/google/model-garden/alphafold3-request?project=YOUR_PROJECT_ID`
   - Complete the [AlphaFold 3 Access Request Form](https://docs.google.com/forms/d/e/1FAIpQLSe31oNAW1HgEptWxwFhu7oOw9WvC32688stgHqsqYxkxeX8nw/viewform) with your **GCP Project ID** and **Project Number** (`gcloud projects describe YOUR_PROJECT_ID --format='value(projectNumber)'`).
   - For commercial use, coordinate with your Google Cloud account team to obtain a commercial subscription and allowlist your project.
3. **Request Custom Model Serving H100 80GB Quota (Required for Dedicated Endpoint):**
   - In [IAM & Admin → Quotas](https://console.cloud.google.com/iam-admin/quotas), filter by `aiplatform.googleapis.com` and `H100` in your target region (`us-central1` or `us-west1`) and request **1–2 GPUs** for:
     - **`Custom model serving preemptible Nvidia H100 80GB GPUs per region`** (`aiplatform.googleapis.com/custom_model_serving_preemptible_nvidia_h100_80gb_gpus`) — **required for DWS FlexStart / Spot** (preferred for `a3-highgpu-1g` sub-shapes; defaults to `0` on new projects).
     - **`Custom model serving Nvidia H100 80GB GPUs per region`** (`aiplatform.googleapis.com/custom_model_serving_nvidia_h100_80gb_gpus`) — used for standard `ANY_RESERVATION` fallback.
4. **Provisioning the AlphaFold 3 Model Garden Endpoint (Terraform):**
   - **During full/infra deployment** (`--enable-af3` or `ENABLE_AF3=true`, which sets `-var="enable_af3=true"` in Terraform):
     ```bash
     ./deploy-all.sh YOUR_PROJECT_ID us-central1 --enable-af3
     ```
   - See also the official [AlphaFold 3 on Gemini platform Model Garden Deployment Guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/open-models/alphafold-3#deploy-alphafold-3). The endpoint is managed by Terraform; if it is ever removed, re-run the infra step to redeploy it.


### Service Accounts and IAM

Terraform creates seven dedicated service accounts with least-privilege roles.
You do **not** need to configure these manually — `deploy-all.sh` handles everything.

| Service Account | ID | Purpose | Key Roles |
|---|---|---|---|
| **Agent SA** | `foldrun-agent-sa` | Agent Runtime identity, active Hyperdisk ML discovery & GCE `InstanceTemplate` creation | `aiplatform.user`, `aiplatform.sessionUser`, `batch.jobsEditor`, `compute.instanceAdmin.v1`, `compute.viewer`, `run.developer`, `storage.bucketViewer`, `iam.serviceAccountUser` on `pipelines-sa`, `batch-compute-sa`, `batch-msa-sa` |
| **Pipelines SA** | `pipelines-sa` | Gemini Platform Pipelines (KFP v2) & Cloud Batch MSA launcher | `aiplatform.user`, `batch.jobsEditor`, `compute.viewer` (read-only), `logging.viewer`, `artifactregistry.reader`, `storage.objectUser` (data bucket), `storage.objectViewer` (databases bucket), `iam.serviceAccountUser` on `batch-msa-sa`, `run.jobsExecutorWithOverrides` (analysis job) |
| **Batch MSA SA** | `batch-msa-sa` | Cloud Batch MSA & AF2 data-pipeline worker VMs | `batch.agentReporter`, `logging.logWriter`, `artifactregistry.reader` (`foldrun-repo`), `storage.objectViewer` (data bucket), `storage.objectUser` (`batch_msa_jobs/` only), `storage.objectCreator` (`caches/shared_msas_cache/` and `caches/of3_msas_cache/` write-once only; **zero** access to `pipeline_runs/` writes, `caches/af2_features_cache/` writes, or databases bucket) |
| **Batch Compute SA** | `batch-compute-sa` | Cloud Batch database download, MMseqs2 convert & Hyperdisk ML hydration VMs | `batch.agentReporter`, `logging.logWriter`, `storage.bucketViewer`, `storage.objectUser` (databases bucket only; **zero** access to data bucket) |
| **Build SA** | `foldrun-build-sa` | Cloud Build CI/CD | `aiplatform.user`, `artifactregistry.writer`, `run.developer`, `compute.viewer` |
| **Viewer SA** | `foldrun-viewer-sa` | Cloud Run viewer service | `storage.objectViewer` (bucket-scoped) |
| **Analysis SA** | `foldrun-analysis-sa` | Cloud Run analysis jobs | `aiplatform.user`, `storage.objectAdmin` (bucket-scoped) |

> [!NOTE]
> **Least-Privilege Template & Worker Isolation:** `foldrun-agent-sa` creates or reuses the Shielded VM `InstanceTemplate` at pipeline submission time and passes its URL (`BATCH_INSTANCE_TEMPLATE_URL`) to the KFP launcher pod. Consequently, `pipelines-sa` needs **zero Compute Engine write permissions** — only `roles/batch.jobsEditor`, read-only `roles/compute.viewer`, and `roles/iam.serviceAccountUser` on the dedicated `batch-msa-sa` (which has zero access to `{project}-foldrun-gdbs` and prefix-conditioned writes strictly to `batch_msa_jobs/` and text MSA caches under `caches/shared_msas_cache/` and `caches/of3_msas_cache/`).

Additionally, Terraform grants:
- **Agent Platform Custom Code SA** (`gcp-sa-aiplatform-cc`): `artifactregistry.reader` on the container repo, plus `storage.objectAdmin` and `storage.legacyBucketWriter` on `{project}-foldrun-data` (so Dedicated Endpoints such as AlphaFold 3 can write multi-sample prediction outputs directly to `output_dir`)
- **IAP Service Agent**: `run.invoker` on the viewer service

### Organization Policies

- **External IP access (`constraints/compute.vmExternalIpAccess`)**: The architecture uses **Cloud NAT** for outbound internet
  access from private VMs. No external IPs are assigned to Batch or Pipeline VMs.
- **Trusted Image Projects (`constraints/compute.trustedImageProjects`)**: Both Cloud Batch container MSA VMs and database download/hydration VMs default to standard **`projects/debian-cloud/global/images/family/debian-12`**, which is compliant out of the box with typical enterprise `constraints/compute.trustedImageProjects` policies (**zero exception needed for `projects/batch-custom-image`**; Cloud Batch automatically installs `docker-ce` and `docker-credential-gcr` on boot in ~30s). Organizations that explicitly allow `projects/batch-custom-image` (or maintain a custom pre-baked image) can optionally set `BATCH_CONTAINER_IMAGE=projects/batch-custom-image/global/images/family/batch-debian-12-official` (or their custom image URI) to skip the ~30s bootstrap.
- **Shielded VM & GPU Secure Boot (`constraints/compute.requireShieldedVm`)**: All CPU Cloud Batch `InstanceTemplate`s enable full Shielded VM protections (`enable_vtpm=True`, `enable_integrity_monitoring=True`, `enable_secure_boot=True`). For optional **AlphaFold 2 `mmseqs2` GPU MSA** (`g2-standard-12` + NVIDIA L4 with `install_gpu_drivers=True`), the pipeline sets **`enable_secure_boot=False`** (while keeping vTPM and Integrity Monitoring enabled) because Debian's automated NVIDIA driver installation loads unsigned kernel modules that UEFI Secure Boot rejects (`Key was rejected by service`).
- **IAM domain restriction (`constraints/iam.allowedPolicyMemberDomains`)**: If your org enforces this policy,
  ensure your corporate domain is allowed — needed for IAP-secured viewer access.
- **Zero VPC Peering / Zero PSA (`constraints/compute.restrictVpcPeering`)**: All four KFP v2 inference pipelines (AF2, OF3, Boltz-2, ESMFold 2) and Terraform infrastructure are **100% peering-free** (**Zero Filestore** and **Zero Private Services Access**). Neither standalone nor Shared VPC deployments require any reserved peering CIDR block (`0` peered IPs required).

### Network Architecture

```
┌────────────────────────────────────────────────────────────────────────────┐
│  Air-Gapped KFP v2 Control Plane (Zero VPC Peering / Zero PSA)             │
│  ┌──────────────────────────┐    ┌──────────────────────────────────────┐  │
│  │ KFP Batch MSA Launcher   │    │ Gemini Platform GPU Predict          │  │
│  │ (batch-launcher)         │    │ (GCS-backed, DWS FLEX_START)         │  │
│  └────────────┬─────────────┘    └──────────────────┬───────────────────┘  │
└───────────────┼─────────────────────────────────────┼──────────────────────┘
                │ Batch API (create/poll/cancel)      │ GCS parallel transfer
                ▼                                     ▼
┌───────────────────────────────────────────┐  ┌─────────────────────────────┐
│  Customer VPC / Shared VPC Subnet         │  │ Cloud Storage (GCS)         │
│  (Private-Only via Cloud NAT, Zero PSA)   │  │ • {project}-foldrun-data    │
│  ┌─────────────────────────────────────┐  │  │   (outputs, GCS MSA/feature │
│  │ Cloud Batch MSA VM (Shielded VM)    │  │  │    caches, templates.tar)   │
│  │ • CPU: n4-standard-8 Gen 3/4 ladder │  │  │ • {project}-foldrun-gdbs    │
│  │ • AF2 mmseqs2: g2-standard-12 + L4  │  │  │   (canonical DBs, weights,  │
│  │ • Hyperdisk ML (:ro in Runnable[1]) │  │  │    mols.tar, hydrate src)   │
│  └──────────────────┬──────────────────┘  │  └─────────────────────────────┘
│                     │ ro,noload, ra=4096  │
│  ┌──────────────────▼──────────────────┐  │
│  │ Zonal Hyperdisk ML (READ_ONLY_MANY) │  │
│  │ psp-ref-db-<ts> in GCP_ZONE         │  │
│  │ 2,000 GiB / 1,200 MiB/s (~$304/mo)  │  │
│  └─────────────────────────────────────┘  │
└───────────────────────────────────────────┘
```

For the complete architecture rationale, empirical benchmarks, GCS cache schema, and blue/green Hyperdisk ML design, see [`docs/cloud-batch-execution-design.md`](docs/cloud-batch-execution-design.md).

### Zero-PSA Execution & Phase 1 → Phase 2 Upgrade Runbook

- **Phase 2 Architecture (Zonal Hyperdisk ML, Zero Filestore / Zero PSA):** All four KFP v2 pipelines execute CPU/GPU MSA via Cloud Batch inside the customer VPC subnet attaching a versioned Zonal Hyperdisk ML (`READ_ONLY_MANY`) disk hydrated from `gs://{project}-foldrun-gdbs/` (`ro,noload,nosuid,nodev,noexec`, `read_ahead_kb=4096`), store cross-model caches in GCS, and stage GPU Predict weights, MSAs, and matched templates directly from GCS. The dedicated air-gapped `batch-launcher` image runs KFP control-plane steps with `install_kfp_package=False` and two-layer cancellation safety while preserving KFP `enable_caching=True`.
- **Upgrading an existing Phase 1 deployment (strict order — do NOT run `--steps infra` first):**
  1. **Hydrate a Zonal Hyperdisk ML disk from your existing `{project}-foldrun-gdbs` bucket (~5–15 min):**
     ```bash
     ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps hydrate
     ```
  2. **Rebuild `batch-launcher` and deploy the updated Agent Runtime (zero ML worker container rebuilds needed):**
     ```bash
     ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --build-target launcher
     ```
  3. **One-time Agent Runtime legacy env-var scrub:** Because `google-agents-cli` merges `--update-env-vars` without removing previously persisted Phase 1 keys, scrub deprecated Phase 1 Filestore/NFS/storage-backend keys once via REST `PATCH` on `spec.deployment_spec.env` right after deploying Phase 2 (so the old Phase 1 container is not restarted without its legacy vars):
     ```bash
     REGION="us-central1"
     AGENT_RUNTIME_ID="projects/YOUR_PROJECT_NUMBER/locations/${REGION}/reasoningEngines/YOUR_ENGINE_ID"
     TOKEN="$(gcloud auth print-access-token)"
     ENDPOINT="https://${REGION}-aiplatform.googleapis.com/v1beta1/${AGENT_RUNTIME_ID}"

     curl -sf -H "Authorization: Bearer ${TOKEN}" "${ENDPOINT}" | python3 -c '
     import json, sys
     engine = json.load(sys.stdin)
     env_list = engine.get("spec", {}).get("deploymentSpec", {}).get("env", [])
     legacy_prefixes = ("FILESTORE", "NFS")
     legacy_exact = {"STORAGE" + "_BACKEND", "NETWORK"}
     kept = [
         e for e in env_list
         if not any(e.get("name", "").startswith(p + "_") for p in legacy_prefixes)
         and e.get("name") not in legacy_exact
     ]
     print(json.dumps({"spec": {"deploymentSpec": {"env": kept}}}))
     ' > /tmp/scrub_env_payload.json

     curl -sf -X PATCH \
       -H "Authorization: Bearer ${TOKEN}" \
       -H "Content-Type: application/json" \
       -d @/tmp/scrub_env_payload.json \
       "${ENDPOINT}?updateMask=spec.deployment_spec.env"
     rm -f /tmp/scrub_env_payload.json
     ```
  4. **Verify live Hyperdisk ML predictions and `./check-status.sh YOUR_PROJECT_ID us-central1`.**
  5. **Tear down legacy Filestore and PSA peering via Terraform (only after Step 4 succeeds):**
     ```bash
     ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps infra
     ```
     *(GCP Service Networking PSA cooldown note: if Terraform deletes the legacy Filestore instance and immediately fails deleting the Service Networking peering connection with `400 FailedPrecondition: Producer services are still using this connection`, wait 60–120 seconds for Filestore to release its tenant peering and re-run `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps infra`. Your active Zonal Hyperdisk ML disk is managed outside Terraform and remains untouched.)*
- **Custom MSAs & Templates:** All custom pre-computed MSA and template alignment paths supplied in query JSON/YAML must be authorized `gs://` URIs residing in `{project}-foldrun-data` (or `"empty"` for Boltz-2 / ESMFold 2).
- **Rolling Back a Deployment:** Pin `--image-tag` to a prior container image release tag (or revert the Git revision) and re-run `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --image-tag <prior-tag>`. To keep the prior Hyperdisk ML volume for rollback during database updates, run `uv run python scripts/setup_data.py --hydrate --keep-old-disks` and pin `HYPERDISK_ML_DISK_NAME=<prior-disk>`.

## 2. Deployment Steps

All deployment is driven by a single script. No `.env` file is needed — all
configuration is derived from Terraform outputs and passed via CLI arguments.

### Step A: Authenticate and Set Project

```bash
gcloud auth login
gcloud auth application-default login
gcloud config set project YOUR_PROJECT_ID
```

If you need to **create a new GCP project**:
```bash
gcloud projects create YOUR_PROJECT_ID --organization=YOUR_ORG_ID
BILLING=$(gcloud billing projects describe EXISTING_PROJECT --format='value(billingAccountName)')
gcloud billing projects link YOUR_PROJECT_ID --billing-account="${BILLING#billingAccounts/}"
```

### Step B: Full Deployment (recommended)

```bash
cd applications/protein-structure-prediction
./deploy-all.sh YOUR_PROJECT_ID
# Or include AlphaFold 3 Model Garden Dedicated Endpoint provisioning in Terraform:
./deploy-all.sh YOUR_PROJECT_ID us-central1 --enable-af3
```

This runs three stages sequentially:

| Stage | What it does | Time |
|-------|-------------|------|
| **infra** | Enables the required GCP APIs, creates Terraform state bucket, provisions Zero-PSA VPC, Cloud NAT, GCS buckets, Artifact Registry, service accounts, Cloud Run services, and (when `--enable-af3` is set) deploys the AlphaFold 3 Model Garden Dedicated Endpoint with 3,600s timeout | ~5 min |
| **build** | Cloud Build: builds container images (`batch-launcher`, AF2/OF3/Boltz-2/ESMFold 2 components, viewer, analysis jobs), deploys to Cloud Run, deploys agent to Agent Runtime | ~15 min |
| **data** | Interactive prompt for GCS database download/restore + automatic Zonal Hyperdisk ML (`READ_ONLY_MANY`) hydration | 10 min – 4 hrs |
| **hydrate** | Standalone blue/green hydration of a versioned Zonal Hyperdisk ML (`READ_ONLY_MANY`) disk from `gs://{project}-foldrun-gdbs/` (also runs automatically at the end of `data`) | ~5–15 min |

### Step C: Database Setup & Zonal Hyperdisk ML Hydration

The deploy script presents three options for populating the canonical GCS database
bucket (`gs://{project}-foldrun-gdbs/`) and hydrating a Zonal Hyperdisk ML (`READ_ONLY_MANY`) disk:

| Option | Time | When to use |
|--------|------|-------------|
| **1. Download from internet** | 2–4 hours | First-time setup with no existing GCS copy (stages on ephemeral Cloud Batch scratch straight to GCS, then auto-hydrates Hyperdisk ML) |
| **2. Restore from GCS bucket** | ~10–15 min | Colleague shared their bucket, or rehydrating Hyperdisk ML from this project's bucket |
| **3. Skip** | 0 min | Deploy the agent now; run `--steps hydrate` later or opt into `ALLOW_DISKLESS_CORE_MODE=true` for `$0/mo` weights-only core mode |

**Fast setup from a shared bucket** (skip the interactive prompt):
```bash
GCS_SOURCE_BUCKET=source-project-foldrun-gdbs ./deploy-all.sh YOUR_PROJECT_ID
```

`--steps data` runs parallel Cloud Batch downloads to `gs://{project}-foldrun-gdbs/`,
waits for completion, and automatically hydrates and promotes a versioned Zonal Hyperdisk ML
disk (`psp-ref-db-<YYYYMMDD-HHMMSS>`) whenever any MSA/template reference database was requested
(weight-only runs like `DOWNLOAD_MODE=core` or `--db boltz2_cache` skip hydration cleanly).

### Running Individual Steps

```bash
./deploy-all.sh YOUR_PROJECT_ID --steps infra                   # Only Terraform (Zero Filestore / Zero PSA)
./deploy-all.sh YOUR_PROJECT_ID --steps build                   # Only Cloud Build
./deploy-all.sh YOUR_PROJECT_ID --steps data                    # Download to GCS + auto-hydrate Hyperdisk ML
./deploy-all.sh YOUR_PROJECT_ID --steps hydrate                 # Hydrate Zonal Hyperdisk ML from existing GCS (~5-15 min)
./deploy-all.sh YOUR_PROJECT_ID --steps data --db uniref90      # Single database + full Hyperdisk ML refresh
./deploy-all.sh YOUR_PROJECT_ID --steps data --force            # Re-download existing + rehydrate
./deploy-all.sh YOUR_PROJECT_ID --steps convert,hydrate         # Build MMseqs2 indexes in GCS, wait, then hydrate
HYPERDISK_ML_SIZE_GB=auto ./deploy-all.sh YOUR_PROJECT_ID --steps hydrate  # Auto-size disk (+20% headroom)
DOWNLOAD_MODE=core ./deploy-all.sh YOUR_PROJECT_ID              # Core weights/CCD only (combine with ALLOW_DISKLESS_CORE_MODE=true)
DOWNLOAD_MODE=full ./deploy-all.sh YOUR_PROJECT_ID              # Full BFD (~272GB compressed / ~1.8TB uncompressed)
```

### Private Worker Pools (Cloud Build)

If your organization requires builds to run in an existing Cloud Build private worker pool (same project or cross-project), pass `--worker-pool` or set `CLOUDBUILD_WORKER_POOL`:

```bash
# Full resource path (supports cross-project and cross-region pools)
./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build \
  --worker-pool projects/POOL_PROJECT_ID/locations/POOL_REGION/workerPools/YOUR_POOL_ID

# Short pool ID (same project and deployment region, or CLOUDBUILD_REGION)
./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --worker-pool YOUR_POOL_ID
```

- **Automatic region matching:** When a full pool resource path is provided, `deploy-all.sh` automatically passes `--region=POOL_REGION` to `gcloud builds submit` (failing fast if `CLOUDBUILD_REGION` is set to a different region or `global`). On the default pool, `--region` defaults to the deployment `REGION` (override with `CLOUDBUILD_REGION`).
- **Worker sizing:** `cloudbuild.yaml` omits `options.machineType` and `options.diskSizeGb` so builds run on private pools without editing YAML. On the default pool, `deploy-all.sh` passes `--machine-type=e2-highcpu-8` (`CLOUDBUILD_MACHINE_TYPE`) and `--disk-size=200GB` (`CLOUDBUILD_DISK_SIZE`). When invoking `gcloud builds submit --config cloudbuild.yaml` directly on the default pool, include those flags manually. For private pools, configure at least **8 vCPUs** and **200 GB disk** on the pool's `workerConfig`.
- **Caller IAM:** The user or automation identity submitting the build needs `roles/cloudbuild.workerPoolUser` (`cloudbuild.workerpools.use`) on the worker pool's hosting project. `roles/cloudbuild.builds.editor` does not include this permission.
- **Standalone scripts:** `src/foldrun-viewer/deploy.sh` and `src/foldrun-analysis-job/deploy.sh` are thin wrappers around `deploy-all.sh` (`viewer` defaults to `SKIP_AGENT=true`) and inherit all flags and environment variables (`--worker-pool`, `CLOUDBUILD_WORKER_POOL`, `CLOUDBUILD_REGION`, `CLOUDBUILD_MACHINE_TYPE`, `BUILD_SA_EMAIL`, `--runner=local`, `--image-tag`).
- **Adapting to other CI/CD tools:** See [docs/ci-cd.md](docs/ci-cd.md) to run the shared `scripts/ci/*.sh` scripts directly from GitHub Actions, GitLab CI, Jenkins, or via `./deploy-all.sh --steps build --runner=local`.
- **Network egress & source staging:** Private pool workers must be able to reach container registries and Python package indexes (via public egress, Cloud NAT, or private mirrors). If your organization enforces `constraints/gcp.resourceLocations`, note that `gcloud builds submit` still uses `gs://<project>_cloudbuild/source` (US multi-region) by default unless `--default-buckets-behavior=regional-user-owned-bucket` or `--gcs-source-staging-dir` is supplied via a direct `gcloud builds submit` invocation (`deploy-all.sh` and the standalone `deploy.sh` wrappers do not forward those flags).

### Cross-Project Database Sharing

To restore databases from an existing deployment project:

**1. Provision your infrastructure first** (creates the batch-compute-sa):
```bash
./deploy-all.sh YOUR_PROJECT_ID --steps infra
```

**2. The source project owner grants read access:**
```bash
gcloud storage buckets add-iam-policy-binding gs://SOURCE_PROJECT-foldrun-gdbs \
  --member="serviceAccount:batch-compute-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/storage.objectViewer"
```

**3. Deploy with the source bucket:**
```bash
GCS_SOURCE_BUCKET=SOURCE_PROJECT-foldrun-gdbs ./deploy-all.sh YOUR_PROJECT_ID
```

## 3. What Gets Created

| Resource | Name | Purpose |
|----------|------|---------|
| VPC + Subnet + Cloud NAT | `foldrun-network` | Private network with outbound internet (**Zero PSA peering**) |
| Zonal Hyperdisk ML *(outside Terraform)* | `psp-ref-db-<YYYYMMDD-HHMMSS>` | Versioned `READ_ONLY_MANY` reference database volume in `GCP_ZONE` (default `2,000 GiB`, `1,200 MiB/s`, `~$304/mo`), managed by `--steps hydrate` |
| GCS Bucket | `{project}-foldrun-data` | Pipeline outputs, AF3 results, cross-model GCS MSA/feature caches, analysis bundles |
| GCS Bucket | `{project}-foldrun-gdbs` | Canonical genetic databases, model weights, Boltz-2 `mols.tar`, AF3 630 GB MSA bundle, Hyperdisk ML hydration source |
| Artifact Registry | `foldrun-repo` | Container images (`batch-launcher`, model components, viewer, analysis) |
| Vertex AI Endpoint | `alphafold3-endpoint` | Managed AlphaFold 3 endpoint (`a3-highgpu-1g` H100 80GB, scales to `$0.00/hr` when idle) |
| Cloud Run Service | `foldrun-viewer` | 3D structure viewer (IAP-secured, AF2 + AF3 + OF3 + Boltz-2 + ESMFold 2) |
| Cloud Run Job | `foldrun-analysis-job` | Parallel prediction analysis (AF2 + OF3 + Boltz-2 + ESMFold 2) |
| Agent Runtime | `Protein Structure Prediction Agent` | Deployed Gemini agent (`displayName` `FoldRun_Agent`) |

> [!IMPORTANT]
> **AlphaFold 3 Model Registry Image URI (`serving_container_image_uri`):**
> Vertex AI `DeployModel`'s server-side allowlist for the restricted AlphaFold 3 serving container checks exact string equality against the **tagless** URI `us-docker.pkg.dev/vertex-ai-restricted/alphafold3/alphafold3-inference`. When registering an AlphaFold 3 model in Vertex AI Model Registry, do **not** append `:latest` to `serving_container_image_uri` (otherwise `DeployModel` rejects it with `400 Model doesn't have an image uri that's allowed for creating a new endpoint.`). Auto-discovery automatically prefers models registered with the tagless URI.

## 4. Testing and Validation

### Health Check

```bash
./check-status.sh YOUR_PROJECT_ID
```

Expected output:
```
✅ [Terraform] Infrastructure is initialized
✅ [Storage] Bucket YOUR_PROJECT_ID-foldrun-data created
✅ [Cloud Run] foldrun-viewer service is deployed and active
✅ [Cloud Run] foldrun-analysis-job is deployed
✅ [Agent Platform] Protein Structure Prediction Agent Runtime is deployed
✅ [Data] Databases present (14 folders)
✅ [Hyperdisk ML] Active READ_ONLY_MANY disk 'psp-ref-db-YYYYMMDD-HHMMSS' in us-central1-a (2000 GiB, 1200 MiB/s, status=READY)
```

### Unit and Integration Tests

```bash
cd foldrun-agent
uv sync --dev

# Unit tests (no GCP credentials needed)
uv run pytest tests/unit/ -v

# Integration tests (requires gcloud auth application-default login)
uv run pytest tests/integration/ -v -m integration
```

### End-to-End Smoke Test

Run the agent locally against your deployed infrastructure:

```bash
cd foldrun-agent
uv run python -m foldrun_app.cli --query "Predict the structure of ubiquitin"
```

Or use the Agent Runtime playground (see Production Access below).

### Monitor Database Downloads

```bash
# List all Batch jobs
gcloud batch jobs list --project=YOUR_PROJECT_ID --location=YOUR_REGION

# Or use the Cloud Console
# https://console.cloud.google.com/batch/jobs?project=YOUR_PROJECT_ID
```

## 5. Production Access

### Agent Runtime Playground

The agent is accessible via the Agent Platform Console:

1. Navigate to **Agent Platform > Agents > Deployments**
2. Select **FoldRun_Agent**
3. Use the **Playground** tab

The Agent Runtime ID is printed at the end of deployment and saved in
`foldrun-agent/deployment_metadata.json`.

**Example prompts:**
- "Predict the structure of ubiquitin with AlphaFold 3" (AF3 monomer, 4-stage KFP + H100 endpoint)
- "Fold this kinase domain with ATP and Mg2+ using AlphaFold 3" (AF3 protein + CCD ligand + metal ion)
- "Fold this protein with ATP: MQIFVKTLTGKTITL..." (OF3, protein + ligand)
- "What's the structure of P69905?" (checks AlphaFold DB first)

### Structure Viewer

Results are viewed through the IAP-secured Cloud Run viewer:

```bash
# Get the viewer URL
gcloud run services describe foldrun-viewer \
  --region=YOUR_REGION \
  --format='value(status.url)' \
  --project=YOUR_PROJECT_ID
```

Access requires authentication through your organization's IAP configuration.
The `iap_access_domain` Terraform variable controls which domain's users can
access the viewer.

> [!TIP]
> **Disabling IAP (e.g., for Custom Load Balancers):**
> If you plan to use a custom Load Balancer with its own access control in front of the Viewer, you can disable the built-in IAP.
> Set the `ENABLE_VIEWER_IAP` environment variable to `false` before running the deployment:
> ```bash
> export ENABLE_VIEWER_IAP=false
> ./deploy-all.sh
> ```
> Alternatively, if running Terraform directly, set `enable_viewer_iap = false` in your variables.


> [!NOTE]
> If you are using a custom domain in front of the Viewer service (instead of the default Cloud Run `run.app` URL), you can override the URL provided to the agent by setting the `FOLDRUN_VIEWER_URL` environment variable before running the deployment:
> ```bash
> export FOLDRUN_VIEWER_URL="https://your-custom-domain.com"
> ./deploy-all.sh
> ```

## 5b. A2A Protocol Integration (Native)

The Protein Structure Prediction Agent natively exposes endpoints via the [A2A protocol](https://google.github.io/a2a/) directly from the Agent Runtime deployment, enabling interoperability with other A2A-compatible agents without requiring a separate proxy service.

### Exposing the A2A Endpoint

The native A2A API routes are mounted automatically by the ADK framework when the agent is deployed.
The base A2A URL format is:
```
https://{location}-aiplatform.googleapis.com/reasoningEngines/v1/projects/{project_id}/locations/{location}/reasoningEngines/{agent_runtime_id}/api/a2a/foldrun_app
```
where `{agent_runtime_id}` is the numeric ID of your Reasoning Engine instance. The full URL is printed to the console on a successful `./deploy-all.sh --steps build` deployment.

### Grant Access to the A2A Endpoint

Access to the native Agent Runtime A2A endpoint is managed via Agent Platform IAM permissions. Callers must have the `roles/aiplatform.user` role (or the specific `aiplatform.reasoningEngines.query` and `aiplatform.reasoningEngines.get` permissions) on the target project or Reasoning Engine resource.

Grant access to individual users, a Google Group, or a service account:

```bash
# Grant access to a service account (for agent-to-agent calls)
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:other-agent-sa@OTHER_PROJECT.iam.gserviceaccount.com" \
  --role="roles/aiplatform.user"
```

### Authenticating and Querying

Because the endpoint is hosted under `aiplatform.googleapis.com`, callers must authenticate using standard Google OAuth **Access Tokens** (`gcloud auth print-access-token` or application default credentials) rather than OIDC Identity Tokens.

#### 1. Check the Agent Card

The A2A agent card describes the agent's tools, system instructions, and schema. Retrieve it via:

```bash
# Construct A2A_URL from your deployment outputs
A2A_URL="https://YOUR_REGION-aiplatform.googleapis.com/reasoningEngines/v1/projects/YOUR_PROJECT_ID/locations/YOUR_REGION/reasoningEngines/YOUR_AGENT_RUNTIME_ID/api/a2a/foldrun_app"

curl -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "${A2A_URL}/.well-known/agent-card.json"
```

#### 2. Query the Endpoint using CLI

You can query the native A2A endpoint using the `google-agents-cli`:

```bash
agents-cli run \
  --url "https://YOUR_REGION-aiplatform.googleapis.com/v1/projects/YOUR_PROJECT_ID/locations/YOUR_REGION/reasoningEngines/YOUR_AGENT_RUNTIME_ID" \
  --mode a2a \
  "What can you do?"
```

#### 3. Connect via Standalone Gemini CLI (`kind: remote`)

If using the standalone open-source `gemini` CLI (which natively parses `kind: remote` A2A agent cards), create `~/.gemini/agents/foldrun.md`:

```markdown
---
kind: remote
name: Protein Structure Prediction Agent
description: Agentic biomolecular structure prediction on Google Cloud (AF2, AF3, OF3, Boltz-2)
agent_card_url: https://YOUR_REGION-aiplatform.googleapis.com/reasoningEngines/v1/projects/YOUR_PROJECT_ID/locations/YOUR_REGION/reasoningEngines/YOUR_AGENT_RUNTIME_ID/api/a2a/foldrun_app/.well-known/agent-card.json
auth:
  type: google-credentials
---
```

Then query the agent:

```bash
gemini -a foldrun "Predict the structure of ubiquitin with AlphaFold 3"
```

#### 4. Connect via Antigravity (`agy`) & `a2a-cli` (`a2a-foldrun` Wrapper)

Unlike the standalone `gemini` CLI, **Antigravity (`agy`) does not natively parse `kind: remote` A2A `agent_card_url` definitions**. Instead, `agy` connects to the agent via the official [`a2a-cli`](https://github.com/a2aproject/a2a-cli) through an authenticated `~/.local/bin/a2a-foldrun` wrapper:

```bash
# 1. Install a2a-cli v0.3.0 into ~/.local/bin
mkdir -p ~/.local/bin
curl -sL "https://github.com/a2aproject/a2a-cli/releases/download/v0.3.0/a2a_0.3.0_linux_amd64.tar.gz" -o ~/.local/bin/a2a.tar.gz
tar -xzf ~/.local/bin/a2a.tar.gz -C ~/.local/bin a2a && chmod +x ~/.local/bin/a2a
ln -sf ~/.local/bin/a2a ~/.local/bin/a2a-cli && rm -f ~/.local/bin/a2a.tar.gz

# 2. Cache the Agent Card locally (avoids remote resolution latency)
mkdir -p ~/.config/a2a
curl -s -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "${A2A_URL}/.well-known/agent-card.json" \
  -o ~/.config/a2a/foldrun-agent-card.json

# 3. Create ~/.local/bin/a2a-foldrun wrapper (auto-injects fresh GCP OAuth Bearer token)
cat << 'EOF' > ~/.local/bin/a2a-foldrun
#!/usr/bin/env bash
set -e
CARD_PATH="${A2A_FOLDRUN_CARD:-$HOME/.config/a2a/foldrun-agent-card.json}"
TOKEN="$(gcloud auth print-access-token)"
if [ "$#" -eq 0 ]; then
    echo "Usage: a2a-foldrun [flags] \"<message>\" | a2a-foldrun card"
    exit 1
fi
if [ "$1" = "card" ]; then
    shift
    exec a2a card get "$CARD_PATH" --auth "Bearer $TOKEN" "$@"
fi
exec a2a send -a "$CARD_PATH" --auth "Bearer $TOKEN" "$@"
EOF
chmod +x ~/.local/bin/a2a-foldrun
```

Then query with real-time SSE streaming:
```bash
a2a-foldrun card
a2a-foldrun --stream "check af3 endpoint status and queue depth"
a2a-foldrun --stream "get prediction results for af3_zinc_finger_dna"
```

You can also register `foldrun` as a local Antigravity (`agy`) custom agent in `~/.gemini/config/agents/foldrun.md` (`tools: [run_command]`, `commandExecutionPolicy: auto`) so `agy --agent foldrun` (or subagent invocation inside `agy`) calls `a2a-foldrun --stream` automatically:
```bash
alias agy-yolo="agy --dangerously-skip-permissions --mode accept-edits"
agy-yolo --agent foldrun -p "Check active structure prediction pipeline jobs and report back"
```

## 5c. Gemini Enterprise Integration (Optional)

You can automatically register your deployed agent with Gemini Enterprise during deployment by passing your application ID to the deployment script.

```bash
./deploy-all.sh YOUR_PROJECT_ID --gemini-enterprise-app-id YOUR_GEMINI_ENTERPRISE_APP_ID
```

Alternatively, you can set it as an environment variable before running the script:
```bash
export GEMINI_ENTERPRISE_APP_ID="YOUR_GEMINI_ENTERPRISE_APP_ID"
./deploy-all.sh YOUR_PROJECT_ID
```

This triggers the `register-agent` step in the Cloud Build pipeline, which runs `agents-cli publish gemini-enterprise` to register the agent's definition and deployment runtime against the specified app ID.

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `401 Unauthorized` or `Reauthentication required` | Expired local credentials | `gcloud auth login && gcloud auth application-default login` |
| `GOOGLE_GENAI_USE_ENTERPRISE` errors | Agent trying to use API keys instead of IAM | Ensure `GOOGLE_GENAI_USE_ENTERPRISE=true` is set in the agent's env vars (Cloud Build sets this automatically) |
| GPU quota exceeded / no capacity | Insufficient GPU quota or regional availability | Check quota page; enable DWS FLEX_START scheduling (default) to queue for capacity |
| `service account does not exist` | SA created asynchronously after API enablement | Wait 60 seconds and retry — Terraform includes a sleep for this |
| Cloud Build timeout | OF3 components image is large (~15 min first build) | Re-run `./deploy-all.sh --steps build`; subsequent builds use Docker layer caching |
| Cloud Build private pool `PERMISSION_DENIED` (`cloudbuild.workerpools.use`) | Submitting user/SA lacks WorkerPool User role on the pool project (`roles/cloudbuild.builds.editor` omits it) | Grant `roles/cloudbuild.workerPoolUser` on the worker pool's hosting project to the caller running `deploy-all.sh` |
| Cloud Build private pool `no space left on device` | Pool `workerConfig.diskSizeGb` is too small for parallel container builds (build-level `--disk-size` cannot override private pools) | Increase the private pool's disk size to at least `200` GB (or rebuild components individually with `--build-target`) |
| Terraform backend error | State bucket mismatch | Script runs `terraform init -reconfigure` automatically |
| Predictions fail after deploy (`No active Hyperdisk ML disk`) | Reference databases have not been hydrated onto a Zonal Hyperdisk ML disk in `GCP_ZONE` | Run `./deploy-all.sh YOUR_PROJECT_ID YOUR_REGION --steps hydrate` (or set `ALLOW_DISKLESS_CORE_MODE=true` for `$0/mo` weights-only core mode) |
| Phase 1→2 `--steps infra` fails with `400 FailedPrecondition: Producer services are still using this connection` | GCP Service Networking peering takes 60–120s to release after deleting a legacy Filestore instance | Wait 60–120 seconds and re-run `./deploy-all.sh YOUR_PROJECT_ID YOUR_REGION --steps infra` |
| `check-status.sh` warns of leftover `retired` / `failed` Hyperdisk ML disks | An in-flight Cloud Batch MSA VM was still attached during blue/green promotion, or a hydration failed with `--keep-failed-disk` | Once in-flight jobs finish, run `cd foldrun-agent && uv run python scripts/setup_data.py --prune-old-disks` |
| Cloud Batch MSA fails with unsupported machine type for Hyperdisk ML | `MSA_MACHINE_TYPE` set to a legacy Gen 1/2 family (`c2`, `n2d`, `n1`) | Use a Hyperdisk-ML-compatible Gen 3/4 CPU family (`n4`, `n4d`, `c4`, `c4d`, `c3`, `c3d`) or `g2` for AF2 `mmseqs2` |
| OF3 error: `deprecated pre-OpenBind checkpoint` or missing `of3-ob-2025-06-30-174k.pt` | Upgrading from OF3 0.4 (`of3-p2-155k.pt`) to 0.5+ OpenBind | Download OpenBind v0 weights: `./deploy-all.sh YOUR_PROJECT_ID --steps data --db of3_params --force` and unset any custom `OF3_PARAMS_PATH` |
| AF3 Model Garden card or endpoint deployment fails with `403 Permission Denied` / API not enabled | Project has not enabled Gemini platform Endpoint APIs or is not yet allowlisted for AlphaFold 3 | Enable APIs (`gcloud services enable aiplatform.googleapis.com compute.googleapis.com --project=YOUR_PROJECT_ID`) and submit the [AlphaFold 3 Access Request Form](https://docs.google.com/forms/d/e/1FAIpQLSe31oNAW1HgEptWxwFhu7oOw9WvC32688stgHqsqYxkxeX8nw/viewform) via the [Model Garden Request Page](https://console.cloud.google.com/agent-platform/publishers/google/model-garden/alphafold3-request) |
| AF3 `DeployModel` error: `400 Model doesn't have an image uri that's allowed for creating a new endpoint.` | Model in Gemini platform Model Registry was registered with a `:latest` tag on `serving_container_image_uri` | Register the model using the exact tagless URI `us-docker.pkg.dev/vertex-ai-restricted/alphafold3/alphafold3-inference` (no `:latest` suffix) |
| Viewer shows 403 | IAP not configured for your domain | Set `iap_access_domain` in Terraform and re-apply |
| A2A endpoint returns 403 | Caller lacks `aiplatform.user` role or invalid token | Ensure caller has `roles/aiplatform.user` on the project, and is passing a GCP Access Token (`gcloud auth print-access-token`), NOT an Identity Token |
| A2A endpoint returns 404 | Agent Runtime URL or app name is incorrect | Verify that the path suffix matches your configured app name (default: `/api/a2a/foldrun_app`) and the reasoning engine ID is correct |
| Cloud Batch MSA fails with `PERMISSION_DENIED` after upgrade | Existing deployment missing `batch-msa-sa` or updated `pipelines-sa` / `foldrun-agent-sa` IAM bindings | Re-run `./deploy-all.sh YOUR_PROJECT_ID --steps infra` to provision `batch-msa-sa` (`artifactregistry.reader`, `storage.objectViewer` on data bucket, conditioned `storage.objectUser` on `batch_msa_jobs/`, conditioned `storage.objectCreator` on `caches/shared_msas_cache/` and `caches/of3_msas_cache/`) and grant `pipelines-sa` (`batch.jobsEditor`, `compute.viewer`, `actAs batch-msa-sa`) and `foldrun-agent-sa` (`actAs batch-msa-sa`) |
| Cloud Batch VM fails with Trusted Image org policy error | `constraints/compute.trustedImageProjects` blocks the configured `BATCH_CONTAINER_IMAGE` project (or `projects/debian-cloud`) | Leave `BATCH_CONTAINER_IMAGE` unset to use the org-policy-friendly default `projects/debian-cloud/global/images/family/debian-12`, or allowlist the target image project (e.g., `projects/batch-custom-image`) in `constraints/compute.trustedImageProjects` |
| AF2 `mmseqs2` GPU Batch job fails with `Key was rejected by service` | UEFI Secure Boot rejects unsigned NVIDIA drivers installed by `install_gpu_drivers=True` | Ensure GPU `InstanceTemplate` has `enable_secure_boot=False` (set automatically for `accelerator_count > 0`; verify org policy does not force Secure Boot on GPU VMs) |
| Custom MSA/template path rejected with `ValueError` | Local filesystem path or unauthorized GCS bucket supplied in query JSON/YAML | Upload custom alignment files to `{project}-foldrun-data` and supply authorized `gs://` URIs (or `"empty"` for Boltz-2 / ESMFold 2) |

## 7. Local Development

Local development is the **only** scenario that requires a `.env` file.
Deployment via `deploy-all.sh` and Cloud Build does not use `.env`.

```bash
cd foldrun-agent
cp .env.example .env   # Edit with your project settings
uv sync
uv run python -m foldrun_app.cli
```

For the ADK web UI:
```bash
uv run adk web foldrun_app
```

## 8. Estimated Costs

| Component | Estimated Monthly Cost |
|-----------|----------------------|
| Zonal Hyperdisk ML (2,000 GiB, 1,200 MiB/s) | ~$304/mo |
| GCS (~1TB databases + results) | ~$20/mo |
| Agent Runtime (idle) | ~$0 (pay per query) |
| Cloud Run (viewer + analysis, idle) | ~$0 (scale to zero) |
| GPU predictions (per job) | $2–15 per job (L4: ~$2, A100: ~$8–15) |
| Gemini API (per analysis) | ~$0.01–0.05 per analysis |

The primary fixed cost is Zonal Hyperdisk ML (**~$304/mo**, `us-central1` list price:
`2,000 GiB × $0.08/GiB-mo = $160/mo` capacity + `1,200 MiB/s × $0.12/(MiB/s)-mo = $144/mo`
provisioned throughput) — roughly **60% lower** than legacy 2.5 TiB Filestore `BASIC_SSD` (~$768/mo)
with **Zero PSA** peering overhead.

- **Right-size automatically:** Set `HYPERDISK_ML_SIZE_GB=auto` (or `--size-gb auto`) during `--steps hydrate` to size capacity from your actual GCS database prefixes + 20% headroom (500 GiB minimum, 100 GiB steps), and tune `HYPERDISK_ML_THROUGHPUT_MBPS` (minimum `max(400, ceil(0.12 × size_gb))` MiB/s).
- **Zero fixed disk cost (weights-only core mode):** Deploy with `ALLOW_DISKLESS_CORE_MODE=true` and `DOWNLOAD_MODE=core` (`$0/mo` Hyperdisk ML; single-sequence / GCS-cached predictions only).
- **Pause between campaigns:** Because `gs://{project}-foldrun-gdbs/` is the canonical store, you can delete the active Hyperdisk ML disk when idle and rehydrate a fresh disk in ~5–15 minutes with `./deploy-all.sh YOUR_PROJECT_ID YOUR_REGION --steps hydrate`.
