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

"""FoldRun cost estimation engine.

Calculates per-job and monthly costs using GCP pricing for the specific
machine types and GPUs used by FoldRun pipelines. Prices can be fetched
live from the Cloud Billing Catalog API or fall back to verified defaults.

Verified against Cloud Billing Catalog API on 2026-04-15.
"""

import importlib
import itertools
import logging
import os
import re

from foldrun_app.core.hardware import AF3_HARDWARE_TIER_LADDER
from foldrun_app.core.kfp_tools import KFPModelTool
from foldrun_app.models.af2.base import AF2Tool
from foldrun_app.models.boltz2.base import BOLTZ2Tool
from foldrun_app.models.esmfold2.base import ESMFOLD2Tool
from foldrun_app.models.of3.base import OF3Tool

logger = logging.getLogger(__name__)

_BATCH_MODEL_MAP = {
    "af2": "alphafold2",
    "of3": "openfold3",
    "boltz2": "boltz2",
    "esmfold2": "esmfold2",
}
_BATCH_TMPL_MACHINE_RE = re.compile(
    r"foldrun-batch-([a-z0-9]+-(?:standard|highcpu|highmem|highgpu|ultragpu)-\d+g?(?:-lssd)?)"
)


def _build_actual_cost_task(
    *,
    phase: str,
    machine_type: str,
    gpu_enum: str | None,
    gpu_count: int,
    is_spot: bool,
    duration_min: float,
    prices: dict,
) -> dict:
    """Build a normalized actual-cost task entry shared by Gemini Platform CustomJobs and Cloud Batch jobs."""
    hourly_rate_od = _hourly_rate(machine_type, gpu_enum, gpu_count, False, prices)
    hourly_rate_spot = _hourly_rate(machine_type, gpu_enum, gpu_count, True, prices)
    actual_rate = hourly_rate_spot if is_spot else hourly_rate_od
    return {
        "phase": phase,
        "machine_type": machine_type,
        "gpu": f"{gpu_enum} x{gpu_count}" if gpu_enum else "None (CPU)",
        "scheduling": "FLEX_START" if is_spot else "ON_DEMAND",
        "actual_duration_minutes": round(duration_min, 1),
        "hourly_rate": round(actual_rate, 4),
        "actual_cost": round((duration_min / 60.0) * actual_rate, 2),
        "on_demand_cost": round((duration_min / 60.0) * hourly_rate_od, 2),
        "flex_start_cost": round((duration_min / 60.0) * hourly_rate_spot, 2),
    }


def _collect_cloud_batch_actual_costs(
    *,
    parent: str,
    pipeline_job_id: str | None,
    limit: int,
    prices: dict,
    pipelines: dict,
    run_id_to_billing_id: dict,
    pipeline_meta_by_billing_id: dict,
) -> None:
    """Fold succeeded Cloud Batch MSA / AF2 data pipeline jobs into ``pipelines`` in place."""
    sanitized_filter_id = (
        re.sub(r"[^a-z0-9_-]", "-", pipeline_job_id.strip().lower()).strip("-_")[:63]
        if pipeline_job_id
        else ""
    )

    try:
        from google.api_core import exceptions as gexc
        from google.cloud import batch_v1alpha as batch_v1

        batch_client = batch_v1.BatchServiceClient()
        batch_page_size = min(max(limit, 50), 100)
        batch_filter = 'labels.submitted-by="foldrun-agent" AND status.state=SUCCEEDED'

        def _iter_batch_jobs():
            try:
                pager = batch_client.list_jobs(
                    request=batch_v1.ListJobsRequest(
                        parent=parent,
                        filter=batch_filter,
                        order_by="create_time desc",
                        page_size=batch_page_size,
                    ),
                    timeout=15.0,
                )
                it = iter(pager)
                first = next(it, None)
                if first is None:
                    return iter(())
                return itertools.chain([first], it)
            except (gexc.InvalidArgument, ValueError) as filter_exc:
                logger.debug(
                    "Cloud Batch list_jobs server-side filter rejected (%s); "
                    "retrying with order_by only and client-side filtering",
                    filter_exc,
                )
                return iter(
                    batch_client.list_jobs(
                        request=batch_v1.ListJobsRequest(
                            parent=parent,
                            order_by="create_time desc",
                            page_size=batch_page_size,
                        ),
                        timeout=15.0,
                    )
                )

        batch_jobs_added = 0
        batch_jobs_scanned = 0
        max_batch_scan = max(limit * 10, 500)
        for bjob in _iter_batch_jobs():
            batch_jobs_scanned += 1
            if batch_jobs_scanned > max_batch_scan:
                break
            b_status = getattr(bjob, "status", None)
            b_state = getattr(b_status, "state", None)
            state_name = getattr(b_state, "name", None)
            if not isinstance(state_name, str):
                state_name = (
                    "SUCCEEDED"
                    if b_state == batch_v1.JobStatus.State.SUCCEEDED
                    else str(b_state).rsplit(".", 1)[-1]
                )
            if state_name != "SUCCEEDED":
                continue

            b_labels = dict(getattr(bjob, "labels", None) or {})
            if b_labels.get("submitted-by") != "foldrun-agent":
                continue
            b_task = b_labels.get("task", "")
            if b_task not in ("batch-msa", "batch-af2"):
                continue

            batch_pipeline_id = (b_labels.get("pipeline-job-id") or "").strip()
            if pipeline_job_id:
                matches_requested = (
                    batch_pipeline_id == sanitized_filter_id
                    or run_id_to_billing_id.get(batch_pipeline_id) == pipeline_job_id
                )
                if not matches_requested:
                    continue

            from batch_runner.batch_launcher import extract_allocated_machine_type

            alloc = getattr(bjob, "allocation_policy", None)
            b_machine_type = extract_allocated_machine_type(bjob)
            b_gpu_enum = None
            b_gpu_count = 0
            install_gpu = False

            if alloc is not None:
                if not b_machine_type:
                    flex = getattr(alloc, "instance_flexibility_policy", None)
                    selections = getattr(flex, "instance_selections", None) or {}
                    if selections:
                        first_sel = selections.get("rank-1") or next(iter(selections.values()))
                        mtypes = list(getattr(first_sel, "machine_types", None) or [])
                        if mtypes:
                            b_machine_type = str(mtypes[0])

                inst_list = list(getattr(alloc, "instances", None) or [])
                if inst_list:
                    inst0 = inst_list[0]
                    install_gpu = bool(getattr(inst0, "install_gpu_drivers", False))
                    policy_obj = getattr(inst0, "policy", None)
                    if policy_obj is not None:
                        if not b_machine_type and getattr(policy_obj, "machine_type", None):
                            b_machine_type = str(policy_obj.machine_type)
                        accels = list(getattr(policy_obj, "accelerators", None) or [])
                        if accels:
                            b_gpu_enum = str(getattr(accels[0], "type_", "") or "") or None
                            b_gpu_count = int(getattr(accels[0], "count", 0) or 0)
                    tmpl_url = str(getattr(inst0, "instance_template", "") or "")
                    if not b_machine_type and tmpl_url:
                        m_tmpl = _BATCH_TMPL_MACHINE_RE.search(tmpl_url)
                        if m_tmpl:
                            b_machine_type = m_tmpl.group(1)

            msa_method_lbl = b_labels.get("msa-method", "jackhmmer")
            if not b_machine_type:
                b_machine_type = (
                    "g2-standard-12"
                    if (msa_method_lbl == "mmseqs2" or install_gpu)
                    else "n4-standard-8"
                )
            if b_gpu_enum is None and (
                install_gpu or msa_method_lbl == "mmseqs2" or b_machine_type.startswith("g2-")
            ):
                b_gpu_enum = "NVIDIA_L4"
                b_gpu_count = 1

            b_duration_min = 0.0
            run_dur = getattr(b_status, "run_duration", None)
            if run_dur is not None:
                if hasattr(run_dur, "total_seconds"):
                    b_duration_min = max(0.0, run_dur.total_seconds() / 60.0)
                else:
                    secs = getattr(run_dur, "seconds", 0) or 0
                    nanos = getattr(run_dur, "nanos", 0) or 0
                    b_duration_min = max(0.0, (secs + nanos / 1e9) / 60.0)
            if b_duration_min <= 0.0:
                b_start = getattr(bjob, "create_time", None)
                b_end = getattr(bjob, "update_time", None)
                if b_start and b_end:
                    b_duration_min = max(0.0, (b_end - b_start).total_seconds() / 60.0)

            b_model_key = b_labels.get("model", "unknown")
            b_phase = (
                f"Cloud Batch AF2 Data Pipeline ({msa_method_lbl})"
                if b_task == "batch-af2"
                else f"Cloud Batch MSA ({b_model_key})"
            )

            if batch_pipeline_id and batch_pipeline_id in pipelines:
                target_key = batch_pipeline_id
            elif batch_pipeline_id and batch_pipeline_id in run_id_to_billing_id:
                target_key = run_id_to_billing_id[batch_pipeline_id]
            elif pipeline_job_id and pipeline_job_id in pipelines:
                target_key = pipeline_job_id
            else:
                bjob_short_id = str(getattr(bjob, "name", "") or "").rsplit("/", 1)[-1]
                target_key = batch_pipeline_id or bjob_short_id or "batch-unknown"

            if target_key not in pipelines:
                pj_meta = pipeline_meta_by_billing_id.get(target_key, {})
                pipelines[target_key] = {
                    "model_type": pj_meta.get(
                        "model_type", _BATCH_MODEL_MAP.get(b_model_key, b_model_key)
                    ),
                    "model_variant": pj_meta.get("model_variant", ""),
                    "job_type": pj_meta.get("job_type", "unknown"),
                    "seq_name": pj_meta.get("seq_name") or pj_meta.get("query_name", "unknown"),
                    "seq_len": pj_meta.get("seq_len") or pj_meta.get("num_tokens", "unknown"),
                    "gpu_type": pj_meta.get("gpu_type", b_gpu_enum or "unknown"),
                    "tasks": [],
                }

            pipelines[target_key]["tasks"].append(
                _build_actual_cost_task(
                    phase=b_phase,
                    machine_type=b_machine_type,
                    gpu_enum=b_gpu_enum,
                    gpu_count=b_gpu_count,
                    is_spot=b_labels.get("scheduling") == "flex-start",
                    duration_min=b_duration_min,
                    prices=prices,
                )
            )
            batch_jobs_added += 1
            if batch_jobs_added >= limit:
                break
    except Exception as exc:
        logger.warning("Could not include Cloud Batch MSA jobs in actual cost calculation: %s", exc)


