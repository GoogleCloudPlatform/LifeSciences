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

"""Unified Google Cloud Batch execution, quota inspection, and GCS staging for Parabricks."""

from __future__ import annotations

import json
import logging
import re
import shlex
from datetime import UTC, datetime
from typing import Any

from app.tools.gcs_bucket import (
    MAX_DECOMPRESSED_BYTES,
    _download_gcs_blob_bytes_sync,
    _safe_gunzip_bytes,
    parse_gcs_uri,
)
from app.tools.parabricks_config import (
    CLOUD_SDK_SLIM_IMAGE,
    DEFAULT_GRCH38_REF_GCS_URI,
    DEFAULT_PARABRICKS_IMAGE,
    GPU_TIER_CATALOG,
    GPU_TIER_PREFERENCE_ORDER,
    PARABRICKS_CALLER_OPTIONS,
    _infer_gpu_type_from_machine_type,
    _resolve_instance_template,
    _resolve_instance_template_gpu_type,
    _resolve_orchestrator_sa,
    _resolve_subnet,
    _resolve_vpc_network,
    _resolve_worker_sa,
    _validate_batch_job_id,
    _validate_caller,
    _validate_gpu_count,
    _validate_gpu_type,
    _validate_machine_type,
    _validate_project_id,
    _validate_region,
    _validate_run_id,
    _validate_run_prefix,
    _validate_zone,
    build_instance_flexibility_policy,
    get_task_compute_resource,
)
from app.tools.parabricks_state import _IMPERSONATED_CRED_CACHE

logger = logging.getLogger(__name__)

# Cloud Batch default `batch-cos` has a read-only `/` root filesystem; bind-mount
# onto `/mnt/stateful_partition` (writable and backed by the 200 GB boot disk).
BATCH_WORK_VOLUME_MOUNT = "/mnt/stateful_partition/parabricks_work:/work"
_SAFE_COHORT_SAMPLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BWA_REF_INDEX_EXTS = (
    ".fai .amb .ann .bwt .pac .sa .alt .64.amb .64.ann .64.bwt .64.pac .64.sa .64.alt"
)


def _get_compute_authed_session(project_id: str | None = None) -> Any:
    """Return an AuthorizedSession using impersonated `parabricks-orchestrator-sa` credentials."""
    import google.auth
    from google.auth import impersonated_credentials
    from google.auth.transport.requests import AuthorizedSession

    source_creds, adc_proj = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    target_proj = _validate_project_id(project_id) if project_id else (adc_proj or "")
    if target_proj:
        orchestrator_sa = _resolve_orchestrator_sa(target_proj)
        cache_key = (target_proj, orchestrator_sa)
        cached = _IMPERSONATED_CRED_CACHE.get(cache_key)
        if cached is not None:
            return AuthorizedSession(cached)
        try:
            imp_creds = impersonated_credentials.Credentials(
                source_credentials=source_creds,
                target_principal=orchestrator_sa,
                target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
                lifetime=1800,
            )
            _IMPERSONATED_CRED_CACHE[cache_key] = imp_creds
            return AuthorizedSession(imp_creds)
        except Exception as exc:
            logger.debug(
                "Orchestrator SA impersonation unavailable locally (%s); falling back to ADC.",
                exc,
            )
    return AuthorizedSession(source_creds)


def _build_pbrun_container_command(
    caller: str,
    single_end: bool = False,
    low_memory: bool = False,
) -> str:
    """Return the containerized NVIDIA Clara Parabricks `pbrun` pipeline shell command.

    Uses `--in-se-fq /work/R1.fq.gz` for single-end FASTQ runs and
    `--in-fq /work/R1.fq.gz /work/R2.fq.gz` for paired-end FASTQ runs.
    When `low_memory=True` (for 24 GB GPUs such as NVIDIA L4, below `fq2bam`'s
    default 38 GB GPU memory footprint), appends `--low-memory` to `fq2bam` and
    `germline` to prevent `SIGSEGV` / GPU OOM during Sorting Phase-I.
    """
    fq_input_arg = (
        "--in-se-fq /work/R1.fq.gz"
        if single_end
        else "--in-fq /work/R1.fq.gz /work/R2.fq.gz"
    )
    low_mem_arg = " --low-memory" if low_memory else ""
    if caller == "germline":
        return (
            f"pbrun germline --ref /work/ref.fa {fq_input_arg} "
            f"--out-bam /work/output.bam --out-variants /work/output.vcf{low_mem_arg}"
        )
    if caller == "haplotypecaller":
        return (
            f"pbrun fq2bam --ref /work/ref.fa {fq_input_arg} "
            f"--out-bam /work/output.bam{low_mem_arg} && "
            "pbrun haplotypecaller --ref /work/ref.fa "
            "--in-bam /work/output.bam --out-variants /work/output.vcf"
        )
    if caller == "mutectcaller":
        return (
            f"pbrun fq2bam --ref /work/ref.fa {fq_input_arg} "
            f"--out-bam /work/output.bam{low_mem_arg} && "
            "pbrun mutectcaller --ref /work/ref.fa "
            "--in-tumor-bam /work/output.bam --out-vcf /work/output.vcf"
        )
    if caller == "deepsomatic":
        return (
            f"pbrun fq2bam --ref /work/ref.fa {fq_input_arg} "
            f"--out-bam /work/output.bam{low_mem_arg} && "
            "pbrun deepsomatic --ref /work/ref.fa "
            "--in-tumor-bam /work/output.bam --out-variants /work/output.vcf"
        )
    return (
        f"pbrun fq2bam --ref /work/ref.fa {fq_input_arg} "
        f"--out-bam /work/output.bam{low_mem_arg} && "
        "pbrun deepvariant --ref /work/ref.fa "
        "--in-bam /work/output.bam --out-variants /work/output.vcf"
    )


def _sanitize_cohort_sample_id(raw_rel_key: str, seen_ids: set[str]) -> str:
    """Sanitize a relative cohort sample key into a unique `[A-Za-z0-9._-]+` identifier."""
    normalized = raw_rel_key.replace("/", "__")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", normalized)
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = cleaned.strip("._-")
    if not cleaned:
        cleaned = "sample"
    cleaned = cleaned[:110]
    candidate = cleaned
    suffix = 2
    while candidate in seen_ids:
        candidate = f"{cleaned}_{suffix}"
        suffix += 1
    seen_ids.add(candidate)
    return candidate


def _discover_cohort_fastq_pairs_sync(
    project_id: str,
    cohort_gcs_prefix: str,
    max_pairs: int = 100,
) -> list[tuple[str, str, str]]:
    """Discover real paired-end R1/R2 FASTQ objects under `cohort_gcs_prefix` in GCS.

    Keys R1/R2 pairs by relative subpath under `obj_prefix` (preventing collisions across
    nested sample directories) and sanitizes every `sample_id` to `[A-Za-z0-9._-]+`.
    """
    parsed = parse_gcs_uri(cohort_gcs_prefix)
    if not parsed.get("valid"):
        return []
    bucket_name = parsed["bucket"]
    obj_prefix = parsed["object_path"]
    if obj_prefix and not obj_prefix.endswith("/"):
        obj_prefix += "/"

    from google.cloud import storage  # type: ignore[import-untyped]

    client = storage.Client(project=project_id)
    r1_map: dict[str, str] = {}
    r2_map: dict[str, str] = {}
    r1_re = re.compile(
        r"^(?P<stem>.+?)(?:_R1(?:_001)?|_1)\.(?:fastq|fq)(?:\.gz)?$", re.IGNORECASE
    )
    r2_re = re.compile(
        r"^(?P<stem>.+?)(?:_R2(?:_001)?|_2)\.(?:fastq|fq)(?:\.gz)?$", re.IGNORECASE
    )

    for blob in client.list_blobs(bucket_name, prefix=obj_prefix):
        name = str(blob.name)
        if name.endswith("/"):
            continue
        uri = f"gs://{bucket_name}/{name}"
        if any(ord(ch) < 32 for ch in uri) or "\t" in uri:
            continue
        rel = (
            name[len(obj_prefix) :]
            if obj_prefix and name.startswith(obj_prefix)
            else name
        )
        if "/" in rel:
            subdir, base = rel.rsplit("/", 1)
        else:
            subdir, base = "", rel

        m1 = r1_re.match(base)
        if m1:
            rel_key = f"{subdir}/{m1.group('stem')}" if subdir else m1.group("stem")
            r1_map[rel_key] = uri
            continue
        m2 = r2_re.match(base)
        if m2:
            rel_key = f"{subdir}/{m2.group('stem')}" if subdir else m2.group("stem")
            r2_map[rel_key] = uri

    pairs: list[tuple[str, str, str]] = []
    seen_ids: set[str] = set()
    for rel_key in sorted(r1_map.keys()):
        if rel_key in r2_map:
            safe_sid = _sanitize_cohort_sample_id(rel_key, seen_ids)
            pairs.append((safe_sid, r1_map[rel_key], r2_map[rel_key]))
            if len(pairs) >= max_pairs:
                break
    return pairs


