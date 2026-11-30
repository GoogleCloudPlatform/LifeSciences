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

"""Configuration, GPU tier catalog, datasets, and strict GCP validators for Parabricks pipelines."""

from __future__ import annotations

import logging
import os
import pathlib
import re
from typing import Any

from app.tools.gcs_bucket import _is_agent_logs_bucket, parse_gcs_uri

logger = logging.getLogger(__name__)

SAMPLES_DIR = pathlib.Path(__file__).resolve().parents[2] / "samples"

NVIDIA_GCP_GUIDE_URL = (
    "https://docs.nvidia.com/clara/parabricks/tutorials/cloud-usage-guides/gcp"
)
DEFAULT_PARABRICKS_IMAGE = "nvcr.io/nvidia/clara/clara-parabricks:4.8.0-1"
CLOUD_SDK_SLIM_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:slim"
DEFAULT_GRCH38_REF = "Homo_sapiens_assembly38.fasta"
DEFAULT_GRCH38_REF_GCS_URI = (
    "gs://genomics-public-data/resources/broad/hg38/v0/Homo_sapiens_assembly38.fasta"
)
MAX_INLINE_VARIANTS = 100
MAX_ATLAS_LIVE_QUERIES = 25
MAX_VEP_ENRICH_VARIANTS = 25

# Strict single-segment ASCII identifier validators
_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9\-]{4,28}[a-z0-9]$", re.ASCII)
_REGION_RE = re.compile(r"^[a-z]{2,20}-[a-z]{2,20}\d{1,2}$", re.ASCII)
_ZONE_RE = re.compile(r"^[a-z]{2,20}-[a-z]{2,20}\d{1,2}-[a-z]$", re.ASCII)
_RUN_ID_RE = re.compile(r"^pb-[a-f0-9]{10}$", re.ASCII)
_BATCH_JOB_ID_RE = re.compile(r"^parabricks-(?:run|cohort)-pb-[a-f0-9]{10}$", re.ASCII)
_MACHINE_TYPE_RE = re.compile(r"^[a-z0-9]+-[a-z0-9]+-\d+[a-z0-9]*$", re.ASCII)
_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._\-]{1,61}[a-z0-9]$", re.ASCII)
_VPC_RESOURCE_RE = re.compile(r"^[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?$", re.ASCII)
_SA_EMAIL_RE = re.compile(
    r"^[a-z][a-z0-9\-]{4,29}@[a-z][a-z0-9\-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com$",
    re.ASCII,
)
_RUN_PREFIX_RE = re.compile(r"^runs/pb-[a-f0-9]{10}$", re.ASCII)

USER_CUSTOM_DATASETS_STATE_KEY = "user:parabricks_custom_datasets"
USER_RUN_REGISTRY_STATE_KEY = "user:parabricks_run_registry"
UNIFORM_RUN_NOT_FOUND_ERROR = "Run ID not found in your session registry."

GPU_TIER_PREFERENCE_ORDER: tuple[str, ...] = (
    "nvidia-rtx-pro-6000",
    "nvidia-h100-80gb",
    "nvidia-l4",
)

# Whole-GPU Cloud Batch flexibility rules:
# Compute Engine / Cloud Batch GPU compatibility constraints:
# - Fractional G4 vGPU shapes (`g4-standard-6`, `g4-standard-12`, `g4-standard-24`) cannot be
#   mixed with whole-GPU shapes in `instanceFlexibilityPolicy` when `installGpuDrivers: true`.
# - A3 High sub-8 GPU shapes (`a3-highgpu-1g`, `a3-highgpu-2g`, `a3-highgpu-4g`) only support
#   `SPOT` (and `FLEX_START`, which is incompatible with `instanceFlexibilityPolicy`); only
#   `a3-highgpu-8g` supports On-Demand (`STANDARD`) provisioning on Compute Engine.
# - Every machine type in a single job's `instanceFlexibilityPolicy` must match the accelerator
#   family declared in `allocationPolicy.instances[0].policy.accelerators` (G4 -> `g4-*`,
#   A3 -> `a3-*`, G2 -> `g2-*`); cross-family fallback (G4 -> A3 -> G2) is performed during
#   pre-flight quota auto-selection before Cloud Batch submission.
_FRACTIONAL_GPU_MACHINE_TYPES: frozenset[str] = frozenset(
    {"g4-standard-6", "g4-standard-12", "g4-standard-24"}
)
_SPOT_ONLY_A3_MACHINE_TYPES: frozenset[str] = frozenset(
    {"a3-highgpu-1g", "a3-highgpu-2g", "a3-highgpu-4g"}
)

