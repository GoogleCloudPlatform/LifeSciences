# Peering-Free Pipeline Execution with Cloud Batch & Zonal Hyperdisk ML (Phase 2 Architecture)

This document describes the Protein Structure Prediction **Phase 2 peering-free, Zero-Filestore / Zero-PSA execution architecture** across all four Gemini Platform Pipelines (KFP v2) inference workflows (**AlphaFold 2**, **OpenFold 3**, **Boltz-2**, and **ESMFold 2 / ESMFold 2-Fast**). Phase 2 replaces Filestore NFS and all Private Services Access (PSA) VPC peering with **Zonal Hyperdisk ML (`READ_ONLY_MANY`)** hydrated from Cloud Storage (GCS), cutting always-on reference database storage cost by ~60% (**~$304/mo** vs ~$768/mo), delivering up to **~735 MiB/s** concurrent multi-VM read throughput (`read_ahead_kb=4096`), and eliminating **100% of VPC peering / PSA CIDR requirements**.

---

## 1. Problem Statement & Motivation

The Protein Structure Prediction Agent orchestrates AlphaFold 2, OpenFold 3, Boltz-2, and ESMFold 2 via **Gemini Platform Pipelines (KFP v2)**:

- **CPU MSA / Feature Generation** scans **~180–500 GiB** of flat-file genetic reference databases (`uniref90`, `mgnify`, `small_bfd`/`bfd`, `uniref30`, `pdb70`, `pdb_mmcif`, `rfam`, `rnacentral`) per cold prediction.
- **GPU Structure Prediction** loads **2–30 GiB** of model checkpoints, chemical component dictionaries (CCD / `mols`), and pre-computed MSAs/templates onto GPU nodes (`L4`, `A100`, `A100_80GB`, `RTX_PRO_6000`).

Legacy NFS-over-peering architectures created three adoption blockers in enterprise **Shared VPC** environments:

1. **VPC PSA Peering Allocation Overhead:** Serverless training jobs mounting NFS over Private Services Access required a `/18` (16,384 IP) regional CIDR block, and even Filestore-only PSA required allocating a dedicated peered IP range and managing `servicenetworking.googleapis.com` peering connections on enterprise Shared VPC host networks.
2. **PSC-I NFS Bottlenecks:** Routing NFS over Private Service Connect Interfaces (PSC-I) avoided the `/18` peering block but introduced severe single-client NFS read bottlenecks (**>10x slower MSA**, ~23 MiB/s vs ~294–418 MiB/s on tuned Hyperdisk ML).
3. **High Always-On Storage Cost (~$768/mo):** Provisioning a 2.5 TiB SSD Filestore instance solely for read-mostly genetic reference databases dominated fixed monthly infrastructure spend.

---

## 2. Design Goals

1. **Zero Filestore & Zero PSA Peering:** Eliminate Filestore instances, `file.googleapis.com`, `servicenetworking.googleapis.com`, VPC peering ranges, and `roles/file.viewer`. Dispatch I/O-intensive CPU MSA (and optional AlphaFold 2 `mmseqs2` GPU MSA) jobs to **Cloud Batch** directly inside the customer's existing VPC or Shared VPC subnet (**100% GA**, private-only via Cloud NAT, Shielded VM compliant). Compiled KFP pipeline YAML contains **zero `network` fields** and **zero NFS mounts** across all four models.
2. **Blue/Green Zonal Hyperdisk ML (`READ_ONLY_MANY`):** Hydrate manifest-defined MSA/template reference databases from the canonical GCS databases bucket (`{project}-foldrun-gdbs`) onto versioned zonal `hyperdisk-ml` disks (`psp-ref-db-<YYYYMMDD-HHMMSS>`, default **`2,000 GiB` + `1,200 MiB/s`**, **~$304/mo**), irreversibly sealed to `READ_ONLY_MANY` for concurrent multi-VM attachment.
3. **Preserve the KFP v2 Control Plane & Worker Container Contract:** Retain Gemini Platform Pipelines (KFP v2) DAG orchestration, metadata/lineage tracking, `enable_caching=True` step caching, Cloud Run analysis/viewer integration, unprivileged worker containers (`/mnt/ref-db:ro`, `--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`), and GCS cross-model caches (`caches/shared_msas_cache/`, `caches/of3_msas_cache/`, `caches/af2_features_cache/`).
4. **Peering-Free GCS-Backed GPU Predict:** Stage model weights, Boltz-2 `mols.tar`, `gs://` MSAs, and OpenFold 3 matched-only `templates.tar` from GCS onto fast ephemeral NVMe/tmp storage on Gemini Platform Serverless GPU (`DWS FLEX_START` or `STANDARD`), with an optional Phase 3 path for in-VPC Cloud Batch GPU Predict.
5. **Air-Gapped Execution, Diskless Core Mode & Least-Privilege IAM:** Run every KFP task and GPU predict container with zero runtime PyPI, Hugging Face, or RCSB egress; support explicit `ALLOW_DISKLESS_CORE_MODE=true` opt-in for `$0/mo` weights-only deployments; keep `pipelines-sa` free of Compute Engine write permissions; and isolate Cloud Batch MSA workers on a dedicated `batch-msa-sa`.

---

## 3. Target Architecture Overview

