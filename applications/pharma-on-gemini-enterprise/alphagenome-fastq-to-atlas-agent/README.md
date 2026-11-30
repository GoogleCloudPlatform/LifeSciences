# FASTQ to AlphaGenome Atlas Agent

### Unified Google Cloud Batch NVIDIA Clara Parabricks (FASTQ → BAM → VCF) + Ensembl VEP & AlphaGenome Atlas AI Agent on Gemini Enterprise

**Platform:** Google Cloud ADK & Gemini Enterprise | **Compute:** Unified Private Google Cloud Batch (Instance Flexibility + Hyperdisk Balanced) | **Security:** Zero-Public-IP GCP, VPC-SC/CMEK Ready, Least-Privilege IAM & Stateful 2-Turn Cleanup Gate

> End-to-end private genomics agent built with the Google Cloud Agent Development Kit (ADK) and deployed on Gemini Enterprise. Orchestrates GPU-accelerated NVIDIA Clara Parabricks (FASTQ → BAM → VCF) via unified **Google Cloud Batch** jobs for both single samples (`taskCount=1`) and 100+ sample cohorts (`taskCount=N`), enriches called GRCh38 variants with **Ensembl VEP** and 18-modality **AlphaGenome Variant Impact (AVI)** scoring, and publishes private HTML, Markdown, and JSON reports with full untruncated AlphaGenome Atlas links.

![Architecture](./assets/architecture.png)

---

## 1. Architecture Overview & Unified Cloud Batch Execution Flow

Before launching compute, the agent inspects live regional On-Demand and Spot GPU, vCPU, and disk quotas across modern accelerator generations (G4, A3, and G2) to recommend an optimal region, GPU tier, and variant caller. All GPU workloads execute inside a private VPC on **Google Cloud Batch**, which natively manages GPU driver installation (`installGpuDrivers: true`), containerized runnable sequencing, and guaranteed worker VM + ephemeral boot disk teardown upon completion:

| Pipeline Stage | Single Sample (`taskCount=1`) | Multi-Sample Cohort (`taskCount=N`) | Guardrails & Artifacts |
| :--- | :--- | :--- | :--- |
| **1. Pre-Flight & Inputs** | Paired-end R1/R2 FASTQs (read-only GCS or official NVIDIA sample) or instant bundled VCF panels | Paired-end `.fq.gz` cohorts discovered in GCS before launch; fails closed if 0 FASTQ pairs exist | Dedicated Agent Identity IAM; checks regional G4/A3/G2 GPU & vCPU quotas |
| **2. Compute & Flexibility** | Private Google Cloud Batch job (`parabricks-run-pb-*`, `taskCount=1`) with Instance Flexibility | Private Google Cloud Batch array (`parabricks-cohort-pb-*`, `taskCount=N`) with quota-capped parallelism | Regional multi-zone placement (`regions/<region>`); `hyperdisk-balanced` on G4/A3, `pd-balanced` on G2; zero public IPs |
| **3. Alignment & Calling** | 3-stage `container` runnables (GCS/GRCh38 stage → `clara-parabricks:4.8.0-1` → GCS upload) | 3-stage `container` runnables per task with Spot retries (`maxRetryCount=3`) and shared GRCh38 ref support | Fails closed on 0 GPU quota (zero CPU fallback); `blockProjectSshKeys: true`; dedicated `parabricks-worker-sa` |
| **4. VEP, AVI & Atlas Links** | `check_parabricks_pipeline_status` ingests real VCF/QC → AlphaGenome API + Ensembl VEP + canonical Atlas links | `check_parabricks_batch_job_status` ingests completed cohort VCF → AlphaGenome API + Ensembl VEP + Atlas links | Publishes private `.html`, `.md`, and `.json` reports in GCS with full untruncated clickable Atlas URLs |
| **5. Post-Run Lifecycle** | Cloud Batch auto-deletes worker VM and ephemeral boot disk immediately on completion | Cloud Batch auto-deletes 100% of parallel worker VMs and boot disks upon completion (`0` leftover VMs) | Stateful 2-turn Ask-Twice token gate required before deleting generated `runs/<run_id>/` outputs |