# Modern GPU accelerator tiers ordered by preference (G4 -> A3 -> G2).
# Hyperdisk Balanced (`hyperdisk-balanced`) is preferred on modern G4/A3 series;
# G2 (`nvidia-l4`) requires `pd-balanced` boot disks per Compute Engine compatibility.
GPU_TIER_CATALOG: dict[str, dict[str, Any]] = {
    "nvidia-rtx-pro-6000": {
        "gpu_type": "nvidia-rtx-pro-6000",
        "series": "G4",
        "machine_family_prefix": "g4-",
        "display_name": "NVIDIA RTX PRO 6000 Blackwell (G4 Series)",
        "quota_metric": "NVIDIA_RTX_PRO_6000_GPUS",
        "quota_metric_aliases": ("NVIDIA_RTX_PRO_6000_GPUS",),
        "spot_quota_metric": "PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",
        "spot_quota_metric_aliases": ("PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",),
        "default_machine_type": "g4-standard-48",
        "boot_disk_type": "hyperdisk-balanced",
        "boot_disk_size_gb": 200,
        "estimated_wgs_runtime_min": 14,
        "estimated_cost_usd_on_demand": 0.65,
        "estimated_cost_usd_spot": 0.24,
        "machine_types_by_count": {
            1: ["g4-standard-48"],
            2: ["g4-standard-96"],
            4: ["g4-standard-192"],
            8: ["g4-standard-384"],
        },
        "fallback_pool_by_count": {
            1: [],
            2: [],
            4: [],
            8: [],
        },
        # Strictly above fractional `g4-standard-24` (24 vCPU / 92 GiB) so Cloud Batch
        # constructs its base GCE Instance Template with whole-GPU `g4-standard-48`.
        "compute_resource_by_count": {
            1: {"cpuMilli": 32000, "memoryMib": 122880},
            2: {"cpuMilli": 64000, "memoryMib": 245760},
            4: {"cpuMilli": 128000, "memoryMib": 491520},
            8: {"cpuMilli": 256000, "memoryMib": 983040},
        },
    },
    "nvidia-h100-80gb": {
        "gpu_type": "nvidia-h100-80gb",
        "series": "A3",
        "machine_family_prefix": "a3-",
        "display_name": "NVIDIA H100 80GB (A3 Series)",
        "quota_metric": "NVIDIA_H100_GPUS",
        "quota_metric_aliases": ("NVIDIA_H100_GPUS", "NVIDIA_H100_80GB_GPUS"),
        "spot_quota_metric": "PREEMPTIBLE_NVIDIA_H100_GPUS",
        "spot_quota_metric_aliases": (
            "PREEMPTIBLE_NVIDIA_H100_GPUS",
            "PREEMPTIBLE_NVIDIA_H100_80GB_GPUS",
        ),
        "default_machine_type": "a3-highgpu-1g",
        "boot_disk_type": "hyperdisk-balanced",
        "boot_disk_size_gb": 200,
        "estimated_wgs_runtime_min": 12,
        "estimated_cost_usd_on_demand": 1.35,
        "estimated_cost_usd_spot": 0.52,
        "machine_types_by_count": {
            1: ["a3-highgpu-1g"],
            2: ["a3-highgpu-2g"],
            4: ["a3-highgpu-4g"],
            8: ["a3-highgpu-8g"],
        },
        "fallback_pool_by_count": {
            1: [],
            2: [],
            4: [],
            8: [],
        },
        "compute_resource_by_count": {
            1: {"cpuMilli": 16000, "memoryMib": 65536},
            2: {"cpuMilli": 32000, "memoryMib": 131072},
            4: {"cpuMilli": 64000, "memoryMib": 262144},
            8: {"cpuMilli": 128000, "memoryMib": 524288},
        },
    },
    "nvidia-l4": {
        "gpu_type": "nvidia-l4",
        "series": "G2",
        "machine_family_prefix": "g2-",
        "display_name": "NVIDIA L4 (G2 Series)",
        "quota_metric": "NVIDIA_L4_GPUS",
        "quota_metric_aliases": ("NVIDIA_L4_GPUS",),
        "spot_quota_metric": "PREEMPTIBLE_NVIDIA_L4_GPUS",
        "spot_quota_metric_aliases": ("PREEMPTIBLE_NVIDIA_L4_GPUS",),
        "default_machine_type": "g2-standard-12",
        "boot_disk_type": "pd-balanced",
        "boot_disk_size_gb": 200,
        "estimated_wgs_runtime_min": 35,
        "estimated_cost_usd_on_demand": 0.50,
        "estimated_cost_usd_spot": 0.18,
        "machine_types_by_count": {
            1: ["g2-standard-12", "g2-standard-16"],
            2: ["g2-standard-24"],
            4: ["g2-standard-48"],
            8: ["g2-standard-96"],
        },
        "fallback_pool_by_count": {
            1: ["g2-standard-32"],
            2: [],
            4: [],
            8: [],
        },
        # Fits `g2-standard-12` (12 vCPU / 48 GiB) and larger 1-GPU G2 shapes (`g2-standard-16`
        # / `g2-standard-32`) while excluding undersized 32 GiB `g2-standard-8` / `g2-standard-4`
        # shapes that can exhaust host RAM during GRCh38 WGS `pbrun deepvariant`.
        "compute_resource_by_count": {
            1: {"cpuMilli": 8000, "memoryMib": 30720},
            2: {"cpuMilli": 16000, "memoryMib": 65536},
            4: {"cpuMilli": 32000, "memoryMib": 131072},
            8: {"cpuMilli": 64000, "memoryMib": 262144},
        },
    },
}

ALLOWED_GPU_TYPES: frozenset[str] = frozenset(GPU_TIER_CATALOG.keys())