def _best_quota_entry(
    metrics_found: dict[str, dict[str, float]],
    metric_names: tuple[str, ...],
) -> dict[str, float]:
    """Return the quota entry with highest available capacity across primary/alias metric names."""
    best: dict[str, float] = {}
    best_avail = -1.0
    for name in metric_names:
        entry = metrics_found.get(name)
        if entry is not None and entry.get("available", 0.0) > best_avail:
            best = entry
            best_avail = entry.get("available", 0.0)
    return best


def _available_gpus_for_tier(
    metrics_found: dict[str, dict[str, float]],
    gpu_key: str,
    use_spot_gpus: bool,
) -> int:
    """Compute available regional GPUs for `gpu_key`, checking Spot + On-Demand aliases."""
    tier = GPU_TIER_CATALOG[gpu_key]
    od_names = tuple(tier.get("quota_metric_aliases") or (tier["quota_metric"],))
    spot_names = tuple(
        tier.get("spot_quota_metric_aliases") or (tier["spot_quota_metric"],)
    )
    candidate_names = (spot_names + od_names) if use_spot_gpus else od_names
    best = _best_quota_entry(metrics_found, candidate_names)
    return max(0, int(best.get("available", 0.0)))


_SERVICE_USAGE_QUOTA_BASE = (
    "https://serviceusage.googleapis.com/v1beta1/projects/{project}"
    "/services/compute.googleapis.com/consumerQuotaMetrics/{metric}"
)

_SERVICE_USAGE_GPU_BACKFILL_SPECS: tuple[tuple[str, str, str | None], ...] = (
    (
        "PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",
        "compute.googleapis.com%2Fpreemptible_nvidia_rtx_pro_6000_gpus",
        None,
    ),
    (
        "PREEMPTIBLE_NVIDIA_H100_GPUS",
        "compute.googleapis.com%2Fpreemptible_nvidia_h100_gpus",
        None,
    ),
    (
        "NVIDIA_RTX_PRO_6000_GPUS",
        "compute.googleapis.com%2Fgpus_per_gpu_family",
        "NVIDIA_RTX_PRO_6000",
    ),
    (
        "NVIDIA_H100_GPUS",
        "compute.googleapis.com%2Fgpus_per_gpu_family",
        "NVIDIA_H100",
    ),
)


def _extract_service_usage_regional_limit(
    payload: dict[str, Any],
    region: str,
    gpu_family: str | None = None,
) -> float | None:
    """Extract regional `effectiveLimit` (> 0) from a Service Usage quota metric payload.

    Skips `{zone}` limits (which default to `-1`) and prefers the `quotaBuckets`
    entry matching `dimensions.region == region`, falling back to the default
    bucket without a `region` dimension. When `gpu_family` is set, requires a
    matching `dimensions.gpu_family`.
    """
    region_match: float | None = None
    default_match: float | None = None
    for lim in payload.get("consumerQuotaLimits") or []:
        unit = str(lim.get("unit") or "")
        if "{region}" not in unit or "{zone}" in unit:
            continue
        for bucket in lim.get("quotaBuckets") or []:
            dims = bucket.get("dimensions") or {}
            if gpu_family is not None:
                if dims.get("gpu_family") != gpu_family:
                    continue
            elif dims.get("gpu_family"):
                continue
            raw_limit = bucket.get("effectiveLimit")
            if raw_limit is None:
                continue
            try:
                limit_val = float(raw_limit)
            except (TypeError, ValueError):
                continue
            if limit_val <= 0:
                continue
            bucket_region = dims.get("region")
            if bucket_region == region:
                region_match = limit_val
            elif not bucket_region and default_match is None:
                default_match = limit_val
    return region_match if region_match is not None else default_match


def _fetch_regional_gpu_quotas_sync(
    authed_session: Any,
    project_id: str,
    region: str,
    *,
    target_metrics: set[str] | None = None,
    service_usage_cache: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, float]], str | None]:
    """Fetch regional quotas from Compute Engine v1 and backfill missing G4/A3 limits via Service Usage."""
    url = f"https://compute.googleapis.com/compute/v1/projects/{project_id}/regions/{region}"
    metrics_found: dict[str, dict[str, float]] = {}
    quota_api_error: str | None = None
    try:
        r = authed_session.get(url, timeout=15)
        if r.status_code == 200:
            for q in r.json().get("quotas", []):
                m_name = str(q.get("metric", ""))
                if target_metrics is not None and m_name not in target_metrics:
                    continue
                limit_v = float(q.get("limit", 0.0))
                usage_v = float(q.get("usage", 0.0))
                metrics_found[m_name] = {
                    "limit": limit_v,
                    "usage": usage_v,
                    "available": max(0.0, limit_v - usage_v),
                }
        else:
            quota_api_error = (
                f"Compute Engine quota API returned HTTP {r.status_code} for "
                f"region `{region}` in project `{project_id}` (verify "
                "`roles/compute.viewer` and Compute Engine API enablement)."
            )
            logger.warning("%s", quota_api_error)
    except Exception as exc:
        quota_api_error = (
            f"Compute Engine quota API request failed for region `{region}` "
            f"in project `{project_id}`: {exc}"
        )
        logger.warning("%s", quota_api_error)

    if quota_api_error:
        return metrics_found, quota_api_error

    cache = service_usage_cache if service_usage_cache is not None else {}
    for metric_key, encoded_metric, gpu_family in _SERVICE_USAGE_GPU_BACKFILL_SPECS:
        if target_metrics is not None and metric_key not in target_metrics:
            continue
        if metric_key in metrics_found:
            continue
        if encoded_metric not in cache:
            su_url = _SERVICE_USAGE_QUOTA_BASE.format(
                project=project_id, metric=encoded_metric
            )
            su_payload: dict[str, Any] = {}
            try:
                sr = authed_session.get(su_url, timeout=15)
                if sr.status_code == 200:
                    data = sr.json()
                    if isinstance(data, dict):
                        su_payload = data
            except Exception as exc:
                logger.debug(
                    "Service Usage quota backfill skipped for %s in %s: %s",
                    encoded_metric,
                    project_id,
                    exc,
                )
            cache[encoded_metric] = su_payload
        su_limit = _extract_service_usage_regional_limit(
            cache[encoded_metric], region, gpu_family=gpu_family
        )
        if su_limit is not None and su_limit > 0:
            metrics_found[metric_key] = {
                "limit": su_limit,
                "usage": 0.0,
                "available": su_limit,
            }

    return metrics_found, None