```mermaid
flowchart LR
    subgraph Setup["Data Ingestion & Blue/Green Hydration (Zero Filestore / Zero PSA)"]
        DL["--steps data / convert\n(Parallel Cloud Batch + Ephemeral Scratch\n-> gs://{databases_bucket})"] --> DbGCS
        DbGCS["GCS Databases Bucket\n({project}-foldrun-gdbs)\nCanonical Source of Truth\n(MSA DBs + GPU Weights)"] -- "c4-standard-16 (~625 MiB/s)\nmkfs.ext4 -m 0 + rsync + e2fsck" --> Hydrate["--steps hydrate\n(1. Create READ_WRITE_SINGLE\n2. Sync MSA/Template DBs\n3. Seal -> READ_ONLY_MANY\n4. Label active + prune retired)"]
        Hydrate --> HDML["Zonal Hyperdisk ML\n(psp-ref-db-<ts>)\n2,000 GiB, 1,200 MiB/s\nREAD_ONLY_MANY (~$304/mo)"]
    end

    Agent["Protein Structure Prediction ADK Agent\n(foldrun-agent-sa:\ndiscovers active Hyperdisk ML,\ncreates/reuses Shielded InstanceTemplate)"] --> KFP["Gemini Platform Pipelines\n(KFP v2 DAG + Lineage, Zero PSA)"]

    subgraph ControlPlane["Air-Gapped KFP Control Plane (Zero PSA)"]
        KFP --> ConfigStep["ConfigureRun / ConfigureSeeds\n(batch-launcher, install_kfp=False)"]
        KFP --> Launcher["BatchMSALauncherOp / BatchDataPipelineOp\n(batch-launcher, SIGTERM + parent poll -> cancel)"]
        KFP --> PredictGPU["GPU Predict on Gemini Platform\n(GCS-backed, DWS FLEX_START)"]
    end

    subgraph SharedVPC["Customer VPC / Shared VPC Subnet (Private-Only, Zero PSA Peering)"]
        Launcher -- "Batch API: create_job / poll / cancel\n(pipelines-sa, zero Compute write roles)" --> BatchMSA["Cloud Batch MSA VM (batch-msa-sa)\nGen 3/4 CPU ladder | AF2 mmseqs2: g2-std-12 L4\nRunnable[0]: tune read_ahead_kb=4096\nRunnable[1]: /mnt/disks/ref-db:/mnt/ref-db:ro"]
        BatchMSA -- "Attached Disk (mode=READ_ONLY)\nro,noload,nosuid,nodev,noexec" --> HDML
    end

    BatchMSA <--> DataGCS["GCS Pipeline Bucket ({project}-foldrun-data)\nInputs, Outputs, GCS Caches, Matched templates.tar"]
    PredictGPU <-- "google-cloud-storage transfer_manager" --> DataGCS
    PredictGPU <-- "Read-Only Weights & CCD" --> DbGCS
```

### Pipeline Stage Execution Matrix (Phase 2 Default)

| Pipeline Stage | Execution Plane | VPC Peering / PSA | Storage & Artifacts |
|---|---|---|---|
| `configure_seeds` / `configure_run` | Gemini Platform Pipelines (`@dsl.component`) | **Zero PSA** | KFP outputs only; runs in `batch-launcher` (`install_kfp_package=False`) |
| MSA / AF2 Data Pipeline (`BatchMSALauncherOp` / `BatchDataPipelineOp`) | Lightweight KFP launcher pod → **Cloud Batch** VM in customer VPC subnet | **Zero PSA** (Cloud Batch VM runs directly in VPC/Shared VPC subnet) | Attaches Zonal Hyperdisk ML (`READ_ONLY_MANY`) via Cloud Batch `Volume(device_name="ref-db", mount_options=["ro", "noload", "nosuid", "nodev", "noexec"])`, tuned to `read_ahead_kb=4096`, bind-mounted `:ro` at `/mnt/ref-db`; reads/writes shared MSAs, AF2 features, and OF3 matched `templates.tar` via **GCS** |
| GPU Prediction (`Predict*` — AF2, OF3, Boltz-2, ESMFold 2) | Gemini Platform Custom Training Job (`FLEX_START` or `STANDARD`) | **Zero PSA** | Downloads model weights from `GCS_DATABASES_BUCKET` + MSAs, templates, and features from GCS directly to local NVMe/ephemeral `/tmp` |

---

## 4. Empirical Benchmark Validation

All storage and execution configurations were benchmarked standalone on the parallelized OpenFold 3 CPU MSA workload:

- **Query:** `ubiquitin` (76 aa)
- **Tooling & Flags:** `HMMER 3.3.2` (`jackhmmer --noali -o /dev/null -N 1 -E 0.0001 --incE 0.0001`), cold OS page cache
- **Dataset Scanned:** **178.6 GiB** across `mgnify`, `uniref90`, and `pdb_seqres`

| Execution Path & Storage Configuration | Machine Type | `uniref90` Time | `mgnify` Time | Total Cold MSA Time | Effective Throughput | Monthly Storage Cost | PSA / Peering Requirement |
|---|---|---|---|---|---|---|---|
| Historical baseline — Gemini Platform PSC-I (untuned network mount) | `c2-standard-16` | — | — | **129.3–142.4 min** | ~23 MiB/s | $768/mo | `/29`–`/26` + PSC-I subnet |
| Historical baseline — Gemini Platform PSA (untuned network mount) | `c2-standard-16` | — | — | **24.1–27.1 min** | ~115 MiB/s | $768/mo | `/18` PSA (16,384 IPs) |
| Phase 1 baseline — Cloud Batch + Tuned Filestore (solo) | `n4-standard-8` | 5.67 min | 12.28 min | **12.28 min** | **248.1 MiB/s** | $768/mo | `/29`–`/26` PSA |
| **Phase 2 — Cloud Batch + Zonal Hyperdisk ML (`read_ahead_kb=128`, solo)** | `n4-standard-8` | 5.91 min | 12.84 min | **12.84 min** | **237.3 MiB/s** | **$304/mo** | **Zero PSA** |
| **Phase 2 — Cloud Batch + Zonal Hyperdisk ML (`read_ahead_kb=4096`, solo)** | `n4-standard-16` | 4.04 min | 10.37 min | **10.37 min** | **293.7 MiB/s** | **$304/mo** | **Zero PSA** |
| **Phase 2 Default — Cloud Batch + Zonal Hyperdisk ML (`read_ahead_kb=4096`, 2x concurrent VMs)** | **2 × `n4-standard-8`** | **4.16 / 4.23 min** | **7.29 / 9.59 min** | **7.29 / 9.59 min** | **417.8 / 317.7 MiB/s (~735 MiB/s combined)** | **$304/mo** | **Zero PSA** |

