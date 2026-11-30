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

"""ADK tool entry points for unified Cloud Batch Parabricks orchestration, AVI/VEP scoring, and cleanup.

Delegates configuration/validation (`parabricks_config`), per-user session state (`parabricks_state`),
unified Cloud Batch execution (`parabricks_batch`), and QC/VEP/HTML/Markdown reporting (`parabricks_report`)
to focused submodules.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
from datetime import UTC, datetime
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.tools.alphagenome_scoring import (
    ALPHAGENOME_ATLAS_BASE_URL,
    parse_and_score_alphagenome_output,
    query_alphagenome_variant_score,
    resolve_variant_identifiers,
)
from app.tools.gcs_bucket import _download_gcs_blob_bytes_sync, parse_gcs_uri
from app.tools.parabricks_batch import (
    _delete_live_batch_and_storage_sync,
    _discover_cohort_fastq_pairs_sync,
    _get_compute_authed_session,
    _inspect_cloud_batch_job_sync,
    _inspect_gpu_quotas_sync,
    _read_cohort_vcfs_if_present_sync,
    _read_gcs_text_if_present_sync,
    _submit_cloud_batch_job_sync,
    _upload_completed_report_artifacts_sync,
)
from app.tools.parabricks_config import (
    ALLOWED_GPU_TYPES,
    BUILT_IN_SAMPLE_DATASETS,
    CLOUD_SDK_SLIM_IMAGE,
    DEFAULT_GRCH38_REF,
    DEFAULT_GRCH38_REF_GCS_URI,
    DEFAULT_PARABRICKS_IMAGE,
    GPU_TIER_CATALOG,
    MAX_ATLAS_LIVE_QUERIES,
    MAX_INLINE_VARIANTS,
    MAX_VEP_ENRICH_VARIANTS,
    NVIDIA_GCP_GUIDE_URL,
    PARABRICKS_CALLER_OPTIONS,
    SAMPLES_DIR,
    UNIFORM_RUN_NOT_FOUND_ERROR,
    USER_CUSTOM_DATASETS_STATE_KEY,
    USER_RUN_REGISTRY_STATE_KEY,
    _resolve_instance_template,
    _resolve_orchestrator_sa,
    _resolve_output_bucket,
    _resolve_project_id,
    _resolve_subnet,
    _resolve_vpc_network,
    _resolve_worker_sa,
    _validate_batch_job_id,
    _validate_caller,
    _validate_dataset_uri_field,
    _validate_gpu_count,
    _validate_gpu_type,
    _validate_machine_type,
    _validate_region,
    _validate_run_id,
    _validate_zone,
    build_instance_flexibility_policy,
)
from app.tools.parabricks_report import (
    _compute_real_vcf_qc_metrics,
    _enrich_scored_variants_with_atlas_links,
    _score_unannotated_variants_via_atlas,
    generate_parabricks_alphagenome_html_report,
    generate_parabricks_alphagenome_markdown_report,
)
from app.tools.parabricks_state import (
    _constant_time_token_match,
    _current_invocation_id,
    _generate_run_id,
    _load_user_datasets,
    _load_user_run_registry,
    _mint_step1_confirmation_token,
    _mint_step2_output_delete_token,
    _save_user_datasets,
    _save_user_run_registry,
    _use_tool_context_state,
    _validate_tool_caller_or_error,
    reset_local_parabricks_state_for_tests,
)

logger = logging.getLogger(__name__)

_TERMINAL_FAILURE_BATCH_STATES: frozenset[str] = frozenset(
    {
        "FAILED",
        "CANCELLED",
        "DELETION_IN_PROGRESS",
        "DELETED_OR_NOT_FOUND",
    }
)


_ACTIVE_OR_UNKNOWN_BATCH_STATES: frozenset[str] = frozenset(
    {
        "QUEUED",
        "SCHEDULED",
        "RUNNING",
        "STATE_UNSPECIFIED",
        "UNKNOWN",
    }
)


def _is_terminal_failure_batch_state(batch_state: str) -> bool:
    """Return True when Cloud Batch has terminated in a non-success state."""
    upper = (batch_state or "").strip().upper()
    return upper in _TERMINAL_FAILURE_BATCH_STATES or upper.startswith(
        "STATUS_CHECK_ERROR"
    )


def _is_non_terminal_batch_state(batch_state: str) -> bool:
    """Return True when Cloud Batch has not yet reached a terminal state."""
    upper = (batch_state or "").strip().upper()
    return (
        not upper
        or upper in _ACTIVE_OR_UNKNOWN_BATCH_STATES
        or (upper != "SUCCEEDED" and not _is_terminal_failure_batch_state(upper))
    )


__all__ = [
    "ALLOWED_GPU_TYPES",
    "BUILT_IN_SAMPLE_DATASETS",
    "CLOUD_SDK_SLIM_IMAGE",
    "DEFAULT_GRCH38_REF",
    "DEFAULT_GRCH38_REF_GCS_URI",
    "DEFAULT_PARABRICKS_IMAGE",
    "GPU_TIER_CATALOG",
    "MAX_ATLAS_LIVE_QUERIES",
    "MAX_INLINE_VARIANTS",
    "MAX_VEP_ENRICH_VARIANTS",
    "NVIDIA_GCP_GUIDE_URL",
    "PARABRICKS_CALLER_OPTIONS",
    "SAMPLES_DIR",
    "UNIFORM_RUN_NOT_FOUND_ERROR",
    "USER_CUSTOM_DATASETS_STATE_KEY",
    "USER_RUN_REGISTRY_STATE_KEY",
    "_compute_real_vcf_qc_metrics",
    "_delete_live_batch_and_storage_sync",
    "_discover_cohort_fastq_pairs_sync",
    "_download_gcs_blob_bytes_sync",
    "_enrich_scored_variants_with_atlas_links",
    "_get_compute_authed_session",
    "_inspect_cloud_batch_job_sync",
    "_inspect_gpu_quotas_sync",
    "_read_gcs_text_if_present_sync",
    "_resolve_orchestrator_sa",
    "_resolve_output_bucket",
    "_resolve_project_id",
    "_resolve_subnet",
    "_resolve_vpc_network",
    "_resolve_worker_sa",
    "_score_unannotated_variants_via_atlas",
    "_submit_cloud_batch_job_sync",
    "_upload_completed_report_artifacts_sync",
    "_use_tool_context_state",
    "build_instance_flexibility_policy",
    "check_gpu_quota_and_recommend_config",
    "check_parabricks_batch_job_status",
    "check_parabricks_pipeline_status",
    "confirm_and_delete_parabricks_resources",
    "deploy_and_run_parabricks_pipeline",
    "generate_parabricks_alphagenome_html_report",
    "generate_parabricks_alphagenome_markdown_report",
    "list_parabricks_datasets",
    "preview_parabricks_resource_cleanup",
    "query_alphagenome_variant_score",
    "register_custom_parabricks_dataset",
    "reset_local_parabricks_state_for_tests",
    "resolve_variant_identifiers",
    "submit_parabricks_cohort_batch_job",
]


def _build_live_scoring_summary(
    all_variants: list[dict[str, Any]],
    scored_variants: list[dict[str, Any]],
    eff_phred_threshold: float,
) -> tuple[int, bool, str | None]:
    """Compute live-scored count, truncation flag, and warning when unannotated calls exceed MAX_ATLAS_LIVE_QUERIES."""
    unannotated_total = sum(1 for v in all_variants if v.get("avi_phred") is None)
    variants_scored_live_count = sum(
        1 for v in scored_variants if v.get("avi_phred") is not None
    )
    live_scoring_truncated = unannotated_total > MAX_ATLAS_LIVE_QUERIES
    if not live_scoring_truncated:
        return variants_scored_live_count, False, None
    threshold_suffix = (
        f" and were excluded by phred_threshold={eff_phred_threshold}."
        if eff_phred_threshold > 0.0
        else "."
    )
    warning = (
        f"Live AlphaGenome Atlas API scoring was capped at the first "
        f"{MAX_ATLAS_LIVE_QUERIES} unannotated variants out of {len(all_variants)} "
        f"called variants ({variants_scored_live_count} returned numeric AVI Phred scores). "
        f"Remaining unannotated variants were not scored live{threshold_suffix}"
    )
    return variants_scored_live_count, True, warning


def _default_cleanup_options_summary(run_id: str, run_gcs_uri: str) -> dict[str, Any]:
    """Return post-report lifecycle summary without pre-minting confirmation tokens."""
    return {
        "note": (
            "Cloud Batch automatically deletes all worker VMs and ephemeral boot disks on completion. "
            "Original input and sample buckets are strictly read-only and NEVER deleted."
        ),
        "options": [
            {
                "cleanup_option": "keep_all_resources",
                "description": (
                    f"Keep generated outputs under `{run_gcs_uri}` (default; worker VMs auto-delete on completion)."
                ),
            },
            {
                "cleanup_option": "keep_storage_delete_compute",
                "description": (
                    f"Cancel active Cloud Batch job for `{run_id}` (if still running) while keeping generated GCS outputs."
                ),
            },
            {
                "cleanup_option": "delete_all_resources",
                "description": (
                    f"Cancel Cloud Batch job AND delete ONLY generated run outputs under `{run_gcs_uri}/` "
                    "(requires 2-turn Ask-Twice human confirmation)."
                ),
            },
        ],
    }


async def check_gpu_quota_and_recommend_config(
    regions: list[str] | None = None,
    sample_count: int = 1,
) -> dict[str, Any]:
    """Check live GCP regional quotas for G4/A3/G2 GPUs, estimate cost/runtime, and recommend config."""
    configured_region = (
        os.getenv("PARABRICKS_REGION", "us-central1").strip() or "us-central1"
    )
    default_regions = list(
        dict.fromkeys(
            [
                configured_region,
                "us-central1",
                "us-east1",
                "us-west1",
                "europe-west4",
            ]
        )
    )
    target_regions = regions or default_regions
    try:
        project_id = _resolve_project_id()
        validated_regions = [_validate_region(r) for r in target_regions]
    except ValueError as exc:
        return {"valid": False, "status": "error", "error": str(exc)}

    capped_samples = max(1, min(int(sample_count or 1), 10000))
    try:
        return await asyncio.to_thread(
            _inspect_gpu_quotas_sync,
            project_id,
            validated_regions,
            capped_samples,
        )
    except (ValueError, RuntimeError) as exc:
        return {"valid": False, "status": "error", "error": str(exc)}


async def list_parabricks_datasets(
    include_custom: bool = True,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """List built-in GRCh38 sample/cohort datasets and per-user registered custom datasets."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    custom_list: list[dict[str, Any]] = []
    if include_custom:
        custom_map = _load_user_datasets(tool_context)
        custom_list = list(custom_map.values())

    return {
        "source": "NVIDIA Clara Parabricks GRCh38 Dataset Catalog",
        "total_built_in_samples": len(BUILT_IN_SAMPLE_DATASETS),
        "built_in_samples": list(BUILT_IN_SAMPLE_DATASETS.values()),
        "total_custom_datasets": len(custom_list),
        "custom_user_datasets": custom_list,
    }


