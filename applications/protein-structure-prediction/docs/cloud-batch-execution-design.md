# Peering-Free Pipeline Execution with Cloud Batch (Phase 1 Design)

This document describes the Protein Structure Prediction **Phase 1 peering-free execution architecture** across all four Gemini Platform Pipelines (KFP v2) inference workflows (**AlphaFold 2**, **OpenFold 3**, **Boltz-2**, and **ESMFold 2 / ESMFold 2-Fast**). Phase 1 eliminates the `/18` Private Services Access (PSA) VPC peering requirement for enterprise Shared VPC customers, improves cold CPU MSA throughput by **>2x over legacy PSA** (**>10x over PSC-I**) with zero storage migration, and establishes the read-only storage and Cloud Storage (GCS) cache abstraction required for **Phase 2 Zonal Hyperdisk ML (`STORAGE_BACKEND=hyperdisk_ml`)** and full Filestore removal.

---

## 1. Problem Statement & Motivation

The Protein Structure Prediction Agent orchestrates AlphaFold 2, OpenFold 3, Boltz-2, and ESMFold 2 via **Gemini Platform Pipelines (KFP v2)**:

- **CPU MSA / Feature Generation** scans **~180–500 GiB** of flat-file genetic reference databases (`uniref90`, `mgnify`, `small_bfd`/`bfd`, `uniref30`, `pdb70`, `pdb_mmcif`, `rfam`, `rnacentral`) per cold prediction.
- **GPU Structure Prediction** loads **2–30 GiB** of model checkpoints, chemical component dictionaries (CCD / `mols`), and pre-computed MSAs/templates onto GPU nodes (`L4`, `A100`, `A100_80GB`, `RTX_PRO_6000`).

In enterprise **Shared VPC** environments, mounting Filestore NFS directly into serverless training jobs over VPC peering creates two primary adoption blockers:

1. **`/18` (16,384 IP) PSA Peering CIDR Requirement:** Serverless training jobs accessing Filestore over Private Services Access require a `/18` reserved CIDR range per region for Google-managed tenant VPC peering. Many enterprise Shared VPC host networks cannot allocate `/18` contiguous private IP blocks per region.
2. **PSC-I NFS Bottlenecks & Unconfigurable NFS Client Options:** Routing Filestore NFS over Private Service Connect Interfaces (PSC-I) avoids the `/18` peering block but introduces severe single-client NFS read bottlenecks (**>10x slower MSA** in empirical testing, ~23 MiB/s vs ~248 MiB/s tuned), relies on Preview NFS-over-PSC-I capabilities, and provides no API to tune Linux NFS client mount options (`nconnect`, `rsize`, `wsize`, `read_ahead_kb`) via the serverless training `NfsMount` specification.

---

## 2. Design Goals

1. **Eliminate `/18` PSA Peering for Pipelines:** Dispatch I/O-intensive CPU MSA (and optional AlphaFold 2 `mmseqs2` GPU MSA) jobs to **Cloud Batch** directly inside the customer's existing VPC or Shared VPC subnet (**100% GA**, private-only via Cloud NAT, Shielded VM compliant). Compiled KFP pipeline YAML contains **zero `network` fields** and **zero `nfs_mounts` entries** across all four models.
2. **Preserve the KFP v2 Control Plane & Agent Surface:** Retain Gemini Platform Pipelines (KFP v2) DAG orchestration, metadata/lineage tracking, `enable_caching=True` step caching, Cloud Run analysis/viewer integration, and all 26 ADK agent tools without breaking changes.
3. **One Clean Storage Abstraction for Phase 1 & Phase 2:**
   - **Phase 1 (`STORAGE_BACKEND=nfs`):** Keep existing Filestore `BASIC_SSD` (~$768/mo) with zero data migration, mounted read-only (`:ro`) into Cloud Batch workers using tuned Linux NFSv3 (`nconnect=7, rsize=1048576, wsize=524288, read_ahead_kb=15360`). New Shared VPC setups only require a **`/29`–`/26` Filestore-only PSA range**.
   - **Phase 2 (Roadmap — `STORAGE_BACKEND=hyperdisk_ml`):** Swap the read-only reference database mount to **Zonal Hyperdisk ML (`READ_ONLY_MANY`)** (~$304/mo vs ~$768/mo, **Zero PSA**, full Filestore removal) while keeping the worker container, GCS caches, and KFP control plane identical.
4. **NFS-Free, Peering-Free GPU Predict:** Match AlphaFold 2's proven GCS-only predict pattern across OpenFold 3 (`params_gcs_path`), Boltz-2 (`cache_gcs_path`), and ESMFold 2 (`cache_gcs_path`), staging model weights, Boltz-2 `mols.tar`, `gs://` MSAs, and OpenFold 3 matched-only `templates.tar` from GCS onto fast ephemeral NVMe/tmp storage on Gemini Platform Serverless GPU (`DWS FLEX_START` or `STANDARD`), with an optional Phase 3 path for in-VPC Cloud Batch GPU Predict.
5. **Air-Gapped Execution & Least-Privilege IAM:** Run every KFP task and GPU predict container with zero runtime PyPI, Hugging Face, or RCSB egress; keep `pipelines-sa` free of Compute Engine write permissions; isolate Cloud Batch MSA workers on a dedicated `batch-msa-sa`; and require custom alignments to use authorized `gs://` URIs in the pipeline data bucket.