def _inspect_gpu_quotas_sync(
    project_id: str,
    regions: list[str],
    sample_count: int,
) -> dict[str, Any]:
    """Query live Compute Engine regional quotas across modern GPU tiers (G4, A3, G2)."""
    clean_proj = _validate_project_id(project_id)
    validated_regions = [_validate_region(reg) for reg in regions]
    if not validated_regions:
        raise ValueError("At least one valid GCP region must be provided.")

    authed_session = _get_compute_authed_session(clean_proj)
    target_metrics = {
        "NVIDIA_RTX_PRO_6000_GPUS",
        "PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",
        "NVIDIA_H100_GPUS",
        "PREEMPTIBLE_NVIDIA_H100_GPUS",
        "NVIDIA_H100_80GB_GPUS",
        "PREEMPTIBLE_NVIDIA_H100_80GB_GPUS",
        "NVIDIA_L4_GPUS",
        "PREEMPTIBLE_NVIDIA_L4_GPUS",
        "GPUS_ALL_REGIONS",
        "CPUS",
        "HYPERDISK_BALANCED_CAPACITY",
        "SSD_TOTAL_GB",
    }

    regional_quotas: list[dict[str, Any]] = []
    quota_api_errors: list[str] = []
    best_option: dict[str, Any] | None = None
    service_usage_cache: dict[str, dict[str, Any]] = {}

    for reg in validated_regions:
        metrics_found, region_quota_error = _fetch_regional_gpu_quotas_sync(
            authed_session,
            clean_proj,
            reg,
            target_metrics=target_metrics,
            service_usage_cache=service_usage_cache,
        )

        if region_quota_error:
            quota_api_errors.append(region_quota_error)

        cpu_avail: float | None = (
            metrics_found["CPUS"]["available"] if "CPUS" in metrics_found else None
        )
        gpu_options_in_region: list[dict[str, Any]] = []

        for gpu_key in GPU_TIER_PREFERENCE_ORDER:
            tier = GPU_TIER_CATALOG[gpu_key]
            q_metric = str(tier["quota_metric"])
            spot_metric = str(tier["spot_quota_metric"])
            od_info = _best_quota_entry(
                metrics_found,
                tuple(tier.get("quota_metric_aliases") or (q_metric,)),
            )
            spot_info = _best_quota_entry(
                metrics_found,
                tuple(tier.get("spot_quota_metric_aliases") or (spot_metric,)),
            )
            od_avail = float(od_info.get("available", 0.0))
            spot_avail = float(spot_info.get("available", 0.0))
            est_runtime = (
                int(tier["estimated_wgs_runtime_min"])
                if sample_count == 1
                else round(int(tier["estimated_wgs_runtime_min"]) * sample_count / 10)
            )
            od_cost = round(
                float(tier["estimated_cost_usd_on_demand"]) * sample_count, 2
            )
            spot_cost = round(float(tier["estimated_cost_usd_spot"]) * sample_count, 2)

            gpu_options_in_region.append(
                {
                    "gpu_type": gpu_key,
                    "series": tier["series"],
                    "display_name": tier["display_name"],
                    "machine_type": tier["default_machine_type"],
                    "boot_disk_type": tier["boot_disk_type"],
                    "supported_provisioning_models": (
                        ["SPOT"]
                        if gpu_key == "nvidia-h100-80gb"
                        else ["STANDARD", "SPOT"]
                    ),
                    "quota_metric": q_metric,
                    "quota_limit": (
                        None if region_quota_error else float(od_info.get("limit", 0.0))
                    ),
                    "quota_usage": (
                        None if region_quota_error else float(od_info.get("usage", 0.0))
                    ),
                    "quota_available": None if region_quota_error else od_avail,
                    "spot_quota_metric": spot_metric,
                    "spot_quota_available": None if region_quota_error else spot_avail,
                    "estimated_wgs_runtime_min": est_runtime,
                    "estimated_cost_usd_on_demand": od_cost,
                    "estimated_cost_usd_spot": spot_cost,
                }
            )

            # A3 High sub-8 GPU shapes (a3-highgpu-1g) only support SPOT provisioning on GCE
            tier_eligible = (
                False
                if region_quota_error
                else (
                    spot_avail >= 1
                    if gpu_key == "nvidia-h100-80gb"
                    else (od_avail >= 1 or spot_avail >= 1)
                )
            )
            if best_option is None and tier_eligible:
                rec_use_spot = (
                    True
                    if gpu_key == "nvidia-h100-80gb"
                    else (od_avail < 1 and spot_avail >= 1)
                )
                flex_policy, boot_disk, _ = build_instance_flexibility_policy(
                    gpu_key,
                    use_spot_gpus=rec_use_spot,
                )
                best_option = {
                    "recommended_badge": (
                        f"(Recommended) {tier['display_name']} "
                        f"({'SPOT' if rec_use_spot else 'STANDARD'}) with Cloud Batch "
                        f"Instance Flexibility & `{boot_disk}`"
                    ),
                    "region": reg,
                    "placement_policy": f"regions/{reg}",
                    "gpu_type": gpu_key,
                    "machine_type": tier["default_machine_type"],
                    "recommended_provisioning_model": (
                        "SPOT" if rec_use_spot else "STANDARD"
                    ),
                    "boot_disk_type": boot_disk,
                    "instance_flexibility_selections": flex_policy[
                        "instanceSelections"
                    ],
                    "available_gpu_quota": (
                        spot_avail if rec_use_spot else max(od_avail, spot_avail)
                    ),
                    "recommended_variant_caller": "deepvariant (pbrun deepvariant — 99.95% SNP F1 accuracy)",
                    "estimated_runtime_min": est_runtime,
                    "estimated_cost_usd": f"${od_cost:.2f} on-demand (${spot_cost:.2f} Spot)",
                }

        region_entry: dict[str, Any] = {
            "region": reg,
            "placement_policy": f"regions/{reg}",
            "quota_check_status": "API_ERROR" if region_quota_error else "OK",
            "cpu_quota_available": cpu_avail,
            "gpu_options": gpu_options_in_region,
        }
        if region_quota_error:
            region_entry["quota_error"] = region_quota_error
        regional_quotas.append(region_entry)

    if best_option is None:
        primary_reg = validated_regions[0]
        default_tier = GPU_TIER_CATALOG["nvidia-rtx-pro-6000"]
        flex_policy, boot_disk, _ = build_instance_flexibility_policy(
            "nvidia-rtx-pro-6000",
            use_spot_gpus=False,
        )
        od_cost = round(
            float(default_tier["estimated_cost_usd_on_demand"]) * sample_count, 2
        )
        spot_cost = round(
            float(default_tier["estimated_cost_usd_spot"]) * sample_count, 2
        )
        all_regions_errored = len(quota_api_errors) == len(validated_regions)
        best_option = {
            "recommended_badge": (
                f"QUOTA_API_ERROR ({quota_api_errors[0]})"
                if all_regions_errored and quota_api_errors
                else (
                    "NO_GPU_QUOTA_AVAILABLE (Request NVIDIA_RTX_PRO_6000_GPUS, "
                    "NVIDIA_H100_GPUS, or NVIDIA_L4_GPUS quota before launching)"
                )
            ),
            "region": primary_reg,
            "placement_policy": f"regions/{primary_reg}",
            "gpu_type": "nvidia-rtx-pro-6000",
            "machine_type": default_tier["default_machine_type"],
            "boot_disk_type": boot_disk,
            "instance_flexibility_selections": flex_policy["instanceSelections"],
            "available_gpu_quota": None if all_regions_errored else 0.0,
            "recommended_variant_caller": "deepvariant (pbrun deepvariant — 99.95% SNP F1 accuracy)",
            "estimated_runtime_min": int(default_tier["estimated_wgs_runtime_min"]),
            "estimated_cost_usd": f"${od_cost:.2f} on-demand (${spot_cost:.2f} Spot)",
        }

    all_regions_errored = len(quota_api_errors) == len(validated_regions)
    result: dict[str, Any] = {
        "project_id": clean_proj,
        "sample_count_evaluated": sample_count,
        "recommended_option": best_option,
        "regional_gpu_quotas": regional_quotas,
        "supported_variant_caller_options": list(PARABRICKS_CALLER_OPTIONS.values()),
        "user_prompt_question": (
            f"Unable to verify live regional GPU quotas in project `{clean_proj}` "
            f"({quota_api_errors[0]}). Verify Compute Engine API enablement and "
            "`roles/compute.viewer` permissions before launching Cloud Batch."
            if all_regions_errored and quota_api_errors
            else (
                f"Recommended Configuration: **{best_option['gpu_type']}** (`{best_option['machine_type']}`, "
                f"`{best_option['boot_disk_type']}`) in region **`{best_option['region']}`** "
                f"(Cloud Batch regional placement + Instance Flexibility) with variant caller **`deepvariant`** "
                f"(Est. {best_option['estimated_runtime_min']} min, {best_option['estimated_cost_usd']}). "
                "Which GPU tier (`nvidia-rtx-pro-6000`, `nvidia-h100-80gb`, or `nvidia-l4`), region, and "
                "variant caller (`deepvariant`, `haplotypecaller`, `germline`, `mutectcaller`, or `deepsomatic`) "
                "would you like to use?"
            )
        ),
    }
    if quota_api_errors:
        result["quota_api_errors"] = quota_api_errors
        if all_regions_errored:
            result["status"] = "QUOTA_API_ERROR"
            result["error"] = "; ".join(quota_api_errors)
    return result