_VALID_PIPELINE_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")

# ---------------------------------------------------------------------------
# GCP service IDs (Cloud Billing Catalog)
# ---------------------------------------------------------------------------
COMPUTE_ENGINE_SERVICE = "services/6F81-5844-456A"
FILESTORE_SERVICE = "services/D97E-AB26-5D95"
CLOUD_STORAGE_SERVICE = "services/95FF-2EF5-5EA1"

# ---------------------------------------------------------------------------
# Default prices — verified 2026-04-15 via Cloud Billing Catalog API
# All prices are per-hour unless noted. Region: us-central1.
# ---------------------------------------------------------------------------
DEFAULT_PRICES = {
    # --- On-demand (per hour) ---
    "n4_core": 0.031200,
    "n4_ram_gib": 0.003540,
    "n4d_core": 0.028080,
    "n4d_ram_gib": 0.003190,
    "c4_core": 0.039350,
    "c4_ram_gib": 0.004416,
    "c4d_core": 0.035415,
    "c4d_ram_gib": 0.003974,
    "c3_core": 0.036149,
    "c3_ram_gib": 0.004845,
    "c3d_core": 0.032534,
    "c3d_ram_gib": 0.004361,
    "c2_core": 0.033982,
    "c2_ram_gib": 0.004555,
    "n2d_core": 0.027502,
    "n2d_ram_gib": 0.003686,
    "n1_core": 0.031611,
    "n1_ram_gib": 0.004237,
    "g2_core": 0.024988,
    "g2_ram_gib": 0.002927,
    "g4_core": 0.025200,
    "g4_ram_gib": 0.003000,
    "a2_core": 0.031611,
    "a2_ram_gib": 0.004237,
    "a3_core": 0.031611,
    "a3_ram_gib": 0.004237,
    "nvidia_l4": 0.560040,
    "nvidia_a100": 2.933908,
    "nvidia_a100_80gb": 3.930000,
    "nvidia_rtx_pro_6000": 2.750400,
    "nvidia_h100": 9.354000,
    # --- Spot / preemptible (per hour) ---
    "n4_core_spot": 0.018490,
    "n4_ram_gib_spot": 0.002098,
    "n4d_core_spot": 0.011232,
    "n4d_ram_gib_spot": 0.001276,
    "c4_core_spot": 0.015740,
    "c4_ram_gib_spot": 0.001766,
    "c4d_core_spot": 0.014166,
    "c4d_ram_gib_spot": 0.001590,
    "c3_core_spot": 0.011780,
    "c3_ram_gib_spot": 0.001580,
    "c3d_core_spot": 0.010590,
    "c3d_ram_gib_spot": 0.001422,
    "c2_core_spot": 0.011080,
    "c2_ram_gib_spot": 0.001478,
    "n2d_core_spot": 0.006600,
    "n2d_ram_gib_spot": 0.000885,
    "n1_core_spot": 0.006655,
    "n1_ram_gib_spot": 0.000892,
    "g2_core_spot": 0.010000,
    "g2_ram_gib_spot": 0.001171,
    "g4_core_spot": 0.009300,
    "g4_ram_gib_spot": 0.001100,
    "a2_core_spot": 0.015810,
    "a2_ram_gib_spot": 0.002118,
    "a3_core_spot": 0.015810,
    "a3_ram_gib_spot": 0.002118,
    "nvidia_l4_spot": 0.223100,
    "nvidia_a100_spot": 1.434100,
    "nvidia_a100_80gb_spot": 1.964000,
    "nvidia_rtx_pro_6000_spot": 1.015600,
    "nvidia_h100_spot": 3.273900,
    # --- Storage (per GiB-month, us-central1 list prices) ---
    # Filestore Basic SSD (default tier, 2.5 TiB minimum)
    "filestore_basic_ssd_gib_mo": 0.300000,
    # Filestore Basic HDD (1 TiB minimum)
    "filestore_basic_hdd_gib_mo": 0.160000,
    # Filestore Zonal (capacity-based performance: 1-9.75 TiB vs 10-100 TiB)
    "filestore_zonal_gib_mo": 0.250000,
    "filestore_zonal_high_scale_gib_mo": 0.225000,
    # Filestore Zonal custom performance ($20/instance-mo + $0.12/GiB-mo + $0.0145/IOPS-mo)
    "filestore_zonal_custom_instance_mo": 20.000000,
    "filestore_zonal_custom_gib_mo": 0.120000,
    "filestore_zonal_custom_iops_mo": 0.014500,
    # Filestore Regional / Enterprise (capacity-based performance)
    "filestore_regional_gib_mo": 0.450000,
    # Filestore Regional custom performance ($40/instance-mo + $0.21/GiB-mo + $0.027/IOPS-mo)
    "filestore_regional_custom_instance_mo": 40.000000,
    "filestore_regional_custom_gib_mo": 0.210000,
    "filestore_regional_custom_iops_mo": 0.027000,
    "gcs_standard_gib_mo": 0.020000,
}

# ---------------------------------------------------------------------------
# Machine type specifications
# ---------------------------------------------------------------------------
_FIXED_GPU_MACHINE_SPECS: dict[str, tuple[str, int, float]] = {
    "a2-highgpu-1g": ("a2", 12, 85.0),
    "a2-ultragpu-1g": ("a2", 12, 170.0),
    "a3-highgpu-1g": ("a3", 26, 234.0),
}
_GPU_MACHINE_RE = re.compile(r"^(a2|a3)-(highgpu|ultragpu)-(\d+)g$")
_MACHINE_TYPE_RE = re.compile(r"^([a-z0-9]+)-(standard|highcpu|highmem)-(\d+)(?:-lssd)?$")
_TIER_GIB_PER_VCPU: dict[str, float] = {
    "standard": 4.0,
    "highcpu": 2.0,
    "highmem": 8.0,
}
_STANDARD_GIB_PER_VCPU_OVERRIDES: dict[str, float] = {
    "n1": 3.75,
    "g4": 3.75,
}


def _resolve_machine_spec(machine_type: str) -> tuple[str, int, float] | None:
    """Resolve (core_key, vcpus, ram_gib) for a GCE machine type."""
    if machine_type in _FIXED_GPU_MACHINE_SPECS:
        return _FIXED_GPU_MACHINE_SPECS[machine_type]
    gpu_match = _GPU_MACHINE_RE.match(machine_type)
    if gpu_match:
        family, tier, gpus_str = gpu_match.groups()
        base = _FIXED_GPU_MACHINE_SPECS.get(f"{family}-{tier}-1g")
        if base:
            num_gpus = int(gpus_str)
            return base[0], base[1] * num_gpus, base[2] * num_gpus
    match = _MACHINE_TYPE_RE.match(machine_type)
    if not match:
        return None
    family, tier, vcpus_str = match.groups()
    vcpus = int(vcpus_str)
    gib_per_vcpu = (
        _STANDARD_GIB_PER_VCPU_OVERRIDES.get(family, 4.0)
        if tier == "standard"
        else _TIER_GIB_PER_VCPU[tier]
    )
    return family, vcpus, vcpus * gib_per_vcpu