---

## 3. Target Architecture Overview

```mermaid
flowchart LR
    Agent["Protein Structure Prediction ADK Agent\n(foldrun-agent-sa:\ncreates/reuses Shielded VM InstanceTemplate)"] --> KFP["Gemini Platform Pipelines\n(KFP v2 DAG + Lineage, Zero Peering)"]

    subgraph ControlPlane["Air-Gapped KFP Control Plane (Zero PSA / Zero NFS)"]
        KFP --> ConfigStep["ConfigureRun / ConfigureSeeds\n(batch-launcher, install_kfp=False)"]
        KFP --> Launcher["BatchMSALauncherOp / BatchDataPipelineOp\n(batch-launcher, SIGTERM + parent poll -> cancel)"]
        KFP --> PredictGPU["GPU Predict on Gemini Platform\n(GCS-backed, DWS FLEX_START, Zero NFS)"]
    end

    subgraph SharedVPC["Customer VPC / Shared VPC Subnet (Private-Only, Shielded VMs)"]
        Launcher -- "Batch API: create_job / poll / cancel\n(pipelines-sa, zero Compute write roles)" --> BatchMSA["Cloud Batch MSA VM (batch-msa-sa)\nCPU: n4-std-8 Gen 3/4 ladder | AF2 mmseqs2: g2-std-12 L4"]
        BatchMSA -- "Runnable[0]: host NFS read_ahead_kb=15360\nRunnable[1]: bind-mount /mnt/ref-db:ro" --> Filestore["Filestore BASIC_SSD\n(/29-/26 Filestore-only PSA)\nPhase 2: Hyperdisk ML (Zero PSA)"]
    end

    BatchMSA <--> DataGCS["GCS Pipeline Bucket ({project}-foldrun-data)\nInputs, Outputs, GCS Caches, Matched templates.tar"]
    PredictGPU <-- "google-cloud-storage transfer_manager\n(Weights, mols.tar, templates.tar, MSAs)" --> DataGCS
    PredictGPU <-- "Read-Only Weights & CCD" --> DbGCS["GCS Databases Bucket ({project}-foldrun-gdbs)\nModel Checkpoints, mols.tar, DB Backups"]
```

### Pipeline Stage Execution Matrix (Phase 1 Default)

| Pipeline Stage | Execution Plane | VPC Peering / `network` | Filestore `nfs_mounts` | Storage & Artifacts |
|---|---|---|---|---|
| `configure_seeds` / `configure_run` | Gemini Platform Pipelines (`@dsl.component`) | **None** | **None** | KFP outputs only; runs in `batch-launcher` (`install_kfp_package=False`) |
| MSA / AF2 Data Pipeline (`BatchMSALauncherOp` / `BatchDataPipelineOp`) | Lightweight KFP launcher pod → **Cloud Batch** VM in customer VPC subnet | **None** on KFP task (Cloud Batch VM runs directly in VPC subnet) | **None** on KFP task (Cloud Batch `Volume.nfs` mounts Filestore `:ro` into worker container) | Reads reference DBs strictly `:ro` via tuned NFSv3 (`nconnect=7, rsize=1M, wsize=512K, read_ahead_kb=15360`); reads/writes shared MSAs, AF2 features, and OF3 matched `templates.tar` via **GCS** |
| GPU Prediction (`Predict*` — AF2, OF3, Boltz-2, ESMFold 2) | Gemini Platform Custom Training Job (`FLEX_START` or `STANDARD`) | **None** | **None** | Downloads model weights from `GCS_DATABASES_BUCKET` + MSAs, templates, and features from GCS directly to local NVMe/ephemeral `/tmp` |

---

## 4. Empirical Benchmark Validation

All storage and execution configurations were benchmarked standalone on the parallelized OpenFold 3 CPU MSA workload:

- **Query:** `ubiquitin` (76 aa)
- **Tooling & Flags:** `HMMER 3.3.2` (`jackhmmer --noali -o /dev/null -N 1 -E 0.0001 --incE 0.0001`), cold OS page cache
- **Dataset Scanned:** **178.6 GiB** across `mgnify`, `uniref90`, and `pdb_seqres`