BUILT_IN_SAMPLE_DATASETS: dict[str, dict[str, Any]] = {
    "nvidia_parabricks_grch38_wgs_sample": {
        "dataset_id": "nvidia_parabricks_grch38_wgs_sample",
        "dataset_kind": "fastq_archive",
        "name": "NVIDIA Clara Parabricks Official GRCh38 Sample Dataset",
        "source_archive_url": "https://s3.amazonaws.com/parabricks.sample/parabricks_sample.tar.gz",
        "documentation_url": NVIDIA_GCP_GUIDE_URL,
        "reference_build": "GRCh38",
        "reference_fasta": "parabricks_sample/Ref/Homo_sapiens_assembly38.fasta",
        "fastq_r1": "parabricks_sample/Data/sample_1.fq.gz",
        "fastq_r2": "parabricks_sample/Data/sample_2.fq.gz",
        "local_sample_vcf": str(SAMPLES_DIR / "parabricks_called_variants.vcf"),
        "local_sample_r1": str(SAMPLES_DIR / "parabricks_sample_R1.fastq"),
        "local_sample_r2": str(SAMPLES_DIR / "parabricks_sample_R2.fastq"),
        "recommended_caller": "deepvariant",
        "target_genes": ["CYP2C19", "CAPN3", "SORT1", "HBB", "APOA1"],
        "description": (
            "Official NVIDIA Clara Parabricks GCP tutorial sample dataset "
            "(paired-end FASTQ reads + Homo_sapiens_assembly38.fasta GRCh38 reference) "
            "for end-to-end GPU alignment, variant calling, and AlphaGenome AVI scoring."
        ),
    },
    "cardio_pharmacogenomics_grch38_sample": {
        "dataset_id": "cardio_pharmacogenomics_grch38_sample",
        "dataset_kind": "bundled_vcf_panel",
        "name": "Cardiovascular & Pharmacogenomics GRCh38 Targeted VCF Panel",
        "source_archive_url": "samples/sample_alphagenome_variants.vcf",
        "documentation_url": NVIDIA_GCP_GUIDE_URL,
        "reference_build": "GRCh38",
        "reference_fasta": DEFAULT_GRCH38_REF_GCS_URI,
        "fastq_r1": "",
        "fastq_r2": "",
        "local_sample_vcf": str(SAMPLES_DIR / "sample_alphagenome_variants.vcf"),
        "recommended_caller": "germline",
        "target_genes": ["CYP2C19", "SORT1", "HBB"],
        "description": (
            "Pre-called GRCh38 VCF benchmark panel highlighting pharmacogenomic splicing variants "
            "(CYP2C19*2), non-coding enhancer eQTLs (SORT1), and HBB variants — scored directly "
            "with AlphaGenome AVI & Atlas links without booting billable GPU compute."
        ),
    },
    "splicing_regulatory_grch38_sample": {
        "dataset_id": "splicing_regulatory_grch38_sample",
        "dataset_kind": "bundled_vcf_panel",
        "name": "Deep Intronic & Splice-Disrupting GRCh38 Benchmark VCF Panel",
        "source_archive_url": "samples/parabricks_called_variants.vcf",
        "documentation_url": NVIDIA_GCP_GUIDE_URL,
        "reference_build": "GRCh38",
        "reference_fasta": DEFAULT_GRCH38_REF_GCS_URI,
        "fastq_r1": "",
        "fastq_r2": "",
        "local_sample_vcf": str(SAMPLES_DIR / "parabricks_called_variants.vcf"),
        "recommended_caller": "deepvariant",
        "target_genes": ["CAPN3", "CYP2C19", "SORT1", "HBB", "APOA1"],
        "description": (
            "Pre-called GRCh38 splicing and regulatory VCF benchmark panel for testing "
            "AlphaGenome MERGED_SPLICING + MAX_ABS_RNA_SEQ scoring and Atlas deep-links "
            "without booting billable GPU compute."
        ),
    },
    "multi_sample_100_paired_fastq_cohort": {
        "dataset_id": "multi_sample_100_paired_fastq_cohort",
        "dataset_kind": "cohort_template",
        "name": "100-Sample Paired-End FASTQ Cohort Template (Cloud Batch Array)",
        "source_archive_url": "samples/parabricks_called_variants.vcf",
        "documentation_url": NVIDIA_GCP_GUIDE_URL,
        "reference_build": "GRCh38",
        "reference_fasta": DEFAULT_GRCH38_REF_GCS_URI,
        "fastq_r1": "cohorts/cohort_100_paired_fastq/sample_{001..100}_R1.fq.gz",
        "fastq_r2": "cohorts/cohort_100_paired_fastq/sample_{001..100}_R2.fq.gz",
        "sample_pair_count": 100,
        "local_sample_vcf": str(SAMPLES_DIR / "parabricks_called_variants.vcf"),
        "recommended_caller": "deepvariant",
        "target_genes": ["CYP2C19", "CAPN3", "SORT1", "HBB", "APOA1"],
        "description": (
            "Template layout for high-throughput multi-sample paired-end GRCh38 FASTQ cohorts "
            "executed via Google Cloud Batch (`submit_parabricks_cohort_batch_job`). Requires "
            "real paired `.fq.gz` files staged under the target `gs://` cohort prefix before launch."
        ),
    },
}