async def register_custom_parabricks_dataset(
    dataset_id: str,
    fastq_r1_uri: str,
    fastq_r2_uri: str = "",
    reference_fasta_uri: str = DEFAULT_GRCH38_REF_GCS_URI,
    recommended_caller: str = "deepvariant",
    target_genes: list[str] | None = None,
    description: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Register a custom per-user paired-end `gs://` FASTQ/VCF dataset in ADK session state."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    clean_id = (dataset_id or "").strip()
    if not re.fullmatch(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{1,63}$", clean_id):
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Invalid dataset_id '{dataset_id}'. Use 2-64 alphanumeric, '_' or '-' characters."
            ),
        }

    try:
        valid_r1 = _validate_dataset_uri_field(fastq_r1_uri, "fastq_r1_uri")
        valid_r2 = _validate_dataset_uri_field(fastq_r2_uri, "fastq_r2_uri")
        valid_ref = _validate_dataset_uri_field(
            reference_fasta_uri, "reference_fasta_uri"
        )
    except ValueError as exc:
        return {"valid": False, "status": "error", "error": str(exc)}

    if not valid_r1:
        return {
            "valid": False,
            "status": "error",
            "error": "fastq_r1_uri must be a valid `gs://bucket/object` URI.",
        }

    try:
        caller_key = _validate_caller(recommended_caller)
    except ValueError as exc:
        return {"valid": False, "status": "error", "error": str(exc)}

    record = {
        "dataset_id": clean_id,
        "dataset_kind": "custom_gcs_fastq",
        "name": f"Custom User Dataset ({clean_id})",
        "fastq_r1": valid_r1,
        "fastq_r2": valid_r2,
        "reference_fasta": valid_ref or DEFAULT_GRCH38_REF_GCS_URI,
        "reference_build": "GRCh38",
        "recommended_caller": caller_key,
        "target_genes": list(target_genes or []),
        "description": description
        or f"User-registered private GCS dataset {clean_id}.",
        "registered_at_utc": datetime.now(UTC).isoformat(),
    }
    user_ds = _load_user_datasets(tool_context)
    user_ds[clean_id] = record
    _save_user_datasets(tool_context, user_ds)

    return {
        "status": "REGISTERED",
        "dataset_id": clean_id,
        "dataset": record,
    }