| Execution Path & Storage Configuration | Machine Type | `uniref90` Time | `mgnify` Time | Total Cold MSA Time | Effective Throughput | Monthly Storage Cost | PSA / Peering Requirement |
|---|---|---|---|---|---|---|---|
| Prior baseline — Gemini Platform PSC-I (untuned NFS) | `c2-standard-16` | — | — | **129.3–142.4 min** | ~23 MiB/s | $768/mo | `/29`–`/26` + PSC-I subnet |
| Prior baseline — Gemini Platform PSA (untuned NFS) | `c2-standard-16` | — | — | **24.1–27.1 min** | ~115 MiB/s | $768/mo | `/18` PSA (16,384 IPs) |
| **Phase 1 Default — Cloud Batch + Tuned NFS** (`nconnect=7, rsize=1M, wsize=512K, read_ahead_kb=15360`, solo) | **`n4-standard-8`** | 5.67 min | 12.28 min | **12.28 min** | **248.1 MiB/s** | $768/mo | **`/29`–`/26` PSA (Filestore only)** |
| Phase 1 — Cloud Batch + Tuned NFS (solo) | `n4-standard-16` | 5.76 min | 10.41 min | **10.41 min** | **292.6 MiB/s** | $768/mo | `/29`–`/26` PSA (Filestore only) |
| Phase 2 — Cloud Batch + Hyperdisk ML (`read_ahead_kb=128` default, solo) | `n4-standard-8` | 5.91 min | 12.84 min | **12.84 min** | **237.3 MiB/s** | **$304/mo** | **Zero PSA** |
| Phase 2 — Cloud Batch + Hyperdisk ML (`read_ahead_kb=4096`, solo) | `n4-standard-16` | 4.04 min | 10.37 min | **10.37 min** | **293.7 MiB/s** | **$304/mo** | **Zero PSA** |
| Phase 2 — Cloud Batch + Hyperdisk ML (`read_ahead_kb=4096`, **2x concurrent VMs**) | 2 × `n4-standard-8` | 4.16 / 4.23 min | 7.29 / 9.59 min | **7.29 / 9.59 min** | **417.8 / 317.7 MiB/s** (~735 MiB/s combined) | **$304/mo** | **Zero PSA** |

**GCS → Hyperdisk ML Hydration Benchmark (Phase 2 Reference):**
- Hydrating **178.6 GiB** of genetic databases from Cloud Storage onto Zonal Hyperdisk ML on a `c4-standard-16` VM completed in **310 seconds (5.17 min)** at **~625 MiB/s** sustained throughput.

### Key Benchmark Takeaways

- **2.1x faster than legacy PSA (and >10x faster than PSC-I) with half the vCPUs:** Moving CPU MSA from untuned Gemini Platform PSA (`c2-standard-16`, 24.1–27.1 min) to tuned NFSv3 on Cloud Batch (`n4-standard-8`, 12.28 min) cuts cold MSA latency in half while reducing the MSA VM hourly list rate from ~$0.68/hr to ~$0.36/hr (`n4-standard-8` on-demand).
- **Why `nconnect=7` + `read_ahead_kb=15360` matters:** Untuned Linux NFSv3 opens a single TCP connection with a small 128 KiB BDI read-ahead window, starving Filestore `BASIC_SSD`'s ~1,200 MiB/s read ceiling. Parallelizing TCP transport (`nconnect=7`), maximizing RPC payload size (`rsize=1048576, wsize=524288`), and widening sequential read-ahead (`read_ahead_kb=15360`) unlocks **248–293 MiB/s** per VM.
- **Seamless bridge to Phase 2:** Single-VM tuned NFS performance on `n4-standard-8` (12.28 min) matches single-VM Hyperdisk ML (12.84 min), letting teams eliminate `/18` PSA immediately in Phase 1 before Phase 2 removes Filestore entirely to unlock ~$464/mo savings ($304/mo vs $768/mo) and ~735 MiB/s multi-VM scaling.

---

## 5. Phase 1 Detailed Design

### 5.1 Configuration Surface

All storage and Cloud Batch parameters are validated eagerly in `CoreConfig._validate()` and propagated into pipeline compilation environments:

| Environment Variable | Default | Allowed Values | Behavior |
|---|---|---|---|
| `STORAGE_BACKEND` | `nfs` | `nfs` *(Phase 2: `hyperdisk_ml`)* | Reference database storage backend seam. Keeps `FILESTORE_ID` required when `nfs`. |
| `NFS_MOUNT_OPTIONS` | `vers=3,nconnect=7,rsize=1048576,wsize=524288,hard,timeo=600,retrans=3` | Strict token allowlist (`^[a-zA-Z0-9_=.-]+$`, `rw` forbidden; `ro,nosuid,nodev` enforced) | Applied at initial Cloud Batch `Volume.nfs` mount time. |
| `NFS_READ_AHEAD_KB` | `15360` | Integer `128`–`65536` | Written to `/sys/class/bdi/<dev>/read_ahead_kb` by host `Runnable[0]`. |
| `BATCH_LAUNCHER_IMAGE` | `""` *(set by CI/CD)* | Artifact Registry URI | Required air-gapped `batch-launcher` image (`install_kfp_package=False`). |
| `BATCH_CONTAINER_IMAGE` | `projects/debian-cloud/global/images/family/debian-12` | GCE image family or image URI | Base VM OS image for Cloud Batch container MSA VMs. Defaults to standard `projects/debian-cloud` (org-policy compliant); optional override for `projects/batch-custom-image/global/images/family/batch-debian-12-official` or a custom pre-baked image. |
| `SUBNET_ID` | `""` *(auto-discovered)* | Subnet name or full resource path | Optional explicit subnet override for Shared VPC / multi-subnet networks. |