GPU_PRICE_KEYS = {
    "L4": "nvidia_l4",
    "A100": "nvidia_a100",
    "A100_80GB": "nvidia_a100_80gb",
    "RTX_PRO_6000": "nvidia_rtx_pro_6000",
    "H100": "nvidia_h100",
    "NVIDIA_L4": "nvidia_l4",
    "NVIDIA_TESLA_A100": "nvidia_a100",
    "NVIDIA_A100_80GB": "nvidia_a100_80gb",
    "NVIDIA_RTX_PRO_6000": "nvidia_rtx_pro_6000",
    "NVIDIA_H100_80GB": "nvidia_h100",
}

# ---------------------------------------------------------------------------
# Duration model — piecewise-linear interpolation on sequence length
#
# Each entry is a list of (residue_count, msa_min, predict_per_task_min,
# relax_per_task_min) anchor points.  Durations are linearly interpolated
# between anchors; below the first or above the last anchor the nearest
# value is used (clamped).
#
# "predict_per_task_min" is per individual predict task:
#   - AF2 monomer:  5 tasks  (5 models x 1 seed)
#   - AF2 multimer: 25 tasks (5 models x num_predictions_per_model, default 5)
#   - OF3:          num_seeds tasks, each running num_diffusion_samples serially
#
# Anchors derived from production benchmarks and FoldRun documentation.
# ---------------------------------------------------------------------------
_OF3_ANCHORS = {
    # Cold CPU MSA anchors reflect empirical tuned-NFSv3 Cloud Batch n4-standard-8
    # timings (nconnect=7, rsize=1M, wsize=512K, read_ahead_kb=15360: ~12.3 min at
    # 76-100 aa, ~13 min at 300 aa); warm GCS shared_msas_cache hits finish in <2 min.
    # predict_per_task is per seed (each seed runs num_diffusion_samples).
    "A100": [
        (100, 12, 1.5, 0),
        (300, 13, 2.5, 0),
        (600, 15, 5, 0),
        (1000, 18, 8, 0),
        (1500, 20, 12, 0),
        (2000, 25, 18, 0),
    ],
    "A100_80GB": [
        (100, 12, 1, 0),
        (300, 13, 2, 0),
        (600, 15, 4, 0),
        (1000, 18, 6, 0),
        (1500, 20, 10, 0),
        (2000, 25, 15, 0),
        (3000, 30, 22, 0),
    ],
    "RTX_PRO_6000": [
        (100, 12, 0.9, 0),
        (300, 13, 1.8, 0),
        (600, 15, 3.5, 0),
        (1000, 18, 5.5, 0),
        (1500, 20, 9.0, 0),
        (2000, 25, 13.5, 0),
        (3000, 30, 20.0, 0),
    ],
}

DURATION_ANCHORS = {
    "af2_monomer": {
        # Parallelized HMMER MSA (mgnify/uniref90/small_bfd + overlapped template search)
        # running on Cloud Batch n4-standard-8 with tuned NFSv3 (nconnect=7,
        # read_ahead_kb=15360) cuts cold MSA wall-clock to ~12-28 min, and AMBER
        # relaxation runs inline inside the predict GPU task (relax_per_task_min=0;
        # marginal inline relax time folded into predict_per_task_min). Warm GCS
        # shared_msas_cache / af2_features_cache hits reduce MSA further to <10s-5 min.
        "L4": [
            #  residues, msa, predict+relax/task, separate_relax/task
            (50, 12, 16.5, 0),
            (100, 13, 17.5, 0),
            (300, 16, 19.5, 0),
            (500, 18, 23, 0),
            (750, 21, 29, 0),
            (1000, 24, 36.5, 0),
            (1500, 28, 47, 0),
        ],
        "A100": [
            (50, 12, 8.5, 0),
            (100, 13, 9.5, 0),
            (300, 16, 11.5, 0),
            (500, 18, 14.5, 0),
            (1000, 24, 21, 0),
            (1500, 28, 29.5, 0),
        ],
        "A100_80GB": [
            (50, 12, 6.5, 0),
            (100, 13, 7.5, 0),
            (300, 16, 9.5, 0),
            (500, 18, 12.5, 0),
            (1000, 24, 18, 0),
            (2000, 32, 26.5, 0),
        ],
    },
    "af2_multimer": {
        # Parallel Cloud Batch n4-standard-8 tuned-NFS MSA (incl. uniprot & pdb_seqres);
        # predict_per_task is per individual prediction (of 25 total by default),
        # including inline AMBER relaxation on the same GPU (relax_per_task_min=0).
        "A100": [
            (300, 16, 15.5, 0),
            (1000, 21, 23, 0),
            (2000, 26, 36.5, 0),
            (3000, 32, 52, 0),
        ],
        "A100_80GB": [
            (300, 16, 12.5, 0),
            (1000, 21, 19, 0),
            (2000, 26, 29.5, 0),
            (3000, 32, 42, 0),
        ],
    },
    "of3": _OF3_ANCHORS,
    "boltz2": {
        **_OF3_ANCHORS,
        # Explicit L4 override (g2-standard-12, 24 GB GDDR6; runs --no_kernels
        # --write_full_pde without fused cuEquivariance kernels, scaling ~2x slower
        # than A100; inputs >1000 tokens carry high OOM risk on 24 GB VRAM).
        "L4": [
            (100, 12, 3.0, 0),
            (300, 13, 5.5, 0),
            (600, 15, 11.0, 0),
            (1000, 18, 18.0, 0),
            (1500, 20, 27.0, 0),
            (2000, 25, 40.0, 0),
        ],
    },
    "af3": {
        # AlphaFold 3 KFP pipeline (H100 / A100_80GB)
        "H100": [
            (100, 12, 0.8, 0),
            (300, 15, 1.5, 0),
            (600, 18, 3.0, 0),
            (1000, 22, 5.0, 0),
            (2000, 28, 10.0, 0),
            (3000, 35, 16.0, 0),
        ],
        "A100_80GB": [
            (100, 12, 1.2, 0),
            (300, 15, 2.2, 0),
            (600, 18, 4.5, 0),
            (1000, 22, 7.5, 0),
            (2000, 28, 15.0, 0),
            (3000, 35, 24.0, 0),
        ],
    },
    "esmfold2_fast": {
        # ESMFold2-Fast (biohub/ESMFold2-Fast, 24-block trunk): zero-MSA single-sequence mode
        "L4": [
            (100, 0, 1.0, 0),
            (300, 0, 1.5, 0),
            (600, 0, 2.5, 0),
            (1000, 0, 4.0, 0),
            (1500, 0, 6.0, 0),
        ],
        "A100": [
            (100, 0, 0.8, 0),
            (300, 0, 1.0, 0),
            (600, 0, 1.8, 0),
            (1000, 0, 3.0, 0),
            (1500, 0, 4.5, 0),
            (2000, 0, 6.5, 0),
        ],
        "A100_80GB": [
            (100, 0, 0.7, 0),
            (300, 0, 0.9, 0),
            (600, 0, 1.5, 0),
            (1000, 0, 2.5, 0),
            (2000, 0, 5.0, 0),
            (3000, 0, 8.0, 0),
        ],
        "RTX_PRO_6000": [
            (100, 0, 0.6, 0),
            (300, 0, 0.8, 0),
            (600, 0, 1.3, 0),
            (1000, 0, 2.2, 0),
            (2000, 0, 4.5, 0),
            (3000, 0, 7.0, 0),
        ],
    },
    "esmfold2": {
        # Full ESMFold2 (biohub/ESMFold2, 48-block trunk) with tuned-NFS Cloud Batch
        # n4-standard-8 Jackhmmer CPU MSA and cross-model GCS shared_msas_cache
        "L4": [
            (100, 12, 2.5, 0),
            (300, 13, 4.5, 0),
            (600, 15, 8.0, 0),
            (1000, 18, 13.0, 0),
        ],
        "A100": [
            (100, 12, 1.5, 0),
            (300, 13, 2.5, 0),
            (600, 15, 4.5, 0),
            (1000, 18, 7.0, 0),
            (1500, 20, 11.0, 0),
            (2000, 25, 16.0, 0),
        ],
        "A100_80GB": [
            (100, 12, 1.0, 0),
            (300, 13, 2.0, 0),
            (600, 15, 3.5, 0),
            (1000, 18, 5.5, 0),
            (1500, 20, 9.0, 0),
            (2000, 25, 13.0, 0),
            (3000, 30, 20.0, 0),
        ],
        "RTX_PRO_6000": [
            (100, 12, 0.9, 0),
            (300, 13, 1.8, 0),
            (600, 15, 3.2, 0),
            (1000, 18, 5.0, 0),
            (1500, 20, 8.0, 0),
            (2000, 25, 11.5, 0),
            (3000, 30, 18.0, 0),
        ],
    },
}