**GCS → Hyperdisk ML Hydration Benchmark:**
- Hydrating **178.6 GiB** of genetic databases from Cloud Storage onto Zonal Hyperdisk ML on a `c4-standard-16` VM completed in **310 seconds (5.17 min)** at **~625 MiB/s** sustained throughput.

### Key Benchmark Takeaways

- **~60% lower fixed storage cost with Zero PSA:** Replacing 2.5 TiB Filestore `BASIC_SSD` (~$768/mo) with a `2,000 GiB`, `1,200 MiB/s` Zonal Hyperdisk ML disk (**~$304/mo**) saves **~$464/mo (~$5,568/yr)** while removing 100% of VPC peering and Private Services Access infrastructure.
- **High concurrent multi-VM throughput with `read_ahead_kb=4096`:** Tuning Linux BDI and parent block-device `read_ahead_kb` to `4096` KiB unlocks **294–418 MiB/s** per VM (**~735 MiB/s** combined across 2 concurrent `n4-standard-8` VMs) with sub-millisecond block I/O.
- **Fast blue/green rebuilds from GCS:** Because `gs://{project}-foldrun-gdbs` is the canonical store, creating and sealing a fresh Hyperdisk ML volume takes **~5–15 minutes** end-to-end via `./deploy-all.sh PROJECT REGION --steps hydrate`.

---

## 5. Phase 2 Detailed Design

### 5.1 Configuration Surface

All VPC, Cloud Batch, and Hyperdisk ML parameters are validated eagerly in `CoreConfig._validate()` and propagated into pipeline compilation environments:

| Environment Variable | Default | Allowed Values | Behavior |
|---|---|---|---|
| `VPC_NETWORK` *(or `NETWORK_ID`)* | `projects/{project}/global/networks/foldrun-network` | VPC network resource path | Customer VPC or Shared VPC network for Cloud Batch VMs (Zero PSA). |
| `SUBNET_ID` | `""` *(auto-discovered)* | Subnet name or full resource path | Optional explicit subnet override for Shared VPC / multi-subnet networks. |
| `HYPERDISK_ML_DISK_NAME` | `""` *(auto-discover active)* | RFC-1035 lowercase disk name (`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`) | Optional explicit pin to a specific Zonal Hyperdisk ML disk in `GCP_ZONE`. Fail-closed: never silently degrades to diskless mode if the pinned disk is missing, unready, or not `READ_ONLY_MANY`. |
| `HYPERDISK_ML_SIZE_GB` | `2000` | Integer `4`–`65536` or `"auto"` | Capacity (GiB) used by `--steps hydrate` / `setup_data.py`. `"auto"` sums GCS prefix sizes + 20% headroom (500 GiB floor, rounded up to 100 GiB steps). |
| `HYPERDISK_ML_THROUGHPUT_MBPS` | `1200` | Integer within GCP formula `max(400, ceil(0.12 * size)) .. min(2097152, 1600 * size)` | Provisioned throughput (MiB/s) for Hyperdisk ML hydration and cost estimation. |
| `HYPERDISK_MOUNT_POINT` | `/mnt/disks/ref-db` | Safe absolute mount path | Host VM mount path for the attached Hyperdisk ML volume (bind-mounted `:ro` into worker containers at `/mnt/ref-db`). |
| `HYPERDISK_READ_AHEAD_KB` | `4096` | Integer `128`–`65536` | Written to `/sys/class/bdi/<dev>/read_ahead_kb` and parent `/sys/block/<pkname>/queue/read_ahead_kb` by host `Runnable[0]`. |
| `ALLOW_DISKLESS_CORE_MODE` | `false` | `true`/`false`/`1`/`0`/`yes`/`no` | Explicit opt-in allowing predictions to run without an active Hyperdisk ML disk (`$0/mo` weights-only core mode). Mounts an empty `0555` `:ro` directory and preserves GCS cache hits while preventing core-mode fallbacks from poisoning `caches/shared_msas_cache/`. |
| `BATCH_LAUNCHER_IMAGE` | `""` *(set by CI/CD)* | Artifact Registry URI | Required air-gapped `batch-launcher` image (`install_kfp_package=False`). |
| `BATCH_CONTAINER_IMAGE` | `projects/debian-cloud/global/images/family/debian-12` | GCE image family or image URI | Base VM OS image for Cloud Batch container MSA VMs. Org-policy compliant out of the box; optional override for `projects/batch-custom-image/global/images/family/batch-debian-12-official` or a custom pre-baked image. |

---

### 5.2 Blue/Green Zonal Hyperdisk ML Lifecycle & Platform Invariants

GCP enforces a key platform rule on Hyperdisk ML: **transitioning a disk from `READ_WRITE_SINGLE` to `READ_ONLY_MANY` is irreversible**, and snapshots cannot restore a `READ_ONLY_MANY` disk back to writable mode. Protein Structure Prediction therefore manages versioned zonal disks outside Terraform via blue/green hydration (`foldrun_app/core/hyperdisk.py`):