---

### 5.2 Tuned NFSv3 Two-Runnable Cloud Batch Worker & `batch-runner`

Linux NFSv3 **ignores `nconnect=` during `mount -o remount`** — `nconnect=7` must be supplied at initial mount time, while BDI read-ahead is configured via sysfs after the mount is active. The Cloud Batch `TaskSpec` therefore combines Cloud Batch's native `Volume.nfs.mount_options` with a two-runnable execution pattern:

1. **Cloud Batch `Volume.nfs` Mount:**
   - Mounts `filestore_ip:/<nfs_share>` at `<nfs_mount>` on the host VM with `mount_options = parse_nfs_mount_options(NFS_MOUNT_OPTIONS)` (default: `vers=3,nconnect=7,rsize=1048576,wsize=524288,hard,timeo=600,retrans=3`). Every token is validated against `^[a-zA-Z0-9_=.-]+$` to prevent option injection.
2. **`Runnable[0]` — Host NFS Read-Ahead Tuning Script (`build_nfs_tune_script`):**
   - Runs directly on the host VM immediately after Cloud Batch mounts the NFS volume.
   - Verifies `mountpoint -q "<nfs_mount>"`, resolves the BDI device ID via `mountpoint -d "<nfs_mount>"`, writes `NFS_READ_AHEAD_KB` (default `15360`) to `/sys/class/bdi/${DEV_ID}/read_ahead_kb`, and logs the effective `findmnt` mount options and verified `read_ahead_kb` value to Cloud Logging (`[batch-nfs-tune] ...`).
3. **`Runnable[1]` — Unprivileged Worker Container (`:ro` Reference DB Mount):**
   - Runs the model's component image (`alphafold-components`, `openfold3-components`, `boltz2-components`, or `esmfold2-components`) with the Filestore share bind-mounted strictly **read-only**:
     ```text
     volumes: ["<nfs_mount>:/mnt/ref-db:ro"]
     entrypoint: "python3"
     commands: ["-m", "batch_runner.cli", "--mode", "<msa|af2>", "--request-gcs-uri", "gs://..."]
     ```
   - All scratch directories, FASTA inputs, `.sto`/`.a3m` intermediate alignments, and `templates.tar` archives are written locally under `/tmp`, making the worker contract **100% identical to Phase 2 Zonal Hyperdisk ML (`READ_ONLY_MANY`)**.

#### Single-Source `batch-runner` Package (Python 3.11–3.14)

The four component containers ship different Python minor versions (`alphafold-components` = 3.11, `boltz2-components` and `esmfold2-components` = 3.12, `foldrun-agent` / `batch-launcher` = 3.13, `openfold3-components` = 3.14). The project maintains a single shared package at `foldrun-agent/packages/batch-runner/` copied onto `PYTHONPATH` in all four component Dockerfiles:

- Zero runtime dependencies beyond Python stdlib + `google-cloud-storage>=3.0.0` (with `pyyaml` lazy-imported only for Boltz-2 YAML handling).
- Enforces Python 3.11 syntax compatibility (no PEP 695 syntax or Python 3.12+-only stdlib APIs) and implements `safe_extract_tar()` validating every `TarInfo` member (rejecting absolute paths, `..` traversal, symlinks, hardlinks, and device/FIFO nodes via `os.path.commonpath`, plus `filter="data"` on Python 3.12+).
- Preserves exact bioinformatics parity across all four models: DB-size-weighted `resolve_hmmer_cpus()` across `ThreadPoolExecutor(max_workers=min(2, len(jobs)))`, tuned `jackhmmer`/`nhmmer` flags, `#=GC RF`-validated `combined.a3m` capped at 16,384 unique sequences, and pre-populated `gs://` custom MSA/template preservation.

---

### 5.3 VM Image, Boot Disks, CPU Ladders & AF2 `mmseqs2` GPU on Cloud Batch

| Workload | OS Image Family | Machine Policy / Flexibility Ladder | Boot Disk | Shielded VM / Scheduling |
|---|---|---|---|---|
| **CPU MSA** (OF3, Boltz-2, ESMFold 2, AF2 `jackhmmer`) | `projects/debian-cloud/global/images/family/debian-12` *(optional override: `BATCH_CONTAINER_IMAGE`)* | `n4-standard-8` (`n4`/`n4d` → `c4`/`c4d` → `c3`/`c3d`) or `n4-standard-16` ladder via `InstanceFlexibilityPolicy` | `150 GB` `hyperdisk-balanced` (auto-selected by `resolve_boot_disk_type()`) | `enable_vtpm=True`, `enable_integrity_monitoring=True`, `enable_secure_boot=True` |
| **GPU MSA** (AF2 `msa_method="mmseqs2"`) | `projects/debian-cloud/global/images/family/debian-12` *(optional override: `BATCH_CONTAINER_IMAGE`)* | Fixed `g2-standard-12` (bundles 1x NVIDIA L4 natively — no duplicate `guest_accelerators`; no `InstanceFlexibilityPolicy`) | `200 GB` `pd-balanced` (G2 rejects Hyperdisk; 200 GB fits unpacked image + NVIDIA drivers + scratch) | `install_gpu_drivers=True`, `on_host_maintenance="TERMINATE"`, `FLEX_START` (`DELETE`, `NO_RESERVATION`, `max_run_duration`) when enabled; `enable_vtpm=True`, `enable_integrity_monitoring=True`, **`enable_secure_boot=False`** |