```mermaid
flowchart LR
    subgraph Tier0 ["0. Pre-Flight Quota & Capacity Check"]
        direction TB
        Quota["check_gpu_quota_and_recommend_config\n• Live On-Demand & Spot Quotas (G4 RTX PRO 6000, A3 H100, G2 L4)\n• Regional Placement & Disk Readiness\n• Runtime & $/Genome Recommendation"]
    end

    subgraph Tier1 ["1. Protected Read-Only Inputs"]
        direction TB
        Sample[("Built-In GRCh38 Sample & Benchmark VCF Panels\n(Strictly Read-Only — NEVER Deleted)")]
        Custom[("User Paired-End FASTQs & Cohorts in Private GCS\n(Strictly Read-Only — NEVER Deleted)")]
    end

    subgraph Tier2 ["2. Unified Private Cloud Batch Compute"]
        direction TB
        Batch["Google Cloud Batch (Single taskCount=1 & Cohort taskCount=N)\n• Instance Flexibility Pools (G4 / A3 + Hyperdisk Balanced; G2 + PD-Balanced)\n• Regional Multi-Zone Placement (regions/<region>) & Spot Retries\n• Private VPC (noExternalIpAddress=True) & Dedicated Worker SA\n• Auto-Deletes All Worker VMs & Boot Disks on Completion"]
    end

    subgraph Tier3 ["3. Ensembl VEP, 18-Modality AVI & Safe Cleanup"]
        direction TB
        AVI["Ensembl GRCh38 VEP (Gene, rsID, Consequence)\n+ 18-Modality AlphaGenome AVI & Canonical Atlas Links"]
        Report["Private HTML, Markdown & JSON Reports in GCS\n(Full Untruncated Clickable Atlas URLs)"]
        Cleanup["Stateful 2-Turn Ask-Twice Output Deletion Gate\n• Deletes gs://<output_bucket>/runs/<run_id>/ ONLY\n• Input & Reference Buckets Remain Read-Only"]
        AVI --> Report --> Cleanup
    end

    Quota --> Batch
    Sample & Custom --> Batch
    Batch --> AVI
```

---

## 2. Unified Compute, Bioinformatics & Security Capabilities

### 2.1 Live Regional Quota Discovery, Modern GPU Tiers & Instance Flexibility

* **Modern Accelerator Quota Inspection (`check_gpu_quota_and_recommend_config`):** Queries both On-Demand and Spot/Preemptible regional quotas for **G4 (`NVIDIA_RTX_PRO_6000_GPUS`)**, **A3 (`NVIDIA_H100_GPUS`)**, and **G2 (`NVIDIA_L4_GPUS`)** along with regional vCPU and disk capacity across `us-central1`, `us-east1`, `us-west1`, and `europe-west4`.
* **Cloud Batch Instance Flexibility & Hyperdisk Balanced:** Rather than pinning jobs to a single rigid machine type, every Cloud Batch job submits a ranked `allocationPolicy.instanceFlexibilityPolicy.instanceSelections` pool across regional placement (`allowedLocations: ["regions/<region>"]`), improving obtainability and lowering Spot preemption risk. Modern G4 and A3 pools automatically use **`hyperdisk-balanced`** (`200 GB`) boot disks for higher Parabricks staging/sorting throughput; G2 (`nvidia-l4`) pools use compatible **`pd-balanced`** (`200 GB`) boot disks.
* **Cost & Runtime Recommendation:** Computes illustrative per-genome runtime and On-Demand vs. Spot cost estimates before execution, returning a ranked `(Recommended)` region, GPU tier, and variant caller configuration.

### 2.2 Unified Google Cloud Batch Execution (Single-Sample & 100+ Sample Cohorts)

* **Single-Sample Execution (`deploy_and_run_parabricks_pipeline` & `check_parabricks_pipeline_status`):**
  * **Bundled Pre-Called VCF Panels:** Benchmark panels (`cardio_pharmacogenomics_grch38_sample`, `splicing_regulatory_grch38_sample`) score directly with AlphaGenome AVI and Atlas deep-links at `$0.00` compute cost without launching a GPU job.
  * **Real FASTQ Workloads:** Dispatches an asynchronous zero-public-IP Google Cloud Batch job (`parabricks-run-pb-*`, `taskCount=1`) running 3 containerized runnables (GCS/indexed-GRCh38 staging → `nvcr.io/nvidia/clara/clara-parabricks:4.8.0-1` → private GCS upload). Worker VMs and ephemeral boot disks are automatically deleted by Cloud Batch on completion—eliminating idle VM and lingering boot-disk billing.