def _build_stage_runnable_script(
    is_single_sample: bool,
    fastq_r1: str = "",
    fastq_r2: str = "",
    ref_uri: str = DEFAULT_GRCH38_REF_GCS_URI,
    source_archive_url: str = "",
    manifest_gcs_uri: str = "",
) -> str:
    """Build the stage-1 container shell script that fetches FASTQs + indexed GRCh38 ref.

    Clears per-sample intermediate files while keeping `/work/ref.fa*` cached across
    sequential cohort tasks on the same worker VM, stages both standard and `.64.*`
    64-bit BWA indexes, fails loudly if no `.bwt`/`.64.bwt` index is present, and
    never duplicates R1 as R2 on single-end FASTQ runs.
    """
    # Cloud Batch automatically injects `CLOUDSDK_PYTHON=/usr/bin/python3` into
    # container runnables; unset it so `google-cloud-cli:slim` uses its own
    # container Python binary rather than failing on a missing `/usr/bin/python3`.
    per_sample_reset = (
        "set -euo pipefail; unset CLOUDSDK_PYTHON; mkdir -p /work; "
        "rm -f /work/R1.fq.gz /work/R2.fq.gz /work/output.* /work/sample_id.txt /work/manifest.tsv; "
    )
    q_ref = shlex.quote(ref_uri)
    ref_download = (
        'if [ -f "/work/ref.fa" ] && { [ -f "/work/ref.fa.bwt" ] || [ -f "/work/ref.fa.64.bwt" ]; }; then '
        "true; "
        "else "
        f"REF_URI={q_ref}; "
        'gcloud storage cp "$REF_URI" /work/ref.fa; '
        f"for ext in {_BWA_REF_INDEX_EXTS}; do "
        'gcloud storage cp "${REF_URI}${ext}" "/work/ref.fa${ext}" || true; '
        "done; "
        "fi; "
        'if [ ! -f "/work/ref.fa.bwt" ] && [ ! -f "/work/ref.fa.64.bwt" ]; then '
        'echo "ERROR: Missing BWA index (.bwt or .64.bwt) for reference FASTA." >&2; exit 1; '
        "fi"
    )
    if is_single_sample:
        if fastq_r1.startswith("gs://"):
            r2_part = (
                f"gcloud storage cp {shlex.quote(fastq_r2)} /work/R2.fq.gz; "
                if fastq_r2.startswith("gs://")
                else ""
            )
            return (
                f"{per_sample_reset}"
                f"gcloud storage cp {shlex.quote(fastq_r1)} /work/R1.fq.gz; "
                f"{r2_part}"
                f"{ref_download}"
            )
        archive_url = (
            source_archive_url
            or "https://s3.amazonaws.com/parabricks.sample/parabricks_sample.tar.gz"
        )
        if not archive_url.lower().startswith(("https://", "http://")):
            raise ValueError(
                f"Invalid source_archive_url '{archive_url}': must be an HTTP(S) URL."
            )
        return (
            f"{per_sample_reset}"
            f"curl -fsSL {shlex.quote(archive_url)} -o /work/parabricks_sample.tar.gz; "
            "tar -xzf /work/parabricks_sample.tar.gz -C /work; "
            "ln -sf /work/parabricks_sample/Data/sample_1.fq.gz /work/R1.fq.gz; "
            "ln -sf /work/parabricks_sample/Data/sample_2.fq.gz /work/R2.fq.gz; "
            "ln -sf /work/parabricks_sample/Ref/Homo_sapiens_assembly38.fasta /work/ref.fa; "
            f"for ext in {_BWA_REF_INDEX_EXTS}; do "
            'if [ -f "/work/parabricks_sample/Ref/Homo_sapiens_assembly38.fasta${ext}" ]; then '
            'ln -sf "/work/parabricks_sample/Ref/Homo_sapiens_assembly38.fasta${ext}" "/work/ref.fa${ext}"; '
            "fi; done; "
            'if [ ! -f "/work/ref.fa.bwt" ] && [ ! -f "/work/ref.fa.64.bwt" ]; then '
            'echo "ERROR: Missing BWA index (.bwt or .64.bwt) in sample archive." >&2; exit 1; '
            "fi"
        )

    return (
        f"{per_sample_reset}"
        f"gcloud storage cp {shlex.quote(manifest_gcs_uri)} /work/manifest.tsv; "
        "ROW=$(awk -v idx=\"$BATCH_TASK_INDEX\" 'NR==idx+2 {print $0}' /work/manifest.tsv); "
        'if [ -z "$ROW" ]; then echo "ERROR: Missing manifest row for task $BATCH_TASK_INDEX" >&2; exit 1; fi; '
        "SAMPLE_ID=$(printf '%s\\n' \"$ROW\" | cut -f1); "
        "R1_URI=$(printf '%s\\n' \"$ROW\" | cut -f2); "
        "R2_URI=$(printf '%s\\n' \"$ROW\" | cut -f3); "
        "if ! printf '%s' \"$SAMPLE_ID\" | grep -Eq '^[A-Za-z0-9._-]+$' "
        "|| printf '%s' \"$SAMPLE_ID\" | grep -q '\\.\\.'; then "
        'echo "ERROR: Invalid cohort sample_id: $SAMPLE_ID" >&2; exit 1; fi; '
        "printf '%s' \"$SAMPLE_ID\" > /work/sample_id.txt; "
        'gcloud storage cp "$R1_URI" /work/R1.fq.gz; '
        'gcloud storage cp "$R2_URI" /work/R2.fq.gz; '
        f"{ref_download}"
    )


