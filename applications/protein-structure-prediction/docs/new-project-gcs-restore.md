# New Project Setup: Restoring Databases from an Existing GCS Bucket

Use this guide when deploying the Protein Structure Prediction Agent to a new GCP project and an existing
deployment has already downloaded the genomic databases. Restoring from
GCS and hydrating Zonal Hyperdisk ML takes ~10–15 minutes vs 2–4 hours for a fresh internet download.

## Prerequisites

- Access to an existing deployment project whose databases bucket you will restore from
- Owner or Editor role on the new target project
- `gcloud` CLI authenticated on your local machine
- `terraform` >= 1.0 installed
- The `uv` Python package manager installed

## Overview

```
Step 1: Create the new GCP project and link billing
Step 2: Run --steps infra  →  provisions Zero-PSA VPC, GCS buckets, IAM, Cloud Run
Step 3: Grant the new project read access to the source databases bucket
Step 4: Run --steps build  →  builds containers and deploys the agent
Step 5: Run --steps data   →  copies databases to GCS + hydrates Zonal Hyperdisk ML (~10–15 min)
```

Steps 4 and 5 can be combined into a single `--steps build,data` invocation.

*(For an existing project that already has databases in `gs://{project}-foldrun-gdbs/`, you can hydrate or rebuild a fresh Zonal Hyperdisk ML volume directly in ~5–10 minutes with `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps hydrate`.)*

---

## Step 1: Create the Project

```bash
# Create the project
gcloud projects create YOUR_NEW_PROJECT_ID --name="Protein Structure Prediction"

# Link billing (find your billing account ID with: gcloud billing accounts list)
gcloud billing projects link YOUR_NEW_PROJECT_ID \
  --billing-account=YOUR_BILLING_ACCOUNT_ID

# Set as default for subsequent commands
gcloud config set project YOUR_NEW_PROJECT_ID
```

---

## Step 2: Provision Infrastructure

From the `applications/protein-structure-prediction/` directory:

```bash
./deploy-all.sh YOUR_NEW_PROJECT_ID us-central1 --steps infra
```

This uses Terraform to create all required GCP resources (with **Zero Filestore** and **Zero VPC PSA peering**):
- VPC network, subnet, firewall rules, and Cloud NAT
- GCS buckets (`{project}-foldrun-data` for pipeline outputs/caches and `{project}-foldrun-gdbs` for canonical databases & weights)
- Artifact Registry repository
- Least-privilege service accounts with IAM roles
- Cloud Run service (viewer) and Cloud Run Job (prediction analysis)

**Wait for this to complete before proceeding to Step 3.** The `batch-compute-sa`
service account must exist before the sharing grant can be applied.

---

## Step 3: Grant Database Bucket Access

The database restore and hydration jobs run on Cloud Batch as the new project's
`batch-compute-sa` service account. Grant it read access to the source
project's databases bucket:

**Run this on the source project side (or as an admin of the source project):**

```bash
gcloud storage buckets add-iam-policy-binding \
  gs://SOURCE_PROJECT_ID-foldrun-gdbs \
  --member="serviceAccount:batch-compute-sa@YOUR_NEW_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/storage.objectViewer"
```

Replace:
- `SOURCE_PROJECT_ID` — the existing project whose databases you are restoring from
- `YOUR_NEW_PROJECT_ID` — the new project you are deploying to

**Verify the grant was applied:**

```bash
gcloud storage buckets get-iam-policy gs://SOURCE_PROJECT_ID-foldrun-gdbs \
  --filter="bindings.members:batch-compute-sa@YOUR_NEW_PROJECT_ID.iam.gserviceaccount.com"
```

### Cross-org IAM (restricted source projects)

If the source project has an `iam.allowedPolicyMemberDomains` org policy inherited
from its folder, the binding will fail with `HTTP 412: One or more users named in the
policy do not belong to a permitted customer.`

Override the policy at the project level, apply the binding, then restore:

```bash
# 1. Enable the Org Policy API if not already enabled
gcloud services enable orgpolicy.googleapis.com --project=SOURCE_PROJECT_ID

# 2. Override the domain restriction at project level
gcloud org-policies set-policy /dev/stdin --project=SOURCE_PROJECT_ID <<'EOF'
name: projects/SOURCE_PROJECT_ID/policies/iam.allowedPolicyMemberDomains
spec:
  reset: true
EOF

# 3. Wait ~10s for propagation, then apply the binding
gcloud storage buckets add-iam-policy-binding \
  gs://SOURCE_PROJECT_ID-foldrun-gdbs \
  --member="serviceAccount:batch-compute-sa@YOUR_NEW_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/storage.objectViewer"

# 4. Restore folder-level policy inheritance
gcloud org-policies delete iam.allowedPolicyMemberDomains --project=SOURCE_PROJECT_ID
```

The bucket-level IAM binding persists after the project-level override is removed.

---

## Step 4 + 5: Build, Restore to GCS & Hydrate Zonal Hyperdisk ML

Run build (containers + agent) and data (GCS restore + automatic Zonal Hyperdisk ML hydration) together:

```bash
GCS_SOURCE_BUCKET=SOURCE_PROJECT_ID-foldrun-gdbs \
./deploy-all.sh YOUR_NEW_PROJECT_ID us-central1 --steps build,data
```

`GCS_SOURCE_BUCKET` tells `--steps data` to copy each database directly from
`gs://SOURCE_PROJECT_ID-foldrun-gdbs/` into `gs://YOUR_NEW_PROJECT_ID-foldrun-gdbs/`
via parallel Cloud Batch GCS-to-GCS `gcloud storage rsync` jobs (zero ephemeral staging disk needed).
Once all copy jobs finish, `setup_data.py` automatically creates, formats (`ext4` + `e2fsck`),
populates, and seals a versioned Zonal Hyperdisk ML (`READ_ONLY_MANY`) disk (`psp-ref-db-<YYYYMMDD-HHMMSS>`,
default `2,000 GiB` + `1,200 MiB/s`, `~$304/mo`) in `us-central1-a` containing all MSA/template reference databases.

### What gets restored

All databases present in the source bucket are synced to `gs://YOUR_NEW_PROJECT_ID-foldrun-gdbs/`:

| Path | Content | Models | Storage Plane at Inference |
|------|---------|--------|---------------------------|
| `uniref90/` | UniRef90 FASTA (+ optional MMseqs2) | AF2, OF3, Boltz-2, ESMFold 2 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `mgnify/` | MGnify clusters (+ optional MMseqs2) | AF2, OF3, Boltz-2, ESMFold 2 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `pdb_seqres/` | PDB sequences | AF2, OF3 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `pdb_mmcif/` | PDB CIF structures | AF2, OF3 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `uniprot/` | UniProt FASTA | AF2, OF3 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `small_bfd/` | Small BFD database (+ optional MMseqs2) | AF2 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `pdb70/` | PDB70 HHsuite DB | AF2 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `rfam/` | Rfam RNA database | OF3 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `rnacentral/` | RNAcentral RNA database | OF3 | Hydrated to Zonal Hyperdisk ML (`:ro`) |
| `alphafold2/params/` | AF2 model weights | AF2 | GCS-only (staged by GPU Predict) |
| `of3/params/` | OF3 model weights | OF3 | GCS-only (staged by GPU Predict) |
| `of3/ccd/` | Chemical Component Dict | OF3 | GCS-only (staged by GPU Predict) |
| `boltz2/cache/` | Boltz-2 weights + `mols.tar` | Boltz-2 | GCS-only (staged by GPU Predict) |
| `esmfold2/` | ESMFold 2 / Fast safetensors + `ccd.pkl` | ESMFold 2 | GCS-only (staged by GPU Predict) |

### Monitoring restore & hydration progress

Restore and hydration jobs run on Cloud Batch and are waited on automatically by `--steps data`.
You can also monitor them in parallel:

```bash
gcloud batch jobs list \
  --project=YOUR_NEW_PROJECT_ID \
  --location=us-central1
```

Or view in the [Cloud Batch console](https://console.cloud.google.com/batch/jobs).

Typical total time: **~10–15 minutes** (internal GCP network, zero egress costs when source and destination buckets are in the same region).

---

## Step 6: Verify

```bash
./check-status.sh YOUR_NEW_PROJECT_ID us-central1
```

Expected output when complete:

```
✅ [Terraform] Infrastructure is initialized
✅ [Storage] Bucket YOUR_NEW_PROJECT_ID-foldrun-data created
✅ [Cloud Run] foldrun-viewer service is deployed and active
✅ [Cloud Run] foldrun-analysis-job is deployed
✅ [Agent Platform] Protein Structure Prediction Agent Runtime is deployed
✅ [Data] Databases present (14 folders)
   ✅ AF2 core databases (uniref90 etc.)
   ✅ OF3 weights + CCD
   ✅ Boltz-2 cache (weights + mols)
✅ [Hyperdisk ML] Active READ_ONLY_MANY disk 'psp-ref-db-YYYYMMDD-HHMMSS' in us-central1-a (2000 GiB, 1200 MiB/s, status=READY)
```

---

## Cross-Project Sharing Notes

- The IAM grant on the source bucket is permanent until explicitly removed.
  Remove it after the restore completes if you want to restrict ongoing access:
  ```bash
  gcloud storage buckets remove-iam-policy-binding \
    gs://SOURCE_PROJECT_ID-foldrun-gdbs \
    --member="serviceAccount:batch-compute-sa@YOUR_NEW_PROJECT_ID.iam.gserviceaccount.com" \
    --role="roles/storage.objectViewer"
  ```

- The restore populates the new project's own canonical GCS bucket (`YOUR_NEW_PROJECT_ID-foldrun-gdbs`)
  so future Hyperdisk ML refreshes (`./deploy-all.sh YOUR_NEW_PROJECT_ID us-central1 --steps hydrate`)
  never require ongoing access to the original project.

- If source and destination projects are in different regions, match deployment regions to avoid inter-region GCS transfer costs.