* **High-Throughput Cohort Arrays (`submit_parabricks_cohort_batch_job` & `check_parabricks_batch_job_status`):**
  * Verifies that real paired-end `R1`/`R2` FASTQ files exist under the target GCS prefix before submitting compute (fails closed with `COHORT_INPUTS_NOT_FOUND_IN_GCS` if none are found).
  * Caps `effective_parallelism` to verified regional GPU quota, enables optional Spot GPUs (`use_spot_gpus=True`, `maxRetryCount=3`), and auto-deletes 100% of worker VMs upon cohort completion.

### 2.3 Germline/Somatic Calling, Ensembl VEP Enrichment & Untruncated HTML/Markdown Reports

* **Germline & Somatic Callers:** Supports `deepvariant` *(Recommended)*, `haplotypecaller`, `germline`, `mutectcaller`, and `deepsomatic`. Detailed scientific caller trade-offs and WGS/WES QC thresholds live in [`app/skills/nvidia-parabricks-gcp-pipeline/SKILL.md`](./app/skills/nvidia-parabricks-gcp-pipeline/SKILL.md).
* **Real VCF QC, Configurable AlphaGenome API & Ensembl VEP Enrichment:** Computes observed VCF metrics (PASS variant count, SNPs, Indels, Ti/Tv ratio, mean `DP`) directly from real Parabricks VCFs (skipping non-PASS `RefCall`/`LowQual` and symbolic `<NON_REF>`/`*` records). Queries the configurable `ALPHAGENOME_ATLAS_API_BASE` endpoint and enriches top unannotated `PASS` variants via **Ensembl GRCh38 VEP** (`resolve_variant_identifiers`) so real FASTQ runs receive `gene_symbol`, `rsid`, and `most_severe_consequence` alongside full canonical AlphaGenome Atlas links.
* **Private HTML, Markdown & JSON Reports:** Generates and uploads `alphagenome_atlas_report.html`, `alphagenome_atlas_report.md`, and `alphagenome_atlas_report.json` (or `cohort_*` equivalents) to private GCS—preserving complete, untruncated clickable AlphaGenome Atlas URLs and full variant tables without single-page truncation.

### 2.4 Private GCP Security, Least-Privilege IAM & Stateful Ask-Twice Cleanup

* **Private GCP Networking & Storage:** All Cloud Batch worker VMs run inside a pre-existing platform-managed private VPC with external IPs disabled (`noExternalIpAddress: true`), a regional Private Google Access subnet, Cloud NAT, and `blockProjectSshKeys: true`. Target networking is supplied at deploy time via `PARABRICKS_VPC_NETWORK` and `PARABRICKS_SUBNET` (both default to `default` and accept either short same-project names or full Shared VPC resource paths with optional `{region}` substitution). For projects enforcing `constraints/compute.requireShieldedVm` (Secure Boot) and `constraints/compute.trustedImageProjects`, set optional `PARABRICKS_INSTANCE_TEMPLATE` to a same-project global Compute Engine Shielded VM Instance Template (e.g., `rocky-linux-accelerator-cloud/rocky-linux-8-optimized-gcp-nvidia-580` with Secure Boot, vTPM, and Integrity Monitoring enabled; size L4 templates at **`g2-standard-12` (`48 GiB` RAM) minimum** for GRCh38 `pbrun deepvariant`, or **`g2-standard-16` (`64 GiB` RAM, `300–500 GB` disk)** for full 30x+ human WGS — avoid `32 GiB` `g2-standard-8` shapes) and optional `PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE` (e.g., `nvidia-l4`; inferred automatically when the template name includes the GPU tier). When `PARABRICKS_INSTANCE_TEMPLATE` is set, Cloud Batch omits `instanceFlexibilityPolicy` and pins `taskSpec.computeResource` to the template's GPU tier. Both GCS buckets (`uniform_bucket_level_access = true`, `public_access_prevention = "enforced"`) and disks support VPC Service Controls (VPC-SC) and Customer-Managed Encryption Keys (CMEK).
* **Least-Privilege Agent & Service Account Isolation:** Terraform provisions two minimal service accounts—`parabricks-orchestrator-sa` (holding only `roles/batch.jobsEditor`, `roles/compute.viewer`, and `roles/iam.serviceAccountUser` scoped exclusively to the worker SA; no raw `roles/compute.instanceAdmin.v1`) and `parabricks-worker-sa` (`roles/batch.agentReporter`, `roles/logging.logWriter`, `roles/monitoring.metricWriter`, and bucket-scoped `roles/storage.objectAdmin` on `alphagenome_outputs_bucket`). Bucket access for GCS tools is enforced primarily by GCP IAM on the dedicated Agent Identity, complemented by URI/path-traversal validation and 50 MiB download / streaming-gunzip caps.
* **Stateful Multi-Turn Ask-Twice Output Deletion Gate:** Custom datasets and run registries are isolated per authenticated user in ADK `ToolContext.state`. Calling `preview_parabricks_resource_cleanup` mints a server-side cryptographic single-use token bound to the ADK `invocation_id`; `confirm_and_delete_parabricks_resources` enforces turn separation (1 distinct confirmation turn for cancelling an active Batch job; 2 distinct confirmation turns for `delete_all_resources`, deleting ONLY `gs://<output_bucket>/runs/<run_id>/`).