def _submit_cloud_batch_job_sync(
    project_id: str,
    region: str,
    run_id: str,
    bucket_name: str,
    caller: str = "deepvariant",
    gpu_type: str = "auto",
    gpu_count: int = 1,
    machine_type: str | None = None,
    use_spot_gpus: bool = False,
    is_cohort: bool = False,
    sample_count: int = 1,
    max_parallel_vms: int = 1,
    dataset_info: dict[str, Any] | None = None,
    cohort_gcs_prefix: str = "",
    zone: str | None = None,
) -> dict[str, Any]:
    """Submit a 100% private Google Cloud Batch GPU job for single-sample (`taskCount=1`) or cohort (`taskCount=N`).

    Features:
    - Live regional GPU quota pre-check across modern GPU tiers (when `gpu_type="auto"`, selects the
      highest tier with live regional quota in preference order G4 -> A3 -> G2 L4; fails closed on 0 quota).
    - Cloud Batch Instance Flexibility (`allocationPolicy.instanceFlexibilityPolicy.instanceSelections`)
      with `hyperdisk-balanced` on modern G4/A3 pools and `pd-balanced` on G2 pools.
    - Regional multi-zone placement (`allowedLocations: [f"regions/{region}"]`) by default, or
      validated zonal placement (`allowedLocations: [f"zones/{zone}"]`) when `zone` is specified.
    - Zero external IPs (`noExternalIpAddress: True`), `installGpuDrivers: True`, `blockProjectSshKeys: True`,
      dedicated `parabricks-worker-sa`, and guaranteed worker VM + boot disk auto-deletion on completion.
    """
    clean_proj = _validate_project_id(project_id)
    clean_reg = _validate_region(region)
    clean_zone = _validate_zone(zone, clean_reg) if zone else None
    placement_location = f"zones/{clean_zone}" if clean_zone else f"regions/{clean_reg}"
    clean_run_id = _validate_run_id(run_id)
    requested_gpu = _validate_gpu_type(gpu_type, allow_auto=True)
    clean_gpu_count = _validate_gpu_count(gpu_count, requested_gpu)
    clean_mt = _validate_machine_type(machine_type) if machine_type else None
    run_prefix = _validate_run_prefix(f"runs/{clean_run_id}")

    caller_key = _validate_caller(caller)
    caller_meta = PARABRICKS_CALLER_OPTIONS[caller_key]
    job_prefix = "parabricks-cohort" if is_cohort else "parabricks-run"
    batch_job_id = _validate_batch_job_id(f"{job_prefix}-{clean_run_id}")
    worker_sa = _resolve_worker_sa(clean_proj)
    vpc_network_uri = _resolve_vpc_network(clean_proj)
    subnet_uri = _resolve_subnet(clean_reg, clean_proj)
    instance_template = _resolve_instance_template(clean_proj, clean_reg)
    template_gpu = (
        _resolve_instance_template_gpu_type(instance_template)
        if instance_template
        else None
    )
    inferred_mt_gpu = _infer_gpu_type_from_machine_type(clean_mt) if clean_mt else None

    if (
        requested_gpu != "auto"
        and inferred_mt_gpu is not None
        and inferred_mt_gpu != requested_gpu
    ):
        raise ValueError(
            f"Incompatible machine_type '{clean_mt}' (GPU tier '{inferred_mt_gpu}') "
            f"for requested gpu_type '{requested_gpu}'."
        )

    effective_requested_gpu = requested_gpu
    gpu_selection_mode = (
        "auto_selected_from_live_quota" if requested_gpu == "auto" else "user_specified"
    )

    if instance_template:
        if template_gpu is not None:
            if requested_gpu != "auto" and requested_gpu != template_gpu:
                raise ValueError(
                    f"Requested gpu_type '{requested_gpu}' conflicts with configured "
                    f"PARABRICKS_INSTANCE_TEMPLATE '{instance_template}' (GPU tier '{template_gpu}')."
                )
            if inferred_mt_gpu is not None and inferred_mt_gpu != template_gpu:
                raise ValueError(
                    f"Requested machine_type '{clean_mt}' (GPU tier '{inferred_mt_gpu}') "
                    f"conflicts with configured PARABRICKS_INSTANCE_TEMPLATE "
                    f"'{instance_template}' (GPU tier '{template_gpu}')."
                )
            effective_requested_gpu = template_gpu
            if requested_gpu == "auto":
                gpu_selection_mode = "pinned_to_instance_template"
        elif requested_gpu == "auto":
            raise ValueError(
                f"PARABRICKS_INSTANCE_TEMPLATE '{instance_template}' is configured without "
                "PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE and its GPU tier cannot be inferred "
                "from the template name. Set PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE "
                "(e.g., 'nvidia-l4', 'nvidia-h100-80gb', or 'nvidia-rtx-pro-6000') or pass "
                "an explicit matching `gpu_type`."
            )
    elif requested_gpu == "auto" and inferred_mt_gpu is not None:
        effective_requested_gpu = inferred_mt_gpu
        gpu_selection_mode = "inferred_from_machine_type"

    authed_session = _get_compute_authed_session(clean_proj)
    provisioning_model = "SPOT" if use_spot_gpus else "STANDARD"
    metrics_found, quota_api_error = _fetch_regional_gpu_quotas_sync(
        authed_session, clean_proj, clean_reg
    )

    run_gcs_uri = f"gs://{bucket_name}/{run_prefix}"

    if quota_api_error:
        return {
            "batch_result": {
                "batch_job_id": batch_job_id,
                "region": clean_reg,
                "placement_policy": placement_location,
                "created_in_gcp": False,
                "status": "QUOTA_API_ERROR",
                "gpu_type": (
                    GPU_TIER_PREFERENCE_ORDER[0]
                    if effective_requested_gpu == "auto"
                    else effective_requested_gpu
                ),
                "gpu_selection_mode": gpu_selection_mode,
                "error": quota_api_error,
            },
            "caller_meta": caller_meta,
            "qc_metrics": {},
            "gcs_staged_files": [],
            "run_gcs_uri": run_gcs_uri,
        }

    if effective_requested_gpu == "auto":
        clean_gpu = GPU_TIER_PREFERENCE_ORDER[0]
        available_gpus = 0
        for candidate_gpu in GPU_TIER_PREFERENCE_ORDER:
            if (
                clean_gpu_count
                not in GPU_TIER_CATALOG[candidate_gpu]["machine_types_by_count"]
            ):
                continue
            # A3 High sub-8 GPU shapes only support SPOT provisioning on Compute Engine
            if (
                candidate_gpu == "nvidia-h100-80gb"
                and not use_spot_gpus
                and clean_gpu_count < 8
            ):
                continue
            cand_avail = _available_gpus_for_tier(
                metrics_found, candidate_gpu, use_spot_gpus
            )
            if cand_avail >= clean_gpu_count:
                clean_gpu = candidate_gpu
                available_gpus = cand_avail
                break
    else:
        clean_gpu = effective_requested_gpu
        available_gpus = _available_gpus_for_tier(
            metrics_found, clean_gpu, use_spot_gpus
        )

    try:
        flex_policy, boot_disk_type, boot_disk_size_gb = (
            build_instance_flexibility_policy(
                gpu_type=clean_gpu,
                gpu_count=clean_gpu_count,
                preferred_machine_type=clean_mt,
                use_spot_gpus=use_spot_gpus,
            )
        )
        task_compute_resource, norm_gpu_count = get_task_compute_resource(
            gpu_type=clean_gpu,
            gpu_count=clean_gpu_count,
        )
    except ValueError as exc:
        err_lower = str(exc).lower()
        err_status = (
            "INVALID_PROVISIONING_MODEL_FOR_GPU_SHAPE"
            if ("provisioning model" in err_lower or "only supports spot" in err_lower)
            else "INVALID_GPU_OR_MACHINE_CONFIGURATION"
        )
        return {
            "batch_result": {
                "batch_job_id": batch_job_id,
                "region": clean_reg,
                "placement_policy": placement_location,
                "created_in_gcp": False,
                "status": err_status,
                "gpu_type": clean_gpu,
                "gpu_selection_mode": gpu_selection_mode,
                "provisioning_model": provisioning_model,
                "error": str(exc),
            },
            "caller_meta": caller_meta,
            "qc_metrics": {},
            "gcs_staged_files": [],
            "run_gcs_uri": run_gcs_uri,
        }

    all_flex_machines = [
        mt
        for sel in flex_policy["instanceSelections"].values()
        for mt in sel["machineTypes"]
    ]
    effective_flex_policy = None if instance_template else flex_policy
    flex_summary = (
        f"instanceTemplate:{instance_template.rsplit('/', 1)[-1]}"
        if instance_template
        else ", ".join(all_flex_machines)
    )

    if available_gpus < clean_gpu_count:
        return {
            "batch_result": {
                "batch_job_id": batch_job_id,
                "region": clean_reg,
                "placement_policy": placement_location,
                "created_in_gcp": False,
                "status": "QUOTA_OR_STOCKOUT_BLOCKED",
                "gpu_type": clean_gpu,
                "gpu_selection_mode": gpu_selection_mode,
                "boot_disk_type": boot_disk_type,
                "instance_template": instance_template or None,
                "instance_flexibility_policy": effective_flex_policy,
                "available_gpu_quota": available_gpus,
                "error": (
                    f"Insufficient {provisioning_model} GPU quota in `{clean_reg}` "
                    f"({available_gpus} available, {clean_gpu_count} required) for `{clean_gpu}` "
                    f"(flexibility pool: {flex_summary}). Failing closed without CPU fallback."
                ),
            },
            "caller_meta": caller_meta,
            "qc_metrics": {},
            "gcs_staged_files": [],
            "run_gcs_uri": run_gcs_uri,
        }

    # Cohort mode: discover real paired-end FASTQs before billing any GPU workers
    manifest_gcs_uri = f"{run_gcs_uri}/cohort_paired_fastq_manifest.tsv"
    discovered_pairs: list[tuple[str, str, str]] = []
    if is_cohort:
        discovered_pairs = _discover_cohort_fastq_pairs_sync(
            project_id=clean_proj,
            cohort_gcs_prefix=cohort_gcs_prefix,
            max_pairs=max(1, min(int(sample_count), 1000)),
        )
        if not discovered_pairs:
            return {
                "batch_result": {
                    "batch_job_id": batch_job_id,
                    "region": clean_reg,
                    "placement_policy": placement_location,
                    "created_in_gcp": False,
                    "status": "COHORT_INPUTS_NOT_FOUND_IN_GCS",
                    "gpu_type": clean_gpu,
                    "boot_disk_type": boot_disk_type,
                    "instance_template": instance_template or None,
                    "instance_flexibility_policy": effective_flex_policy,
                    "error": (
                        f"No paired-end R1/R2 FASTQ files (*_R1.fq.gz / *_R2.fq.gz) were found under "
                        f"`{cohort_gcs_prefix}`. Upload paired FASTQ files to GCS before launching Cloud Batch."
                    ),
                },
                "caller_meta": caller_meta,
                "qc_metrics": {},
                "gcs_staged_files": [],
                "run_gcs_uri": run_gcs_uri,
            }

    effective_task_count = len(discovered_pairs) if is_cohort else 1
    effective_parallelism = (
        max(1, min(int(max_parallel_vms), effective_task_count, available_gpus))
        if is_cohort
        else 1
    )

    # Stage job spec (and cohort manifest when is_cohort=True) to private GCS
    staged_files: list[str] = []
    job_spec_uri = f"{run_gcs_uri}/job_spec.json"
    ds = dataset_info or {}
    try:
        from google.cloud import storage  # type: ignore[import-untyped]

        gcs_client = storage.Client(project=clean_proj)
        bucket = gcs_client.bucket(bucket_name)

        if is_cohort:
            manifest_lines = ["sample_id\tr1_uri\tr2_uri"] + [
                f"{sid}\t{r1}\t{r2}" for sid, r1, r2 in discovered_pairs
            ]
            bucket.blob(
                f"{run_prefix}/cohort_paired_fastq_manifest.tsv"
            ).upload_from_string(
                "\n".join(manifest_lines) + "\n",
                content_type="text/tab-separated-values",
            )
            staged_files.append(manifest_gcs_uri)

        job_spec_payload = {
            "run_id": clean_run_id,
            "batch_job_id": batch_job_id,
            "mode": "cohort_batch" if is_cohort else "single_sample_batch",
            "caller": caller_meta["caller_option"],
            "parabricks_image": DEFAULT_PARABRICKS_IMAGE,
            "gpu_type": clean_gpu,
            "boot_disk_type": boot_disk_type,
            "instance_template": instance_template or None,
            "instance_flexibility_policy": effective_flex_policy,
            "task_count": effective_task_count,
            "parallelism": effective_parallelism,
            "provisioning_model": provisioning_model,
            "region": clean_reg,
            "zone": clean_zone,
            "placement_policy": placement_location,
            "dataset_id": ds.get("dataset_id", ""),
            "created_at_utc": datetime.now(UTC).isoformat(),
        }
        bucket.blob(f"{run_prefix}/job_spec.json").upload_from_string(
            json.dumps(job_spec_payload, indent=2),
            content_type="application/json",
        )
        staged_files.append(job_spec_uri)
    except Exception as exc:
        staging_err = f"GCS staging failed for `{run_gcs_uri}/` before Cloud Batch submission: {exc}"
        logger.warning("%s", staging_err)
        return {
            "batch_result": {
                "batch_job_id": batch_job_id,
                "region": clean_reg,
                "placement_policy": placement_location,
                "created_in_gcp": False,
                "status": "GCS_STAGING_FAILED",
                "gpu_type": clean_gpu,
                "gpu_selection_mode": gpu_selection_mode,
                "boot_disk_type": boot_disk_type,
                "instance_template": instance_template or None,
                "instance_flexibility_policy": effective_flex_policy,
                "error": staging_err,
            },
            "caller_meta": caller_meta,
            "qc_metrics": {},
            "gcs_staged_files": staged_files,
            "run_gcs_uri": run_gcs_uri,
        }

    # Build 3 containerized runnables (GCS stage -> NVIDIA Clara Parabricks -> GCS upload)
    fastq_r1_str = str(ds.get("fastq_r1", ""))
    fastq_r2_str = str(ds.get("fastq_r2", ""))
    is_single_end = (
        (not is_cohort)
        and fastq_r1_str.startswith("gs://")
        and (not fastq_r2_str.startswith("gs://"))
    )
    stage_script = _build_stage_runnable_script(
        is_single_sample=not is_cohort,
        fastq_r1=fastq_r1_str,
        fastq_r2=fastq_r2_str,
        ref_uri=(
            str(ds.get("reference_fasta", ""))
            if str(ds.get("reference_fasta", "")).startswith("gs://")
            else DEFAULT_GRCH38_REF_GCS_URI
        ),
        source_archive_url=str(ds.get("source_archive_url", "")),
        manifest_gcs_uri=manifest_gcs_uri,
    )
    pbrun_cmd = _build_pbrun_container_command(
        caller_meta["caller_option"],
        single_end=is_single_end,
        low_memory=(clean_gpu == "nvidia-l4"),
    )
    if is_cohort:
        upload_script = (
            "set -euo pipefail; unset CLOUDSDK_PYTHON; "
            "SID=$(cat /work/sample_id.txt); "
            "if ! printf '%s' \"$SID\" | grep -Eq '^[A-Za-z0-9._-]+$' "
            "|| printf '%s' \"$SID\" | grep -q '\\.\\.'; then "
            'echo "ERROR: Invalid cohort sample_id in /work/sample_id.txt" >&2; exit 1; fi; '
            f'gcloud storage cp /work/output.vcf "{run_gcs_uri}/samples/${{SID}}/called_variants.vcf"; '
            f'gcloud storage cp /work/output.bam "{run_gcs_uri}/samples/${{SID}}/fq2bam_output.bam"'
        )
    else:
        upload_script = (
            "set -euo pipefail; unset CLOUDSDK_PYTHON; "
            f'gcloud storage cp /work/output.bam "{run_gcs_uri}/fq2bam_output.bam"; '
            f'gcloud storage cp /work/output.vcf "{run_gcs_uri}/parabricks_called_variants.vcf"; '
            f'printf \'{{"run_id":"{clean_run_id}","stage":"SUCCEEDED","caller":"{caller_meta["caller_option"]}"}}\\n\' '
            f'| gcloud storage cp - "{run_gcs_uri}/run_status.json"'
        )

    # Cloud Batch v1 Job payload (validated against google/cloud/batch/v1/job.proto):
    # - Uses official `InstancePolicyOrTemplate` oneof:
    #   * When `PARABRICKS_INSTANCE_TEMPLATE` is set (for projects enforcing org policies
    #     like `constraints/compute.requireShieldedVm` / Secure Boot), references the
    #     same-project global Compute Engine Instance Template (`instanceTemplate`).
    #   * Otherwise uses inline `policy` with explicit `accelerators` + `bootDisk` +
    #     `provisioningModel` (no invalid `shieldedVm` field).
    # - Sets tier-matched `taskSpec.computeResource` and `taskCountPerNode: 1` so Cloud
    #   Batch builds a matching GPU base template and schedules strictly 1 task per GPU VM.
    # - Pairs same-family `instanceFlexibilityPolicy` with regional `allowedLocations`
    #   when using inline `policy` (omitted when `PARABRICKS_INSTANCE_TEMPLATE` is set
    #   so the template's fixed machine type, disk, and Shielded VM settings govern).
    # - Sets `installGpuDrivers: True`, `blockProjectSshKeys: True`, zero public IPs, and
    #   dedicated `parabricks-worker-sa`.
    if instance_template:
        instance_policy_or_template: dict[str, Any] = {
            "instanceTemplate": instance_template,
            "installGpuDrivers": True,
            "blockProjectSshKeys": True,
        }
    else:
        instance_policy_or_template = {
            "policy": {
                "provisioningModel": provisioning_model,
                "accelerators": [
                    {
                        "type": clean_gpu,
                        "count": norm_gpu_count,
                    }
                ],
                "bootDisk": {
                    "type": boot_disk_type,
                    "sizeGb": boot_disk_size_gb,
                },
            },
            "installGpuDrivers": True,
            "blockProjectSshKeys": True,
        }

    allocation_policy: dict[str, Any] = {
        "location": {"allowedLocations": [placement_location]},
        "instances": [instance_policy_or_template],
        "serviceAccount": {"email": worker_sa},
        "labels": {
            "app": "alphagenome-fastq-to-atlas-agent",
            "engine": "clara-parabricks",
            "run_id": clean_run_id,
            "mode": "cohort" if is_cohort else "single-sample",
        },
    }
    if not instance_template:
        allocation_policy["instanceFlexibilityPolicy"] = flex_policy
        allocation_policy["network"] = {
            "networkInterfaces": [
                {
                    "network": vpc_network_uri,
                    "subnetwork": subnet_uri,
                    "noExternalIpAddress": True,
                }
            ]
        }

    batch_job_payload: dict[str, Any] = {
        "taskGroups": [
            {
                "taskSpec": {
                    "computeResource": task_compute_resource,
                    "runnables": [
                        {
                            "container": {
                                "imageUri": CLOUD_SDK_SLIM_IMAGE,
                                "entrypoint": "/bin/bash",
                                "commands": ["-c", stage_script],
                                "volumes": [BATCH_WORK_VOLUME_MOUNT],
                            }
                        },
                        {
                            "container": {
                                "imageUri": DEFAULT_PARABRICKS_IMAGE,
                                "entrypoint": "/bin/bash",
                                "commands": ["-c", pbrun_cmd],
                                "volumes": [BATCH_WORK_VOLUME_MOUNT],
                            }
                        },
                        {
                            "container": {
                                "imageUri": CLOUD_SDK_SLIM_IMAGE,
                                "entrypoint": "/bin/bash",
                                "commands": ["-c", upload_script],
                                "volumes": [BATCH_WORK_VOLUME_MOUNT],
                            }
                        },
                    ],
                    "maxRetryCount": 3 if use_spot_gpus else 1,
                    "maxRunDuration": "14400s",
                },
                "taskCount": effective_task_count,
                "parallelism": effective_parallelism,
                "taskCountPerNode": 1,
            }
        ],
        "allocationPolicy": allocation_policy,
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }

    batch_url = (
        f"https://batch.googleapis.com/v1/projects/{clean_proj}"
        f"/locations/{clean_reg}/jobs?job_id={batch_job_id}"
    )
    resp = authed_session.post(batch_url, json=batch_job_payload, timeout=30)
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Cloud Batch submission failed (HTTP {resp.status_code}): {resp.text[:400]}"
        )
    resp_data = resp.json() if hasattr(resp, "json") else {}
    job_state = str((resp_data.get("status") or {}).get("state") or "SCHEDULED")

    prefix_name = "cohort_" if is_cohort else ""
    return {
        "batch_result": {
            "batch_job_id": batch_job_id,
            "batch_job_resource": resp_data.get(
                "name",
                f"projects/{clean_proj}/locations/{clean_reg}/jobs/{batch_job_id}",
            ),
            "region": clean_reg,
            "placement_policy": placement_location,
            "created_in_gcp": True,
            "status": job_state,
            "task_count": effective_task_count,
            "effective_parallelism": effective_parallelism,
            "provisioning_model": provisioning_model,
            "gpu_type": clean_gpu,
            "gpu_selection_mode": gpu_selection_mode,
            "boot_disk_type": boot_disk_type,
            "boot_disk_size_gb": boot_disk_size_gb,
            "instance_template": instance_template or None,
            "instance_flexibility_policy": effective_flex_policy,
            "instance_flexibility_summary": flex_summary,
            "worker_service_account": worker_sa,
            "read_layout": "single-end" if is_single_end else "paired-end",
            "external_ip": "NONE (noExternalIpAddress=True)",
            "worker_lifecycle": (
                "Cloud Batch automatically deletes all worker VMs and ephemeral boot disks "
                "immediately upon job completion or cancellation."
            ),
        },
        "caller_meta": caller_meta,
        "qc_metrics": {},
        "gcs_staged_files": staged_files,
        "job_spec_gcs_uri": job_spec_uri,
        "manifest_gcs_uri": manifest_gcs_uri if is_cohort else None,
        "bam_gcs_uri": (
            f"{run_gcs_uri}/samples/"
            if is_cohort
            else f"{run_gcs_uri}/fq2bam_output.bam"
        ),
        "vcf_gcs_uri": (
            f"{run_gcs_uri}/samples/"
            if is_cohort
            else f"{run_gcs_uri}/parabricks_called_variants.vcf"
        ),
        "report_gcs_uri": f"{run_gcs_uri}/{prefix_name}alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": f"{run_gcs_uri}/{prefix_name}alphagenome_atlas_report.md",
        "html_report_gcs_uri": f"{run_gcs_uri}/{prefix_name}alphagenome_atlas_report.html",
        "html_browser_url": (
            f"https://storage.cloud.google.com/{bucket_name}/{run_prefix}/{prefix_name}alphagenome_atlas_report.html"
        ),
        "run_gcs_uri": run_gcs_uri,
    }