PARABRICKS_CALLER_OPTIONS: dict[str, dict[str, str]] = {
    "deepvariant": {
        "caller_option": "deepvariant",
        "display_name": "NVIDIA Clara Parabricks GPU DeepVariant (pbrun deepvariant)",
        "cli_command": "pbrun fq2bam --ref Homo_sapiens_assembly38.fasta && pbrun deepvariant --ref Homo_sapiens_assembly38.fasta",
        "accuracy_profile": "Highest germline SNP (99.95% F1) & Indel (99.60% F1) accuracy via deep CNN",
    },
    "haplotypecaller": {
        "caller_option": "haplotypecaller",
        "display_name": "NVIDIA Clara Parabricks GPU GATK HaplotypeCaller (pbrun haplotypecaller)",
        "cli_command": "pbrun fq2bam --ref Homo_sapiens_assembly38.fasta && pbrun haplotypecaller --ref Homo_sapiens_assembly38.fasta",
        "accuracy_profile": "GATK4 gold-standard local de-novo haplotype assembly for germline SNPs & Indels",
    },
    "germline": {
        "caller_option": "germline",
        "display_name": "NVIDIA Clara Parabricks End-to-End Germline Pipeline (pbrun germline)",
        "cli_command": "pbrun germline --ref Homo_sapiens_assembly38.fasta --in-fq sample_R1.fq.gz sample_R2.fq.gz",
        "accuracy_profile": "Unified single-command FASTQ -> BWA-MEM -> Sort -> MarkDup -> HaplotypeCaller -> VCF",
    },
    "mutectcaller": {
        "caller_option": "mutectcaller",
        "display_name": "NVIDIA Clara Parabricks GPU GATK Mutect2 Somatic Caller (pbrun mutectcaller)",
        "cli_command": "pbrun fq2bam --ref Homo_sapiens_assembly38.fasta && pbrun mutectcaller --ref Homo_sapiens_assembly38.fasta",
        "accuracy_profile": "Somatic tumor-normal and tumor-only SNV/Indel calling",
    },
    "deepsomatic": {
        "caller_option": "deepsomatic",
        "display_name": "NVIDIA Clara Parabricks GPU DeepSomatic Caller (pbrun deepsomatic)",
        "cli_command": "pbrun fq2bam --ref Homo_sapiens_assembly38.fasta && pbrun deepsomatic --ref Homo_sapiens_assembly38.fasta",
        "accuracy_profile": "Deep-learning somatic variant calling for tumor-normal / tumor-only sequencing",
    },
}


# ---------------------------------------------------------------------------
# Strict GCP Identifier Validators & Configuration Resolvers
# ---------------------------------------------------------------------------


_RESOLVED_PROJECT_NUMBER_CACHE: dict[str, str] = {}
_APP_URL_PROJECT_RE = re.compile(r"/projects/([a-z][a-z0-9\-]{4,28}[a-z0-9])/")


def _validate_project_id(project_id: str) -> str:
    """Validate that `project_id` strictly matches Google Cloud project ID syntax."""
    cleaned = (project_id or "").strip()
    if not _PROJECT_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid GCP project_id '{project_id}'. Must match ^[a-z][a-z0-9\\-]{{4,28}}[a-z0-9]$."
        )
    return cleaned


def _resolve_project_number_to_id(project_number: str) -> str | None:
    """Resolve a numeric GCP project number (injected by Agent Runtime) to its string project ID."""
    cached = _RESOLVED_PROJECT_NUMBER_CACHE.get(project_number)
    if cached:
        return cached

    # 1. Explicit project ID env vars (if supplied alongside numeric GOOGLE_CLOUD_PROJECT)
    for var_name in ("PARABRICKS_PROJECT_ID", "GCP_PROJECT_ID"):
        candidate = os.getenv(var_name, "").strip()
        if candidate and _PROJECT_ID_RE.fullmatch(candidate):
            _RESOLVED_PROJECT_NUMBER_CACHE[project_number] = candidate
            return candidate

    # 2. Agent Runtime APP_URL (e.g., .../projects/<project_id>/locations/.../reasoningEngines/...)
    app_url = os.getenv("APP_URL", "").strip()
    m_url = _APP_URL_PROJECT_RE.search(app_url)
    if m_url:
        candidate = m_url.group(1)
        _RESOLVED_PROJECT_NUMBER_CACHE[project_number] = candidate
        return candidate

    # 3. Application Default Credentials project ID (if non-numeric)
    try:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        creds, adc_proj = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        if adc_proj and _PROJECT_ID_RE.fullmatch(str(adc_proj).strip()):
            candidate = str(adc_proj).strip()
            _RESOLVED_PROJECT_NUMBER_CACHE[project_number] = candidate
            return candidate

        # 4. Cloud Resource Manager v3 lookup (supported by Agent Identity's roles/browser)
        session = AuthorizedSession(creds)
        resp = session.get(
            f"https://cloudresourcemanager.googleapis.com/v3/projects/{project_number}",
            timeout=10,
        )
        if resp.status_code == 200:
            pid = str(resp.json().get("projectId", "")).strip()
            if _PROJECT_ID_RE.fullmatch(pid):
                _RESOLVED_PROJECT_NUMBER_CACHE[project_number] = pid
                return pid
    except Exception as exc:
        logger.debug("Project number %s lookup failed: %s", project_number, exc)
    return None


def _resolve_project_id() -> str:
    """Resolve and strictly validate the target GCP project ID (fail-closed)."""
    env_proj = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    if env_proj:
        if env_proj.isdigit():
            resolved = _resolve_project_number_to_id(env_proj)
            if resolved:
                return _validate_project_id(resolved)
        return _validate_project_id(env_proj)
    try:
        import google.auth

        _, adc_proj = google.auth.default()
        if adc_proj:
            adc_str = str(adc_proj).strip()
            if adc_str.isdigit():
                resolved = _resolve_project_number_to_id(adc_str)
                if resolved:
                    return _validate_project_id(resolved)
            return _validate_project_id(adc_str)
    except Exception as exc:
        logger.debug("ADC project lookup skipped: %s", exc)
    raise ValueError(
        "GOOGLE_CLOUD_PROJECT is not configured and could not be determined from "
        "Application Default Credentials. Set GOOGLE_CLOUD_PROJECT before invoking "
        "GCP Compute or Cloud Batch tools."
    )