1. **Naming & Label Schema (in `GCP_ZONE`, default `<region>-a`):**
   - Disk name: `psp-ref-db-<YYYYMMDD-HHMMSS>` (`type = zones/{zone}/diskTypes/hyperdisk-ml`)
   - Labels: `psp-role=ref-db` and `psp-state` ∈ `{hydrating, active, retired, failed}`
2. **Manifest-Scoped Hydration (`databases.yaml`):**
   - Each database entry declares a relative `db_path` and `hydrate_to_hyperdisk` (default `true`).
   - Only MSA/template reference databases (`uniref90`, `mgnify`, `small_bfd`, `bfd`, `uniref30`, `pdb70`, `pdb_seqres`, `pdb_mmcif`, `uniprot`, `rfam`, `rnacentral`) are hydrated onto Hyperdisk ML.
   - GPU-only weight/CCD entries (`alphafold_params`, `of3_params`, `of3_ccd`, `boltz2_cache`, `esmfold2_fast_cache`, `esmfold2_cache`) set `hydrate_to_hyperdisk: false` and remain GCS-only.
   - Whenever `--steps data` downloads any entry with `hydrate_to_hyperdisk: true`, it waits for all download jobs and automatically hydrates a complete Hyperdisk ML volume containing **all** manifest ref-DB prefixes currently present in `gs://{databases_bucket}/` (so partial runs like `--db uniref90` never overwrite the active disk with an incomplete subset). Passing `--no-hydrate` suppresses auto-hydration (used automatically by `./deploy-all.sh --steps data,hydrate` and `--steps data,convert,hydrate` to prevent double hydration).
3. **Clean `ext4` Initialization & Irreversible Sealing (`build_hydration_script`):**
   - Creates the disk as `READ_WRITE_SINGLE` (`psp-state=hydrating`), attaches it `READ_WRITE` (`device_name="ref-db-hydrate"`, `auto_delete=False`) to a `c4-standard-16` Cloud Batch hydration VM (`batch-compute-sa`).
   - Runs `mkfs.ext4 -m 0 -F -E lazy_itable_init=0,lazy_journal_init=0 "$DEV"` (ensuring zero deferred inode-table or journal initialization before sealing read-only).
   - Mounts `rw,noatime`, runs `gcloud storage rsync --recursive` for each available prefix, normalizes world-readable permissions (`chmod a+rX` + `find` pruning `lost+found`), writes `.psp-hyperdisk-manifest.json`, and executes `sync && umount "$MOUNT_POINT" && e2fsck -fy "$DEV"` (validating exit code `0` or `1` with follow-up `e2fsck -fn`).
   - Waits for `disk.users == []` after VM exit, seals the disk to `accessMode="READ_ONLY_MANY"`, re-fetches to verify `status == "READY"` and `accessMode == "READ_ONLY_MANY"`, promotes the new disk to `psp-state=active` **first**, demotes prior `active` disks to `psp-state=retired`, and best-effort prunes unattached `retired` disks (`--keep-old-disks` to retain for staged rollback; `--prune-old-disks` to sweep later if an in-flight VM held a reference).
   - On hydration failure, waits for detach and automatically deletes the failed staging disk (unless `--keep-failed-disk`, which labels it `psp-state=failed`) without disturbing the currently active disk.
4. **Dynamic Runtime Discovery (`resolve_active_hyperdisk`):**
   - At pipeline submission time, `foldrun-agent-sa` discovers the newest `READY` + `hyperdisk-ml` + `READ_ONLY_MANY` disk labeled `psp-role=ref-db,psp-state=active` in `GCP_ZONE` (or verifies the explicit `HYPERDISK_ML_DISK_NAME` pin fail-closed) and attaches its unqualified RFC-1035 name (`source=<disk_name>`, `mode="READ_ONLY"`, `auto_delete=False`, `device_name="ref-db"`) to the Shielded VM `InstanceTemplate` (resolved in `allowed_locations = [f"zones/{zone}"]`).
   - If zero active disks exist in `GCP_ZONE`, submission fails fast with an actionable `--steps hydrate` command unless `ALLOW_DISKLESS_CORE_MODE=true` is explicitly configured.

---

### 5.3 Two-Runnable Cloud Batch Worker & `batch-runner`

The Cloud Batch `TaskSpec` pairs native GCE attached-disk mounting with a two-runnable execution pattern (`packages/batch-runner/batch_runner/batch_launcher.py`):

1. **Cloud Batch Attached Disk `Volume` Mount:**
   - Mounts `device_name="ref-db"` at `HYPERDISK_MOUNT_POINT` (`/mnt/disks/ref-db`) with strict read-only hardening options: `mount_options=["ro", "noload", "nosuid", "nodev", "noexec"]` (`noload` avoids journal replay on sealed `READ_ONLY_MANY` block devices). In `ALLOW_DISKLESS_CORE_MODE=true`, `TaskSpec.volumes` is empty (`[]`).
2. **`Runnable[0]` — Host Hyperdisk Read-Ahead Tuning Script (`build_hyperdisk_tune_script`):**
   - Runs on the host VM immediately after volume attachment.
   - Verifies `mountpoint -q "$MOUNT_POINT"` (mounting `/dev/disk/by-id/google-ref-db` with `ro,noload,nosuid,nodev,noexec` if not already mounted), writes `HYPERDISK_READ_AHEAD_KB` (default `4096`) to both `/sys/class/bdi/${DEV_ID}/read_ahead_kb` and parent `/sys/block/${BLK_NAME}/queue/read_ahead_kb`, and logs `[batch-hyperdisk-tune] mount=... dev=... read_ahead_kb=4096`.
   - In diskless core mode, creates an empty `0555` directory at `$MOUNT_POINT` and logs `[batch-hyperdisk-tune] mode=diskless-core-mode`.