---

## 3. Tool Catalog & Regional GPU Tier Summary

### 3.1 ADK Agent Tool Catalog

| Tool Function | Scope | Execution Pattern & Purpose |
| :--- | :--- | :--- |
| `check_gpu_quota_and_recommend_config` | Pre-Flight | Read-only regional quota check (G4, A3, G2 GPUs + vCPU/disk); returns runtime/cost estimate and `(Recommended)` config. |
| `list_parabricks_datasets` / `register_custom_parabricks_dataset` | Dataset Catalog | Lists 4 built-in GRCh38 sample/cohort datasets and registers per-user custom `gs://` FASTQ datasets in session state. |
| `deploy_and_run_parabricks_pipeline` | Single Sample | Submits private Cloud Batch (`taskCount=1`) job with Instance Flexibility, or scores bundled VCF panels directly. |
| `check_parabricks_pipeline_status` | Single Monitor | Polls live Cloud Batch job, ingests real GCS VCF/QC, runs AlphaGenome API + Ensembl VEP enrichment, uploads HTML/Markdown/JSON reports. |
| `submit_parabricks_cohort_batch_job` / `check_parabricks_batch_job_status` | Cohort Batch | Submits multi-sample Cloud Batch array (`taskCount=N`) with Spot retries and aggregates completed cohort VCFs + reports. |
| `parse_and_score_alphagenome_output` / `query_alphagenome_variant_score` / `resolve_variant_identifiers` / `build_alphagenome_atlas_links` | Variant Scoring | Parses VCF/JSON/TSV/CSV outputs, queries configurable AlphaGenome API, resolves GRCh38 Ensembl VEP IDs, builds canonical Atlas links. |
| `list_alphagenome_bucket_files` / `import_alphagenome_from_gcs` | GCS Import | Lists and imports IAM-authorized GCS outputs (`.json`, `.tsv`, `.csv`, `.vcf`, `.vcf.gz` up to 50 MiB). |
| `preview_parabricks_resource_cleanup` / `confirm_and_delete_parabricks_resources` | Safe Cleanup | Enforces stateful 2-turn Ask-Twice token gate; deletes only `gs://<output_bucket>/runs/<run_id>/` while inputs stay read-only. |

### 3.2 Regional GPU Tiers & Boot Disk Compatibility

Live per-genome estimates are computed at pre-flight by `check_gpu_quota_and_recommend_config` across supported regions (`us-central1`, `us-east1`, `us-west1`, `europe-west4`):

| GPU Tier (Machine Series) | Quota Metrics Checked (Standard / Spot) | Boot Disk & Instance Flexibility Pool | Workload Fit |
| :--- | :--- | :--- | :--- |
| **NVIDIA RTX PRO 6000 Blackwell (`g4-standard-*`)**<br>*Recommended Modern Default* | `NVIDIA_RTX_PRO_6000_GPUS`<br>`PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS` | **`hyperdisk-balanced`** (200 GB)<br>Whole-GPU G4 pool (`g4-standard-48/96/192/384`) + explicit `accelerators` | High-throughput Parabricks alignment & DeepVariant/DeepSomatic calling with Hyperdisk I/O (`auto` falls back G4 → A3 → G2 pre-flight). |
| **NVIDIA H100 80GB (`a3-highgpu-*`)**<br>*Fastest Turnaround* | `NVIDIA_H100_GPUS`<br>`PREEMPTIBLE_NVIDIA_H100_GPUS` | **`hyperdisk-balanced`** (200 GB)<br>Whole-GPU A3 pool (`SPOT` / 8-GPU `STANDARD`) + explicit `accelerators` | Lowest wall-clock latency for time-sensitive WGS and matched Tumor–Normal somatic runs (`a3-highgpu-{1,2,4}g` require `SPOT`; `a3-highgpu-8g` supports On-Demand & Spot). |
| **NVIDIA L4 (`g2-standard-*`)**<br>*Wide Regional Availability* | `NVIDIA_L4_GPUS`<br>`PREEMPTIBLE_NVIDIA_L4_GPUS` | **`pd-balanced`** (200 GB default; use 300–500 GB for 30x+ WGS)<br>Flex pool: `g2-standard-12/16` (`rank 0`) → `g2-standard-32` (`rank 1`) + explicit `accelerators` | Cost-effective germline/WES and large Spot cohorts in regions with abundant L4 quota (`>= 48 GiB` RAM for GRCh38 `deepvariant`; `>= 64 GiB` `g2-standard-16` recommended for 30x+ WGS). |