def _validate_region(region: str) -> str:
    """Validate single-segment GCP region (e.g., `us-central1`, `europe-west4`)."""
    cleaned = (region or "").strip().lower()
    if not _REGION_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid GCP region '{region}'. Expected format like 'us-central1' or 'europe-west4'."
        )
    return cleaned


def _validate_zone(zone: str, region: str | None = None) -> str:
    """Validate optional single-segment GCP zone and optional region consistency."""
    cleaned = (zone or "").strip().lower()
    if not _ZONE_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid GCP zone '{zone}'. Expected format like 'us-central1-a'."
        )
    if region:
        clean_reg = _validate_region(region)
        if not cleaned.startswith(f"{clean_reg}-"):
            raise ValueError(
                f"Zone '{cleaned}' does not belong to region '{clean_reg}'."
            )
    return cleaned


def _validate_run_id(run_id: str) -> str:
    """Validate canonical `pb-<10 hex chars>` run ID."""
    cleaned = (run_id or "").strip()
    if not _RUN_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid run_id '{run_id}'. Expected format 'pb-<10 lowercase hex chars>'."
        )
    return cleaned


def _validate_batch_job_id(batch_job_id: str) -> str:
    """Validate Cloud Batch job ID (`parabricks-run-pb-...` or `parabricks-cohort-pb-...`)."""
    cleaned = (batch_job_id or "").strip()
    if not _BATCH_JOB_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid batch_job_id '{batch_job_id}'. Expected 'parabricks-(run|cohort)-pb-<10 hex chars>'."
        )
    return cleaned


def _validate_gpu_type(gpu_type: str, *, allow_auto: bool = False) -> str:
    """Validate that `gpu_type` is an allowed NVIDIA GPU accelerator tier (or 'auto')."""
    cleaned = (gpu_type or "").strip().lower()
    if allow_auto and cleaned == "auto":
        return "auto"
    if cleaned not in ALLOWED_GPU_TYPES:
        allowed_list = sorted(ALLOWED_GPU_TYPES) + (["auto"] if allow_auto else [])
        raise ValueError(
            f"Unsupported gpu_type '{gpu_type}'. Supported GPU tiers: {allowed_list}."
        )
    return cleaned


def _validate_machine_type(machine_type: str) -> str:
    """Validate single-segment GCE machine type name (e.g., `g4-standard-48`)."""
    cleaned = (machine_type or "").strip().lower()
    if not _MACHINE_TYPE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid GCP machine_type '{machine_type}'.")
    return cleaned


def _validate_run_prefix(run_prefix: str) -> str:
    """Validate that cleanup/artifact prefix strictly matches `runs/pb-<10 hex>`."""
    cleaned = (run_prefix or "").strip().strip("/")
    if not _RUN_PREFIX_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid run prefix '{run_prefix}'. Only 'runs/pb-<10 hex chars>' is allowed."
        )
    return cleaned


def _validate_dataset_uri_field(raw_uri: str, field_name: str) -> str:
    """Validate optional custom dataset `gs://` URI field against traversal or bad syntax."""
    cleaned = (raw_uri or "").strip()
    if not cleaned:
        return ""
    if not cleaned.lower().startswith("gs://"):
        raise ValueError(
            f"Invalid {field_name} URI '{raw_uri}': must start with 'gs://'."
        )
    parsed = parse_gcs_uri(cleaned)
    if not parsed.get("valid") or not parsed.get("object_path"):
        detail = parsed.get("error") or "expected a full gs://bucket/object URI"
        raise ValueError(f"Invalid {field_name} URI '{raw_uri}': {detail}")
    return str(parsed["gcs_uri"])


def _resolve_output_bucket(project_id: str) -> str:
    """Resolve and validate the private GCS bucket used for Parabricks run artifacts."""
    clean_proj = _validate_project_id(project_id)
    raw_bucket = os.getenv("ALPHAGENOME_GCS_BUCKET", "").strip()
    if raw_bucket.lower().startswith("gs://"):
        raw_bucket = raw_bucket[5:]
    bucket = (
        raw_bucket.strip("/") or f"{clean_proj}-alphagenome-fastq-outputs"
    ).lower()
    if not _BUCKET_NAME_RE.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"Invalid output bucket name '{bucket}'.")
    if _is_agent_logs_bucket(bucket):
        raise ValueError(
            f"Bucket 'gs://{bucket}' is configured as LOGS_BUCKET_NAME and cannot store Parabricks outputs."
        )
    return bucket


def _resolve_orchestrator_sa(project_id: str) -> str:
    """Resolve and validate the least-privilege Cloud Batch orchestrator service account."""
    clean_proj = _validate_project_id(project_id)
    sa = (
        os.getenv("PARABRICKS_ORCHESTRATOR_SA", "").strip()
        or f"parabricks-orchestrator-sa@{clean_proj}.iam.gserviceaccount.com"
    )
    if not _SA_EMAIL_RE.fullmatch(sa):
        raise ValueError(f"Invalid PARABRICKS_ORCHESTRATOR_SA email '{sa}'.")
    return sa