def _inspect_cloud_batch_job_sync(
    project_id: str,
    region: str,
    batch_job_id: str,
    bucket_name: str | None = None,
    run_prefix: str | None = None,
) -> dict[str, Any]:
    """Query live Cloud Batch job state, task counts, and generated GCS run artifacts."""
    clean_proj = _validate_project_id(project_id)
    clean_reg = _validate_region(region)
    clean_job_id = _validate_batch_job_id(batch_job_id)

    url = (
        f"https://batch.googleapis.com/v1/projects/{clean_proj}"
        f"/locations/{clean_reg}/jobs/{clean_job_id}"
    )
    job_state = "UNKNOWN"
    task_counts: dict[str, int] = {}
    try:
        authed_session = _get_compute_authed_session(clean_proj)
        r = authed_session.get(url, timeout=15)
        if r.status_code == 200:
            data = r.json()
            status_obj = data.get("status") or {}
            job_state = str(status_obj.get("state") or "UNKNOWN")
            tg_map = status_obj.get("taskGroups") or {}
            if isinstance(tg_map, dict):
                for tg_info in tg_map.values():
                    if isinstance(tg_info, dict) and isinstance(
                        tg_info.get("counts"), dict
                    ):
                        for k, v in tg_info["counts"].items():
                            task_counts[str(k)] = task_counts.get(str(k), 0) + int(v)
        elif r.status_code == 404:
            job_state = "DELETED_OR_NOT_FOUND"
        else:
            job_state = f"STATUS_CHECK_ERROR: HTTP {r.status_code}"
    except Exception as exc:
        logger.debug("Cloud Batch status query failed for %s: %s", clean_job_id, exc)
        job_state = f"STATUS_CHECK_ERROR: {exc}"

    gcs_objects: list[str] = []
    gcs_objects_truncated = False
    gcs_listing_error: str | None = None
    if bucket_name and run_prefix:
        clean_prefix = _validate_run_prefix(run_prefix)
        try:
            from google.cloud import storage  # type: ignore[import-untyped]

            client = storage.Client(project=clean_proj)
            for b in client.list_blobs(
                bucket_name, prefix=f"{clean_prefix}/", max_results=501
            ):
                if not b.name.endswith("/"):
                    if len(gcs_objects) >= 500:
                        gcs_objects_truncated = True
                        break
                    gcs_objects.append(f"gs://{bucket_name}/{b.name}")
        except Exception as exc:
            gcs_listing_error = f"Failed to list GCS artifacts under gs://{bucket_name}/{clean_prefix}/: {exc}"
            logger.warning("%s", gcs_listing_error)

    out: dict[str, Any] = {
        "batch_job_id": clean_job_id,
        "region": clean_reg,
        "batch_state": job_state,
        "task_counts": task_counts,
        "gcs_objects": gcs_objects,
        "gcs_objects_truncated": gcs_objects_truncated,
    }
    if gcs_listing_error:
        out["gcs_listing_error"] = gcs_listing_error
    return out