3. **`Runnable[1]` — Unprivileged Worker Container (`:ro` Reference DB Mount):**
   - Runs the model's component image (`alphafold-components`, `openfold3-components`, `boltz2-components`, or `esmfold2-components`) strictly unprivileged (`--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`) with the reference disk bind-mounted read-only:
     ```text
     volumes: ["/mnt/disks/ref-db:/mnt/ref-db:ro"]
     entrypoint: "python3"
     commands: ["-m", "batch_runner.cli", "--mode", "<msa|af2>", "--request-gcs-uri", "gs://..."]
     ```
   - All scratch directories, FASTA inputs, `.sto`/`.a3m` intermediate alignments, and `templates.tar` archives are written locally under `/tmp`, identical to Phase 1 (requiring zero ML component container rebuilds).

#### Single-Source `batch-runner` Package (Python 3.11–3.14)

The four component containers ship different Python minor versions (`alphafold-components` = 3.11, `boltz2-components` and `esmfold2-components` = 3.12, `foldrun-agent` / `batch-launcher` = 3.13, `openfold3-components` = 3.14). The project maintains a single shared package at `foldrun-agent/packages/batch-runner/` copied onto `PYTHONPATH` in all four component Dockerfiles:

- Zero runtime dependencies beyond Python stdlib + `google-cloud-storage>=3.0.0` (with `pyyaml` lazy-imported only for Boltz-2 YAML handling).
- Enforces Python 3.11 syntax compatibility and implements `safe_extract_tar()` validating every `TarInfo` member (rejecting absolute paths, `..` traversal, symlinks, hardlinks, and device/FIFO nodes via `os.path.commonpath`, plus `filter="data"` on Python 3.12+).
- Preserves exact bioinformatics parity across all four models: DB-size-weighted `resolve_hmmer_cpus()` across `ThreadPoolExecutor(max_workers=min(2, len(jobs)))`, tuned `jackhmmer`/`nhmmer` flags, `#=GC RF`-validated `combined.a3m` capped at 16,384 unique sequences, and pre-populated `gs://` custom MSA/template preservation.

---

### 5.4 VM Image, Boot Disks, Hyperdisk-Compatible Machine Ladders & Filestore-Free Ingestion

Hyperdisk ML requires Gen 3/4 CPU families (`n4`, `n4a`, `n4d`, `c4`, `c4a`, `c4d`, `c3`, `c3d`) or compatible GPU families (`g2`, `g4`, `a2`, `a3`, `a4`); legacy `c2`, `n2d`, and `n1` families cannot attach Hyperdisk ML and are enforced fail-fast at submission time (`is_hyperdisk_ml_supported_machine()`).

| Workload | OS Image Family | Machine Policy / Flexibility Ladder | Disks / Storage | Shielded VM / Scheduling |
|---|---|---|---|---|
| **CPU MSA** (OF3, Boltz-2, ESMFold 2, AF2 `jackhmmer`) | `projects/debian-cloud/global/images/family/debian-12` *(override: `BATCH_CONTAINER_IMAGE`)* | `n4-standard-8` ladder (`n4`/`n4d` → `c4`/`c4d` → `c3`/`c3d`) via `InstanceFlexibilityPolicy` | `150 GB` `hyperdisk-balanced` boot + attached Zonal Hyperdisk ML (`READ_ONLY`, `device_name="ref-db"`) | `enable_vtpm=True`, `enable_integrity_monitoring=True`, `enable_secure_boot=True` |
| **GPU MSA** (AF2 `msa_method="mmseqs2"`) | `projects/debian-cloud/global/images/family/debian-12` | Fixed `g2-standard-12` (1x NVIDIA L4; `g2` supports Hyperdisk ML) | `200 GB` `pd-balanced` boot + attached Zonal Hyperdisk ML (`READ_ONLY`, `device_name="ref-db"`) | `install_gpu_drivers=True`, `on_host_maintenance="TERMINATE"`, `FLEX_START` when enabled; `enable_vtpm=True`, `enable_integrity_monitoring=True`, **`enable_secure_boot=False`** |
| **Hyperdisk ML Hydration** (`--steps hydrate`) | `projects/debian-cloud/global/images/family/debian-12` | `c4-standard-16` ladder (`c4`/`c4d` → `n4`/`n4d` → `c3`/`c3d`) | `50 GB` `hyperdisk-balanced` boot + target Hyperdisk ML (`READ_WRITE`, `device_name="ref-db-hydrate"`) | Shielded VM (`batch-compute-sa`) |
| **DB Download** (`--steps data`) | `projects/debian-cloud/global/images/family/debian-12` | `n4-standard-8` / `n4-standard-16` | `50 GB` boot + ephemeral `auto_delete=True` `hyperdisk-balanced` scratch (`device_name="db-stage"`, sized per DB `scratch_disk_gb`, e.g. `2500` GiB for `bfd`) → `gs://{databases_bucket}/` | Shielded VM (`batch-compute-sa`); zero staging disk for cross-project GCS-to-GCS `rsync` |
| **MMseqs2 Conversion** (`--steps convert`) | `projects/debian-cloud/global/images/family/debian-12` | `c4-highmem-32-lssd` (`c4d-highmem-32-lssd` / `c3d-highmem-30-lssd`) | Bundled Titanium NVMe RAID-0 (`/mnt/localssd`, fail-closed if absent) reading FASTA from and uploading `*_mmseqs*` indexes directly to `gs://{databases_bucket}/` | Shielded VM (`batch-compute-sa`) |