def _resolve_worker_sa(project_id: str) -> str:
    """Resolve and validate the least-privilege Cloud Batch worker service account."""
    clean_proj = _validate_project_id(project_id)
    sa = (
        os.getenv("PARABRICKS_WORKER_SA", "").strip()
        or f"parabricks-worker-sa@{clean_proj}.iam.gserviceaccount.com"
    )
    if not _SA_EMAIL_RE.fullmatch(sa):
        raise ValueError(f"Invalid PARABRICKS_WORKER_SA email '{sa}'.")
    return sa


_FULL_VPC_NETWORK_RE = re.compile(
    r"^projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/global/networks/([a-z](?:[-a-z0-9]{0,61}[a-z0-9])?)$",
    re.ASCII,
)
_FULL_SUBNET_RE = re.compile(
    r"^projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/regions/([a-z]{2,20}-[a-z]{2,20}\d{1,2})/subnetworks/([a-z](?:[-a-z0-9]{0,61}[a-z0-9])?)$",
    re.ASCII,
)


def _resolve_vpc_network(project_id: str | None = None) -> str:
    """Resolve and validate PARABRICKS_VPC_NETWORK (short name or Shared VPC resource path)."""
    net = os.getenv("PARABRICKS_VPC_NETWORK", "").strip() or "default"
    if _FULL_VPC_NETWORK_RE.fullmatch(net):
        return net
    if _VPC_RESOURCE_RE.fullmatch(net):
        if project_id is not None:
            clean_proj = _validate_project_id(project_id)
            return f"projects/{clean_proj}/global/networks/{net}"
        return net
    raise ValueError(
        f"Invalid PARABRICKS_VPC_NETWORK '{net}'. Expected a VPC name (e.g., 'default') "
        "or 'projects/<project_id>/global/networks/<network>'."
    )


def _resolve_subnet(region: str, project_id: str | None = None) -> str:
    """Resolve and validate PARABRICKS_SUBNET (short name, {region} template, or Shared VPC path)."""
    clean_reg = _validate_region(region)
    raw = (os.getenv("PARABRICKS_SUBNET", "").strip() or "default").replace(
        "{region}", clean_reg
    )
    m_full = _FULL_SUBNET_RE.fullmatch(raw)
    if m_full:
        if m_full.group(2) != clean_reg:
            raise ValueError(
                f"PARABRICKS_SUBNET '{raw}' targets region '{m_full.group(2)}', "
                f"which does not match job region '{clean_reg}'."
            )
        return raw
    if _VPC_RESOURCE_RE.fullmatch(raw):
        if project_id is not None:
            clean_proj = _validate_project_id(project_id)
            return f"projects/{clean_proj}/regions/{clean_reg}/subnetworks/{raw}"
        return raw
    raise ValueError(
        f"Invalid PARABRICKS_SUBNET '{raw}'. Expected a subnet name (e.g., 'default'), "
        "a '{region}' template, or 'projects/<project_id>/regions/<region>/subnetworks/<subnet>'."
    )


_GLOBAL_INSTANCE_TEMPLATE_RE = re.compile(
    r"^projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/global/instanceTemplates/([a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)$"
)


def _resolve_instance_template(project_id: str, region: str | None = None) -> str:
    """Resolve optional same-project global Compute Engine Instance Template for Cloud Batch.

    When `PARABRICKS_INSTANCE_TEMPLATE` is set (for projects enforcing org policies
    such as `constraints/compute.requireShieldedVm` / Secure Boot), returns a validated
    `projects/<project_id>/global/instanceTemplates/<name>` resource path.
    - Supports an optional `{region}` placeholder (e.g., `shielded-l4-{region}-spot`)
      which is substituted with the validated target `region` so multi-region runs
      resolve to a matching regional subnet.
    - Rejects static (non-parameterized) templates when `PARABRICKS_REGION` is
      explicitly configured for a different region than `region`, preventing
      cross-region GCE subnetwork `CODE_GCE_RESOURCE_NOT_FOUND` failures.
    - Returns `""` when unset so Cloud Batch uses inline `allocationPolicy.instances[0].policy`.
    """
    clean_proj = _validate_project_id(project_id)
    raw = os.getenv("PARABRICKS_INSTANCE_TEMPLATE", "").strip()
    if not raw:
        return ""
    if ".." in raw or "?" in raw or "#" in raw:
        raise ValueError(f"Invalid PARABRICKS_INSTANCE_TEMPLATE '{raw}'.")

    clean_reg = _validate_region(region) if region else None
    if "{region}" in raw:
        effective_reg = clean_reg or _validate_region(
            os.getenv("PARABRICKS_REGION", "us-central1").strip() or "us-central1"
        )
        resolved_raw = raw.replace("{region}", effective_reg)
    else:
        configured_reg = os.getenv("PARABRICKS_REGION", "").strip()
        if clean_reg and configured_reg:
            clean_cfg_reg = _validate_region(configured_reg)
            if clean_reg != clean_cfg_reg:
                raise ValueError(
                    f"PARABRICKS_INSTANCE_TEMPLATE '{raw}' is bound to "
                    f"PARABRICKS_REGION='{clean_cfg_reg}' and cannot be used in "
                    f"region '{clean_reg}' (its subnetwork is regional). Submit in "
                    f"region '{clean_cfg_reg}' or configure a '{{region}}' pattern "
                    "in PARABRICKS_INSTANCE_TEMPLATE."
                )
        resolved_raw = raw

    if _VPC_RESOURCE_RE.fullmatch(resolved_raw):
        return f"projects/{clean_proj}/global/instanceTemplates/{resolved_raw}"
    match = _GLOBAL_INSTANCE_TEMPLATE_RE.fullmatch(resolved_raw)
    if not match or match.group(1) != clean_proj:
        raise ValueError(
            f"Invalid PARABRICKS_INSTANCE_TEMPLATE '{raw}': must be a template name or "
            f"'projects/{clean_proj}/global/instanceTemplates/<name>' in the same project."
        )
    return resolved_raw