async def deploy_and_run_parabricks_pipeline(
    dataset_path_or_id: str = "nvidia_parabricks_grch38_wgs_sample",
    caller: str = "deepvariant",
    gpu_type: str = "auto",
    gpu_count: int = 1,
    machine_type: str | None = None,
    region: str | None = None,
    zone: str | None = None,
    use_spot_gpus: bool = False,
    phred_threshold: float = 0.0,
    target_biosample: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Run a single-sample Parabricks pipeline via Google Cloud Batch (`taskCount=1`) or score a bundled VCF panel.

    - Bundled pre-called VCF benchmark panels (`cardio_pharmacogenomics_grch38_sample`,
      `splicing_regulatory_grch38_sample`) are scored immediately without billing GPU compute.
    - Real FASTQ datasets dispatch an asynchronous zero-public-IP **Google Cloud Batch**
      (`taskCount=1`) job using Instance Flexibility (`hyperdisk-balanced` on G4/A3, `pd-balanced` on G2)
      and regional multi-zone placement (`regions/<region>`). When `gpu_type="auto"`, automatically
      picks the highest GPU generation with live regional quota (G4 -> A3 -> G2 L4).
    """
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    try:
        project_id = _resolve_project_id()
        clean_reg = _validate_region(
            region or os.getenv("PARABRICKS_REGION", "us-central1")
        )
        clean_zone = _validate_zone(zone, clean_reg) if zone else None
        clean_gpu = _validate_gpu_type(gpu_type, allow_auto=True)
        clean_gpu_count = _validate_gpu_count(gpu_count, clean_gpu)
        caller_key = _validate_caller(caller)
        clean_mt = _validate_machine_type(machine_type) if machine_type else None
        bucket_name = _resolve_output_bucket(project_id)
        _resolve_instance_template(project_id, clean_reg)
    except ValueError as exc:
        return {"valid": False, "status": "error", "error": str(exc)}

    caller_meta = PARABRICKS_CALLER_OPTIONS[caller_key]
    user_ds = _load_user_datasets(tool_context)
    raw_input = (dataset_path_or_id or "nvidia_parabricks_grch38_wgs_sample").strip()

    if raw_input in BUILT_IN_SAMPLE_DATASETS:
        dataset_info = dict(BUILT_IN_SAMPLE_DATASETS[raw_input])
    elif raw_input in user_ds:
        dataset_info = dict(user_ds[raw_input])
    elif raw_input.lower().startswith("gs://"):
        parsed_uri = parse_gcs_uri(raw_input)
        if not parsed_uri.get("valid") or not parsed_uri.get("object_path"):
            return {
                "valid": False,
                "status": "error",
                "error": (
                    parsed_uri.get("error")
                    or f"Invalid GCS URI '{raw_input}': expected a full gs://bucket/object URI."
                ),
            }
        dataset_info = {
            "dataset_id": "custom_gcs_input",
            "dataset_kind": "custom_gcs_fastq",
            "name": f"Custom GCS Input ({parsed_uri['gcs_uri']})",
            "fastq_r1": parsed_uri["gcs_uri"],
            "fastq_r2": "",
            "reference_fasta": DEFAULT_GRCH38_REF_GCS_URI,
        }
    else:
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Unknown dataset '{raw_input}'. Provide a built-in dataset ID, a registered "
                "custom dataset ID, or a valid `gs://bucket/path` FASTQ URI."
            ),
        }

    run_id = _generate_run_id(f"{raw_input}:{caller_key}:{clean_reg}")
    run_prefix = f"runs/{run_id}"
    run_gcs_uri = f"gs://{bucket_name}/{run_prefix}"

    # Reject multi-sample cohort templates on the single-sample endpoint before provisioning GPU compute
    if dataset_info.get("dataset_kind") == "cohort_template":
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Dataset '{raw_input}' is a multi-sample cohort template "
                "(`dataset_kind='cohort_template'`) and cannot be launched via single-sample "
                "`deploy_and_run_parabricks_pipeline`. Use `submit_parabricks_cohort_batch_job` instead."
            ),
        }

    # Direct pre-called VCF benchmark panel scoring (zero billable GPU compute)
    if dataset_info.get("dataset_kind") == "bundled_vcf_panel":
        vcf_path = pathlib.Path(str(dataset_info.get("local_sample_vcf", "")))
        raw_vcf = vcf_path.read_text(encoding="utf-8") if vcf_path.is_file() else ""
        qc_metrics = _compute_real_vcf_qc_metrics(raw_vcf)
        parsed = await parse_and_score_alphagenome_output(
            alphagenome_data=raw_vcf,
            phred_threshold=phred_threshold,
        )
        all_variants = parsed.get("variants", [])
        inline_variants = all_variants[:MAX_INLINE_VARIANTS]
        enriched = await _enrich_scored_variants_with_atlas_links(
            inline_variants, target_biosample=target_biosample
        )
        return {
            "run_id": run_id,
            "status": "COMPLETED_DIRECT_VCF_PANEL_SCORING",
            "dataset": dataset_info,
            "variant_caller": caller_meta,
            "deployment_and_pipeline": {
                "execution_backend": "DIRECT_BUNDLED_VCF_PANEL_SCORING",
                "batch_job_created_in_gcp": False,
                "compute_cost_incurred": "$0.00 (no GPU job launched)",
            },
            "observed_qc_metrics": qc_metrics,
            "alphagenome_avi_results": {
                "status": "SCORED",
                "total_variants_called": len(all_variants),
                "variants_returned": len(enriched),
                "truncated_inline": len(all_variants) > MAX_INLINE_VARIANTS,
                "batch_atlas_url": parsed.get("batch_atlas_url"),
                "variants": enriched,
            },
        }

    fastq_r1_val = str(dataset_info.get("fastq_r1", "")).strip()
    archive_val = str(dataset_info.get("source_archive_url", "")).strip()
    if not fastq_r1_val.startswith("gs://") and (
        archive_val and not archive_val.lower().startswith(("https://", "http://"))
    ):
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Dataset '{raw_input}' has non-GCS `fastq_r1` and non-HTTP(S) "
                f"`source_archive_url` ('{archive_val}'). Provide a `gs://` FASTQ URI "
                "or an `https://` archive URL before submitting Cloud Batch."
            ),
        }

    # Unified Google Cloud Batch submission (`taskCount=1`) for real FASTQ workloads
    try:
        live = await asyncio.to_thread(
            _submit_cloud_batch_job_sync,
            project_id,
            clean_reg,
            run_id,
            bucket_name,
            caller_meta["caller_option"],
            clean_gpu,
            clean_gpu_count,
            clean_mt,
            bool(use_spot_gpus),
            False,
            1,
            1,
            dataset_info,
            "",
            clean_zone,
        )
    except (ValueError, RuntimeError) as exc:
        return {
            "valid": False,
            "status": "error",
            "run_id": run_id,
            "error": str(exc),
        }
    batch_res = live["batch_result"]
    if not batch_res.get("created_in_gcp"):
        return {
            "run_id": run_id,
            "status": batch_res.get("status", "QUOTA_OR_STOCKOUT_BLOCKED"),
            "deployment_and_pipeline": {
                "execution_backend": "GOOGLE_CLOUD_BATCH",
                "batch_job_created_in_gcp": False,
                **batch_res,
            },
            "alphagenome_avi_results": {
                "status": "NOT_STARTED",
                "variants": [],
            },
            "error": batch_res.get("error"),
        }

    registry = _load_user_run_registry(tool_context)
    registry[run_id] = {
        "run_id": run_id,
        "mode": "single_sample_batch",
        "project_id": project_id,
        "region": clean_reg,
        "zone": clean_zone,
        "batch_job_id": batch_res["batch_job_id"],
        "bucket_name": bucket_name,
        "run_prefix": run_prefix,
        "run_gcs_uri": run_gcs_uri,
        "vcf_gcs_uri": live["vcf_gcs_uri"],
        "bam_gcs_uri": live["bam_gcs_uri"],
        "report_gcs_uri": live["report_gcs_uri"],
        "markdown_report_gcs_uri": live["markdown_report_gcs_uri"],
        "html_report_gcs_uri": live["html_report_gcs_uri"],
        "html_browser_url": live["html_browser_url"],
        "gpu_type": batch_res.get("gpu_type", clean_gpu),
        "boot_disk_type": batch_res["boot_disk_type"],
        "instance_flexibility_summary": batch_res.get(
            "instance_flexibility_summary", ""
        ),
        "caller_meta": caller_meta,
        "dataset_name": dataset_info.get("name", raw_input),
        "phred_threshold": float(phred_threshold or 0.0),
        "target_biosample": target_biosample,
        "created_at_utc": datetime.now(UTC).isoformat(),
    }
    _save_user_run_registry(tool_context, registry)

    return {
        "run_id": run_id,
        "status": "RUNNING_ASYNCHRONOUSLY",
        "dataset": dataset_info,
        "variant_caller": caller_meta,
        "deployment_and_pipeline": {
            "execution_backend": "GOOGLE_CLOUD_BATCH_SINGLE_SAMPLE",
            "batch_job_created_in_gcp": True,
            **batch_res,
        },
        "gcs_artifacts": {
            "run_gcs_uri": run_gcs_uri,
            "job_spec_gcs_uri": live["job_spec_gcs_uri"],
            "expected_bam_gcs_uri": live["bam_gcs_uri"],
            "expected_vcf_gcs_uri": live["vcf_gcs_uri"],
            "expected_html_report_gcs_uri": live["html_report_gcs_uri"],
            "expected_markdown_report_gcs_uri": live["markdown_report_gcs_uri"],
        },
        "alphagenome_avi_results": {
            "status": "AWAITING_REAL_PARABRICKS_VCF",
            "variants": [],
            "note": (
                f"Poll `check_parabricks_pipeline_status(run_id='{run_id}')` to ingest real "
                "called variants, run Ensembl VEP + AlphaGenome AVI scoring, and publish private "
                "HTML/Markdown/JSON reports once Cloud Batch finishes."
            ),
        },
        "post_report_cleanup_options": _default_cleanup_options_summary(
            run_id, run_gcs_uri
        ),
    }


async def check_parabricks_pipeline_status(
    run_id: str = "latest",
    region: str | None = None,
    phred_threshold: float | None = None,
    target_biosample: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Poll a single-sample Cloud Batch Parabricks run, ingest real VCF/QC, enrich via AVI + VEP, and upload reports."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    registry = _load_user_run_registry(tool_context)
    raw_id = (run_id or "latest").strip()
    if raw_id == "latest":
        single_runs = [r for r in registry.values() if r.get("mode") != "cohort_batch"]
        if not single_runs:
            return {
                "valid": False,
                "status": "error",
                "found": False,
                "error": UNIFORM_RUN_NOT_FOUND_ERROR,
            }
        rec = sorted(single_runs, key=lambda x: str(x.get("created_at_utc", "")))[-1]
        resolved_run_id = rec["run_id"]
    else:
        try:
            resolved_run_id = _validate_run_id(raw_id)
        except ValueError as exc:
            return {
                "valid": False,
                "status": "error",
                "found": False,
                "error": str(exc),
            }
        rec = registry.get(resolved_run_id)
        if not rec:
            return {
                "valid": False,
                "status": "error",
                "found": False,
                "error": UNIFORM_RUN_NOT_FOUND_ERROR,
            }

    try:
        eff_region = _validate_region(region) if region else rec["region"]
    except ValueError as exc:
        return {
            "valid": False,
            "status": "error",
            "found": True,
            "run_id": resolved_run_id,
            "error": str(exc),
        }
    live = await asyncio.to_thread(
        _inspect_cloud_batch_job_sync,
        rec["project_id"],
        eff_region,
        rec["batch_job_id"],
        rec["bucket_name"],
        rec["run_prefix"],
    )
    batch_state = str(live.get("batch_state", "UNKNOWN"))
    vcf_obj_path = f"{rec['run_prefix']}/parabricks_called_variants.vcf"

    try:
        raw_vcf = await asyncio.to_thread(
            _read_gcs_text_if_present_sync, rec["bucket_name"], vcf_obj_path
        )
    except ValueError as exc:
        return {
            "run_id": resolved_run_id,
            "found": True,
            "pipeline_stage": "VCF_TOO_LARGE_FOR_INLINE_INGESTION",
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": "ERROR_VCF_EXCEEDS_SIZE_LIMIT",
                "variants": [],
                "error": str(exc),
            },
        }
    except RuntimeError as exc:
        return {
            "run_id": resolved_run_id,
            "found": True,
            "pipeline_stage": "GCS_READ_ERROR",
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": "GCS_READ_ERROR",
                "variants": [],
                "error": str(exc),
            },
        }

    # Never declare COMPLETED while Cloud Batch is still active/non-terminal,
    # even if a VCF has already appeared in GCS (e.g., runnable 3 still finishing).
    if _is_non_terminal_batch_state(batch_state):
        return {
            "run_id": resolved_run_id,
            "found": True,
            "pipeline_stage": batch_state,
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": (
                    "AWAITING_BATCH_JOB_COMPLETION"
                    if raw_vcf and raw_vcf.strip()
                    else "AWAITING_REAL_PARABRICKS_VCF"
                ),
                "variants": [],
            },
        }

    if not raw_vcf or not raw_vcf.strip():
        if _is_terminal_failure_batch_state(batch_state):
            return {
                "run_id": resolved_run_id,
                "found": True,
                "pipeline_stage": batch_state,
                "batch_job_status": live,
                "alphagenome_avi_results": {
                    "status": "BATCH_JOB_FAILED",
                    "variants": [],
                    "error": (
                        f"Cloud Batch job `{rec['batch_job_id']}` terminated in state "
                        f"`{batch_state}` before producing `{vcf_obj_path}`."
                    ),
                },
            }
        return {
            "run_id": resolved_run_id,
            "found": True,
            "pipeline_stage": "VCF_OUTPUT_MISSING",
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": "VCF_OUTPUT_MISSING",
                "variants": [],
                "error": (
                    f"Cloud Batch job `{rec['batch_job_id']}` terminated in state "
                    f"`SUCCEEDED`, but expected VCF output `{vcf_obj_path}` is missing "
                    "or empty in GCS. Polling will not produce new outputs; inspect "
                    "Cloud Batch logs or re-run the pipeline."
                ),
            },
        }

    runtime_qc: dict[str, Any] = {}
    try:
        qc_text = await asyncio.to_thread(
            _read_gcs_text_if_present_sync,
            rec["bucket_name"],
            f"{rec['run_prefix']}/qc_metrics.json",
        )
    except (ValueError, RuntimeError):
        qc_text = None
    if qc_text:
        try:
            runtime_qc = json.loads(qc_text)
        except json.JSONDecodeError:
            runtime_qc = {}

    qc_metrics = _compute_real_vcf_qc_metrics(raw_vcf, runtime_qc=runtime_qc)
    # Parse unannotated Parabricks VCF with threshold=0.0 first so live Atlas scoring
    # populates `avi_phred` before `phred_threshold` filtering is applied.
    parsed = await parse_and_score_alphagenome_output(
        alphagenome_data=raw_vcf,
        phred_threshold=0.0,
    )
    all_variants = parsed.get("variants", [])
    inline_variants = all_variants[:MAX_INLINE_VARIANTS]
    scored_or_vep = await _score_unannotated_variants_via_atlas(inline_variants)
    scored_or_vep.sort(
        key=lambda r: (
            r.get("avi_phred") is not None,
            float(r["avi_phred"]) if r.get("avi_phred") is not None else -1.0,
        ),
        reverse=True,
    )
    eff_phred_threshold = (
        float(phred_threshold)
        if phred_threshold is not None
        else float(rec.get("phred_threshold", 0.0) or 0.0)
    )
    eff_target_biosample = (
        target_biosample
        if target_biosample is not None
        else rec.get("target_biosample")
    )
    (
        variants_scored_live_count,
        live_scoring_truncated,
        live_scoring_warning,
    ) = _build_live_scoring_summary(all_variants, scored_or_vep, eff_phred_threshold)
    if eff_phred_threshold > 0.0:
        scored_or_vep = [
            v
            for v in scored_or_vep
            if v.get("avi_phred") is not None
            and float(v["avi_phred"]) >= eff_phred_threshold
        ]
    enriched = await _enrich_scored_variants_with_atlas_links(
        scored_or_vep, target_biosample=eff_target_biosample
    )

    compute_summary = (
        "Unified Google Cloud Batch (`taskCount=1`): worker VM and ephemeral boot disk "
        "automatically deleted upon completion."
    )
    md_text = generate_parabricks_alphagenome_markdown_report(
        run_id=resolved_run_id,
        project_id=rec["project_id"],
        region=eff_region,
        batch_job_id=rec["batch_job_id"],
        job_status=batch_state,
        compute_summary=compute_summary,
        gpu_config=rec["gpu_type"],
        boot_disk_type=rec.get("boot_disk_type", "hyperdisk-balanced"),
        caller_meta=rec["caller_meta"],
        qc_metrics=qc_metrics,
        dataset_name=rec["dataset_name"],
        scored_variants=enriched,
        run_gcs_uri=rec["run_gcs_uri"],
        instance_flexibility_summary=rec.get("instance_flexibility_summary", ""),
        live_scoring_warning=live_scoring_warning,
    )
    html_text = generate_parabricks_alphagenome_html_report(
        run_id=resolved_run_id,
        project_id=rec["project_id"],
        region=eff_region,
        batch_job_id=rec["batch_job_id"],
        job_status=batch_state,
        compute_summary=compute_summary,
        gpu_config=rec["gpu_type"],
        boot_disk_type=rec.get("boot_disk_type", "hyperdisk-balanced"),
        caller_meta=rec["caller_meta"],
        qc_metrics=qc_metrics,
        dataset_name=rec["dataset_name"],
        scored_variants=enriched,
        run_gcs_uri=rec["run_gcs_uri"],
        instance_flexibility_summary=rec.get("instance_flexibility_summary", ""),
        live_scoring_warning=live_scoring_warning,
    )
    is_terminal_failure = _is_terminal_failure_batch_state(batch_state)
    single_issue_msg = ""
    if is_terminal_failure:
        pipeline_stage = batch_state
        avi_status = "PARTIAL_RESULTS_BATCH_JOB_FAILED"
        single_issue_msg = (
            f"Cloud Batch job `{rec['batch_job_id']}` terminated in state "
            f"`{batch_state}` even though `{vcf_obj_path}` was present in GCS. "
            "Returned variants may reflect partial or stale outputs from a failed attempt."
        )
    else:
        pipeline_stage = "COMPLETED"
        avi_status = "SCORED_AND_ANNOTATED"

    report_payload: dict[str, Any] = {
        "run_id": resolved_run_id,
        "batch_job_id": rec["batch_job_id"],
        "region": eff_region,
        "pipeline_stage": pipeline_stage,
        "observed_qc_metrics": qc_metrics,
        "total_variants_called": len(all_variants),
        "variants_scored_live_count": variants_scored_live_count,
        "live_scoring_truncated": live_scoring_truncated,
        "variants": enriched,
    }
    if live_scoring_warning:
        report_payload["live_scoring_warning"] = live_scoring_warning
    if single_issue_msg:
        report_payload["error"] = single_issue_msg
    report_upload_error: str | None = None
    try:
        uploaded_artifacts = await asyncio.to_thread(
            _upload_completed_report_artifacts_sync,
            rec["project_id"],
            rec["bucket_name"],
            rec["run_prefix"],
            "alphagenome_atlas_report.json",
            "alphagenome_atlas_report.md",
            "alphagenome_atlas_report.html",
            report_payload,
            md_text,
            html_text,
        )
    except RuntimeError as exc:
        uploaded_artifacts = []
        report_upload_error = str(exc)

    single_avi_results: dict[str, Any] = {
        "status": avi_status,
        "total_variants_called": len(all_variants),
        "variants_scored_live_count": variants_scored_live_count,
        "live_scoring_truncated": live_scoring_truncated,
        "variants_returned": len(enriched),
        "truncated_inline": len(all_variants) > MAX_INLINE_VARIANTS,
        "batch_atlas_url": (
            enriched[0].get("atlas_url") if enriched else ALPHAGENOME_ATLAS_BASE_URL
        ),
        "variants": enriched,
    }
    if live_scoring_warning:
        single_avi_results["live_scoring_warning"] = live_scoring_warning
    if single_issue_msg:
        single_avi_results["error"] = single_issue_msg
    single_resp: dict[str, Any] = {
        "run_id": resolved_run_id,
        "found": True,
        "pipeline_stage": pipeline_stage,
        "batch_job_status": live,
        "observed_qc_metrics": qc_metrics,
        "alphagenome_avi_results": single_avi_results,
        "report_gcs_uri": None if report_upload_error else rec["report_gcs_uri"],
        "markdown_report_gcs_uri": (
            None if report_upload_error else rec["markdown_report_gcs_uri"]
        ),
        "html_report_gcs_uri": (
            None if report_upload_error else rec["html_report_gcs_uri"]
        ),
        "html_browser_url": None if report_upload_error else rec["html_browser_url"],
        "uploaded_report_artifacts": uploaded_artifacts,
        "post_report_cleanup_options": _default_cleanup_options_summary(
            resolved_run_id, rec["run_gcs_uri"]
        ),
    }
    if single_issue_msg:
        single_resp["error"] = single_issue_msg
    if report_upload_error:
        single_resp["report_upload_error"] = report_upload_error
    return single_resp


async def submit_parabricks_cohort_batch_job(
    cohort_gcs_prefix_or_id: str = "multi_sample_100_paired_fastq_cohort",
    sample_pair_count: int = 100,
    max_parallel_gpu_vms: int = 10,
    caller: str = "deepvariant",
    gpu_type: str = "auto",
    machine_type: str | None = None,
    region: str | None = None,
    use_spot_gpus: bool = True,
    phred_threshold: float = 0.0,
    target_biosample: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Submit a high-throughput multi-sample paired-end FASTQ cohort array job via Google Cloud Batch."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    try:
        project_id = _resolve_project_id()
        clean_reg = _validate_region(
            region or os.getenv("PARABRICKS_REGION", "us-central1")
        )
        clean_gpu = _validate_gpu_type(gpu_type, allow_auto=True)
        clean_caller = _validate_caller(caller)
        clean_mt = _validate_machine_type(machine_type) if machine_type else None
        if (
            isinstance(sample_pair_count, bool)
            or not isinstance(sample_pair_count, int)
            or not (1 <= sample_pair_count <= 1000)
        ):
            raise ValueError(
                f"Invalid sample_pair_count={sample_pair_count}. Must be an integer between 1 and 1000."
            )
        if (
            isinstance(max_parallel_gpu_vms, bool)
            or not isinstance(max_parallel_gpu_vms, int)
            or not (1 <= max_parallel_gpu_vms <= 1000)
        ):
            raise ValueError(
                f"Invalid max_parallel_gpu_vms={max_parallel_gpu_vms}. Must be an integer between 1 and 1000."
            )
        bucket_name = _resolve_output_bucket(project_id)
        _resolve_instance_template(project_id, clean_reg)
    except ValueError as exc:
        return {"valid": False, "status": "error", "error": str(exc)}

    raw_cohort = (cohort_gcs_prefix_or_id or "").strip()
    if raw_cohort == "multi_sample_100_paired_fastq_cohort":
        cohort_prefix = f"gs://{bucket_name}/cohorts/cohort_100_paired_fastq"
    elif raw_cohort.lower().startswith("gs://"):
        parsed_c = parse_gcs_uri(raw_cohort)
        if not parsed_c.get("valid"):
            return {"valid": False, "status": "error", "error": parsed_c.get("error")}
        cohort_prefix = parsed_c["gcs_uri"]
    else:
        return {
            "valid": False,
            "status": "error",
            "error": (
                f"Invalid cohort_gcs_prefix_or_id '{raw_cohort}'. Provide a `gs://bucket/prefix` "
                "directory containing paired R1/R2 `.fq.gz` files or `multi_sample_100_paired_fastq_cohort`."
            ),
        }

    run_id = _generate_run_id(f"cohort:{cohort_prefix}:{caller}:{clean_reg}")
    run_prefix = f"runs/{run_id}"
    try:
        live = await asyncio.to_thread(
            _submit_cloud_batch_job_sync,
            project_id,
            clean_reg,
            run_id,
            bucket_name,
            clean_caller,
            clean_gpu,
            1,
            clean_mt,
            bool(use_spot_gpus),
            True,
            sample_pair_count,
            max_parallel_gpu_vms,
            {"dataset_id": raw_cohort, "name": f"Cohort Batch ({cohort_prefix})"},
            cohort_prefix,
        )
    except (ValueError, RuntimeError) as exc:
        return {
            "valid": False,
            "status": "error",
            "run_id": run_id,
            "error": str(exc),
        }
    batch_res = live["batch_result"]
    if not batch_res.get("created_in_gcp"):
        return {
            "run_id": run_id,
            "status": batch_res.get("status", "QUOTA_OR_STOCKOUT_BLOCKED"),
            "cloud_batch_deployment": {
                "batch_job_created_in_gcp": False,
                **batch_res,
            },
            "alphagenome_avi_results": {"status": "NOT_STARTED", "variants": []},
            "error": batch_res.get("error"),
        }

    registry = _load_user_run_registry(tool_context)
    registry[run_id] = {
        "run_id": run_id,
        "mode": "cohort_batch",
        "project_id": project_id,
        "region": clean_reg,
        "batch_job_id": batch_res["batch_job_id"],
        "bucket_name": bucket_name,
        "run_prefix": run_prefix,
        "run_gcs_uri": live["run_gcs_uri"],
        "vcf_gcs_uri": live["vcf_gcs_uri"],
        "report_gcs_uri": live["report_gcs_uri"],
        "markdown_report_gcs_uri": live["markdown_report_gcs_uri"],
        "html_report_gcs_uri": live["html_report_gcs_uri"],
        "html_browser_url": live["html_browser_url"],
        "gpu_type": batch_res.get("gpu_type", clean_gpu),
        "boot_disk_type": batch_res["boot_disk_type"],
        "instance_flexibility_summary": batch_res.get(
            "instance_flexibility_summary", ""
        ),
        "caller_meta": live["caller_meta"],
        "dataset_name": f"Cohort ({cohort_prefix})",
        "task_count": batch_res.get("task_count", sample_pair_count),
        "phred_threshold": float(phred_threshold or 0.0),
        "target_biosample": target_biosample,
        "created_at_utc": datetime.now(UTC).isoformat(),
    }
    _save_user_run_registry(tool_context, registry)

    return {
        "run_id": run_id,
        "batch_job_id": batch_res["batch_job_id"],
        "status": "COHORT_BATCH_SUBMITTED_ASYNCHRONOUSLY",
        "cohort_summary": {
            "cohort_gcs_prefix": cohort_prefix,
            "paired_end_samples_scheduled": batch_res.get(
                "task_count", sample_pair_count
            ),
            "effective_parallelism": batch_res.get("effective_parallelism", 1),
            "provisioning_model": batch_res.get("provisioning_model", "SPOT"),
        },
        "cloud_batch_deployment": {
            "batch_job_created_in_gcp": True,
            **batch_res,
        },
        "alphagenome_avi_results": {
            "status": "AWAITING_REAL_COHORT_VCFS",
            "variants": [],
        },
        "post_report_cleanup_options": _default_cleanup_options_summary(
            run_id, live["run_gcs_uri"]
        ),
    }


async def check_parabricks_batch_job_status(
    batch_job_id: str = "latest",
    region: str | None = None,
    phred_threshold: float | None = None,
    target_biosample: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Poll a Cloud Batch cohort job, aggregate completed VCF outputs, enrich via AVI + VEP, and upload reports."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    registry = _load_user_run_registry(tool_context)
    raw_id = (batch_job_id or "latest").strip()
    rec: dict[str, Any] | None = None
    if raw_id == "latest":
        cohort_runs = [r for r in registry.values() if r.get("mode") == "cohort_batch"]
        if cohort_runs:
            rec = sorted(cohort_runs, key=lambda x: str(x.get("created_at_utc", "")))[
                -1
            ]
    else:
        try:
            clean_jid = _validate_batch_job_id(raw_id)
        except ValueError as exc:
            return {
                "valid": False,
                "status": "error",
                "found": False,
                "error": str(exc),
            }
        for candidate in registry.values():
            if candidate.get("batch_job_id") == clean_jid:
                rec = candidate
                break

    if not rec:
        return {
            "valid": False,
            "status": "error",
            "found": False,
            "error": UNIFORM_RUN_NOT_FOUND_ERROR,
        }

    try:
        eff_region = _validate_region(region) if region else rec["region"]
    except ValueError as exc:
        return {
            "valid": False,
            "status": "error",
            "found": True,
            "run_id": rec["run_id"],
            "batch_job_id": rec["batch_job_id"],
            "error": str(exc),
        }
    live = await asyncio.to_thread(
        _inspect_cloud_batch_job_sync,
        rec["project_id"],
        eff_region,
        rec["batch_job_id"],
        rec["bucket_name"],
        rec["run_prefix"],
    )
    batch_state = str(live.get("batch_state", "RUNNING"))
    expected_samples = max(1, int(rec.get("task_count", 1) or 1))
    try:
        cohort_vcfs = await asyncio.to_thread(
            _read_cohort_vcfs_if_present_sync,
            rec["project_id"],
            rec["bucket_name"],
            rec["run_prefix"],
        )
    except ValueError as exc:
        return {
            "run_id": rec["run_id"],
            "batch_job_id": rec["batch_job_id"],
            "found": True,
            "pipeline_stage": "VCF_TOO_LARGE_FOR_INLINE_INGESTION",
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": "ERROR_VCF_EXCEEDS_SIZE_LIMIT",
                "variants": [],
                "error": str(exc),
            },
            "error": str(exc),
        }
    except RuntimeError as exc:
        return {
            "run_id": rec["run_id"],
            "batch_job_id": rec["batch_job_id"],
            "found": True,
            "pipeline_stage": "GCS_READ_ERROR",
            "batch_job_status": live,
            "alphagenome_avi_results": {
                "status": "GCS_READ_ERROR",
                "variants": [],
                "error": str(exc),
            },
            "error": str(exc),
        }

    raw_vcf = cohort_vcfs.get("raw_vcf")
    sample_vcf_uris: list[str] = list(cohort_vcfs.get("sample_vcf_uris") or [])
    vcf_source_mode = str(cohort_vcfs.get("source_mode", "none"))
    carrier_counts: dict[str, int] = dict(cohort_vcfs.get("carrier_counts") or {})

    # Never declare COMPLETED while the Cloud Batch cohort job is still active/non-terminal,
    # regardless of whether expected_samples == 1, all per-sample VCFs have already landed,
    # or a joint VCF is present in GCS.
    if _is_non_terminal_batch_state(batch_state):
        all_vcfs_landed = bool(
            raw_vcf
            and raw_vcf.strip()
            and (
                vcf_source_mode == "joint_vcf"
                or len(sample_vcf_uris) >= expected_samples
            )
        )
        return {
            "run_id": rec["run_id"],
            "batch_job_id": rec["batch_job_id"],
            "found": True,
            "pipeline_stage": batch_state,
            "batch_job_status": live,
            "completed_sample_vcf_count": len(sample_vcf_uris),
            "expected_sample_count": expected_samples,
            "completed_sample_vcfs": sample_vcf_uris,
            "alphagenome_avi_results": {
                "status": (
                    "AWAITING_BATCH_JOB_COMPLETION"
                    if all_vcfs_landed
                    else "AWAITING_REAL_COHORT_VCFS"
                ),
                "variants": [],
            },
        }

    if not raw_vcf or not raw_vcf.strip():
        if _is_terminal_failure_batch_state(batch_state):
            return {
                "run_id": rec["run_id"],
                "batch_job_id": rec["batch_job_id"],
                "found": True,
                "pipeline_stage": batch_state,
                "batch_job_status": live,
                "completed_sample_vcf_count": 0,
                "expected_sample_count": expected_samples,
                "alphagenome_avi_results": {
                    "status": "BATCH_JOB_FAILED",
                    "variants": [],
                    "error": (
                        f"Cloud Batch cohort job `{rec['batch_job_id']}` terminated in state "
                        f"`{batch_state}` without producing per-sample VCF outputs under "
                        f"`{rec['run_gcs_uri']}/samples/`."
                    ),
                },
            }
        return {
            "run_id": rec["run_id"],
            "batch_job_id": rec["batch_job_id"],
            "found": True,
            "pipeline_stage": "VCF_OUTPUT_MISSING",
            "batch_job_status": live,
            "completed_sample_vcf_count": 0,
            "expected_sample_count": expected_samples,
            "alphagenome_avi_results": {
                "status": "VCF_OUTPUT_MISSING",
                "variants": [],
                "error": (
                    f"Cloud Batch cohort job `{rec['batch_job_id']}` terminated in state "
                    f"`SUCCEEDED`, but no non-empty per-sample VCF outputs were found under "
                    f"`{rec['run_gcs_uri']}/samples/`. Polling will not produce new outputs; "
                    "inspect Cloud Batch logs or re-run the cohort job."
                ),
            },
        }

    qc_metrics = _compute_real_vcf_qc_metrics(raw_vcf)
    qc_metrics["cohort_completed_sample_vcfs"] = len(sample_vcf_uris)
    qc_metrics["cohort_expected_samples"] = expected_samples
    qc_metrics["cohort_vcf_source_mode"] = vcf_source_mode
    # Parse unannotated Parabricks VCFs with threshold=0.0 first so live Atlas scoring
    # populates `avi_phred` before `phred_threshold` filtering is applied.
    parsed = await parse_and_score_alphagenome_output(
        alphagenome_data=raw_vcf,
        phred_threshold=0.0,
    )
    all_variants = parsed.get("variants", [])
    inline_variants = all_variants[:MAX_INLINE_VARIANTS]
    scored_or_vep = await _score_unannotated_variants_via_atlas(inline_variants)
    scored_or_vep.sort(
        key=lambda r: (
            r.get("avi_phred") is not None,
            float(r["avi_phred"]) if r.get("avi_phred") is not None else -1.0,
        ),
        reverse=True,
    )
    eff_phred_threshold = (
        float(phred_threshold)
        if phred_threshold is not None
        else float(rec.get("phred_threshold", 0.0) or 0.0)
    )
    eff_target_biosample = (
        target_biosample
        if target_biosample is not None
        else rec.get("target_biosample")
    )
    (
        variants_scored_live_count,
        live_scoring_truncated,
        live_scoring_warning,
    ) = _build_live_scoring_summary(all_variants, scored_or_vep, eff_phred_threshold)
    if eff_phred_threshold > 0.0:
        scored_or_vep = [
            v
            for v in scored_or_vep
            if v.get("avi_phred") is not None
            and float(v["avi_phred"]) >= eff_phred_threshold
        ]
    enriched = await _enrich_scored_variants_with_atlas_links(
        scored_or_vep, target_biosample=eff_target_biosample
    )
    if carrier_counts:
        for var in enriched:
            cid = str(var.get("variant_id") or var.get("canonical_id") or "")
            if cid in carrier_counts:
                var["observed_cohort_carriers"] = carrier_counts[cid]
                var["cohort_samples_evaluated"] = len(sample_vcf_uris)

    is_terminal_failure = _is_terminal_failure_batch_state(batch_state)
    is_incomplete_cohort = (
        vcf_source_mode == "aggregated_per_sample_vcfs"
        and expected_samples > 0
        and len(sample_vcf_uris) < expected_samples
    )
    cohort_issue_key = ""
    cohort_issue_msg = ""
    if is_terminal_failure:
        pipeline_stage = batch_state
        avi_status = "PARTIAL_RESULTS_BATCH_JOB_FAILED"
        cohort_issue_key = "error"
        cohort_issue_msg = (
            f"Cloud Batch cohort job `{rec['batch_job_id']}` terminated in state "
            f"`{batch_state}` with {len(sample_vcf_uris)}/{expected_samples} sample VCF(s) "
            "produced. Returned variants reflect partial outputs only."
        )
    elif is_incomplete_cohort:
        pipeline_stage = "PARTIALLY_COMPLETED"
        avi_status = "PARTIAL_RESULTS_MISSING_SAMPLES"
        cohort_issue_key = "warning"
        cohort_issue_msg = (
            f"Cloud Batch cohort job `{rec['batch_job_id']}` ended in state `{batch_state}` "
            f"with only {len(sample_vcf_uris)}/{expected_samples} expected sample VCF(s) present."
        )
    else:
        pipeline_stage = "COMPLETED"
        avi_status = "SCORED_AND_ANNOTATED"

    compute_summary = (
        "Google Cloud Batch Cohort Array: all parallel GPU worker VMs and ephemeral boot disks "
        "automatically deleted upon completion."
    )
    cohort_report_warnings = [w for w in (cohort_issue_msg, live_scoring_warning) if w]
    cohort_report_warning: str | None = (
        " | ".join(cohort_report_warnings) if cohort_report_warnings else None
    )
    md_text = generate_parabricks_alphagenome_markdown_report(
        run_id=rec["run_id"],
        project_id=rec["project_id"],
        region=eff_region,
        batch_job_id=rec["batch_job_id"],
        job_status=str(live.get("batch_state", "SUCCEEDED")),
        compute_summary=compute_summary,
        gpu_config=rec["gpu_type"],
        boot_disk_type=rec.get("boot_disk_type", "hyperdisk-balanced"),
        caller_meta=rec["caller_meta"],
        qc_metrics=qc_metrics,
        dataset_name=rec["dataset_name"],
        scored_variants=enriched,
        run_gcs_uri=rec["run_gcs_uri"],
        instance_flexibility_summary=rec.get("instance_flexibility_summary", ""),
        live_scoring_warning=cohort_report_warning,
    )
    html_text = generate_parabricks_alphagenome_html_report(
        run_id=rec["run_id"],
        project_id=rec["project_id"],
        region=eff_region,
        batch_job_id=rec["batch_job_id"],
        job_status=str(live.get("batch_state", "SUCCEEDED")),
        compute_summary=compute_summary,
        gpu_config=rec["gpu_type"],
        boot_disk_type=rec.get("boot_disk_type", "hyperdisk-balanced"),
        caller_meta=rec["caller_meta"],
        qc_metrics=qc_metrics,
        dataset_name=rec["dataset_name"],
        scored_variants=enriched,
        run_gcs_uri=rec["run_gcs_uri"],
        instance_flexibility_summary=rec.get("instance_flexibility_summary", ""),
        live_scoring_warning=cohort_report_warning,
    )
    cohort_report_payload: dict[str, Any] = {
        "run_id": rec["run_id"],
        "batch_job_id": rec["batch_job_id"],
        "pipeline_stage": pipeline_stage,
        "observed_qc_metrics": qc_metrics,
        "total_variants_called": len(all_variants),
        "variants_scored_live_count": variants_scored_live_count,
        "live_scoring_truncated": live_scoring_truncated,
        "variants": enriched,
    }
    if live_scoring_warning:
        cohort_report_payload["live_scoring_warning"] = live_scoring_warning
    if cohort_issue_key and cohort_issue_msg:
        cohort_report_payload[cohort_issue_key] = cohort_issue_msg
    cohort_upload_error: str | None = None
    try:
        uploaded = await asyncio.to_thread(
            _upload_completed_report_artifacts_sync,
            rec["project_id"],
            rec["bucket_name"],
            rec["run_prefix"],
            "cohort_alphagenome_atlas_report.json",
            "cohort_alphagenome_atlas_report.md",
            "cohort_alphagenome_atlas_report.html",
            cohort_report_payload,
            md_text,
            html_text,
        )
    except RuntimeError as exc:
        uploaded = []
        cohort_upload_error = str(exc)

    avi_results: dict[str, Any] = {
        "status": avi_status,
        "total_variants_called": len(all_variants),
        "variants_scored_live_count": variants_scored_live_count,
        "live_scoring_truncated": live_scoring_truncated,
        "variants_returned": len(enriched),
        "truncated_inline": len(all_variants) > MAX_INLINE_VARIANTS,
        "batch_atlas_url": (
            enriched[0].get("atlas_url") if enriched else ALPHAGENOME_ATLAS_BASE_URL
        ),
        "variants": enriched,
    }
    if live_scoring_warning:
        avi_results["live_scoring_warning"] = live_scoring_warning
    response: dict[str, Any] = {
        "run_id": rec["run_id"],
        "batch_job_id": rec["batch_job_id"],
        "found": True,
        "pipeline_stage": pipeline_stage,
        "batch_job_status": live,
        "completed_sample_vcf_count": len(sample_vcf_uris),
        "expected_sample_count": expected_samples,
        "completed_sample_vcfs": sample_vcf_uris,
        "vcf_source_mode": vcf_source_mode,
        "observed_qc_metrics": qc_metrics,
        "alphagenome_avi_results": avi_results,
        "report_gcs_uri": None if cohort_upload_error else rec["report_gcs_uri"],
        "markdown_report_gcs_uri": (
            None if cohort_upload_error else rec["markdown_report_gcs_uri"]
        ),
        "html_report_gcs_uri": (
            None if cohort_upload_error else rec["html_report_gcs_uri"]
        ),
        "html_browser_url": None if cohort_upload_error else rec["html_browser_url"],
        "uploaded_report_artifacts": uploaded,
        "post_report_cleanup_options": _default_cleanup_options_summary(
            rec["run_id"], rec["run_gcs_uri"]
        ),
    }
    if cohort_upload_error:
        response["report_upload_error"] = cohort_upload_error
    if cohort_issue_key and cohort_issue_msg:
        avi_results[cohort_issue_key] = cohort_issue_msg
        response[cohort_issue_key] = cohort_issue_msg
    return response


def _resolve_owned_run_record(
    registry: dict[str, dict[str, Any]],
    run_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve `latest` or explicit validated `run_id` strictly within caller's session registry."""
    raw = (run_id or "latest").strip()
    if raw == "latest":
        if not registry:
            return None, {
                "valid": False,
                "status": "error",
                "error": UNIFORM_RUN_NOT_FOUND_ERROR,
            }
        latest = sorted(
            registry.values(), key=lambda x: str(x.get("created_at_utc", ""))
        )[-1]
        return latest, None
    try:
        clean_id = _validate_run_id(raw)
    except ValueError as exc:
        return None, {"valid": False, "status": "error", "error": str(exc)}
    rec = registry.get(clean_id)
    if not rec:
        return None, {
            "valid": False,
            "status": "error",
            "error": UNIFORM_RUN_NOT_FOUND_ERROR,
        }
    return rec, None


async def preview_parabricks_resource_cleanup(
    run_id: str = "latest",
    cleanup_option: str = "keep_storage_delete_compute",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Preview GCP resources targeted for cleanup and mint a turn-bound cryptographic confirmation token."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    opt = (cleanup_option or "keep_storage_delete_compute").strip().lower()
    if opt not in ("keep_storage_delete_compute", "delete_all_resources"):
        return {
            "valid": False,
            "status": "error",
            "error": "cleanup_option must be 'keep_storage_delete_compute' or 'delete_all_resources'.",
        }

    registry = _load_user_run_registry(tool_context)
    rec, err = _resolve_owned_run_record(registry, run_id)
    if err or rec is None:
        return err or {
            "valid": False,
            "status": "error",
            "error": UNIFORM_RUN_NOT_FOUND_ERROR,
        }

    live = await asyncio.to_thread(
        _inspect_cloud_batch_job_sync,
        rec["project_id"],
        rec["region"],
        rec["batch_job_id"],
        rec["bucket_name"],
        rec["run_prefix"],
    )
    step1_token = _mint_step1_confirmation_token(opt)
    inv_id = _current_invocation_id(tool_context)
    rec["pending_cleanup"] = {
        "cleanup_option": opt,
        "step1_token": step1_token,
        "step1_minted_invocation_id": inv_id,
        "step2_token": None,
        "step2_minted_invocation_id": None,
    }
    registry[rec["run_id"]] = rec
    _save_user_run_registry(tool_context, registry)

    to_delete = [
        f"Cloud Batch job `{rec['batch_job_id']}` (region `{rec['region']}`, current state: {live.get('batch_state')})"
    ]
    if opt == "delete_all_resources":
        if live.get("gcs_listing_error"):
            obj_desc = f"GCS object count unavailable: {live['gcs_listing_error']}"
        elif live.get("gcs_objects_truncated"):
            obj_desc = f"{len(live.get('gcs_objects', []))}+ objects"
        else:
            obj_desc = f"{len(live.get('gcs_objects', []))} objects"
        to_delete.append(
            f"Generated output files ONLY under `{rec['run_gcs_uri']}/` ({obj_desc})"
        )

    return {
        "step": "STEP_1_PREVIEW_AWAITING_EXPLICIT_USER_CONFIRMATION",
        "run_id": rec["run_id"],
        "cleanup_option": opt,
        "required_confirmation_token": step1_token,
        "resources_to_be_deleted": to_delete,
        "protected_resources_never_deleted": [
            "All original user input FASTQ buckets and built-in sample/reference datasets (strictly read-only).",
            f"The parent GCS bucket container `gs://{rec['bucket_name']}` itself.",
        ],
        "instructions_for_agent": (
            "STOP and display the exact resources above to the user. Wait for the user's explicit "
            "confirmation in a NEW turn before calling `confirm_and_delete_parabricks_resources`."
        ),
    }


async def confirm_and_delete_parabricks_resources(
    run_id: str,
    cleanup_option: str,
    confirmation_token: str,
    user_confirmed: bool = False,
    second_confirmation_verified: bool = False,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Execute verified cleanup using turn-separated single-use tokens (1-turn compute, 2-turn Ask-Twice outputs)."""
    caller_err = _validate_tool_caller_or_error(tool_context)
    if caller_err:
        return caller_err

    opt = (cleanup_option or "").strip().lower()
    if opt not in ("keep_storage_delete_compute", "delete_all_resources"):
        return {
            "valid": False,
            "status": "error",
            "error": "cleanup_option must be 'keep_storage_delete_compute' or 'delete_all_resources'.",
        }

    registry = _load_user_run_registry(tool_context)
    rec, err = _resolve_owned_run_record(registry, run_id)
    if err or rec is None:
        return err or {
            "valid": False,
            "status": "error",
            "error": UNIFORM_RUN_NOT_FOUND_ERROR,
        }

    if not user_confirmed:
        return {
            "status": "BLOCKED_AWAITING_USER_CONFIRMATION",
            "run_id": rec["run_id"],
            "message": "Cleanup blocked because `user_confirmed` is False. Ask the user to confirm explicitly.",
        }

    pending = rec.get("pending_cleanup")
    if not isinstance(pending, dict) or pending.get("cleanup_option") != opt:
        return {
            "status": "BLOCKED_NO_ACTIVE_PREVIEW",
            "run_id": rec["run_id"],
            "message": "No active cleanup preview exists for this run and option. Run `preview_parabricks_resource_cleanup` first.",
        }

    current_inv = _current_invocation_id(tool_context)
    use_ctx_turns = _use_tool_context_state(tool_context)

    # Option 1: Cancel Cloud Batch job only (keep generated GCS outputs) — 1 distinct human turn
    if opt == "keep_storage_delete_compute":
        expected = str(pending.get("step1_token") or "")
        if not _constant_time_token_match(confirmation_token, expected):
            return {
                "status": "BLOCKED_INVALID_CONFIRMATION_TOKEN",
                "run_id": rec["run_id"],
                "message": "Provided confirmation_token does not match the active preview token.",
            }
        if use_ctx_turns and pending.get("step1_minted_invocation_id") == current_inv:
            return {
                "status": "BLOCKED_SAME_TURN_CONFIRMATION_NOT_ALLOWED",
                "run_id": rec["run_id"],
                "message": "Confirmation must occur in a distinct subsequent user turn.",
            }

        del_res = await asyncio.to_thread(
            _delete_live_batch_and_storage_sync,
            rec["project_id"],
            rec["region"],
            rec["batch_job_id"],
            rec["bucket_name"],
            rec["run_prefix"],
            False,
        )
        cleanup_errors = list(del_res.get("errors") or [])
        cleanup_ok = (
            bool(del_res.get("cleanup_succeeded", len(cleanup_errors) == 0))
            and not cleanup_errors
        )
        if not cleanup_ok:
            return {
                "status": (
                    "CLEANUP_PARTIAL_FAILURE"
                    if del_res.get("deleted_items")
                    else "CLEANUP_FAILED"
                ),
                "run_id": rec["run_id"],
                "cleanup_option": opt,
                "confirmation_token_verified": True,
                "final_resource_state": "CLEANUP_INCOMPLETE_ERRORS_REPORTED",
                **del_res,
            }
        rec["pending_cleanup"] = None
        registry[rec["run_id"]] = rec
        _save_user_run_registry(tool_context, registry)
        return {
            "status": "CLEANUP_COMPLETED_VERIFIED",
            "run_id": rec["run_id"],
            "cleanup_option": opt,
            "confirmation_token_verified": True,
            "final_resource_state": "COMPUTE_DELETED_OUTPUT_STORAGE_RETAINED",
            **del_res,
        }

    # Option 2: Delete compute + generated `runs/<run_id>/` outputs ONLY — MANDATORY 2-TURN ASK-TWICE
    step2_expected = pending.get("step2_token")
    if not step2_expected:
        step1_expected = str(pending.get("step1_token") or "")
        if not _constant_time_token_match(confirmation_token, step1_expected):
            return {
                "status": "BLOCKED_INVALID_CONFIRMATION_TOKEN",
                "run_id": rec["run_id"],
                "message": "Provided Step-1 confirmation_token does not match the active preview token.",
            }
        if use_ctx_turns and pending.get("step1_minted_invocation_id") == current_inv:
            return {
                "status": "BLOCKED_SAME_TURN_CONFIRMATION_NOT_ALLOWED",
                "run_id": rec["run_id"],
                "message": "Ask 1 confirmation must occur in a distinct user turn after preview.",
            }

        step2_token = _mint_step2_output_delete_token()
        pending["step2_token"] = step2_token
        pending["step2_minted_invocation_id"] = current_inv
        rec["pending_cleanup"] = pending
        registry[rec["run_id"]] = rec
        _save_user_run_registry(tool_context, registry)
        return {
            "status": "AWAITING_SECOND_FINAL_USER_CONFIRMATION",
            "run_id": rec["run_id"],
            "cleanup_option": opt,
            "required_second_confirmation_token": step2_token,
            "message": (
                f"Final Confirmation (2 of 2): Are you 100% sure you want to permanently delete "
                f"the generated output files under `{rec['run_gcs_uri']}/`? Original input and "
                "sample buckets will NOT be deleted."
            ),
        }

    if not second_confirmation_verified:
        return {
            "status": "BLOCKED_AWAITING_SECOND_CONFIRMATION",
            "run_id": rec["run_id"],
            "message": "Final output deletion requires `second_confirmation_verified=True` after the user's second Yes.",
        }
    if not _constant_time_token_match(confirmation_token, str(step2_expected)):
        return {
            "status": "BLOCKED_INVALID_CONFIRMATION_TOKEN",
            "run_id": rec["run_id"],
            "message": "Provided Step-2 confirmation_token does not match the active final confirmation token.",
        }
    if use_ctx_turns and pending.get("step2_minted_invocation_id") == current_inv:
        return {
            "status": "BLOCKED_SAME_TURN_CONFIRMATION_NOT_ALLOWED",
            "run_id": rec["run_id"],
            "message": "Final Ask-2 confirmation must occur in a distinct subsequent user turn.",
        }

    del_res = await asyncio.to_thread(
        _delete_live_batch_and_storage_sync,
        rec["project_id"],
        rec["region"],
        rec["batch_job_id"],
        rec["bucket_name"],
        rec["run_prefix"],
        True,
    )
    cleanup_errors = list(del_res.get("errors") or [])
    cleanup_ok = (
        bool(del_res.get("cleanup_succeeded", len(cleanup_errors) == 0))
        and not cleanup_errors
    )
    if not cleanup_ok:
        return {
            "status": (
                "CLEANUP_PARTIAL_FAILURE"
                if del_res.get("deleted_items")
                else "CLEANUP_FAILED"
            ),
            "run_id": rec["run_id"],
            "cleanup_option": opt,
            "confirmation_token_verified": True,
            "final_resource_state": "CLEANUP_INCOMPLETE_ERRORS_REPORTED",
            **del_res,
        }
    rec["pending_cleanup"] = None
    registry[rec["run_id"]] = rec
    _save_user_run_registry(tool_context, registry)
    return {
        "status": "CLEANUP_COMPLETED_VERIFIED",
        "run_id": rec["run_id"],
        "cleanup_option": opt,
        "confirmation_token_verified": True,
        "final_resource_state": "COMPUTE_AND_GENERATED_OUTPUTS_DELETED_INPUTS_PROTECTED",
        **del_res,
    }