**Important Operational Notes:**
- **Org-Policy-Friendly Default Debian 12 Image (`projects/debian-cloud/global/images/family/debian-12`):** Avoids `constraints/compute.trustedImageProjects` org-policy exceptions for `projects/batch-custom-image`. Cloud Batch automatically installs `docker-ce` and `docker-credential-gcr` on boot (~30s). Organizations permitting `projects/batch-custom-image` can optionally set `BATCH_CONTAINER_IMAGE=projects/batch-custom-image/global/images/family/batch-debian-12-official` to skip bootstrap overhead.
- **GPU Secure Boot (`enable_secure_boot=False`):** On Debian 12 GPU VMs, `install_gpu_drivers=True` loads unsigned NVIDIA kernel modules that UEFI Secure Boot rejects (`Key was rejected by service`). CPU templates keep `enable_secure_boot=True`; GPU templates (`accelerator_count > 0`) disable only Secure Boot while preserving vTPM and Integrity Monitoring.
- **Template Isolation:** Template names and hashes incorporate boot disk size, source image (`BATCH_CONTAINER_IMAGE`), accelerator config, `FLEX_START` scheduling, attached disk (`source`, `device_name`, `mode`), and `scratch_disk_size_gb`, ensuring blue/green Hyperdisk swaps, downloads, hydration, CPU MSA, and GPU `mmseqs2` templates never collide.

---

### 5.5 Air-Gapped KFP Launcher (`batch-launcher`), Caching & Cancellation Safety

- **Dedicated Minimal Launcher Image (`src/batch-launcher/`):** Built from `python:3.13-slim` with non-root `appuser`, hash-pinned `requirements.lock` (`--require-hashes`, zero unignored OSV findings), pre-baking `kfp>=2.16.1`, `google-cloud-batch>=0.22.5`, `google-cloud-compute>=1.19.0`, `google-cloud-storage>=3.0.0`, `google-cloud-logging>=3.12.0,<4.0.0`, and `pyyaml>=6.0.2`.
- **100% Air-Gapped KFP DAG:** `BatchMSALauncherOp`, `BatchDataPipelineOp`, `configure_seeds`, and AF2 `configure_run` all execute inside `BATCH_LAUNCHER_IMAGE` with `install_kfp_package=False`.
- **Preserving KFP `enable_caching=True`:** Neither per-run timestamps nor random UUIDs nor `pipeline_root` are passed as KFP component inputs. Instead, `batch_request.json` and `batch_response.json` are staged in GCS beside the component's own KFP output artifact URI, and the RFC-1035 Cloud Batch `job_id` (`psp-msa-<model>-<hex>`) is generated inside the launcher body at runtime.
- **Two-Layer Cancellation Safety:** Combines PID-1 `exec python3` `SIGTERM`/`SIGINT` handling (`threading.Event`) with poll-loop parent `PipelineJob` cancellation detection (`PIPELINE_STATE_CANCELLING` / `PIPELINE_STATE_CANCELLED` → `BatchServiceClient.cancel_job()` within ~15s), plus Cloud Logging tailing on failed jobs.

---

### 5.6 Pure GCS Cross-Model Caches & Core-Mode Isolation

All persistent caches live in the pipeline bucket **`GCS_BUCKET_NAME`** (`{project}-foldrun-data`) — **never** in the canonical `GCS_DATABASES_BUCKET` (`prevent_destroy = true`, read-only for `pipelines-sa`):

| Cache | Canonical GCS Path (`gs://{GCS_BUCKET_NAME}/...`) | Canonical Filenames | Notes |
|---|---|---|---|
| **Shared Protein MSA & Templates** (AF2, OF3, Boltz-2, ESMFold 2) | `caches/shared_msas_cache/protein_{sha256}/` | `uniref90_hits.sto`, `mgnify_hits.sto`, `combined.a3m`, `pdb_seqres.sto` | Keyed by `sha256(sequence.strip().upper())`. Preserves exact basenames required by OF3 `MSASettings.max_seq_counts` and AF2 `alphafold_utils.py`. |
| **OF3 RNA MSA** | `caches/of3_msas_cache/rna_{sha256}/` | `rfam_hits.sto`, `rnacentral_hits.sto` | Generated by parallel `nhmmer` (`rnacentral` + `rfam`). |
| **AF2 Full Features** | `caches/af2_features_cache/{preset}_{sha256}/` | `features.pkl`, `metadata.json` | Keyed by `{preset}_{sha256(json(sequences, max_template_date, preset, use_small_bfd, msa_method))}`. |

**Concurrency, Lazy Reuse & Diskless Core-Mode Isolation Guarantees:**
- **Lock-Free Atomic Promotion (`if_generation_match=0`):** `upload_file_atomic()` rejects 0-byte files and treats HTTP 412 `PreconditionFailed` as a benign concurrent-writer race.
- **Cross-Model Lazy `combined.a3m` Derivation:** If Boltz-2 or ESMFold 2 requests `combined.a3m` for a sequence previously computed by OpenFold 3 or AlphaFold 2, `msa_runner` downloads the cached `.sto` files, builds `#=GC RF`-validated `combined.a3m` (capped at 16,384 unique sequences) in ~1s without running `jackhmmer`, and atomically promotes it to GCS.
- **AF2 Feature Cache Fast-Path (<10s):** Before booting a Cloud Batch VM, `BatchDataPipelineOp` checks `caches/af2_features_cache/{cache_key}/` and server-side copies `features.pkl` directly to `features.uri` on a cache hit.
- **Strict Diskless Core-Mode Isolation:** When `ALLOW_DISKLESS_CORE_MODE=true` (or reference DBs are absent under `/mnt/ref-db`), single-sequence fallbacks are **never** uploaded to `caches/shared_msas_cache/` or `caches/af2_features_cache/`. OF3 writes single-sequence `.sto` stubs under per-run `{task_dir_uri}/core_msas/`, while Boltz-2 and ESMFold 2 emit `msa: "empty"`.