def _infer_gpu_type_from_machine_type(machine_type: str) -> str:
    """Infer the matching Parabricks GPU tier from a GCE machine type family prefix."""
    clean_mt = _validate_machine_type(machine_type)
    for gpu_key, tier in GPU_TIER_CATALOG.items():
        if clean_mt.startswith(str(tier["machine_family_prefix"])):
            return gpu_key
    supported_prefixes = sorted(
        str(t["machine_family_prefix"]) for t in GPU_TIER_CATALOG.values()
    )
    raise ValueError(
        f"Machine type '{clean_mt}' does not match any supported Parabricks GPU family "
        f"prefix ({supported_prefixes})."
    )


def _resolve_instance_template_gpu_type(instance_template: str) -> str | None:
    """Resolve the GPU tier pinned to `PARABRICKS_INSTANCE_TEMPLATE`.

    Checks `PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE` first (explicit override), then
    infers the tier from unambiguous canonical template name tokens (`l4`/`g2`,
    `h100`/`a3`, `rtx`/`pro6000`/`rtxpro6000`/`blackwell`/`g4`). Returns `None`
    if no unambiguous tier can be determined.
    """
    raw_env = os.getenv("PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE", "").strip()
    if raw_env:
        return _validate_gpu_type(raw_env, allow_auto=False)
    tpl_name = (instance_template or "").rsplit("/", 1)[-1].lower()
    if not tpl_name:
        return None
    tokens = set(re.split(r"[-_]+", tpl_name))
    matched_tiers: set[str] = set()
    if tokens & {"l4", "g2"}:
        matched_tiers.add("nvidia-l4")
    if tokens & {"h100", "a3"}:
        matched_tiers.add("nvidia-h100-80gb")
    if tokens & {"rtx", "pro6000", "rtxpro6000", "blackwell", "g4"}:
        matched_tiers.add("nvidia-rtx-pro-6000")
    if len(matched_tiers) == 1:
        return next(iter(matched_tiers))
    return None


def _validate_caller(caller: str | None) -> str:
    """Validate that `caller` is a supported NVIDIA Clara Parabricks variant caller."""
    cleaned = (caller or "deepvariant").strip().lower()
    if cleaned not in PARABRICKS_CALLER_OPTIONS:
        supported = sorted(PARABRICKS_CALLER_OPTIONS.keys())
        raise ValueError(
            f"Unsupported variant caller '{caller}'. Supported callers: {supported}."
        )
    return cleaned


def _validate_gpu_count(gpu_count: int, gpu_type: str = "auto") -> int:
    """Validate `gpu_count` against the supported GPU counts for `gpu_type` (fail closed)."""
    if isinstance(gpu_count, bool) or not isinstance(gpu_count, int):
        raise ValueError(
            f"Invalid gpu_count '{gpu_count}'. Must be an integer in [1, 2, 4, 8]."
        )
    clean_gpu = _validate_gpu_type(gpu_type, allow_auto=True)
    if clean_gpu == "auto":
        valid_counts = sorted(
            {
                cnt
                for tier in GPU_TIER_CATALOG.values()
                for cnt in tier["machine_types_by_count"].keys()
            }
        )
    else:
        valid_counts = sorted(
            GPU_TIER_CATALOG[clean_gpu]["machine_types_by_count"].keys()
        )
    if gpu_count not in valid_counts:
        raise ValueError(
            f"Unsupported gpu_count={gpu_count} for `{clean_gpu}`. "
            f"Supported GPU counts are {valid_counts}."
        )
    return gpu_count