# Number of predict tasks per job type
# AF2 monomer:  5 models x 1 seed = 5 tasks
# AF2 multimer: 5 models x num_predictions_per_model (default 5) = 25 tasks
# AF3: 1 seed default on Vertex AI Dedicated Endpoint (runs num_diffusion_samples serially)
# OF3/Boltz-2: num_seeds tasks (default 5, each runs num_diffusion_samples serially)
# ESMFold2/ESMFold2-Fast: 1 seed default (runs 1 diffusion sample by default)
DEFAULT_PREDICT_TASKS = {
    "af2_monomer": 5,
    "af2_multimer": 25,
    "af3": 1,
    "of3": 5,
    "boltz2": 5,
    "esmfold2": 1,
    "esmfold2_fast": 1,
}

# Infrastructure monthly costs (always-on, independent of job volume)
INFRASTRUCTURE_MONTHLY = {
    "filestore_2_5tb_basic_ssd": {"description": "Filestore (2.5 TB Basic SSD)", "cost": 768.00},
    "gcs_storage": {"description": "Cloud Storage (~1 TB backups + results)", "cost": 25.00},
    "artifact_registry": {"description": "Artifact Registry", "cost": 5.00},
    "agent_engine": {"description": "Agent Runtime", "cost": 50.00},
    "cloud_run_viewer": {"description": "Cloud Run (viewer)", "cost": 20.00},
    "vpc_nat": {"description": "VPC / NAT", "cost": 45.00},
}

# Other monthly costs that scale loosely with usage
OTHER_MONTHLY = {
    "gemini_api": {"description": "Gemini API (~1,300 calls/mo)", "cost": 50.00},
    "logging_monitoring": {"description": "Cloud Logging / Monitoring", "cost": 100.00},
    "egress": {"description": "Egress (downloading results)", "cost": 40.00},
    "db_refresh": {"description": "Database re-downloads (amortized)", "cost": 17.00},
}


def _interpolate_durations(
    job_type: str,
    gpu_type: str,
    sequence_length: int,
) -> tuple:
    """Interpolate (msa_min, predict_per_task_min, relax_per_task_min) from anchors.

    Uses piecewise linear interpolation between anchor points. Values are
    clamped at the first/last anchor for out-of-range sequence lengths.
    """
    anchors = DURATION_ANCHORS.get(job_type, {}).get(gpu_type)
    if not anchors:
        # Prefer A100 before falling back to first available GPU for this job type
        available = DURATION_ANCHORS.get(job_type, {})
        gpu_type = "A100" if "A100" in available else next(iter(available), "A100")
        anchors = available.get(gpu_type, [(300, 35, 15, 5)])

    # Clamp below first anchor
    if sequence_length <= anchors[0][0]:
        return anchors[0][1], anchors[0][2], anchors[0][3]

    # Clamp above last anchor
    if sequence_length >= anchors[-1][0]:
        return anchors[-1][1], anchors[-1][2], anchors[-1][3]

    # Find surrounding anchors and interpolate
    for i in range(len(anchors) - 1):
        lo_len, lo_msa, lo_pred, lo_relax = anchors[i]
        hi_len, hi_msa, hi_pred, hi_relax = anchors[i + 1]
        if lo_len <= sequence_length <= hi_len:
            t = (sequence_length - lo_len) / (hi_len - lo_len)
            msa = lo_msa + t * (hi_msa - lo_msa)
            pred = lo_pred + t * (hi_pred - lo_pred)
            relax = lo_relax + t * (hi_relax - lo_relax)
            return round(msa, 1), round(pred, 1), round(relax, 1)

    # Shouldn't reach here, but fall back to last anchor
    return anchors[-1][1], anchors[-1][2], anchors[-1][3]


def _normalize_gpu_type(gpu_type: str | None) -> str:
    """Normalize GPU type strings (e.g. 'l4', 'a100-80gb', 'auto')."""
    return KFPModelTool._normalize_gpu_type(gpu_type)


def _auto_select_gpu(job_type: str, sequence_length: int) -> str:
    """Auto-select GPU based on job type and sequence length.

    Delegates directly to each model plugin's canonical GPU recommender and
    ``AF3_HARDWARE_TIER_LADDER`` so cost estimation never drifts from submission.
    """
    if job_type == "af3":
        top_tier = AF3_HARDWARE_TIER_LADDER[0]["tier"]
        return "H100" if top_tier.startswith("H100") else top_tier
    if job_type == "of3":
        return OF3Tool._recommend_gpu(sequence_length)
    if job_type == "boltz2":
        return BOLTZ2Tool._recommend_gpu(sequence_length)
    if job_type == "esmfold2_fast":
        return ESMFOLD2Tool._recommend_gpu(sequence_length, model_variant="fast")
    if job_type == "esmfold2":
        return ESMFOLD2Tool._recommend_gpu(sequence_length, model_variant="full")
    if job_type == "af2_multimer":
        return AF2Tool._recommend_gpu(sequence_length, is_multimer=True)
    return AF2Tool._recommend_gpu(sequence_length, is_multimer=False)


def _relax_gpu(predict_gpu: str) -> str:
    """Determine relax GPU from ``KFPModelTool.RELAX_GPU_MAP``."""
    return KFPModelTool.RELAX_GPU_MAP.get(predict_gpu, "A100")


def _machine_for_gpu(gpu_type: str) -> str:
    """Return the machine type paired with a GPU from canonical hardware specs."""
    if gpu_type in KFPModelTool.GPU_SPECS:
        return KFPModelTool.GPU_SPECS[gpu_type][0]
    for entry in AF3_HARDWARE_TIER_LADDER:
        if entry["tier"] == gpu_type or (gpu_type == "H100" and entry["tier"].startswith("H100")):
            return entry["machine_type"]
    return KFPModelTool.GPU_SPECS["A100"][0]


def _hourly_rate(
    machine_type: str, gpu_type: str | None, gpu_count: int, spot: bool, prices: dict
) -> float:
    """Calculate the hourly rate for a machine + GPU combo."""
    spec = _resolve_machine_spec(machine_type)
    if not spec:
        logger.warning(f"Unknown machine type {machine_type}, cannot price")
        return 0.0
    core_key, vcpus, ram_gib = spec
    suffix = "_spot" if spot else ""
    core_price = prices.get(f"{core_key}_core{suffix}", 0)
    ram_price = prices.get(f"{core_key}_ram_gib{suffix}", 0)
    vm_cost = core_price * vcpus + ram_price * ram_gib

    gpu_cost = 0.0
    if gpu_type and gpu_count > 0:
        gpu_price_key = GPU_PRICE_KEYS.get(gpu_type, "")
        if gpu_price_key:
            gpu_cost = prices.get(f"{gpu_price_key}{suffix}", 0) * gpu_count

    return vm_cost + gpu_cost


_CPU_SKU_PREFIXES: tuple[tuple[str, str], ...] = (
    ("n4d amd instance", "n4d"),
    ("n4 instance", "n4"),
    ("c4d amd instance", "c4d"),
    ("c4 instance", "c4"),
    ("c3d amd instance", "c3d"),
    ("c3 instance", "c3"),
    ("n2d amd instance", "n2d"),
    ("n1 predefined instance", "n1"),
    ("g2 instance", "g2"),
    ("g4 instance", "g4"),
    ("a2 instance", "a2"),
    ("a3 instance", "a3"),
)

_GPU_SKU_PATTERNS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("nvidia l4 gpu",), "nvidia_l4"),
    (("rtx pro 6000", "gpu"), "nvidia_rtx_pro_6000"),
    (("nvidia h100 80gb gpu",), "nvidia_h100"),
    (("nvidia tesla a100 80gb gpu",), "nvidia_a100_80gb"),
    (("nvidia tesla a100 gpu",), "nvidia_a100"),
)

_FILESTORE_SINGLE_RATE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("instance capacity", "regional"), "filestore_regional_custom_gib_mo"),
    (("instance capacity", "zonal"), "filestore_zonal_custom_gib_mo"),
    (("instance count", "regional"), "filestore_regional_custom_instance_mo"),
    (("instance count", "zonal"), "filestore_zonal_custom_instance_mo"),
    (("instance iops", "regional"), "filestore_regional_custom_iops_mo"),
    (("instance iops", "zonal"), "filestore_zonal_custom_iops_mo"),
    (("capacity", "basic", "ssd"), "filestore_basic_ssd_gib_mo"),
    (("capacity", "basic", "hdd"), "filestore_basic_hdd_gib_mo"),
    (("capacity", "regional", "enterprise"), "filestore_regional_gib_mo"),
)