---

### 5.7 Peering-Free GCS-Backed GPU Predict

All four GPU prediction components stage weights, alignments, and templates directly from GCS (`params_gcs_path` for OF3, `cache_gcs_path` for Boltz-2 and ESMFold 2, `model_params_gcs_location` for AF2) into per-invocation ephemeral temporary directories without attaching Hyperdisk ML or peering to a VPC:

| Model | `GCS_DATABASES_BUCKET` Weight URI | Runtime Staging & Air-Gap Behavior |
|---|---|---|
| **AlphaFold 2** | `gs://{GCS_DATABASES_BUCKET}/alphafold2` *(appends `/params`)* | 100% GCS-only and peering-free; unchanged downstream `model_predict`, `foldrun-analysis-job`, and `foldrun-viewer`. |
| **OpenFold 3** | `gs://{GCS_DATABASES_BUCKET}/of3/params/of3-ob-2025-06-30-174k.pt` | Downloads checkpoint `.pt` to `/tmp/of3_weights/`; downloads `gs://` MSAs into `/tmp/of3_msas/{hash}/{canonical_basename}`; downloads & safely untars matched-only `templates.tar` (up to 500 unique matched PDB IDs) into `/tmp/mmcif_files` with `fetch_missing_structures=False` (zero RCSB egress). |
| **Boltz-2** | `gs://{GCS_DATABASES_BUCKET}/boltz2/cache` | Downloads `boltz2_conf.ckpt` (required) + `boltz2_aff.ckpt` (optional), `mols.tar` (~2s fast path, with parallel `mols/` fallback for legacy buckets), and `gs://` `.a3m` MSAs. |
| **ESMFold 2 / ESMFold 2-Fast** | `gs://{GCS_DATABASES_BUCKET}/esmfold2/{fast,full}` | Downloads safetensors shards, tokenizer files, and `ccd.pkl` in parallel via `transfer_manager` (`max_workers=16`) into `/tmp/esmfold2_cache`, plus `gs://` `combined.a3m` when `use_msa=True`. Single-sequence `esmfold2_fast` skips Hyperdisk ML discovery and Compute Engine template preparation entirely. |

---

## 6. Least-Privilege IAM & Enterprise Shared VPC Security

### Service Account Privilege Separation

| Service Account | Responsibility in Phase 2 | Key IAM Permissions |
|---|---|---|
| **`foldrun-agent-sa`** | Discovers the active Zonal Hyperdisk ML disk in `GCP_ZONE`, resolves VPC/subnet, and creates or reuses the Shielded VM GCE `InstanceTemplate` at pipeline submission time (outside `GLOBAL_COMPILE_LOCK`). | `roles/compute.instanceAdmin.v1`, `roles/compute.viewer`, `roles/iam.serviceAccountUser` on `pipelines-sa`, `batch-compute-sa`, `batch-msa-sa`. **Zero Filestore roles** (`roles/file.viewer` removed). |
| **`pipelines-sa`** | Runs KFP launcher pods (`BatchMSALauncherOp`, `BatchDataPipelineOp`) and GCS-backed GPU Predict pods. Submits, polls, cancels Cloud Batch jobs, reads templates/logs, and stages GCS artifacts. | `roles/batch.jobsEditor`, `roles/compute.viewer` (read-only), `roles/iam.serviceAccountUser` strictly on `batch-msa-sa`, `roles/logging.viewer`, `roles/storage.objectUser` on `foldrun_bucket`, `roles/storage.objectViewer` on `databases_bucket`. **Zero Compute Engine write roles.** |
| **`batch-msa-sa`** | Dedicated identity of Cloud Batch MSA / AF2 data-pipeline worker VMs executing `Runnable[0]` and `Runnable[1]`. Pulls component images, mounts Hyperdisk ML read-only (`ro,noload,nosuid,nodev,noexec`), runs `Runnable[1]` unprivileged (`--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`), and writes scratch outputs and text MSA caches. | `roles/batch.agentReporter`, `roles/logging.logWriter`, `roles/artifactregistry.reader` on `foldrun_repo`, `roles/storage.objectViewer` + `roles/storage.legacyBucketReader` on `foldrun_bucket`, IAM-conditioned `roles/storage.objectUser` strictly on `batch_msa_jobs/`, and IAM-conditioned `roles/storage.objectCreator` strictly on `caches/shared_msas_cache/` and `caches/of3_msas_cache/`. **Zero write access to `pipeline_runs/`, `caches/af2_features_cache/`, or `databases_bucket`.** |
| **`batch-compute-sa`** | Reserved strictly for database download (`--steps data`), MMseqs2 conversion (`--steps convert`), and Hyperdisk ML hydration (`--steps hydrate`) Cloud Batch jobs. | `roles/batch.agentReporter`, `roles/logging.logWriter`, `roles/storage.bucketViewer`, `roles/storage.objectUser` on `databases_bucket`. **Zero access to `foldrun_bucket` or `foldrun_repo`.** |

### Shared VPC & Organization Policy Checklist