def _delete_live_batch_and_storage_sync(
    project_id: str,
    region: str,
    batch_job_id: str | None,
    bucket_name: str,
    run_prefix: str,
    delete_storage: bool,
) -> dict[str, Any]:
    """Cancel/delete a Cloud Batch job and optionally remove ONLY generated `runs/<run_id>/` outputs."""
    clean_proj = _validate_project_id(project_id)
    clean_reg = _validate_region(region)
    clean_prefix = _validate_run_prefix(run_prefix)
    clean_job_id = _validate_batch_job_id(batch_job_id) if batch_job_id else None

    deleted_items: list[str] = []
    retained_items: list[str] = [
        "PROTECTED (IMMUTABLE): All original input FASTQ buckets and built-in sample/reference datasets remain untouched."
    ]
    errors: list[str] = []

    if clean_job_id:
        del_url = (
            f"https://batch.googleapis.com/v1/projects/{clean_proj}"
            f"/locations/{clean_reg}/jobs/{clean_job_id}"
        )
        try:
            authed_session = _get_compute_authed_session(clean_proj)
            resp = authed_session.delete(del_url, timeout=20)
            if resp.status_code in (200, 202, 204):
                deleted_items.append(
                    f"CANCELLED/DELETED Cloud Batch job `{clean_job_id}` in `{clean_reg}` "
                    "(all worker VMs & ephemeral boot disks automatically terminated)"
                )
            elif resp.status_code == 404:
                deleted_items.append(
                    f"VERIFIED Cloud Batch job `{clean_job_id}` already completed/deleted"
                )
            else:
                msg = (
                    f"Cloud Batch delete failed for `{clean_job_id}` in `{clean_reg}`: "
                    f"HTTP {resp.status_code}"
                )
                logger.warning("%s", msg)
                errors.append(msg)
        except Exception as exc:
            msg = f"Cloud Batch delete failed for `{clean_job_id}` in `{clean_reg}`: {exc}"
            logger.warning("%s", msg)
            errors.append(msg)

    if delete_storage:
        try:
            from google.cloud import storage  # type: ignore[import-untyped]

            client = storage.Client(project=clean_proj)
            removed = 0
            failed_blobs = 0
            for blob in client.list_blobs(bucket_name, prefix=f"{clean_prefix}/"):
                try:
                    blob.delete()
                    removed += 1
                except Exception as blob_exc:
                    failed_blobs += 1
                    msg = (
                        f"GCS object deletion failed for "
                        f"`gs://{bucket_name}/{blob.name}`: {blob_exc}"
                    )
                    logger.warning("%s", msg)
                    errors.append(msg)
            if removed > 0 or failed_blobs == 0:
                deleted_items.append(
                    f"DELETED {removed} generated output objects under `gs://{bucket_name}/{clean_prefix}/`"
                )
        except Exception as exc:
            msg = (
                f"GCS output cleanup failed for "
                f"`gs://{bucket_name}/{clean_prefix}/`: {exc}"
            )
            logger.warning("%s", msg)
            errors.append(msg)
    else:
        retained_items.append(
            f"RETAINED generated run outputs under `gs://{bucket_name}/{clean_prefix}/`"
        )

    return {
        "cleanup_succeeded": len(errors) == 0,
        "deleted_items": deleted_items,
        "retained_items": retained_items,
        "errors": errors,
    }


def _is_gcs_not_found_error(exc: Exception) -> bool:
    """Return True when a GCS exception explicitly indicates HTTP 404 / NotFound."""
    return (
        isinstance(exc, FileNotFoundError)
        or getattr(exc, "code", None) == 404
        or type(exc).__name__ == "NotFound"
    )


def _read_gcs_text_if_present_sync(bucket_name: str, object_path: str) -> str | None:
    """Read a UTF-8 (or gzip-compressed) GCS object if it exists.

    Returns `None` only when the object does not exist (404 NotFound) or is empty.
    Re-raises size-limit `ValueError` and raises `RuntimeError` on non-404 GCS errors
    (such as IAM 403 Forbidden or transient 5xx/network failures).
    """
    try:
        raw = _download_gcs_blob_bytes_sync(bucket_name, object_path)
    except ValueError:
        raise
    except Exception as exc:
        if _is_gcs_not_found_error(exc):
            return None
        raise RuntimeError(
            f"Failed to read gs://{bucket_name}/{object_path} from GCS: {exc}"
        ) from exc
    if not raw:
        return None
    if object_path.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b":
        raw = _safe_gunzip_bytes(raw, max_decompressed_bytes=MAX_DECOMPRESSED_BYTES)
    return raw.decode("utf-8", errors="replace")