def fetch_live_prices(region: str = "us-central1") -> dict | None:
    """Fetch live prices from the Cloud Billing Catalog API.

    Returns a price dict in the same format as DEFAULT_PRICES, or None on failure.
    """
    try:
        billing_v1 = importlib.import_module("google.cloud.billing_v1")

        client = billing_v1.CloudCatalogClient()

        prices = {}
        for sku in client.list_skus(parent=COMPUTE_ENGINE_SERVICE):
            if region not in sku.service_regions or not sku.pricing_info:
                continue
            expr = sku.pricing_info[0].pricing_expression
            if not expr.tiered_rates:
                continue
            rate = expr.tiered_rates[-1]
            price = int(rate.unit_price.units) + rate.unit_price.nanos / 1e9

            key = _match_sku(sku.description.lower())
            if key:
                prices[key] = price

        # Fetch Filestore prices
        for sku in client.list_skus(parent=FILESTORE_SERVICE):
            if region not in sku.service_regions or not sku.pricing_info:
                continue
            desc = sku.description.lower()
            if any(term in desc for term in ("backup", "snapshot", "small instance")):
                continue
            expr = sku.pricing_info[0].pricing_expression
            if not expr.tiered_rates:
                continue
            rate = expr.tiered_rates[-1]
            unit_price = int(rate.unit_price.units) + rate.unit_price.nanos / 1e9

            matched_key = next(
                (
                    key
                    for tokens, key in _FILESTORE_SINGLE_RATE_RULES
                    if all(t in desc for t in tokens)
                ),
                None,
            )
            if matched_key:
                prices[matched_key] = unit_price
            elif "capacity" in desc and "zonal" in desc:
                first_nonzero = next(
                    (
                        int(r.unit_price.units) + r.unit_price.nanos / 1e9
                        for r in expr.tiered_rates
                        if r.unit_price.units or r.unit_price.nanos
                    ),
                    unit_price,
                )
                prices["filestore_zonal_gib_mo"] = first_nonzero
                prices["filestore_zonal_high_scale_gib_mo"] = unit_price

        if len(prices) >= 10:
            logger.info(f"Fetched {len(prices)} live prices for {region}")
            return prices
        logger.warning(f"Only found {len(prices)} prices, falling back to defaults")
        return None

    except Exception as e:
        logger.info(f"Live pricing unavailable ({e}), using defaults")
        return None


def _match_sku(desc: str) -> str | None:
    """Match a SKU description to a price key."""
    if any(term in desc for term in ("commitment", "sole", "virtual workstation")):
        return None

    suffix = "_spot" if ("spot" in desc or "preemptible" in desc) else ""

    if "compute optimized" in desc:
        if "core" in desc:
            return f"c2_core{suffix}"
        if "ram" in desc:
            return f"c2_ram_gib{suffix}"
        return None

    for prefix, family in _CPU_SKU_PREFIXES:
        if f"{prefix} core" in desc:
            return f"{family}_core{suffix}"
        if f"{prefix} ram" in desc:
            return f"{family}_ram_gib{suffix}"

    for tokens, gpu_key in _GPU_SKU_PATTERNS:
        if all(tok in desc for tok in tokens):
            return f"{gpu_key}{suffix}"

    return None


# Session-level cache
_cached_prices = None


def get_prices(region: str = "us-central1") -> dict:
    """Get pricing data, using cached live prices if available."""
    global _cached_prices
    if _cached_prices is not None:
        return _cached_prices

    live = fetch_live_prices(region)
    if live:
        merged = {**DEFAULT_PRICES, **live}
        _cached_prices = merged
        return merged

    _cached_prices = DEFAULT_PRICES.copy()
    return _cached_prices


DISCLAIMER = (
    "These are estimates based on Google Cloud list pricing, not actuals. "
    "Actual costs will vary based on sequence complexity, runtime, and your "
    "organization's pricing agreement with Google Cloud. Check your contract "
    "or billing console for negotiated rates, committed-use discounts, or "
    "enterprise pricing that may apply."
)


def _estimate_phases(
    job_type: str,
    gpu_type: str,
    sequence_length: int,
    num_predictions: int,
    num_diffusion_samples: int,
    spot: bool,
    prices: dict,
) -> list:
    """Build the per-phase cost breakdown for a single pricing mode.

    Args:
        job_type: "af2_monomer", "af2_multimer", or "of3"
        gpu_type: Resolved GPU type
        sequence_length: Residue/token count (drives duration interpolation)
        num_predictions: Total predict tasks (5 for monomer, 25 for multimer,
            num_seeds for OF3)
        num_diffusion_samples: OF3 only — samples per seed (run serially)
        spot: Use spot pricing
        prices: Price dict
    """
    msa_min, predict_per_task_min, relax_per_task_min = _interpolate_durations(
        job_type,
        gpu_type,
        sequence_length,
    )

    phases = []

    if job_type == "af3":
        # AF3 executes both MSA/template search and diffusion inference inside a
        # single endpoint.predict() call on the Vertex AI Dedicated Endpoint
        # (a3-highgpu-1g / H100), which is billed at on-demand rates (DWS FLEX_START
        # does not apply to Model Garden Dedicated Endpoints).
        predict_machine = _machine_for_gpu(gpu_type)
        predict_rate = _hourly_rate(predict_machine, gpu_type, 1, False, prices)
        diffusion_min = predict_per_task_min * num_diffusion_samples * num_predictions
        predict_total_min = msa_min + diffusion_min
        predict_cost = (predict_total_min / 60) * predict_rate
        phases.append(
            {
                "phase": "Predict",
                "machine_type": predict_machine,
                "gpu": f"{gpu_type} x 1",
                "duration_minutes": round(predict_total_min, 1),
                "detail": (
                    f"Dedicated Endpoint: {round(msa_min, 1)}m MSA + "
                    f"{num_predictions} seed(s) x {num_diffusion_samples} samples ({round(diffusion_min, 1)}m)"
                ),
                "hourly_rate": round(predict_rate, 4),
                "cost": round(predict_cost, 2),
            }
        )
        return phases

    # Phase 1: MSA / Data Pipeline (CPU for AF2, OF3, Boltz-2, and full ESMFold2 when msa_min > 0)
    if msa_min > 0:
        msa_machine = KFPModelTool.DEFAULT_MSA_MACHINE
        msa_rate = _hourly_rate(msa_machine, None, 0, spot, prices)
        msa_cost = (msa_min / 60) * msa_rate
        phases.append(
            {
                "phase": "MSA / Data Pipeline",
                "machine_type": msa_machine,
                "gpu": "None (CPU, Jackhmmer)",
                "duration_minutes": round(msa_min, 1),
                "hourly_rate": round(msa_rate, 4),
                "cost": round(msa_cost, 2),
            }
        )

    # Phase 2: Predict
    predict_machine = _machine_for_gpu(gpu_type)
    predict_rate = _hourly_rate(predict_machine, gpu_type, 1, spot, prices)

    if job_type in ["of3", "boltz2", "esmfold2", "esmfold2_fast"]:
        # OF3/Boltz-2/ESMFold2: each seed task runs num_diffusion_samples sequentially
        predict_total_min = predict_per_task_min * num_diffusion_samples * num_predictions
        predict_desc = f"{num_predictions} seeds x {num_diffusion_samples} samples"
    elif job_type == "af2_multimer":
        predict_total_min = predict_per_task_min * num_predictions
        predict_desc = (
            f"5 models x {num_predictions // 5} seeds = {num_predictions} predictions "
            "(incl. inline relax)"
        )
    else:
        predict_total_min = predict_per_task_min * num_predictions
        predict_desc = f"{num_predictions} models (incl. inline relax)"

    predict_cost = (predict_total_min / 60) * predict_rate
    phases.append(
        {
            "phase": "Predict",
            "machine_type": predict_machine,
            "gpu": f"{gpu_type} x 1",
            "duration_minutes": round(predict_total_min, 1),
            "detail": predict_desc,
            "hourly_rate": round(predict_rate, 4),
            "cost": round(predict_cost, 2),
        }
    )

    # Phase 3: Relax (AF2 only — OF3 has no relax step)
    if job_type.startswith("af2") and relax_per_task_min > 0:
        relax_gpu = _relax_gpu(gpu_type)
        relax_machine = _machine_for_gpu(relax_gpu)
        relax_rate = _hourly_rate(relax_machine, relax_gpu, 1, spot, prices)
        relax_total_min = relax_per_task_min * num_predictions
        relax_cost = (relax_total_min / 60) * relax_rate
        phases.append(
            {
                "phase": "Relax",
                "machine_type": relax_machine,
                "gpu": f"{relax_gpu} x 1",
                "duration_minutes": round(relax_total_min, 1),
                "detail": f"{num_predictions} structures",
                "hourly_rate": round(relax_rate, 4),
                "cost": round(relax_cost, 2),
            }
        )

    return phases