**Important Live-Verified Operational Notes:**
- **Org-Policy-Friendly Default Debian 12 Image (`projects/debian-cloud/global/images/family/debian-12`):** Using standard `projects/debian-cloud` avoids `constraints/compute.trustedImageProjects` org-policy exceptions in enterprise Shared VPC projects (**zero exception needed for `projects/batch-custom-image`**). Cloud Batch automatically installs `nfs-common`, `docker-ce`, and `docker-credential-gcr` on boot (~30s), while supporting full Shielded VM protections, host `Runnable.Script` (`Runnable[0]`), tuned NFSv3 (`nconnect=7`, `read_ahead_kb=15360`), and `:ro` container bind-mounts (`Runnable[1]`). Customers who explicitly permit `projects/batch-custom-image` or maintain a custom pre-baked image can optionally set `BATCH_CONTAINER_IMAGE=projects/batch-custom-image/global/images/family/batch-debian-12-official` (or their custom image URI) to save ~30s boot time. *(Note: `batch-cos-stable-official` is not used because Container-Optimized OS does not support host `Runnable.Script`.)*
- **GPU Secure Boot (`enable_secure_boot=False`):** On Debian 12 GPU VMs, Cloud Batch's `install_gpu_drivers=True` builds and loads unsigned NVIDIA kernel modules that UEFI Secure Boot rejects (`Key was rejected by service`). CPU templates keep `enable_secure_boot=True`; GPU templates (`accelerator_count > 0`) disable only Secure Boot while preserving vTPM and Integrity Monitoring.
- **Template Isolation:** Template names and hashes incorporate boot disk size, source image (`BATCH_CONTAINER_IMAGE`), accelerator configuration, and `FLEX_START` scheduling so 50 GB database-download templates, 150 GB CPU MSA templates, and 200 GB GPU `mmseqs2` templates never collide.

---

### 5.4 Air-Gapped KFP Launcher (`batch-launcher`), Caching & Cancellation Safety

- **Dedicated Minimal Launcher Image (`src/batch-launcher/`):** Built from `python:3.13-slim` with non-root `appuser`, hash-pinned `requirements.lock` (`--require-hashes`, zero unignored OSV findings), pre-baking `kfp>=2.16.1`, `google-cloud-batch>=0.22.5`, `google-cloud-compute>=1.19.0`, `google-cloud-storage>=3.0.0`, `google-cloud-logging>=3.12.0,<4.0.0`, and `pyyaml>=6.0.2`.
- **100% Air-Gapped KFP DAG:** `BatchMSALauncherOp`, `BatchDataPipelineOp`, `configure_seeds`, and AF2 `configure_run` all execute inside `BATCH_LAUNCHER_IMAGE` with `install_kfp_package=False`. Together with `kfp>=2.16.1` baked into `openfold3-components`, all four pipelines run with zero runtime PyPI, Hugging Face, or RCSB downloads.
- **Preserving KFP `enable_caching=True`:** Neither per-run timestamps nor random UUIDs nor `pipeline_root` are passed as KFP component inputs. Instead, `batch_request.json` and `batch_response.json` are staged in GCS beside the component's own KFP output artifact URI, and the RFC-1035 Cloud Batch `job_id` (`psp-msa-<model>-<hex>`) is generated inside the launcher body at runtime.
- **Two-Layer Cancellation Safety (Preserving `enable_caching=True`):**
  - **Layer 1 — PID-1 `exec python3` `SIGTERM` / `SIGINT` Forwarding:** Component entrypoints invoke `exec python3` so Python runs as PID 1 inside the KFP container (ensuring container-level `SIGTERM` signals reach the launcher directly rather than being absorbed by a wrapper shell). When running on the main thread, the launcher registers `SIGTERM` and `SIGINT` handlers that **only set a `threading.Event`** (`cancel_event.set()`) — avoiding unsafe gRPC calls inside Python signal handlers — and immediately wake `cancel_event.wait(timeout=interval)`.
  - **Layer 2 — Poll-Loop Parent `PipelineJob` Cancellation Detection:** During each polling interval (`15s → 30s`), the launcher also checks the parent Gemini Platform `PipelineJob` state via the Gemini Platform REST API using the `roles/aiplatform.user` permission already granted to `pipelines-sa` (zero additional IAM roles and zero per-run KFP inputs, preserving `enable_caching=True`). If the parent pipeline enters `PIPELINE_STATE_CANCELLING` or `PIPELINE_STATE_CANCELLED` (or if Layer 1 sets `cancel_event`), the launcher invokes `BatchServiceClient.cancel_job(CancelJobRequest(name=job_name))` on the main thread (reinforced by a `finally:` safety net for any non-terminal job) and transitions the Cloud Batch VM to `CANCELLED` / `DELETION_IN_PROGRESS` within ~15s, preventing orphaned VMs even when managed pipeline runtimes do not forward `SIGTERM` immediately.
  - On `FAILED` or aborted job states, the launcher tails the last ~30 lines from Cloud Logging using `logName="projects/{project}/logs/batch_task_logs" AND labels.job_uid="{job.uid}"` and raises a diagnostic `RuntimeError`.