---

## 4. Sample Prompts & Cloud Build Deployment

### 4.1 Sample Conversational Prompts

* **Pre-Flight Quota Check:** *"Check my live regional GPU quotas across `us-central1` and `europe-west4` for a 10-sample WGS cohort and recommend the best GPU tier and caller."*
* **Single-Sample Cloud Batch Run (Async Dispatch + Poll):** *"Run NVIDIA Parabricks `deepvariant` on `nvidia_parabricks_grch38_wgs_sample` in `us-central1`, check pipeline status, and share the private HTML/Markdown report links and AlphaGenome Atlas URLs once ready."*
* **Instant Bundled VCF Panel (Zero Compute Cost):** *"Score the built-in `splicing_regulatory_grch38_sample` panel with AlphaGenome AVI and return clickable Atlas links."*
* **Multi-Sample Cohort Batch:** *"Submit a 100-sample paired-end FASTQ cohort under `gs://your-bucket/cohorts/cohort_01/` with up to 10 parallel Spot GPUs using `deepvariant`, then check batch job status."*
* **Safe Output-Only Deletion (Stateful 2-Turn Ask-Twice Gate):** *"Delete the generated outputs for run `latest`."* *(Triggers Turn 1 preview + token → Turn 2 Ask 1 → Turn 3 Final Ask 2; input/sample buckets remain untouched.)*

### 4.2 Deployer IAM Prerequisites, Model Configuration & Cloud Build Command