def _read_cohort_vcfs_if_present_sync(
    project_id: str,
    bucket_name: str,
    run_prefix: str,
) -> dict[str, Any]:
    """Read cohort VCF outputs from GCS, aggregating per-sample `samples/*/called_variants.vcf` files.

    Checks `{run_prefix}/cohort_joint_called_variants.vcf` first (for externally joint-called
    VCFs), and otherwise lists and aggregates all per-sample VCFs under
    `{run_prefix}/samples/*/called_variants.vcf(.gz)` written by Cloud Batch array tasks,
    enforcing a bounded total decompressed byte limit (`MAX_DECOMPRESSED_BYTES`) and tracking
    per-variant observed cohort carrier counts across samples.
    """
    clean_proj = _validate_project_id(project_id)
    clean_prefix = _validate_run_prefix(run_prefix)

    joint_obj = f"{clean_prefix}/cohort_joint_called_variants.vcf"
    joint_vcf = _read_gcs_text_if_present_sync(bucket_name, joint_obj)
    if joint_vcf:
        return {
            "raw_vcf": joint_vcf,
            "source_mode": "joint_vcf",
            "sample_vcf_uris": [f"gs://{bucket_name}/{joint_obj}"],
            "carrier_counts": {},
        }

    samples_prefix = f"{clean_prefix}/samples/"
    sample_blobs: list[str] = []
    try:
        from google.cloud import storage  # type: ignore[import-untyped]

        client = storage.Client(project=clean_proj)
        for blob in client.list_blobs(bucket_name, prefix=samples_prefix):
            name = str(blob.name)
            if name.endswith("/called_variants.vcf") or name.endswith(
                "/called_variants.vcf.gz"
            ):
                sample_blobs.append(name)
    except Exception as exc:
        if _is_gcs_not_found_error(exc):
            return {
                "raw_vcf": None,
                "source_mode": "none",
                "sample_vcf_uris": [],
                "carrier_counts": {},
            }
        raise RuntimeError(
            f"Failed to list cohort VCFs under gs://{bucket_name}/{samples_prefix}: {exc}"
        ) from exc

    if not sample_blobs:
        return {
            "raw_vcf": None,
            "source_mode": "none",
            "sample_vcf_uris": [],
            "carrier_counts": {},
        }

    sample_blobs.sort()
    from app.tools.parabricks_report import _extract_vcf_record_dp

    header_lines: list[str] = []
    merged_records: dict[tuple[str, str, str, str], list[str]] = {}
    carrier_sets: dict[str, set[str]] = {}
    dp_by_rec: dict[tuple[str, str, str, str], list[float]] = {}
    sample_vcf_uris: list[str] = []
    total_bytes = 0

    for obj_name in sample_blobs:
        text = _read_gcs_text_if_present_sync(bucket_name, obj_name)
        if not text:
            continue
        encoded_len = len(text.encode("utf-8", errors="replace"))
        total_bytes += encoded_len
        if total_bytes > MAX_DECOMPRESSED_BYTES:
            raise ValueError(
                f"Aggregated cohort VCFs under `gs://{bucket_name}/{samples_prefix}` "
                f"exceed the {MAX_DECOMPRESSED_BYTES // (1024 * 1024)} MiB inline ingestion limit."
            )
        sample_vcf_uris.append(f"gs://{bucket_name}/{obj_name}")
        rel = obj_name[len(samples_prefix) :]
        sample_id = rel.split("/", 1)[0] or obj_name

        local_headers: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#"):
                if not header_lines:
                    local_headers.append(line)
                continue
            cols = line.split("\t")
            if len(cols) < 5:
                continue
            chrom, pos, vid, ref, alt_field = (
                cols[0],
                cols[1],
                cols[2],
                cols[3],
                cols[4],
            )
            qual = cols[5] if len(cols) >= 6 else "."
            flt = cols[6] if len(cols) >= 7 else "PASS"
            info = cols[7] if len(cols) >= 8 else "."
            if flt.strip().upper() not in {"PASS", "."}:
                continue
            if not ref.strip() or ref.strip() == ".":
                continue
            rec_dp = _extract_vcf_record_dp(cols)
            for alt_allele in [a.strip() for a in alt_field.split(",") if a.strip()]:
                if (
                    alt_allele in {".", "*"}
                    or (alt_allele.startswith("<") and alt_allele.endswith(">"))
                    or "[" in alt_allele
                    or "]" in alt_allele
                ):
                    continue
                raw_chrom = chrom.strip()
                if raw_chrom.lower().startswith("chr"):
                    raw_chrom = raw_chrom[3:]
                chrom_core = raw_chrom.upper()
                if chrom_core == "MT":
                    chrom_core = "M"
                norm_chrom = f"chr{chrom_core}"
                canonical_id = f"{norm_chrom}:{pos}:{ref.upper()}>{alt_allele.upper()}"
                carrier_sets.setdefault(canonical_id, set()).add(sample_id)
                rec_key = (norm_chrom, pos, ref.upper(), alt_allele.upper())
                if rec_dp is not None:
                    dp_by_rec.setdefault(rec_key, []).append(rec_dp)
                if rec_key not in merged_records:
                    merged_records[rec_key] = [
                        norm_chrom,
                        pos,
                        vid,
                        ref.upper(),
                        alt_allele.upper(),
                        qual,
                        flt,
                        info,
                    ]
        if local_headers and not header_lines:
            header_lines = [h for h in local_headers if h.startswith("##")] + [
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
            ]

    if not sample_vcf_uris:
        return {
            "raw_vcf": None,
            "source_mode": "none",
            "sample_vcf_uris": [],
            "carrier_counts": {},
        }

    if not header_lines:
        header_lines = [
            "##fileformat=VCFv4.2",
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        ]

    n_samples = len(sample_vcf_uris)
    carrier_counts = {cid: len(sids) for cid, sids in carrier_sets.items()}
    body_lines: list[str] = []
    for rec_key, cols in merged_records.items():
        canonical_id = f"{rec_key[0]}:{rec_key[1]}:{rec_key[2]}>{rec_key[3]}"
        c_count = carrier_counts.get(canonical_id, 1)
        base_info = cols[7] if cols[7] and cols[7] != "." else ""
        info_parts = [p for p in base_info.split(";") if p] if base_info else []
        has_dp = any(p.startswith("DP=") for p in info_parts)
        rec_dps = dp_by_rec.get(rec_key)
        if rec_dps and not has_dp:
            mean_dp = round(sum(rec_dps) / len(rec_dps), 2)
            info_parts.append(f"DP={mean_dp:g}")
        info_parts.append(f"COHORT_CARRIERS={c_count}")
        info_parts.append(f"COHORT_SAMPLES={n_samples}")
        cols[7] = ";".join(info_parts)
        body_lines.append("\t".join(cols))

    merged_vcf = "\n".join(header_lines + body_lines) + "\n"
    return {
        "raw_vcf": merged_vcf,
        "source_mode": "aggregated_per_sample_vcfs",
        "sample_vcf_uris": sample_vcf_uris,
        "carrier_counts": carrier_counts,
    }


def _upload_completed_report_artifacts_sync(
    project_id: str,
    bucket_name: str,
    run_prefix: str,
    json_filename: str,
    md_filename: str,
    html_filename: str,
    report_payload: dict[str, Any],
    markdown_text: str,
    html_text: str,
) -> list[str]:
    """Upload completed JSON, Markdown, and HTML report artifacts to private GCS."""
    clean_proj = _validate_project_id(project_id)
    clean_prefix = _validate_run_prefix(run_prefix)
    uploaded: list[str] = []
    try:
        from google.cloud import storage  # type: ignore[import-untyped]

        client = storage.Client(project=clean_proj)
        bucket = client.bucket(bucket_name)

        json_path = f"{clean_prefix}/{json_filename}"
        bucket.blob(json_path).upload_from_string(
            json.dumps(report_payload, indent=2),
            content_type="application/json",
        )
        uploaded.append(f"gs://{bucket_name}/{json_path}")

        md_path = f"{clean_prefix}/{md_filename}"
        bucket.blob(md_path).upload_from_string(
            markdown_text,
            content_type="text/markdown; charset=utf-8",
        )
        uploaded.append(f"gs://{bucket_name}/{md_path}")

        html_path = f"{clean_prefix}/{html_filename}"
        bucket.blob(html_path).upload_from_string(
            html_text,
            content_type="text/html; charset=utf-8",
        )
        uploaded.append(f"gs://{bucket_name}/{html_path}")
    except Exception as exc:
        msg = f"Failed to upload completed report artifacts to gs://{bucket_name}/{clean_prefix}/: {exc}"
        logger.warning("%s", msg)
        raise RuntimeError(msg) from exc
    return uploaded