def estimate_single_job(
    job_type: str,
    gpu_type: str = "auto",
    sequence_length: int = 300,
    num_predictions_per_model: int | None = None,
    num_diffusion_samples: int = 5,
    region: str = "us-central1",
) -> dict:
    """Estimate the cost of a single FoldRun prediction job.

    Returns both on-demand and DWS FLEX_START (spot/preemptible) pricing
    side by side so users can compare. Durations are interpolated based on
    sequence length for continuous cost scaling.

    Args:
        job_type: "af2_monomer", "af2_multimer", "of3", or "boltz2"
        gpu_type: "L4", "A100", "A100_80GB", or "auto"
        sequence_length: Residue/token count (drives duration estimation
            and GPU auto-selection — larger proteins take longer)
        num_predictions_per_model: For AF2 multimer, number of predictions
            per model (default 5, giving 5 models x 5 = 25 total). For AF2
            monomer, always 1 (5 models x 1 = 5 total). For OF3/Boltz-2, this is
            the number of seeds (default 5).
        num_diffusion_samples: OF3/Boltz-2 only — diffusion samples per seed
            (default 5, run serially on the same GPU). Ignored for AF2.
        region: GCP region

    Returns:
        Dict with per-phase breakdown for both pricing modes, totals, and metadata.
    """
    prices = get_prices(region)

    gpu_type = _normalize_gpu_type(gpu_type)
    if gpu_type == "auto":
        gpu_type = _auto_select_gpu(job_type, sequence_length)
    elif job_type == "of3" and gpu_type == "L4":
        # Mirror OF3Tool._get_hardware_config: OF3 requires >=40GB VRAM and
        # upgrades explicit L4 requests to A100 / A100_80GB by token count.
        gpu_type = _auto_select_gpu("of3", sequence_length)
    elif job_type.startswith("af2") and gpu_type == "RTX_PRO_6000":
        # Mirror AF2Tool._get_hardware_config: AF2 stays on L4/A100/A100_80GB
        # due to CUDA 12.2 / JAX 0.4.26.
        gpu_type = _auto_select_gpu(job_type, sequence_length)

    # Determine total number of predict (and relax) tasks
    if job_type == "af2_monomer":
        num_predictions = 5  # always 5 models x 1 seed
    elif job_type == "af2_multimer":
        eff_per_model = num_predictions_per_model if num_predictions_per_model is not None else 5
        num_predictions = 5 * eff_per_model  # 5 models x N seeds
    elif job_type in ("af3", "esmfold2", "esmfold2_fast"):
        num_predictions = (
            num_predictions_per_model
            if num_predictions_per_model is not None
            else DEFAULT_PREDICT_TASKS[job_type]
        )
    else:  # of3 or boltz2
        num_predictions = num_predictions_per_model if num_predictions_per_model is not None else 5

    eff_diffusion_samples = (
        1
        if job_type in ("esmfold2", "esmfold2_fast") and num_diffusion_samples == 5
        else num_diffusion_samples
    )

    # Build phases for both pricing modes
    spot_phases = _estimate_phases(
        job_type,
        gpu_type,
        sequence_length,
        num_predictions,
        eff_diffusion_samples,
        True,
        prices,
    )
    ondemand_phases = _estimate_phases(
        job_type,
        gpu_type,
        sequence_length,
        num_predictions,
        eff_diffusion_samples,
        False,
        prices,
    )

    spot_total = round(sum(p["cost"] for p in spot_phases), 2)
    ondemand_total = round(sum(p["cost"] for p in ondemand_phases), 2)
    total_minutes = round(sum(p["duration_minutes"] for p in spot_phases), 1)
    savings_pct = round((1 - spot_total / ondemand_total) * 100) if ondemand_total > 0 else 0

    return {
        "job_type": job_type,
        "gpu_type": gpu_type,
        "sequence_length": sequence_length,
        "num_predict_tasks": num_predictions,
        "num_diffusion_samples": (
            eff_diffusion_samples
            if job_type in ("of3", "boltz2", "af3", "esmfold2", "esmfold2_fast")
            else None
        ),
        "region": region,
        "total_duration_minutes": total_minutes,
        "on_demand": {
            "phases": ondemand_phases,
            "estimated_total": ondemand_total,
        },
        "dws_flex_start": {
            "phases": spot_phases,
            "estimated_total": spot_total,
        },
        "flex_start_savings_pct": savings_pct,
        "default_mode": "on_demand" if job_type == "af3" else "dws_flex_start",
        "disclaimer": DISCLAIMER,
    }


def _compute_items_for_mode(
    job_configs: list,
    spot: bool,
    region: str,
    prices: dict,
) -> tuple:
    """Calculate compute line items for a single pricing mode."""
    items = []
    total = 0.0

    for job_type, count, seq_len in job_configs:
        if count <= 0:
            continue

        gpu_type = _auto_select_gpu(job_type, seq_len)
        num_predictions = DEFAULT_PREDICT_TASKS.get(job_type, 5)
        default_samples = 1 if job_type in ("esmfold2", "esmfold2_fast") else 5
        phases = _estimate_phases(
            job_type, gpu_type, seq_len, num_predictions, default_samples, spot, prices
        )
        per_job = round(sum(p["cost"] for p in phases), 2)
        monthly = round(per_job * count, 2)
        total += monthly
        items.append(
            {
                "job_type": job_type,
                "jobs_per_month": count,
                "estimated_cost_per_job": per_job,
                "gpu_type": gpu_type,
                "num_predict_tasks": num_predictions,
                "estimated_monthly": monthly,
            }
        )

    return items, round(total, 2)


def estimate_filestore_monthly_cost(
    tier: str = "BASIC_SSD",
    capacity_gb: int | None = None,
    max_iops: int = 0,
    prices: dict | None = None,
) -> tuple[str, float]:
    """Calculate monthly Filestore cost and line-item label for a given tier, capacity, and IOPS.

    Default BASIC_SSD pricing is $0.30/GiB-month (2560 GiB minimum = $768.00/mo).
    Capacity-based opt-in tiers (us-central1 defaults):
      - BASIC_HDD: $0.16/GiB-month (min 1024 GiB)
      - ZONAL: $0.25/GiB-month (1-9.75 TiB) or $0.225/GiB-month (10-100 TiB)
      - REGIONAL / ENTERPRISE: $0.45/GiB-month
    Custom performance (max_iops > 0):
      - REGIONAL: $40/instance-month + $0.21/GiB-month + $0.027/IOPS-month
      - ZONAL: $20/instance-month + $0.12/GiB-month + $0.0145/IOPS-month
    """
    eff_prices = prices if prices is not None else DEFAULT_PRICES
    eff_tier = (tier or "BASIC_SSD").strip().upper()
    default_cap = 2560 if eff_tier == "BASIC_SSD" else 1024
    cap_gib = capacity_gb if capacity_gb is not None and capacity_gb > 0 else default_cap

    if max_iops > 0 and eff_tier == "REGIONAL":
        inst_fee = eff_prices.get(
            "filestore_regional_custom_instance_mo",
            eff_prices.get("filestore_custom_instance_mo", 40.0),
        )
        gib_rate = eff_prices.get("filestore_regional_custom_gib_mo", 0.21)
        iops_rate = eff_prices.get(
            "filestore_regional_custom_iops_mo",
            eff_prices.get("filestore_custom_iops_mo", 0.027),
        )
        cost = round(inst_fee + cap_gib * gib_rate + max_iops * iops_rate, 2)
        return f"Filestore ({cap_gib} GiB Regional, {max_iops} IOPS)", cost

    if max_iops > 0 and eff_tier == "ZONAL":
        inst_fee = eff_prices.get("filestore_zonal_custom_instance_mo", 20.0)
        gib_rate = eff_prices.get("filestore_zonal_custom_gib_mo", 0.12)
        iops_rate = eff_prices.get("filestore_zonal_custom_iops_mo", 0.0145)
        cost = round(inst_fee + cap_gib * gib_rate + max_iops * iops_rate, 2)
        return f"Filestore ({cap_gib} GiB Zonal, {max_iops} IOPS)", cost

    if eff_tier == "BASIC_SSD":
        rate = eff_prices.get("filestore_basic_ssd_gib_mo", 0.30)
        cost = round(cap_gib * rate, 2)
        if cap_gib == 2560:
            return "Filestore (2.5 TB Basic SSD)", cost
        return f"Filestore ({cap_gib} GiB Basic SSD)", cost

    if eff_tier == "BASIC_HDD":
        rate = eff_prices.get("filestore_basic_hdd_gib_mo", 0.16)
        return f"Filestore ({cap_gib} GiB Basic HDD)", round(cap_gib * rate, 2)

    if eff_tier == "ZONAL":
        if cap_gib >= 10240:
            rate = eff_prices.get(
                "filestore_zonal_high_scale_gib_mo",
                eff_prices.get("filestore_zonal_gib_mo", 0.225),
            )
        else:
            rate = eff_prices.get("filestore_zonal_gib_mo", 0.25)
        return f"Filestore ({cap_gib} GiB Zonal)", round(cap_gib * rate, 2)

    rate = eff_prices.get("filestore_regional_gib_mo", 0.45)
    tier_label = "Regional" if eff_tier == "REGIONAL" else eff_tier.title()
    if eff_tier == "REGIONAL" and cap_gib == 1024:
        return "Filestore (1 TiB Regional)", round(cap_gib * rate, 2)
    return f"Filestore ({cap_gib} GiB {tier_label})", round(cap_gib * rate, 2)