---

### 5.5 Pure GCS Cross-Model Caches & Core-Mode Isolation

All persistent caches live in the pipeline bucket **`GCS_BUCKET_NAME`** (`{project}-foldrun-data`) — **never** in the immutable `GCS_DATABASES_BUCKET` (`prevent_destroy = true`, read-only for `pipelines-sa`):

| Cache | Canonical GCS Path (`gs://{GCS_BUCKET_NAME}/...`) | Canonical Filenames | Notes |
|---|---|---|---|
| **Shared Protein MSA & Templates** (AF2, OF3, Boltz-2, ESMFold 2) | `caches/shared_msas_cache/protein_{sha256}/` | `uniref90_hits.sto`, `mgnify_hits.sto`, `combined.a3m`, `pdb_seqres.sto` | Keyed by `sha256(sequence.strip().upper())`. Preserves exact basenames required by OF3 `MSASettings.max_seq_counts` and AF2 `alphafold_utils.py`. |
| **OF3 RNA MSA** | `caches/of3_msas_cache/rna_{sha256}/` | `rfam_hits.sto`, `rnacentral_hits.sto` | Generated by parallel `nhmmer` (`rnacentral` + `rfam`). |
| **AF2 Full Features** | `caches/af2_features_cache/{preset}_{sha256}/` | `features.pkl`, `metadata.json` | Keyed by `{preset}_{sha256(json(sequences, max_template_date, preset, use_small_bfd, msa_method))}`. |

**Concurrency, Lazy Reuse & Isolation Guarantees:**
- **Lock-Free Atomic Promotion (`if_generation_match=0`):** `upload_file_atomic()` rejects 0-byte files and uploads with `if_generation_match=0`, treating HTTP 412 `PreconditionFailed` as a benign concurrent-writer race rather than an error. Readers verify `size > 0` before accepting a cache hit.
- **Cross-Model Lazy `combined.a3m` Derivation:** If Boltz-2 or ESMFold 2 requests `combined.a3m` for a sequence previously computed by OpenFold 3 or AlphaFold 2, `msa_runner` downloads the cached `uniref90_hits.sto` and `mgnify_hits.sto`, builds `#=GC RF`-validated `combined.a3m` (capped at 16,384 unique sequences) in ~1 second without running `jackhmmer`, and atomically promotes it to GCS.
- **AF2 Feature Cache Fast-Path (<10s):** Before booting a Cloud Batch VM, `BatchDataPipelineOp` checks `gs://{GCS_BUCKET_NAME}/caches/af2_features_cache/{cache_key}/{features.pkl,metadata.json}`. On a hit, it performs a server-side GCS `copy_blob` directly to `features.uri` and completes without launching any VM. On a miss, `af2_runner` pre-hydrates any cached per-chain `uniref90_hits.sto` / `mgnify_hits.sto` from GCS into `/tmp/shared_msas_cache/`, runs `alphafold_utils.run_data_pipeline()` unchanged, and promotes newly generated `.sto` files and `features.pkl` back to GCS.
- **Strict Core-Mode Isolation:** When full reference databases (`uniref90`, `mgnify`) are absent on Filestore (e.g., `DOWNLOAD_MODE=core` or while downloads are still in progress), single-sequence fallbacks are **never** uploaded to `caches/shared_msas_cache/` or `caches/af2_features_cache/`. OF3 writes single-sequence `.sto` stubs under per-run `{task_dir_uri}/core_msas/protein_{sha256}/uniref90_hits.sto`, while Boltz-2 and ESMFold 2 emit `msa: "empty"`.

---

### 5.6 NFS-Free, Peering-Free GPU Predict

All four GPU prediction components stage weights, alignments, and templates directly from GCS (`params_gcs_path` for OF3, `cache_gcs_path` for Boltz-2 and ESMFold 2, `model_params_gcs_location` for AF2) into per-invocation ephemeral temporary directories without mounting Filestore or peering to a VPC:

| Model | `GCS_DATABASES_BUCKET` Weight URI | Runtime Staging & Air-Gap Behavior |
|---|---|---|
| **AlphaFold 2** | `gs://{GCS_DATABASES_BUCKET}/alphafold2` *(appends `/params`)* | Already 100% GCS-only and peering-free; unchanged downstream `model_predict`, `foldrun-analysis-job`, and `foldrun-viewer`. |
| **OpenFold 3** | `gs://{GCS_DATABASES_BUCKET}/of3/params/of3-ob-2025-06-30-174k.pt` | Downloads checkpoint `.pt` to `/tmp/of3_weights/`; downloads `gs://` MSAs into `/tmp/of3_msas/{hash}/{canonical_basename}` (preserving exact basenames required by `MSASettings.max_seq_counts`); downloads & safely untars matched-only `templates.tar` (up to 500 unique matched PDB IDs parsed from `pdb_seqres.sto` in hit order by `msa_runner`) into `/tmp/mmcif_files`. **0-matched-templates guard:** even when a de novo protein matches 0 templates, creates empty `/tmp/mmcif_files` with `fetch_missing_structures=False` to guarantee zero RCSB egress. |
| **Boltz-2** | `gs://{GCS_DATABASES_BUCKET}/boltz2/cache` | Downloads `boltz2_conf.ckpt` (required) + `boltz2_aff.ckpt` (optional) and `gs://` `.a3m` MSAs. **Fast `mols.tar` + `mols/` fallback:** `databases.yaml` now retains `mols.tar` on fresh downloads so `predict_boltz2` downloads and safely untars `mols.tar` (~150 MB) in ~2s; on existing deployments lacking `mols.tar`, automatically logs an informational hint (`--steps data --db boltz2_cache --force`) and falls back to parallel `transfer_manager.download_many_to_path` (`max_workers=32`) on `mols/` without double-nesting directories, keeping `pipelines-sa` strictly read-only on `databases_bucket`. |
| **ESMFold 2 / ESMFold 2-Fast** | `gs://{GCS_DATABASES_BUCKET}/esmfold2/{fast,full}` | Downloads safetensors shards, tokenizer files, and `ccd.pkl` in parallel via `transfer_manager` (`max_workers=16`) into `/tmp/esmfold2_cache`, plus `gs://` `combined.a3m` when `use_msa=True`. Single-sequence `esmfold2_fast` skips Filestore discovery and Compute Engine template preparation entirely. |

---

## 6. Least-Privilege IAM & Enterprise Shared VPC Security

### Service Account Privilege Separation

To avoid granting Compute Engine write roles (`roles/compute.instanceAdmin.v1`) to pipeline worker pods, the architecture splits GCE `InstanceTemplate` lifecycle from Cloud Batch job submission:

| Service Account | Responsibility in Phase 1 | Added / Key IAM Permissions |
|---|---|---|
| **`foldrun-agent-sa`** | Resolves VPC/subnet and creates or reuses the Shielded VM GCE `InstanceTemplate` at pipeline submission time (**outside** `GLOBAL_COMPILE_LOCK` to avoid blocking concurrent compilations), passing `BATCH_INSTANCE_TEMPLATE_URL` into the compile environment. | **Added:** `roles/iam.serviceAccountUser` on `batch-msa-sa`. Already holds `roles/compute.instanceAdmin.v1` and `roles/compute.viewer` (no new broad roles required). |
| **`pipelines-sa`** | Runs KFP launcher pods (`BatchMSALauncherOp`, `BatchDataPipelineOp`) and GCS-backed GPU Predict pods. Submits, polls, cancels Cloud Batch jobs, reads templates/logs, and stages GCS artifacts. | **Added:** `roles/batch.jobsEditor`, `roles/compute.viewer` (read-only), and `roles/iam.serviceAccountUser` strictly on `batch-msa-sa`. **Zero Compute Engine write roles and zero transitive write access to `databases_bucket`.** Already holds `roles/logging.viewer`, `roles/storage.objectUser` on `foldrun_bucket`, and `roles/storage.objectViewer` on `databases_bucket`. |
| **`batch-msa-sa`** | Dedicated identity of Cloud Batch MSA / AF2 data-pipeline worker VMs executing `Runnable[0]` and `Runnable[1]`. Pulls component images, mounts Filestore read-only (`ro,nosuid,nodev,noexec`), runs `Runnable[1]` unprivileged (`--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`, matching the ML component images' baked `USER appuser` UID/GID `10001`), and writes scratch outputs and text MSA caches. | **New SA:** `roles/batch.agentReporter`, `roles/logging.logWriter`, `roles/artifactregistry.reader` on `foldrun_repo`, `roles/storage.objectViewer` + `roles/storage.legacyBucketReader` on `foldrun_bucket`, IAM-conditioned `roles/storage.objectUser` strictly on `batch_msa_jobs/`, and IAM-conditioned `roles/storage.objectCreator` strictly on `caches/shared_msas_cache/` and `caches/of3_msas_cache/` (write-once text MSA cache immutability; AF2 feature pickles under `caches/af2_features_cache/` are promoted exclusively by `pipelines-sa` post-audit). **Zero write access to `pipeline_runs/`, `caches/af2_features_cache/`, or `databases_bucket`.** |
| **`batch-compute-sa`** | Reserved strictly for `foldrun-agent-sa`-launched database download and conversion jobs. | Unchanged (`roles/batch.agentReporter`, `roles/logging.logWriter`, `roles/storage.bucketViewer`, `roles/storage.objectUser` on `databases_bucket`). **Zero access to `foldrun_bucket` or `foldrun_repo`.** |

### Shared VPC & Organization Policy Checklist

- **PSA CIDR Sizing:** Pipeline tasks no longer attach to a VPC or mount NFS, eliminating the `/18` PSA allocation. New Shared VPC deployments only need a **`/29`–`/26` Filestore-only PSA range**. Terraform keeps `variable "peering_cidr"` default `"10.1.0.0/16"` unchanged so existing standalone VPC Terraform states do not recreate peering ranges.
- **No External IPs (`constraints/compute.vmExternalIpAccess`):** Cloud Batch VMs run strictly on private RFC 1918 subnet IPs; outbound registry/API traffic uses Private Google Access and Cloud NAT.
- **Trusted Image Projects (`constraints/compute.trustedImageProjects`):** Both container MSA VMs and database download VMs default to standard `projects/debian-cloud` (`debian-12`), requiring **zero exception for `projects/batch-custom-image`**. Organizations opting into `BATCH_CONTAINER_IMAGE=projects/batch-custom-image/global/images/family/batch-debian-12-official` (or a custom pre-baked image) should allowlist that image project.
- **Non-Root Containers Everywhere:** All 8 container images in the Protein Structure Prediction stack default to non-root users (`USER appuser` at UID/GID `10001` across all 4 GPU ML component images — avoiding Ubuntu 24.04's built-in UID `1000` user — and `USER appuser`/`foldrun` across `batch-launcher`, viewer, analysis job, and agent). Installed code and Python environments remain immutable `root:root` read-only with writable caches redirected to `/tmp` or `/home/appuser`, and Cloud Batch explicitly enforces `--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`.
- **Shielded VMs (`constraints/compute.requireShieldedVm`):** All CPU MSA templates enable vTPM, Integrity Monitoring, and Secure Boot. Optional AF2 `mmseqs2` GPU templates enable vTPM and Integrity Monitoring with `enable_secure_boot=False` to permit `install_gpu_drivers=True` NVIDIA kernel modules.

---

## 7. Operational Upgrade, Rollback & Roadmap

### Upgrading an Existing Deployment

1. **Apply Terraform IAM updates first** (provisions `batch-msa-sa` and grants `pipelines-sa` / `foldrun-agent-sa` permissions without modifying existing Filestore or VPC peering state):
   ```bash
   cd applications/protein-structure-prediction
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps infra
   ```
2. **Build and deploy all container images (including `batch-launcher`) and the Agent Runtime:**
   ```bash
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build
   ```
3. **Normalize permissions on pre-existing Filestore reference databases (one-time for AlphaFold 2 upgrades):**
   Upstream `pdb70` and `uniref30` archives ship with restrictive `0600` permissions owned by upstream numeric UIDs. Because Cloud Batch MSA/AF2 worker containers run unprivileged (`--user 10001:10001 --cap-drop=ALL`), existing Filestore deployments upgrading in place should run a one-time ~15-second permission normalization job (fresh downloads normalize permissions automatically):
   ```bash
   cd foldrun-agent && uv run python scripts/setup_data.py --fix-permissions
   ```
4. *(Optional)* **Refresh Boltz-2 cache to materialize `mols.tar` for ~2s GPU startup:**
   ```bash
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps data --db boltz2_cache --force
   ```

### Rolling Back a Deployment

To revert to a prior release, pin `--image-tag` to the previous container release tag (or check out the prior Git commit) and re-run `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --image-tag <prior-tag>`.

### Multi-Phase Evolution Roadmap

| Phase | Storage Backend (`STORAGE_BACKEND`) | MSA Execution | GPU Predict Execution | Est. Monthly Reference DB Storage | PSA Peering Needed |
|---|---|---|---|---|---|
| **Phase 1 (Current)** | `nfs` (Filestore `BASIC_SSD`, tuned NFSv3 `:ro`) | Cloud Batch (`n4-standard-8` ladder; AF2 `mmseqs2` on `g2-standard-12` L4) | Gemini Platform Serverless GPU (GCS-backed, DWS `FLEX_START`) | ~$768/mo (zero migration) | `/29`–`/26` (Filestore only) |
| **Phase 2 (Planned)** | `hyperdisk_ml` (Zonal Hyperdisk ML `READ_ONLY_MANY` hydrated from GCS in ~5.2 min @ ~625 MiB/s) | Cloud Batch (identical worker container & GCS caches; ~735 MiB/s across 2x concurrent VMs) | Gemini Platform Serverless GPU (GCS-backed, DWS `FLEX_START`) | **~$304/mo** (-60%, Filestore removed) | **Zero PSA** |
| **Phase 3 (Optional)** | `hyperdisk_ml` | Cloud Batch | Optional Cloud Batch GPU execution for customers requiring in-VPC GPU Predict | ~$304/mo | **Zero PSA** |