- **Zero PSA Peering (`constraints/compute.restrictVpcPeering`):** Neither Terraform nor any pipeline requires Private Services Access VPC peering or reserved peering CIDR blocks (**0 peered IPs required**).
- **No External IPs (`constraints/compute.vmExternalIpAccess`):** Cloud Batch VMs run strictly on private RFC 1918 subnet IPs; outbound registry/API traffic uses Private Google Access and Cloud NAT.
- **Trusted Image Projects (`constraints/compute.trustedImageProjects`):** Both container MSA VMs and data/hydration VMs default to standard `projects/debian-cloud` (`debian-12`), requiring **zero exception for `projects/batch-custom-image`**.
- **Non-Root Containers Everywhere:** All 8 container images default to non-root users (`USER appuser` at UID/GID `10001` across all 4 ML component images), and Cloud Batch enforces `--user 10001:10001 --cap-drop=ALL --security-opt=no-new-privileges:true`.
- **Shielded VMs (`constraints/compute.requireShieldedVm`):** All CPU templates enable vTPM, Integrity Monitoring, and Secure Boot. Optional AF2 `mmseqs2` GPU templates enable vTPM and Integrity Monitoring with `enable_secure_boot=False` for NVIDIA kernel modules.

---

## 7. Operational Upgrade (Phase 1 → Phase 2), Rollback & Roadmap

### Phase 1 → Phase 2 Upgrade Runbook (Zero-Downtime Cutover Order)

Because Phase 2 removes Filestore and PSA peering from Terraform completely, execute these steps in **strict order** — do **not** run `--steps infra` until live Hyperdisk ML predictions are verified:

1. **Hydrate a Zonal Hyperdisk ML disk from your existing `{project}-foldrun-gdbs` bucket (~5–15 min):**
   ```bash
   cd applications/protein-structure-prediction
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps hydrate
   ```
   Confirm the sealed active disk in `GCP_ZONE`:
   ```bash
   gcloud compute disks list \
     --project=YOUR_PROJECT_ID \
     --zones=us-central1-a \
     --filter="labels.psp-role=ref-db" \
     --format="table(name,status,sizeGb,provisionedThroughput,accessMode,labels.psp-state)"
   ```

2. **Rebuild `batch-launcher` and deploy the updated Agent Runtime (zero ML component container rebuilds required):**
   ```bash
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --build-target launcher
   ```

3. **One-time Agent Runtime legacy env-var scrub (mandatory when upgrading an existing Phase 1 Agent Runtime):**
   `google-agents-cli` merges `--update-env-vars` over existing Agent Runtime environment variables without removing deleted keys. Run this scrub right after Step 2 via the Gemini Platform REST API (running it before Step 2 would restart the legacy Phase 1 container without its required keys):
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
   Wait for the returned long-running operation (LRO) to finish before proceeding to Step 4.

4. **Verify live Hyperdisk ML execution & health check:**
   - Run `./check-status.sh YOUR_PROJECT_ID us-central1` and confirm `[Hyperdisk ML]` reports your active `READ_ONLY_MANY` disk cleanly.
   - Submit a test prediction and verify Cloud Batch logs show `[batch-hyperdisk-tune] ... read_ahead_kb=4096` and `Runnable[1]` reading `/mnt/ref-db:ro`.

5. **Remove legacy Filestore & PSA peering via Terraform (only after Step 4 passes):**
   ```bash
   ./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps infra
   ```
   > [!NOTE]
   > **60–120s GCP Service Networking PSA Cooldown:** When Terraform destroys a legacy Filestore instance and immediately attempts to delete `google_service_networking_connection.default`, GCP occasionally returns `400 FailedPrecondition: Producer services are still using this connection` while Filestore asynchronously releases its tenant peering. If this occurs, wait **60–120 seconds** and re-run `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps infra` to finish removing the peering connection and allocated IP range cleanly. Your active Zonal Hyperdisk ML disk is managed outside Terraform and remains completely untouched.

### Rolling Back a Deployment

To revert containers or agent code within Phase 2, pin `--image-tag` to the prior release tag and run `./deploy-all.sh YOUR_PROJECT_ID us-central1 --steps build --image-tag <prior-tag>`. To roll back a reference database update, retain the previous disk during hydration (`uv run python scripts/setup_data.py --hydrate --keep-old-disks`) and pin `HYPERDISK_ML_DISK_NAME=<previous-disk-name>`.

### Multi-Phase Evolution Roadmap

| Phase | Reference DB Storage | MSA Execution | GPU Predict Execution | Est. Monthly Reference DB Storage | PSA Peering Needed |
|---|---|---|---|---|---|
| **Phase 1 (Superseded)** | Filestore `BASIC_SSD` (tuned NFSv3 `:ro`) | Cloud Batch (`n4-standard-8` ladder; AF2 `mmseqs2` on `g2-standard-12` L4) | Gemini Platform Serverless GPU (GCS-backed, DWS `FLEX_START`) | ~$768/mo | `/29`–`/26` (Filestore only) |
| **Phase 2 (Current)** | **Zonal Hyperdisk ML (`READ_ONLY_MANY`)** hydrated from GCS in ~5–15 min @ ~625 MiB/s | Cloud Batch (Gen 3/4 CPU ladder + `g2`; ~735 MiB/s across 2x concurrent VMs) | Gemini Platform Serverless GPU (GCS-backed, DWS `FLEX_START`) | **~$304/mo** (-60%, Filestore removed) | **Zero PSA** |
| **Phase 3 (Optional)** | Zonal Hyperdisk ML (`READ_ONLY_MANY`) | Cloud Batch | Optional Cloud Batch GPU execution for customers requiring in-VPC GPU Predict | ~$304/mo | **Zero PSA** |