def estimate_monthly(
    af2_monomer_jobs: int = 0,
    af2_multimer_jobs: int = 0,
    af3_jobs: int = 0,
    of3_jobs: int = 0,
    boltz2_jobs: int = 0,
    esmfold2_jobs: int = 0,
    esmfold2_fast_jobs: int = 0,
    avg_sequence_length: int = 300,
    include_infrastructure: bool = True,
    region: str = "us-central1",
) -> dict:
    """Estimate monthly and annual FoldRun costs.

    Returns both on-demand and DWS FLEX_START (spot/preemptible) estimates
    side by side. Infrastructure and other costs are the same in both modes.

    Uses default prediction counts:
    - AF2 monomer: 5 models x 1 seed = 5 predictions per job
    - AF2 multimer: 5 models x 5 seeds = 25 predictions per job
    - AF3: 1 seed x 5 diffusion samples = 5 structures per job
    - OF3/Boltz-2: 5 seeds x 5 diffusion samples = 25 structures per job
    - ESMFold2 / ESMFold2-Fast: 1 seed x 1 diffusion sample = 1 structure per job

    Args:
        af2_monomer_jobs: Monthly AF2 monomer job count
        af2_multimer_jobs: Monthly AF2 multimer job count
        af3_jobs: Monthly AF3 job count
        of3_jobs: Monthly OF3 job count
        boltz2_jobs: Monthly Boltz-2 job count
        esmfold2_jobs: Monthly full ESMFold2 job count
        esmfold2_fast_jobs: Monthly ESMFold2-Fast job count
        avg_sequence_length: Average sequence length for cost estimation
            (drives duration interpolation and GPU auto-selection)
        include_infrastructure: Include always-on infrastructure costs (default True)
        region: GCP region

    Returns:
        Dict with compute (both modes), infrastructure, other breakdowns,
        monthly and annual totals for both modes.
    """
    prices = get_prices(region)

    job_configs = [
        ("af2_monomer", af2_monomer_jobs, avg_sequence_length),
        ("af2_multimer", af2_multimer_jobs, avg_sequence_length),
        ("af3", af3_jobs, avg_sequence_length),
        ("of3", of3_jobs, avg_sequence_length),
        ("boltz2", boltz2_jobs, avg_sequence_length),
        ("esmfold2", esmfold2_jobs, avg_sequence_length),
        ("esmfold2_fast", esmfold2_fast_jobs, avg_sequence_length),
    ]

    spot_items, spot_compute = _compute_items_for_mode(
        job_configs,
        True,
        region,
        prices,
    )
    od_items, od_compute = _compute_items_for_mode(
        job_configs,
        False,
        region,
        prices,
    )

    # Infrastructure (same regardless of pricing mode)
    infra_total = 0.0
    infra_items = []
    if include_infrastructure:
        filestore_tier = (os.getenv("FILESTORE_TIER") or "").strip().upper()
        filestore_cap_str = (os.getenv("FILESTORE_CAPACITY_GB") or "").strip()
        filestore_iops_str = (os.getenv("FILESTORE_MAX_IOPS") or "").strip()
        for key, item in INFRASTRUCTURE_MONTHLY.items():
            desc = str(item["description"])
            cost = float(item["cost"])
            if key in ("filestore_1tib_regional", "filestore_2_5tb_basic_ssd"):
                eff_tier = filestore_tier or (
                    "REGIONAL" if key == "filestore_1tib_regional" else "BASIC_SSD"
                )
                try:
                    cap_gib = int(filestore_cap_str) if filestore_cap_str else None
                except ValueError:
                    cap_gib = None
                try:
                    max_iops = int(filestore_iops_str) if filestore_iops_str else 0
                except ValueError:
                    max_iops = 0
                desc, cost = estimate_filestore_monthly_cost(
                    tier=eff_tier,
                    capacity_gb=cap_gib,
                    max_iops=max_iops,
                    prices=prices,
                )
            infra_total += cost
            infra_items.append(
                {
                    "item": desc,
                    "monthly_cost": cost,
                }
            )

    # Other costs (same regardless of pricing mode)
    other_total = sum(float(item["cost"]) for item in OTHER_MONTHLY.values())
    other_items = [
        {"item": item["description"], "monthly_cost": item["cost"]}
        for item in OTHER_MONTHLY.values()
    ]

    fixed_monthly = infra_total + other_total

    spot_monthly = spot_compute + fixed_monthly
    od_monthly = od_compute + fixed_monthly
    savings_pct = round((1 - spot_monthly / od_monthly) * 100) if od_monthly > 0 else 0

    return {
        "region": region,
        "on_demand": {
            "compute_items": od_items,
            "estimated_compute_monthly": od_compute,
            "estimated_monthly_total": round(od_monthly, 2),
            "estimated_annual_total": round(od_monthly * 12, 2),
        },
        "dws_flex_start": {
            "compute_items": spot_items,
            "estimated_compute_monthly": spot_compute,
            "estimated_monthly_total": round(spot_monthly, 2),
            "estimated_annual_total": round(spot_monthly * 12, 2),
        },
        "infrastructure": {
            "items": infra_items,
            "monthly_total": round(infra_total, 2),
        },
        "other": {
            "items": other_items,
            "monthly_total": round(other_total, 2),
        },
        "flex_start_savings_pct": savings_pct,
        "default_mode": (
            "on_demand"
            if (
                af3_jobs > 0
                and af2_monomer_jobs == 0
                and af2_multimer_jobs == 0
                and of3_jobs == 0
                and boltz2_jobs == 0
            )
            else "dws_flex_start"
        ),
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# Actual cost retrieval from Agent Platform job history
# ---------------------------------------------------------------------------


def get_actual_costs(
    project_id: str,
    region: str = "us-central1",
    pipeline_job_id: str | None = None,
    limit: int = 50,
) -> dict:
    """Retrieve actual costs for completed Agent Platform jobs.

    Fetches custom job metadata from the Agent Platform API, calculates costs
    from actual runtimes and machine specs, and groups results by pipeline run.

    Args:
        project_id: GCP project ID
        region: GCP region
        pipeline_job_id: Optional pipeline job ID to filter for a specific run.
            If None, returns costs for all recent jobs.
        limit: Max jobs to retrieve (default 50)

    Returns:
        Dict with pipeline runs, per-phase actual costs, and totals.
    """
    from google.cloud import aiplatform_v1

    prices = get_prices(region)

    client = aiplatform_v1.JobServiceClient(
        client_options={"api_endpoint": f"{region}-aiplatform.googleapis.com"}
    )
    parent = f"projects/{project_id}/locations/{region}"

    if pipeline_job_id is not None:
        if not _VALID_PIPELINE_JOB_ID_RE.fullmatch(pipeline_job_id):
            return {"error": f"Invalid pipeline_job_id format: {pipeline_job_id!r}"}

    # Build filter for FoldRun jobs
    filter_str = 'labels.submitted_by="foldrun-agent"'
    if pipeline_job_id:
        filter_str += f' AND labels.vertex-ai-pipelines-run-billing-id="{pipeline_job_id}"'

    request = aiplatform_v1.ListCustomJobsRequest(
        parent=parent,
        filter=filter_str,
        page_size=min(limit, 100),
    )

    # Collect all succeeded jobs
    all_jobs = []
    try:
        for job in client.list_custom_jobs(request=request):
            if job.state != aiplatform_v1.JobState.JOB_STATE_SUCCEEDED:
                continue
            # Skip Agent Platform pipeline orchestrator jobs (not actual compute)
            if job.display_name.startswith("caip_pipelines_"):
                continue
            all_jobs.append(job)
            if len(all_jobs) >= limit:
                break
    except Exception as e:
        logger.error("Failed to list custom jobs for cost estimation: %s", e)
        return {"error": f"Failed to retrieve custom jobs: {e}"}

    def _normalize_run_id(raw: str) -> str:
        return re.sub(r"[^a-z0-9_-]", "-", raw.strip().lower()).strip("-_")[:63]

    # Group by pipeline billing ID and map Gemini Platform pipeline run IDs for Cloud Batch correlation
    pipelines: dict = {}
    run_id_to_billing_id: dict[str, str] = {}
    pipeline_meta_by_billing_id: dict[str, dict[str, str]] = {}

    # Authoritative mapping: Gemini Platform PipelineJob short resource ID -> numeric billing ID.
    # Gemini Platform Pipelines attaches `vertex-ai-pipelines-run-billing-id` to PipelineJobs and
    # child CustomJobs, whereas Cloud Batch launchers attach `pipeline-job-id` (the short
    # PipelineJob resource ID). Querying PipelineServiceClient correlates them reliably.
    try:
        pipeline_client = aiplatform_v1.PipelineServiceClient(
            client_options={"api_endpoint": f"{region}-aiplatform.googleapis.com"}
        )
        pj_filter = 'labels.submitted_by="foldrun-agent"'
        if pipeline_job_id:
            pj_filter += f' AND labels.vertex-ai-pipelines-run-billing-id="{pipeline_job_id}"'
        pj_req = aiplatform_v1.ListPipelineJobsRequest(
            parent=parent,
            filter=pj_filter,
            order_by="create_time desc",
            page_size=min(max(limit, 50), 100),
        )
        pj_seen = 0
        for pj in pipeline_client.list_pipeline_jobs(request=pj_req, timeout=15.0):
            pj_name = str(getattr(pj, "name", "") or "")
            short_run_id = pj_name.rsplit("/", 1)[-1] if "/" in pj_name else pj_name
            pj_labels = dict(getattr(pj, "labels", None) or {})
            pj_billing_id = str(
                pj_labels.get("vertex-ai-pipelines-run-billing-id", "") or ""
            ).strip()
            if short_run_id and pj_billing_id:
                norm_run_id = _normalize_run_id(short_run_id)
                if norm_run_id:
                    run_id_to_billing_id[norm_run_id] = pj_billing_id
                pipeline_meta_by_billing_id.setdefault(pj_billing_id, pj_labels)
            pj_seen += 1
            if pj_seen >= max(limit * 2, 100):
                break
    except Exception as exc:
        logger.warning("Could not list PipelineJobs for Cloud Batch cost correlation: %s", exc)

    for job in all_jobs:
        labels = dict(job.labels) if job.labels else {}
        billing_id = labels.get("vertex-ai-pipelines-run-billing-id", "unknown")
        for run_id_key in ("vertex-ai-pipelines-run-id", "pipeline-job-id"):
            raw_run_id = labels.get(run_id_key, "")
            if raw_run_id:
                norm_run_id = _normalize_run_id(raw_run_id)
                if norm_run_id:
                    run_id_to_billing_id.setdefault(norm_run_id, billing_id)

        # Fallback correlation from CustomJob base_output_directory.output_uri_prefix:
        # gs://{bucket}/.../{project_number}/{pipeline_job_id}/{task_name}_{task_id}
        base_out = getattr(getattr(job, "job_spec", None), "base_output_directory", None)
        out_prefix = str(getattr(base_out, "output_uri_prefix", "") or "")
        if billing_id != "unknown" and out_prefix.startswith("gs://"):
            path_segs = [seg for seg in out_prefix[5:].split("/")[1:] if seg]
            for idx, seg in enumerate(path_segs[:-1]):
                if seg.isdigit() and len(seg) >= 6:
                    cand = path_segs[idx + 1]
                    if cand and not cand.isdigit():
                        norm_cand = _normalize_run_id(cand)
                        if norm_cand:
                            run_id_to_billing_id.setdefault(norm_cand, billing_id)
                        break

        if billing_id not in pipelines:
            pipelines[billing_id] = {
                "model_type": labels.get("model_type", "unknown"),
                "model_variant": labels.get("model_variant", ""),
                "job_type": labels.get("job_type", "unknown"),
                "seq_name": labels.get("seq_name") or labels.get("query_name", "unknown"),
                "seq_len": labels.get("seq_len") or labels.get("num_tokens", "unknown"),
                "gpu_type": labels.get("gpu_type", "unknown"),
                "tasks": [],
            }

        # Extract hardware config from worker pool spec
        machine_type = "unknown"
        gpu_enum = None
        gpu_count = 0
        is_spot = False

        if job.job_spec and job.job_spec.worker_pool_specs:
            pool = job.job_spec.worker_pool_specs[0]
            if pool.machine_spec:
                machine_type = pool.machine_spec.machine_type
                accel = pool.machine_spec.accelerator_type
                if accel and accel.name != "ACCELERATOR_TYPE_UNSPECIFIED":
                    gpu_enum = accel.name
                gpu_count = pool.machine_spec.accelerator_count

        if job.job_spec and job.job_spec.scheduling:
            strategy = job.job_spec.scheduling.strategy
            if strategy and strategy.name == "FLEX_START":
                is_spot = True

        # Calculate actual duration and cost
        start_time = job.create_time
        end_time = job.end_time
        duration_min = 0.0
        if start_time and end_time:
            duration_min = (end_time - start_time).total_seconds() / 60

        pipelines[billing_id]["tasks"].append(
            _build_actual_cost_task(
                phase=job.display_name,
                machine_type=machine_type,
                gpu_enum=gpu_enum,
                gpu_count=gpu_count,
                is_spot=is_spot,
                duration_min=duration_min,
                prices=prices,
            )
        )

    _collect_cloud_batch_actual_costs(
        parent=parent,
        pipeline_job_id=pipeline_job_id,
        limit=limit,
        prices=prices,
        pipelines=pipelines,
        run_id_to_billing_id=run_id_to_billing_id,
        pipeline_meta_by_billing_id=pipeline_meta_by_billing_id,
    )

    # Build pipeline run summaries
    runs = []
    grand_total_actual = 0.0
    grand_total_od = 0.0
    grand_total_spot = 0.0

    for billing_id, pipeline in sorted(pipelines.items(), key=lambda x: x[0]):
        tasks = pipeline["tasks"]
        run_actual = sum(t["actual_cost"] for t in tasks)
        run_od = sum(t["on_demand_cost"] for t in tasks)
        run_spot = sum(t["flex_start_cost"] for t in tasks)
        total_min = sum(t["actual_duration_minutes"] for t in tasks)

        grand_total_actual += run_actual
        grand_total_od += run_od
        grand_total_spot += run_spot

        # Compare against estimate if we have enough metadata
        estimate_comparison = None
        model = pipeline["model_type"]
        seq_len_str = pipeline["seq_len"]
        if seq_len_str and seq_len_str.isdigit():
            seq_len = int(seq_len_str)
            jt = None
            if model == "alphafold2":
                jt = "af2_monomer" if pipeline["job_type"] == "monomer" else "af2_multimer"
            elif model in ("alphafold3", "af3"):
                jt = "af3"
            elif model in ("openfold3", "of3"):
                jt = "of3"
            elif model in ("boltz2", "boltz"):
                jt = "boltz2"
            elif model in ("esmfold2", "esmfold2_fast"):
                jt = (
                    "esmfold2_fast"
                    if model == "esmfold2_fast"
                    or pipeline.get("model_variant") == "fast"
                    or pipeline["job_type"] == "esmfold2_fast"
                    else "esmfold2"
                )

            if jt:
                raw_gpu = pipeline["gpu_type"]
                est_gpu = raw_gpu if raw_gpu and raw_gpu != "unknown" else "auto"
                est = estimate_single_job(jt, est_gpu, seq_len)
                est_spot = est["dws_flex_start"]["estimated_total"]
                est_od = est["on_demand"]["estimated_total"]
                estimate_comparison = {
                    "estimated_on_demand": est_od,
                    "estimated_flex_start": est_spot,
                    "actual_total": round(run_actual, 2),
                    "estimate_accuracy_pct": round((1 - abs(run_spot - est_spot) / est_spot) * 100)
                    if est_spot > 0
                    else None,
                }

        runs.append(
            {
                "pipeline_id": billing_id,
                "model": model,
                "job_type": pipeline["job_type"],
                "sequence_name": pipeline["seq_name"],
                "sequence_length": pipeline["seq_len"],
                "gpu_type": pipeline["gpu_type"],
                "tasks": tasks,
                "actual_total_cost": round(run_actual, 2),
                "on_demand_equivalent": round(run_od, 2),
                "flex_start_equivalent": round(run_spot, 2),
                "total_duration_minutes": round(total_min, 1),
                "estimate_comparison": estimate_comparison,
            }
        )

    return {
        "project_id": project_id,
        "region": region,
        "pipeline_runs": runs,
        "summary": {
            "total_runs": len(runs),
            "total_tasks": sum(len(r["tasks"]) for r in runs),
            "total_actual_cost": round(grand_total_actual, 2),
            "total_on_demand_equivalent": round(grand_total_od, 2),
            "total_flex_start_equivalent": round(grand_total_spot, 2),
        },
        "disclaimer": DISCLAIMER,
    }