def build_instance_flexibility_policy(
    gpu_type: str,
    gpu_count: int = 1,
    preferred_machine_type: str | None = None,
    use_spot_gpus: bool = False,
) -> tuple[dict[str, Any], str, int]:
    """Build a Cloud Batch `instanceFlexibilityPolicy` with disk- and provisioning-compatible GPU tiers.

    Returns:
        `(instance_flexibility_policy_dict, boot_disk_type, boot_disk_size_gb)`
        - Uses whole-GPU machine types only (excludes fractional `g4-standard-24` so
          Cloud Batch `installGpuDrivers: true` remains supported).
        - Includes `a3-highgpu-{1,2,4}g` ONLY when `use_spot_gpus=True` (`SPOT`), since
          Compute Engine does not support `STANDARD` (On-Demand) provisioning on A3 High
          sub-8 GPU shapes (only `a3-highgpu-8g` supports `STANDARD`).
        - Raises `ValueError` if `gpu_count` is not a supported whole-GPU count, if a caller
          explicitly requests `nvidia-h100-80gb` with `gpu_count < 8` and `use_spot_gpus=False`,
          or supplies an incompatible `preferred_machine_type`.
        - Uses `hyperdisk-balanced` (200 GB) on G4/A3 pools and `pd-balanced` (200 GB) on G2.
    """
    clean_gpu = _validate_gpu_type(gpu_type)
    tier = GPU_TIER_CATALOG[clean_gpu]
    norm_count = _validate_gpu_count(gpu_count, clean_gpu)

    if clean_gpu == "nvidia-h100-80gb" and norm_count < 8 and not use_spot_gpus:
        raise ValueError(
            f"Unsupported provisioning model: NVIDIA H100 80GB with {norm_count} GPU(s) "
            f"(`a3-highgpu-{norm_count}g`) does not support STANDARD (On-Demand) provisioning "
            "on Compute Engine; A3 sub-8 GPU shapes only support SPOT (or FLEX_START, which "
            "is incompatible with Cloud Batch instanceFlexibilityPolicy). Pass "
            "`use_spot_gpus=True` for Spot H100s, request `gpu_count=8` (`a3-highgpu-8g`) "
            "for On-Demand, or use `nvidia-rtx-pro-6000` (`g4-standard-48`) / `nvidia-l4`."
        )

    primary_mts = list(tier["machine_types_by_count"][norm_count])
    fallback_mts = list(tier["fallback_pool_by_count"].get(norm_count, []))

    if not use_spot_gpus:
        primary_mts = [m for m in primary_mts if m not in _SPOT_ONLY_A3_MACHINE_TYPES]
        fallback_mts = [m for m in fallback_mts if m not in _SPOT_ONLY_A3_MACHINE_TYPES]

    if preferred_machine_type:
        clean_mt = _validate_machine_type(preferred_machine_type)
        if clean_mt in _FRACTIONAL_GPU_MACHINE_TYPES:
            raise ValueError(
                f"Machine type '{clean_mt}' is a fractional vGPU shape and cannot be mixed "
                "with whole-GPU Cloud Batch instanceFlexibilityPolicy + installGpuDrivers."
            )
        if not use_spot_gpus and clean_mt in _SPOT_ONLY_A3_MACHINE_TYPES:
            raise ValueError(
                f"Machine type '{clean_mt}' only supports SPOT provisioning on Compute Engine "
                "and cannot be used with provisioningModel='STANDARD'. Set use_spot_gpus=True."
            )
        # Fail fast if preferred_machine_type does not match the selected GPU family
        family_prefix = str(tier["machine_family_prefix"])
        if not clean_mt.startswith(family_prefix):
            raise ValueError(
                f"Incompatible preferred_machine_type '{clean_mt}' for gpu_type '{clean_gpu}': "
                f"expected machine family prefix '{family_prefix}' "
                f"(e.g., {', '.join(primary_mts)})."
            )
        # Fail fast if preferred_machine_type is a known shape for a different GPU count
        known_count_for_mt: int | None = None
        for cnt, mts in tier["machine_types_by_count"].items():
            if clean_mt in mts:
                known_count_for_mt = cnt
                break
        if known_count_for_mt is None:
            for cnt, mts in tier["fallback_pool_by_count"].items():
                if clean_mt in mts:
                    known_count_for_mt = cnt
                    break
        if known_count_for_mt is not None and known_count_for_mt != norm_count:
            raise ValueError(
                f"Incompatible preferred_machine_type '{clean_mt}' ({known_count_for_mt} GPU(s)) "
                f"for gpu_count={norm_count} on '{clean_gpu}'. Pass `gpu_count={known_count_for_mt}` "
                f"or select a {norm_count}-GPU machine type (e.g., {', '.join(primary_mts)})."
            )
        primary_mts = [clean_mt] + [m for m in primary_mts if m != clean_mt]
        fallback_mts = [m for m in fallback_mts if m != clean_mt]

    selections: dict[str, dict[str, Any]] = {
        "primary-gpu-tier": {
            "machineTypes": primary_mts,
            "rank": 0,
        }
    }
    dedup_fallback = [m for m in fallback_mts if m not in primary_mts]
    if dedup_fallback:
        selections["fallback-gpu-tier"] = {
            "machineTypes": dedup_fallback,
            "rank": 1,
        }

    return (
        {"instanceSelections": selections},
        str(tier["boot_disk_type"]),
        int(tier["boot_disk_size_gb"]),
    )


def get_task_compute_resource(
    gpu_type: str, gpu_count: int = 1
) -> tuple[dict[str, int], int]:
    """Return `(compute_resource_dict, normalized_gpu_count)` for Cloud Batch `taskSpec`.

    Pairing explicit `allocationPolicy.instances[0].policy.accelerators` with a
    tier-appropriate `taskSpec.computeResource` ensures Cloud Batch constructs a
    matching GPU base Instance Template (rather than falling back to CPU-only
    `e2-highcpu-2` or fractional G4 shapes) and allocates adequate CPU/RAM for
    NVIDIA Clara Parabricks containers.
    """
    clean_gpu = _validate_gpu_type(gpu_type)
    tier = GPU_TIER_CATALOG[clean_gpu]
    norm_count = _validate_gpu_count(gpu_count, clean_gpu)
    res = tier["compute_resource_by_count"][norm_count]
    return (
        {"cpuMilli": int(res["cpuMilli"]), "memoryMib": int(res["memoryMib"])},
        norm_count,
    )