In addition to the base [CI/CD Deployment Service Account](../README.md#cicd-deployment-service-account) roles (`roles/aiplatform.admin`, `roles/storage.admin`, `roles/resourcemanager.projectIamAdmin`, `roles/serviceusage.serviceUsageAdmin`, `roles/logging.logWriter`), grant your Cloud Build deployment service account:
* **`roles/iam.serviceAccountAdmin`** — allows Terraform to create `parabricks-orchestrator-sa` and `parabricks-worker-sa` and bind `serviceAccountTokenCreator` / `serviceAccountUser` on them (or pass pre-created accounts via `-var="parabricks_orchestrator_sa_email=..."` and `-var="parabricks_worker_sa_email=..."`).

**Platform Networking Prerequisite:** Ensure a pre-existing private VPC, a regional Private Google Access subnet, and Cloud NAT exist in your target region(s) (provisioned separately by platform/network infrastructure—no `roles/compute.networkAdmin` is required on the Cloud Build deployer SA). Pass the target network and subnet at deploy time via `PARABRICKS_VPC_NETWORK` and `PARABRICKS_SUBNET` in `_ENV_VARS` (both default to `default` and accept either short same-project names or full Shared VPC resource paths).

Configure the Gemini model using the role-based `AGENT_MODEL_NAME` environment variable and `GOOGLE_GENAI_USE_ENTERPRISE=1` (see `.env.example`). Domain methodology playbooks in `app/skills/` (`alphagenome-avi-interpretation`, `nvidia-parabricks-gcp-pipeline`) are paired at runtime with Google Cloud Agent Registry Science Skills via `ScopedGCPSkillRegistry`:

```bash
gcloud builds submit .. \
  --config=../shared/cloudbuild.yaml \
  --service-account="projects/${PROJECT_ID}/serviceAccounts/${SA_EMAIL}" \
  --substitutions=\
_AGENT_DIR="alphagenome-fastq-to-atlas-agent",\
_REGION="us-central1",\
_GEMINI_ENTERPRISE_APP_ID="your-gemini-enterprise-app-id",\
_TF_STATE_BUCKET="your-tf-state-bucket",\
_LOGS_BUCKET_NAME="your-logs-bucket",\
_ENV_VARS="GOOGLE_GENAI_USE_ENTERPRISE=1;\
USAGE_SCOPE=alphagenome;\
PARABRICKS_VPC_NETWORK=default;\
PARABRICKS_SUBNET=default;\
ALPHAGENOME_GCS_BUCKET=${PROJECT_ID}-alphagenome-fastq-outputs;\
AGENT_MODEL_NAME=<your-gemini-model>"
```

---

## 5. Licensing, Third-Party Terms & Disclaimers

### 5.1 Repository License
This agent's source code, orchestration logic, and infrastructure automation templates are open-sourced under the **Apache License 2.0** (see the repository root `LICENSE` file for the full text).

### 5.2 NVIDIA Clara Parabricks Container & Terms of Use
* **Software License Agreement:** NVIDIA Clara Parabricks binaries and container images (`nvcr.io/nvidia/clara/clara-parabricks`) are proprietary software governed by the **NVIDIA Software License Agreement** and Product-Specific Terms for NVIDIA AI Products.
* **Direct NGC Registry Pull:** In accordance with NVIDIA's licensing terms, this agent does **not** re-host, mirror, or redistribute proprietary Parabricks container images. All compute nodes dynamically pull containers directly from the official NVIDIA NGC registry (`nvcr.io/nvidia/clara/clara-parabricks`), where users accept the NVIDIA End User License Agreement (EULA) directly upon container download.
* **No Software Royalty (v4.0+):** Parabricks version 4.0 and higher is freely available on NVIDIA GPUs without upfront software license fees or license server requirements for research and commercial workloads. Optional paid NVIDIA AI Enterprise subscriptions provide commercial SLAs and enterprise support.
* **Benchmarking:** Any performance or runtime numbers provided in this repository are illustrative reference estimates on Google Cloud infrastructure and are not intended as competitive vendor benchmark comparisons.

### 5.3 AlphaGenome & AlphaGenome Atlas Terms
* **Research Terms:** The AlphaGenome API and AlphaGenome Atlas are provided by Google DeepMind. Access and use of AlphaGenome predictions are subject to Google DeepMind terms of use (free for non-commercial academic and scientific research; commercial research use requires dedicated enterprise agreements).
* **No ML Training or Distillation:** Outputs, annotations, and variant impact scores (AVI) generated by AlphaGenome must not be used to train, evaluate, or distill competing machine learning models.
* **API Credentials:** Users must supply their own authorized `ALPHAGENOME_API_KEY` (and optional `ALPHAGENOME_ATLAS_API_BASE`) via Google Cloud Secret Manager or environment variables.

### 5.4 Medical, Clinical & Diagnostic Regulatory Disclaimer
> **RESEARCH USE ONLY (RUO):** This agent, underlying pipelines, variant classifications, and AlphaGenome Atlas annotations are developed and provided strictly for basic, translational, and computational biology research. This software is **NOT** a Medical Device, has **NOT** been cleared, approved, or certified by the United States Food and Drug Administration (FDA), European Medicines Agency (EMA), or any other national or international regulatory authority under CLIA, CAP, or CE-IVD regulations. This software must **NOT** be used for clinical diagnosis, patient treatment, medical triage, or health decision-making.

### 5.5 Cloud Infrastructure & Cost Liability Disclaimer
This software automates the provisioning and orchestration of Google Cloud Batch GPU jobs, disks, and Storage Buckets. In accordance with Section 8 and Section 9 of the Apache License 2.0:
* The software is provided on an **"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND**.
* Users are solely and exclusively responsible for all Google Cloud billing, GPU compute spend, network egress, and API costs incurred in their own Google Cloud projects as a result of running this agent.

### 5.6 Trademark Attribution
* **NVIDIA®, Clara™, Parabricks®, CUDA®, and TensorRT™** are trademarks or registered trademarks of NVIDIA Corporation.
* **Google®, Google Cloud®, Gemini™, and AlphaGenome™** are trademarks of Google LLC and Google DeepMind.
* All other product names, logos, and brands are property of their respective owners. Nominative use of these names does not imply affiliation, sponsorship, or endorsement.
