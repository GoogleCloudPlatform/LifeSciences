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

"""Unit tests for unified Cloud Batch Parabricks tools, VEP/AVI scoring, reports, and GCS import."""

import gzip
import json
import pathlib
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from app.app_utils.skills_loader import CUSTOM_SKILL_NAMES, SCIENCE_SKILL_IDS
from app.tools.alphagenome_scoring import (
    build_alphagenome_atlas_links,
    classify_avi_phred,
    get_alphagenome_atlas_api_base,
    normalize_variant_id,
    parse_and_score_alphagenome_output,
    query_alphagenome_variant_score,
)
from app.tools.gcs_bucket import (
    import_alphagenome_from_gcs,
    list_alphagenome_bucket_files,
    parse_gcs_uri,
)
from app.tools.parabricks_pipeline import (
    MAX_INLINE_VARIANTS,
    PARABRICKS_CALLER_OPTIONS,
    _read_gcs_text_if_present_sync,
    build_instance_flexibility_policy,
    check_parabricks_pipeline_status,
    confirm_and_delete_parabricks_resources,
    deploy_and_run_parabricks_pipeline,
    generate_parabricks_alphagenome_html_report,
    generate_parabricks_alphagenome_markdown_report,
    list_parabricks_datasets,
    preview_parabricks_resource_cleanup,
    register_custom_parabricks_dataset,
    reset_local_parabricks_state_for_tests,
)

SAMPLES_DIR = pathlib.Path(__file__).resolve().parents[2] / "samples"
AGENT_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_parabricks_datasets_and_custom_registration() -> None:
    catalog = await list_parabricks_datasets(include_custom=True)
    assert catalog["total_built_in_samples"] == 4
    ids = [d["dataset_id"] for d in catalog["built_in_samples"]]
    assert "nvidia_parabricks_grch38_wgs_sample" in ids
    assert "cardio_pharmacogenomics_grch38_sample" in ids
    assert "splicing_regulatory_grch38_sample" in ids
    assert "multi_sample_100_paired_fastq_cohort" in ids

    reg = await register_custom_parabricks_dataset(
        dataset_id="user_cohort_01",
        fastq_r1_uri="gs://private-genomics-bucket/cohort_01/R1.fq.gz",
        fastq_r2_uri="gs://private-genomics-bucket/cohort_01/R2.fq.gz",
        recommended_caller="deepvariant",
        target_genes=["CAPN3", "SORT1"],
    )
    assert reg["status"] == "REGISTERED"
    assert reg["dataset_id"] == "user_cohort_01"
    assert reg["dataset"]["target_genes"] == ["CAPN3", "SORT1"]

    updated_catalog = await list_parabricks_datasets(include_custom=True)
    assert updated_catalog["total_custom_datasets"] >= 1


@pytest.mark.asyncio
async def test_deploy_and_run_unified_cloud_batch_ingest_and_cleanup() -> None:
    fake_live = {
        "batch_result": {
            "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
            "region": "us-central1",
            "placement_policy": "regions/us-central1",
            "created_in_gcp": True,
            "status": "SCHEDULED",
            "task_count": 1,
            "effective_parallelism": 1,
            "provisioning_model": "STANDARD",
            "gpu_type": "nvidia-rtx-pro-6000",
            "boot_disk_type": "hyperdisk-balanced",
            "boot_disk_size_gb": 200,
            "instance_flexibility_summary": "g4-standard-48",
            "external_ip": "NONE (noExternalIpAddress=True)",
        },
        "caller_meta": PARABRICKS_CALLER_OPTIONS["deepvariant"],
        "qc_metrics": {},
        "gcs_staged_files": [
            "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/job_spec.json",
        ],
        "job_spec_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/job_spec.json",
        "bam_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/fq2bam_output.bam",
        "vcf_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/parabricks_called_variants.vcf",
        "report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "run_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5",
    }
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_live,
    ):
        run_out = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="nvidia_parabricks_grch38_wgs_sample",
            caller="deepvariant",
        )
    run_id = run_out["run_id"]
    assert run_id.startswith("pb-")
    assert len(run_id) == 13
    assert run_out["status"] == "RUNNING_ASYNCHRONOUSLY"
    assert run_out["deployment_and_pipeline"]["batch_job_created_in_gcp"] is True
    assert run_out["deployment_and_pipeline"]["boot_disk_type"] == "hyperdisk-balanced"
    assert (
        run_out["alphagenome_avi_results"]["status"] == "AWAITING_REAL_PARABRICKS_VCF"
    )
    assert run_out["alphagenome_avi_results"]["variants"] == []

    real_vcf = (SAMPLES_DIR / "parabricks_called_variants.vcf").read_text(
        encoding="utf-8"
    )
    completed_objs = [
        f"gs://example-alphagenome-outputs/runs/{run_id}/fq2bam_output.bam",
        f"gs://example-alphagenome-outputs/runs/{run_id}/parabricks_called_variants.vcf",
        f"gs://example-alphagenome-outputs/runs/{run_id}/qc_metrics.json",
    ]

    def _fake_read_gcs(bucket: str, obj_path: str) -> str | None:
        if obj_path.endswith("qc_metrics.json"):
            return json.dumps({"parabricks_wall_seconds": 195, "caller": "deepvariant"})
        if obj_path.endswith(".vcf"):
            return real_vcf
        return None

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
                "region": "us-central1",
                "batch_state": "SUCCEEDED",
                "task_counts": {"SUCCEEDED": 1},
                "gcs_objects": completed_objs,
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=_fake_read_gcs,
        ),
        patch(
            "app.tools.parabricks_report.resolve_variant_identifiers",
            new=AsyncMock(
                return_value={
                    "gene_symbols": ["CYP2C19"],
                    "rsids": ["rs4244285"],
                    "rsid": "rs4244285",
                    "most_severe_consequence": "splice_donor_variant",
                }
            ),
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[
                f"gs://example-alphagenome-outputs/runs/{run_id}/alphagenome_atlas_report.json",
                f"gs://example-alphagenome-outputs/runs/{run_id}/alphagenome_atlas_report.md",
                f"gs://example-alphagenome-outputs/runs/{run_id}/alphagenome_atlas_report.html",
            ],
        ),
    ):
        polled = await check_parabricks_pipeline_status(run_id=run_id)

    assert polled["pipeline_stage"] == "COMPLETED"
    assert polled["observed_qc_metrics"]["total_pass_variants"] == 5
    assert polled["observed_qc_metrics"]["parabricks_wall_seconds"] == 195
    assert polled["alphagenome_avi_results"]["total_variants_called"] == 5
    top_var = polled["alphagenome_avi_results"]["variants"][0]
    assert top_var["variant_id"] == "chr10:94781859:G>A"
    assert top_var["avi_phred"] == 31.2
    assert "q=chr10" in top_var["atlas_url"]
    assert "m=variant" in top_var["atlas_url"]
    assert polled["html_report_gcs_uri"].endswith("/alphagenome_atlas_report.html")
    assert polled["markdown_report_gcs_uri"].endswith("/alphagenome_atlas_report.md")

    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value={
            "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
            "region": "us-central1",
            "batch_state": "SUCCEEDED",
            "task_counts": {"SUCCEEDED": 1},
            "gcs_objects": completed_objs,
        },
    ):
        preview = await preview_parabricks_resource_cleanup(
            run_id=run_id,
            cleanup_option="keep_storage_delete_compute",
        )
    assert "STEP_1_PREVIEW" in preview["step"]
    token = preview["required_confirmation_token"]
    assert token.startswith("CONFIRM-KEEP-STORAGE-")

    blocked_unconfirmed = await confirm_and_delete_parabricks_resources(
        run_id=run_id,
        cleanup_option="keep_storage_delete_compute",
        confirmation_token=token,
        user_confirmed=False,
    )
    assert blocked_unconfirmed["status"] == "BLOCKED_AWAITING_USER_CONFIRMATION"
    assert "required_confirmation_token" not in blocked_unconfirmed

    with patch(
        "app.tools.parabricks_pipeline._delete_live_batch_and_storage_sync",
        return_value={
            "deleted_items": [
                "CANCELLED/DELETED Cloud Batch job `parabricks-run-pb-a1b2c3d4e5`"
            ],
            "retained_items": completed_objs,
        },
    ):
        confirmed = await confirm_and_delete_parabricks_resources(
            run_id=run_id,
            cleanup_option="keep_storage_delete_compute",
            confirmation_token=token,
            user_confirmed=True,
        )
    assert confirmed["status"] == "CLEANUP_COMPLETED_VERIFIED"
    assert (
        confirmed["final_resource_state"] == "COMPUTE_DELETED_OUTPUT_STORAGE_RETAINED"
    )


def test_instance_flexibility_policy_disk_compatibility() -> None:
    from app.tools.parabricks_config import get_task_compute_resource

    # 1. G4 STANDARD & SPOT (1 GPU): same-family whole-GPU g4-standard-48 only (never fractional g4-standard-24 or cross-family A3)
    for spot_flag in (False, True):
        g4_flex, g4_disk, g4_gb = build_instance_flexibility_policy(
            "nvidia-rtx-pro-6000", gpu_count=1, use_spot_gpus=spot_flag
        )
        assert g4_disk == "hyperdisk-balanced"
        assert g4_gb == 200
        assert g4_flex["instanceSelections"]["primary-gpu-tier"]["rank"] == 0
        assert g4_flex["instanceSelections"]["primary-gpu-tier"]["machineTypes"] == [
            "g4-standard-48"
        ]
        assert "fallback-gpu-tier" not in g4_flex["instanceSelections"]

    # G4 1-GPU computeResource must exceed fractional g4-standard-24 (24 vCPU / 92 GiB)
    g4_cr, g4_cnt = get_task_compute_resource("nvidia-rtx-pro-6000", 1)
    assert g4_cnt == 1
    assert g4_cr["cpuMilli"] > 24000
    assert g4_cr["memoryMib"] > 92160

    # 2. G4 STANDARD (8 GPUs): same-family g4-standard-384
    g4_8_flex, _, _ = build_instance_flexibility_policy(
        "nvidia-rtx-pro-6000", gpu_count=8, use_spot_gpus=False
    )
    assert g4_8_flex["instanceSelections"]["primary-gpu-tier"]["machineTypes"] == [
        "g4-standard-384"
    ]
    assert "fallback-gpu-tier" not in g4_8_flex["instanceSelections"]

    # 3. A3 sub-8 GPU On-Demand (STANDARD) raises clear ValueError
    for cnt in (1, 2, 4):
        with pytest.raises(ValueError, match="SPOT"):
            build_instance_flexibility_policy(
                "nvidia-h100-80gb", gpu_count=cnt, use_spot_gpus=False
            )

    # 4. A3 SPOT (1 GPU) & A3 STANDARD (8 GPUs) both stay within A3 family (never mix G4)
    a3_spot_flex, a3_disk, _ = build_instance_flexibility_policy(
        "nvidia-h100-80gb", gpu_count=1, use_spot_gpus=True
    )
    assert a3_disk == "hyperdisk-balanced"
    assert a3_spot_flex["instanceSelections"]["primary-gpu-tier"]["machineTypes"] == [
        "a3-highgpu-1g"
    ]
    assert "fallback-gpu-tier" not in a3_spot_flex["instanceSelections"]

    a3_8_flex, _, _ = build_instance_flexibility_policy(
        "nvidia-h100-80gb", gpu_count=8, use_spot_gpus=False
    )
    assert a3_8_flex["instanceSelections"]["primary-gpu-tier"]["machineTypes"] == [
        "a3-highgpu-8g"
    ]
    assert "fallback-gpu-tier" not in a3_8_flex["instanceSelections"]

    # 5. Fractional g4-standard-{6,12,24} preferred_machine_type is rejected
    for frac_mt in ("g4-standard-6", "g4-standard-12", "g4-standard-24"):
        with pytest.raises(ValueError, match="fractional"):
            build_instance_flexibility_policy(
                "nvidia-rtx-pro-6000",
                gpu_count=1,
                preferred_machine_type=frac_mt,
                use_spot_gpus=True,
            )

    # 6. G2 L4: intra-family flexibility (`g2-standard-12/16` rank 0 -> `g2-standard-32` rank 1)
    g2_flex, g2_disk, _ = build_instance_flexibility_policy("nvidia-l4")
    assert g2_disk == "pd-balanced"
    all_g2 = [
        m for s in g2_flex["instanceSelections"].values() for m in s["machineTypes"]
    ]
    assert all(m.startswith("g2-") for m in all_g2)
    assert "g2-standard-8" not in all_g2
    assert "g2-standard-32" in all_g2
    g2_cr, g2_cnt = get_task_compute_resource("nvidia-l4", 1)
    assert g2_cnt == 1
    assert g2_cr == {"cpuMilli": 8000, "memoryMib": 30720}


def test_gpu_auto_selection_prefers_g4_then_a3_alias_then_l4_and_fails_closed_on_zero() -> (
    None
):
    from unittest.mock import MagicMock

    from app.tools.parabricks_pipeline import _submit_cloud_batch_job_sync

    def _run_with_quotas(
        quotas: list[dict[str, object]],
        *,
        gpu_type: str = "auto",
        use_spot_gpus: bool = False,
        gpu_count: int = 1,
    ) -> dict[str, object]:
        sess = MagicMock()
        sess.get.return_value = MagicMock(
            status_code=200,
            json=lambda: {"quotas": quotas},
        )
        sess.post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"name": "jobs/ok", "status": {"state": "SCHEDULED"}},
        )
        with (
            patch(
                "app.tools.parabricks_batch._get_compute_authed_session",
                return_value=sess,
            ),
            patch("google.cloud.storage.Client", return_value=MagicMock()),
        ):
            out = _submit_cloud_batch_job_sync(
                project_id="example-project",
                region="us-central1",
                run_id="pb-a1b2c3d4e5",
                bucket_name="example-alphagenome-outputs",
                gpu_type=gpu_type,
                gpu_count=gpu_count,
                use_spot_gpus=use_spot_gpus,
            )
        return out["batch_result"]

    # 1. Standard L4-only GCP project automatically selects nvidia-l4 + pd-balanced
    l4_only = _run_with_quotas(
        [{"metric": "NVIDIA_L4_GPUS", "limit": 2.0, "usage": 0.0}]
    )
    assert l4_only["created_in_gcp"] is True
    assert l4_only["gpu_type"] == "nvidia-l4"
    assert l4_only["boot_disk_type"] == "pd-balanced"
    assert l4_only["gpu_selection_mode"] == "auto_selected_from_live_quota"

    # 2. STANDARD 1-GPU auto-selection skips Spot-only A3 sub-8g and selects L4 instead
    od_h100_and_l4 = _run_with_quotas(
        [
            {"metric": "NVIDIA_H100_80GB_GPUS", "limit": 4.0, "usage": 0.0},
            {"metric": "NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
        ],
        use_spot_gpus=False,
    )
    assert od_h100_and_l4["created_in_gcp"] is True
    assert od_h100_and_l4["gpu_type"] == "nvidia-l4"

    # 3. SPOT auto-selection with PREEMPTIBLE_NVIDIA_H100_80GB_GPUS alias selects A3 + hyperdisk-balanced
    h100_spot_alias = _run_with_quotas(
        [
            {
                "metric": "PREEMPTIBLE_NVIDIA_H100_80GB_GPUS",
                "limit": 4.0,
                "usage": 0.0,
            },
            {"metric": "PREEMPTIBLE_NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
        ],
        use_spot_gpus=True,
    )
    assert h100_spot_alias["created_in_gcp"] is True
    assert h100_spot_alias["gpu_type"] == "nvidia-h100-80gb"
    assert h100_spot_alias["boot_disk_type"] == "hyperdisk-balanced"

    # 4. Explicit nvidia-h100-80gb with gpu_count<8 and use_spot_gpus=False returns clear error
    h100_od_rejected = _run_with_quotas(
        [{"metric": "NVIDIA_H100_80GB_GPUS", "limit": 4.0, "usage": 0.0}],
        gpu_type="nvidia-h100-80gb",
        gpu_count=1,
        use_spot_gpus=False,
    )
    assert h100_od_rejected["created_in_gcp"] is False
    assert h100_od_rejected["status"] == "INVALID_PROVISIONING_MODEL_FOR_GPU_SHAPE"
    assert "SPOT" in str(h100_od_rejected["error"])

    # 5. Project with G4 + L4 automatically prefers G4 + hyperdisk-balanced
    g4_pref = _run_with_quotas(
        [
            {"metric": "NVIDIA_RTX_PRO_6000_GPUS", "limit": 2.0, "usage": 0.0},
            {"metric": "NVIDIA_L4_GPUS", "limit": 8.0, "usage": 0.0},
        ]
    )
    assert g4_pref["created_in_gcp"] is True
    assert g4_pref["gpu_type"] == "nvidia-rtx-pro-6000"
    assert g4_pref["boot_disk_type"] == "hyperdisk-balanced"

    # 4. Project with 0 GPU quota across all tiers still fails closed (no CPU fallback)
    zero_all = _run_with_quotas(
        [
            {"metric": "NVIDIA_RTX_PRO_6000_GPUS", "limit": 0.0, "usage": 0.0},
            {"metric": "NVIDIA_H100_GPUS", "limit": 0.0, "usage": 0.0},
            {"metric": "NVIDIA_L4_GPUS", "limit": 0.0, "usage": 0.0},
        ]
    )
    assert zero_all["created_in_gcp"] is False
    assert zero_all["status"] == "QUOTA_OR_STOCKOUT_BLOCKED"


@pytest.mark.asyncio
async def test_configurable_alphagenome_atlas_api_base_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_url = "https://custom-alphagenome.example.internal/api"
    monkeypatch.setenv("ALPHAGENOME_ATLAS_API_BASE", custom_url + "/")
    assert get_alphagenome_atlas_api_base() == custom_url

    with patch(
        "app.tools.alphagenome_scoring.post_json",
        new=AsyncMock(
            return_value={
                "results": [
                    {
                        "variant_id": "chr10:94781859:G>A",
                        "avi_phred": 31.2,
                        "top_modality": "MERGED_SPLICING",
                    }
                ]
            }
        ),
    ) as mock_post:
        res = await query_alphagenome_variant_score("chr10:94781859:G>A")
    assert mock_post.await_args is not None
    assert mock_post.await_args.args[0] == f"{custom_url}/v1/score"
    assert res["avi_phred"] == 31.2
    assert res["score_source"] == "alphagenome_atlas_api"


def test_normalize_variant_id() -> None:
    res1 = normalize_variant_id("chr11:5227002:T>A")
    assert res1["valid"] is True
    assert res1["canonical"] == "chr11:5227002:T>A"
    assert res1["chrom"] == "11"
    assert res1["pos"] == 5227002


def test_parse_gcs_uri() -> None:
    u1 = parse_gcs_uri("gs://customer-alphagenome-bucket/runs/output.json")
    assert u1["valid"] is True
    assert u1["bucket"] == "customer-alphagenome-bucket"
    assert u1["object_path"] == "runs/output.json"


@pytest.mark.asyncio
async def test_list_and_import_alphagenome_from_gcs_mocked() -> None:
    fake_files = [
        {
            "name": "runs/sample_alphagenome_outputs.json",
            "gcs_uri": "gs://customer-bucket/runs/sample_alphagenome_outputs.json",
            "size_bytes": 1520,
            "content_type": "application/json",
            "updated": "2026-10-01T00:00:00Z",
        }
    ]
    with patch("app.tools.gcs_bucket._list_gcs_blobs_sync", return_value=fake_files):
        listed = await list_alphagenome_bucket_files("gs://customer-bucket/runs")
        assert listed["bucket"] == "customer-bucket"
        assert listed["file_count"] == 1

    sample_vcf_gz_bytes = gzip.compress(
        (SAMPLES_DIR / "sample_alphagenome_variants.vcf").read_bytes()
    )
    with patch(
        "app.tools.gcs_bucket._download_gcs_blob_bytes_sync",
        return_value=sample_vcf_gz_bytes,
    ):
        imported_vcf = await import_alphagenome_from_gcs(
            "gs://customer-bucket/runs/sample_alphagenome_variants.vcf.gz",
            phred_threshold=28.0,
        )
        assert imported_vcf["total_parsed"] == 3
        assert imported_vcf["returned_count"] == 2


def test_classify_avi_phred() -> None:
    p30 = classify_avi_phred(30.0)
    assert p30["avi_phred"] == 30.0
    assert p30["avi_quantile"] == pytest.approx(0.999, rel=1e-4)
    assert "Extreme Functional Impact" in p30["impact_tier"]


@pytest.mark.asyncio
async def test_build_alphagenome_atlas_links_uses_canonical_params() -> None:
    links = await build_alphagenome_atlas_links(
        variant_id="chr11:5227002:T>A",
        gene_symbol="HBB",
        modalities=["RNA_SEQ", "SPLICE_SITES"],
        tissue_ontology_curie="K562",
    )
    primary = links["links"]["primary_atlas_url"]
    track_url = links["links"]["track_predictions_view"]

    assert primary.startswith("https://deepmind.google.com/science/alphagenome/atlas?")
    parsed_primary = parse_qs(urlparse(primary).query)
    assert parsed_primary["q"] == ["chr11:5227002:T>A"]
    assert parsed_primary["m"] == ["variant"]
    assert "BIOSAMPLE_NAME:K562" in parsed_primary["f"][0]
    assert "SCORER_MODALITY:RNA_SEQ" in parsed_primary["f"][0]
    assert "i" in parsed_primary
    assert "lItems" in parsed_primary
    for bad_param in ("variant", "variants", "locus", "gene", "tissue", "modalities"):
        assert bad_param not in parsed_primary

    parsed_track = parse_qs(urlparse(track_url).query)
    assert parsed_track["q"] == ["chr11:5227002:T>A"]
    assert parsed_track["md"] == ["RNA_SEQ"]
    assert "i" in parsed_track


@pytest.mark.asyncio
async def test_zero_avi_phred_preserved_and_unscored_excluded_above_threshold() -> None:
    payload = json.dumps(
        [
            {
                "variant_id": "chr1:10000:A>G",
                "avi_phred": 0.0,
                "avi_raw": 0.0,
                "avi_quantile": 0.0,
            },
            {"variant_id": "chr1:20000:C>T", "gene": "DEMO"},
            {"variant_id": "chr11:5227002:T>A", "avi_phred": 25.0},
        ]
    )
    res_all = await parse_and_score_alphagenome_output(payload, phred_threshold=0.0)
    by_id = {v["variant_id"]: v for v in res_all["variants"]}
    assert by_id["chr1:10000:A>G"]["avi_phred"] == 0.0
    assert by_id["chr1:10000:A>G"]["avi_raw"] == 0.0
    assert by_id["chr1:10000:A>G"]["avi_quantile"] == 0.0
    assert by_id["chr1:20000:C>T"]["avi_phred"] is None
    assert "lItems=" in (res_all["batch_atlas_url"] or "")
    assert "?variants=" not in (res_all["batch_atlas_url"] or "")

    res_filtered = await parse_and_score_alphagenome_output(
        payload, phred_threshold=10.0
    )
    returned_ids = [v["variant_id"] for v in res_filtered["variants"]]
    assert returned_ids == ["chr11:5227002:T>A"]


@pytest.mark.asyncio
async def test_unannotated_indels_stay_unscored_and_non_pass_symbolic_vcf_rows_skipped() -> (
    None
):
    raw_pbrun_vcf = "\n".join(
        [
            "##fileformat=VCFv4.2",
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
            "chr1\t10001\t.\tA\tG\t50\tPASS\tDP=30",
            "chr1\t10002\t.\tA\tATG\t50\tPASS\tDP=30",
            "chr1\t10003\t.\tATG\tA\t50\tPASS\tDP=30",
            "chr1\t10004\t.\tC\tT\t12\tRefCall\tDP=20",
            "chr1\t10005\t.\tG\tA\t5\tLowQual\tDP=8",
            "chr1\t10006\t.\tT\t.\t40\tPASS\tDP=25",
            "chr1\t10007\t.\tT\t*\t40\tPASS\tDP=25",
            "chr1\t10008\t.\tT\t<NON_REF>\t40\tPASS\tDP=25",
            "chr1\t10009\t.\tT\tC,<NON_REF>\t45\tPASS\tDP=32",
        ]
    )
    parsed = await parse_and_score_alphagenome_output(
        raw_pbrun_vcf, phred_threshold=0.0
    )
    ids = [v["variant_id"] for v in parsed["variants"]]
    assert ids == [
        "chr1:10001:A>G",
        "chr1:10002:A>ATG",
        "chr1:10003:ATG>A",
        "chr1:10009:T>C",
    ]
    for v in parsed["variants"]:
        assert v["avi_phred"] is None
        assert v["avi_raw"] is None
        assert v["avi_quantile"] is None
        assert v["impact_tier"] == "Unscored"

    annotated_indel = json.dumps(
        [{"variant_id": "chr1:10002:A>ATG", "modalities": {"RNA_SEQ": 0.2}}]
    )
    scored_indel = await parse_and_score_alphagenome_output(
        annotated_indel, phred_threshold=0.0
    )
    rec = scored_indel["variants"][0]
    assert rec["avi_phred"] is not None
    assert rec["avi_phred"] < 20.0
    assert rec["top_modality"] == "MAX_ABS_RNA_SEQ"
    assert rec["features"]["IS_INSERTION"] == 1.0


@pytest.mark.asyncio
async def test_unannotated_vcf_vep_enrichment_untruncated_reports_inline_cap_and_oversized_vcf() -> (
    None
):
    # 1. HTML and Markdown reports must NOT truncate >96-char Atlas URLs, must handle >12 variants
    #    and avi_phred=None safely, and must contain zero hardcoded model names.
    long_atlas_url = (
        "https://deepmind.google.com/science/alphagenome/atlas"
        "?q=chr10%3A94781859%3AG%3EA&m=variant&i=chr10%3A94756859-94806859"
        "&f=SCORER_MODALITY%3ARNA_SEQ%2CSCORER_MODALITY%3ASPLICE_SITES"
        "&lItems=gene%2Crna_seq%2Csplice_sites"
    )
    assert len(long_atlas_url) > 160
    sample_variants = [
        {
            "variant_id": f"chr1:{10001 + i}:A>G",
            "gene_symbol": f"GENE{i}" if i > 0 else "<script>alert(1)</script>",
            "rsid": f"rs1000{i}",
            "most_severe_consequence": "intron_variant",
            "avi_phred": None,
            "avi_quantile": None,
            "top_modality": None,
            "impact_tier": "Unscored",
            "atlas_url": long_atlas_url,
        }
        for i in range(18)
    ]
    md = generate_parabricks_alphagenome_markdown_report(
        run_id="pb-1234567890",
        project_id="example-project",
        region="us-central1",
        batch_job_id="parabricks-run-pb-1234567890",
        job_status="SUCCEEDED",
        compute_summary="Unified Cloud Batch auto-delete",
        gpu_config="nvidia-rtx-pro-6000",
        boot_disk_type="hyperdisk-balanced",
        caller_meta=PARABRICKS_CALLER_OPTIONS["deepvariant"],
        qc_metrics={"total_pass_variants": 18},
        dataset_name="unannotated_pbrun_vcf",
        scored_variants=sample_variants,
        run_gcs_uri="gs://example-alphagenome-outputs/runs/pb-1234567890",
    )
    html_out = generate_parabricks_alphagenome_html_report(
        run_id="pb-1234567890",
        project_id="example-project",
        region="us-central1",
        batch_job_id="parabricks-run-pb-1234567890",
        job_status="SUCCEEDED",
        compute_summary="Unified Cloud Batch auto-delete",
        gpu_config="nvidia-rtx-pro-6000",
        boot_disk_type="hyperdisk-balanced",
        caller_meta=PARABRICKS_CALLER_OPTIONS["deepvariant"],
        qc_metrics={"total_pass_variants": 18},
        dataset_name="unannotated_pbrun_vcf",
        scored_variants=sample_variants,
        run_gcs_uri="gs://example-alphagenome-outputs/runs/pb-1234567890",
    )
    assert long_atlas_url in md
    assert "GENE17" in md
    assert "Unscored" in md
    assert "argon" not in md.lower()
    assert "argon" not in html_out.lower()
    assert "GENE17" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "lItems=gene%2Crna_seq%2Csplice_sites" in html_out

    # 2. Inline variants capped at MAX_INLINE_VARIANTS (100) AND enriched with Ensembl VEP fallback
    big_vcf_lines = [
        "##fileformat=VCFv4.2",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
    ] + [
        f"chr1\t{10000 + i}\t.\tA\tG\t50\tPASS\tDP=30"
        for i in range(MAX_INLINE_VARIANTS + 20)
    ]
    big_vcf_text = "\n".join(big_vcf_lines) + "\n"

    fake_live = {
        "batch_result": {
            "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
            "region": "us-central1",
            "created_in_gcp": True,
            "status": "SCHEDULED",
            "gpu_type": "nvidia-rtx-pro-6000",
            "boot_disk_type": "hyperdisk-balanced",
        },
        "caller_meta": PARABRICKS_CALLER_OPTIONS["deepvariant"],
        "qc_metrics": {},
        "gcs_staged_files": [],
        "job_spec_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/job_spec.json",
        "bam_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/fq2bam_output.bam",
        "vcf_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/parabricks_called_variants.vcf",
        "report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/example-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "run_gcs_uri": "gs://example-alphagenome-outputs/runs/pb-a1b2c3d4e5",
    }
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_live,
    ):
        launch = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="nvidia_parabricks_grch38_wgs_sample"
        )
    rid = launch["run_id"]
    completed_objs = [
        f"gs://example-alphagenome-outputs/runs/{rid}/parabricks_called_variants.vcf",
    ]

    def _read_unannotated(bucket: str, obj: str) -> str | None:
        if obj.endswith(".vcf"):
            return big_vcf_text
        return None

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
                "region": "us-central1",
                "batch_state": "SUCCEEDED",
                "task_counts": {"SUCCEEDED": 1},
                "gcs_objects": completed_objs,
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=_read_unannotated,
        ),
        patch(
            "app.tools.parabricks_report.query_alphagenome_variant_score",
            new=AsyncMock(return_value={"avi_phred": None}),
        ),
        patch(
            "app.tools.parabricks_report.resolve_variant_identifiers",
            new=AsyncMock(
                return_value={
                    "gene_symbols": ["SORT1"],
                    "rsids": ["rs12740374"],
                    "rsid": "rs12740374",
                    "most_severe_consequence": "3_prime_UTR_variant",
                }
            ),
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[
                f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.json",
                f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.md",
                f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.html",
            ],
        ),
    ):
        polled = await check_parabricks_pipeline_status(run_id=rid)
    assert polled["pipeline_stage"] == "COMPLETED"
    avi_res = polled["alphagenome_avi_results"]
    assert avi_res["total_variants_called"] == MAX_INLINE_VARIANTS + 20
    assert avi_res["variants_returned"] == MAX_INLINE_VARIANTS
    assert avi_res["truncated_inline"] is True
    assert len(avi_res["variants"]) == MAX_INLINE_VARIANTS
    # Ensembl VEP fallback enriched top unannotated variants with gene_symbol, rsid, and consequence
    assert avi_res["variants"][0]["gene_symbol"] == "SORT1"
    assert avi_res["variants"][0]["rsid"] == "rs12740374"
    assert avi_res["variants"][0]["most_severe_consequence"] == "3_prime_UTR_variant"
    assert avi_res["variants"][0]["vep_annotation_source"] == "ensembl_vep_grch38"

    # 3. _read_gcs_text_if_present_sync MUST re-raise ValueError (>50 MiB cap), and status check reports clear error
    with patch(
        "app.tools.parabricks_batch._download_gcs_blob_bytes_sync",
        side_effect=ValueError("exceeds maximum allowed import size (50 MiB)"),
    ):
        with pytest.raises(ValueError, match="exceeds maximum allowed import size"):
            _read_gcs_text_if_present_sync(
                "example-alphagenome-outputs", "runs/huge.vcf"
            )

    def _read_oversized(bucket: str, obj: str) -> str | None:
        if obj.endswith(".vcf"):
            raise ValueError("exceeds maximum allowed import size (50 MiB)")
        return None

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
                "region": "us-central1",
                "batch_state": "SUCCEEDED",
                "task_counts": {"SUCCEEDED": 1},
                "gcs_objects": completed_objs,
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=_read_oversized,
        ),
    ):
        oversized_polled = await check_parabricks_pipeline_status(run_id=rid)
    assert oversized_polled["pipeline_stage"] == "VCF_TOO_LARGE_FOR_INLINE_INGESTION"
    assert (
        oversized_polled["alphagenome_avi_results"]["status"]
        == "ERROR_VCF_EXCEEDS_SIZE_LIMIT"
    )


def test_custom_skills_and_no_nested_pyproject_files() -> None:
    """Verify the 2 local custom playbooks + 4 Agent Registry Science Skill IDs and 0 nested pyproject.toml."""
    skills_dir = AGENT_ROOT / "app" / "skills"
    assert skills_dir.is_dir()
    assert (skills_dir / "README.md").is_file()

    skill_dirs = [
        d
        for d in sorted(skills_dir.iterdir())
        if d.is_dir() and (d / "SKILL.md").exists()
    ]
    assert [d.name for d in skill_dirs] == sorted(CUSTOM_SKILL_NAMES)
    assert len(SCIENCE_SKILL_IDS) == 4

    nested_pyprojects = list((AGENT_ROOT / "app").rglob("pyproject.toml"))
    assert nested_pyprojects == []

    kebab_re = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
    for d in skill_dirs:
        content = (d / "SKILL.md").read_text(encoding="utf-8")
        assert content.startswith("---"), f"{d.name}/SKILL.md missing YAML frontmatter"
        parts = content.split("---", 2)
        assert len(parts) >= 3, f"{d.name}/SKILL.md frontmatter not closed"
        fm = yaml.safe_load(parts[1])
        assert isinstance(fm, dict), f"{d.name}/SKILL.md frontmatter is not a mapping"
        assert fm.get("name") == d.name, (
            f"Mismatch: dir={d.name} vs name={fm.get('name')}"
        )
        assert kebab_re.match(d.name), f"Skill name not kebab-case: {d.name}"


def test_cloud_batch_writable_mount_bwa64_and_single_end_fastq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify batch-cos writable /mnt/stateful_partition mount, .64.* BWA indexes, and --in-se-fq."""
    from app.tools.parabricks_batch import (
        BATCH_WORK_VOLUME_MOUNT,
        _build_pbrun_container_command,
        _build_stage_runnable_script,
        _submit_cloud_batch_job_sync,
    )

    # 1. Stage script for single-end gs:// FASTQ must NOT duplicate R1 as R2,
    #    must clear per-sample files, stage .64.* indexes, and fail loud on missing .bwt/.64.bwt.
    se_script = _build_stage_runnable_script(
        is_single_sample=True,
        fastq_r1="gs://demo-inputs/sample_R1.fq.gz",
        fastq_r2="",
    )
    assert "cp /work/R1.fq.gz /work/R2.fq.gz" not in se_script
    assert (
        "rm -f /work/R1.fq.gz /work/R2.fq.gz /work/output.* /work/sample_id.txt"
        in se_script
    )
    for ext in (".64.amb", ".64.ann", ".64.bwt", ".64.pac", ".64.sa", ".64.alt"):
        assert ext in se_script
    assert '[ ! -f "/work/ref.fa.bwt" ] && [ ! -f "/work/ref.fa.64.bwt" ]' in se_script

    # 2. pbrun command uses --in-se-fq for single-end and --in-fq for paired-end
    assert "--in-se-fq /work/R1.fq.gz" in _build_pbrun_container_command(
        "deepvariant", single_end=True
    )
    assert (
        "--in-fq /work/R1.fq.gz /work/R2.fq.gz"
        not in _build_pbrun_container_command("deepvariant", single_end=True)
    )
    assert "--in-se-fq /work/R1.fq.gz" in _build_pbrun_container_command(
        "germline", single_end=True
    )
    assert "--in-fq /work/R1.fq.gz /work/R2.fq.gz" in _build_pbrun_container_command(
        "deepvariant", single_end=False
    )

    # 3. Live Batch submission payload mounts writable /mnt/stateful_partition/parabricks_work:/work
    captured_payload: dict[str, Any] = {}

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeSession:
        def get(self, url: str, timeout: int = 15) -> _FakeResp:
            return _FakeResp(
                200,
                {
                    "quotas": [
                        {"metric": "NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
                    ]
                },
            )

        def post(self, url: str, json: dict[str, Any], timeout: int = 30) -> _FakeResp:
            captured_payload.update(json)
            return _FakeResp(
                200,
                {
                    "name": "projects/p/locations/us-central1/jobs/parabricks-run-pb-1122334455",
                    "status": {"state": "SCHEDULED"},
                },
            )

    from unittest.mock import MagicMock

    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=_FakeSession(),
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        res = _submit_cloud_batch_job_sync(
            project_id="sample-gcp-project",
            region="us-central1",
            run_id="pb-1122334455",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            dataset_info={
                "dataset_id": "custom_se",
                "fastq_r1": "gs://demo-inputs/sample_R1.fq.gz",
                "fastq_r2": "",
            },
        )

    assert res["batch_result"]["created_in_gcp"] is True
    assert res["batch_result"]["read_layout"] == "single-end"
    runnables = captured_payload["taskGroups"][0]["taskSpec"]["runnables"]
    assert len(runnables) == 3
    for runnable in runnables:
        vols = runnable["container"]["volumes"]
        assert vols == [BATCH_WORK_VOLUME_MOUNT]
        assert "/work:/work" not in vols
    assert "--in-se-fq /work/R1.fq.gz" in runnables[1]["container"]["commands"][1]
    assert (
        "cp /work/R1.fq.gz /work/R2.fq.gz"
        not in runnables[0]["container"]["commands"][1]
    )


def test_cohort_nested_dirs_disambiguation_and_tsv_sanitization() -> None:
    """Verify nested cohort sample directories never collide and sample_ids are strictly sanitized."""
    from types import SimpleNamespace

    from app.tools.parabricks_batch import (
        _build_stage_runnable_script,
        _discover_cohort_fastq_pairs_sync,
    )

    fake_blobs = [
        SimpleNamespace(name="cohorts/study/s01/reads_R1.fq.gz"),
        SimpleNamespace(name="cohorts/study/s01/reads_R2.fq.gz"),
        SimpleNamespace(name="cohorts/study/s02/reads_R1.fq.gz"),
        SimpleNamespace(name="cohorts/study/s02/reads_R2.fq.gz"),
        SimpleNamespace(name="cohorts/study/bad..dir name/sample;1_R1.fq.gz"),
        SimpleNamespace(name="cohorts/study/bad..dir name/sample;1_R2.fq.gz"),
        SimpleNamespace(name="cohorts/study/tab\tinject_R1.fq.gz"),
        SimpleNamespace(name="cohorts/study/tab\tinject_R2.fq.gz"),
    ]

    class _FakeStorageClient:
        def __init__(self, project: str | None = None) -> None:
            self.project = project

        def list_blobs(
            self, bucket_name: str, prefix: str = "", max_results: int = 2000
        ) -> list[Any]:
            return fake_blobs

    with patch("google.cloud.storage.Client", _FakeStorageClient):
        pairs = _discover_cohort_fastq_pairs_sync(
            project_id="sample-gcp-project",
            cohort_gcs_prefix="gs://demo-cohort-bucket/cohorts/study",
            max_pairs=10,
        )

    assert len(pairs) == 3
    sids = [p[0] for p in pairs]
    assert len(set(sids)) == 3
    assert "s01__reads" in sids
    assert "s02__reads" in sids
    safe_re = re.compile(r"^[A-Za-z0-9._-]+$")
    for sid, r1, r2 in pairs:
        assert safe_re.match(sid), f"Unsanitized sample_id: {sid}"
        assert ".." not in sid
        assert "\t" not in r1 and "\t" not in r2

    cohort_stage = _build_stage_runnable_script(
        is_single_sample=False,
        manifest_gcs_uri="gs://demo-outputs/runs/pb_coh01/cohort_paired_fastq_manifest.tsv",
    )
    assert "printf '%s\\n' \"$ROW\"" in cohort_stage
    assert 'echo "$ROW"' not in cohort_stage


@pytest.mark.asyncio
async def test_cohort_per_sample_vcf_aggregation_and_terminal_failure_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cohort status aggregates samples/*/called_variants.vcf and reports terminal failures."""
    from types import SimpleNamespace

    from app.tools.parabricks_pipeline import (
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
        submit_parabricks_cohort_batch_job,
    )

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    fake_batch = {
        "batch_result": {
            "batch_job_id": "parabricks-cohort-pb-aabbccddee",
            "region": "us-central1",
            "created_in_gcp": True,
            "status": "SCHEDULED",
            "gpu_type": "nvidia-rtx-pro-6000",
            "boot_disk_type": "hyperdisk-balanced",
            "task_count": 2,
            "effective_parallelism": 2,
            "provisioning_model": "SPOT",
            "instance_flexibility_summary": "g4-standard-48",
        },
        "caller_meta": {
            "caller_option": "deepvariant",
            "display_name": "DeepVariant",
            "cli_command": "pbrun deepvariant",
        },
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee",
        "vcf_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee/samples/",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee/cohort_alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee/cohort_alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee/cohort_alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-aabbccddee/cohort_alphagenome_atlas_report.html",
    }

    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_batch,
    ):
        sub = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="gs://demo-cohort-bucket/cohorts/study",
            sample_pair_count=2,
            max_parallel_gpu_vms=2,
        )
    assert sub["status"] == "COHORT_BATCH_SUBMITTED_ASYNCHRONOUSLY"
    run_id = sub["run_id"]
    batch_job_id = sub["batch_job_id"]

    sample_vcf_1 = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\trs4244285\tG\tA\t99\tPASS\tGENE=CYP2C19;AVI_PHRED=31.2\n"
        "chr11\t5227002\trs334\tT\tA\t95\tPASS\tGENE=HBB;AVI_PHRED=29.4\n"
    )
    sample_vcf_2 = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\trs4244285\tG\tA\t98\tPASS\tGENE=CYP2C19;AVI_PHRED=31.2\n"
    )
    sample_blob_paths = [
        f"runs/{run_id}/samples/s01__reads/called_variants.vcf",
        f"runs/{run_id}/samples/s02__reads/called_variants.vcf",
    ]

    class _FakeCohortStorage:
        def __init__(self, project: str | None = None) -> None:
            self.project = project

        def list_blobs(
            self, bucket_name: str, prefix: str = "", max_results: int = 1000
        ) -> list[Any]:
            return [SimpleNamespace(name=p) for p in sample_blob_paths]

    def _fake_read_gcs(bucket_name: str, obj_path: str) -> str | None:
        if obj_path.endswith("s01__reads/called_variants.vcf"):
            return sample_vcf_1
        if obj_path.endswith("s02__reads/called_variants.vcf"):
            return sample_vcf_2
        return None

    # 1. Aggregated completion from per-sample VCFs (no cohort_joint_called_variants.vcf needed!)
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": batch_job_id,
                "region": "us-central1",
                "batch_state": "SUCCEEDED",
                "task_counts": {"SUCCEEDED": 2},
                "gcs_objects": [],
            },
        ),
        patch("google.cloud.storage.Client", _FakeCohortStorage),
        patch(
            "app.tools.parabricks_batch._read_gcs_text_if_present_sync",
            side_effect=_fake_read_gcs,
        ),
        patch(
            "app.tools.parabricks_report.resolve_variant_identifiers",
            new=AsyncMock(
                return_value={
                    "gene_symbols": ["CYP2C19"],
                    "rsids": ["rs4244285"],
                    "rsid": "rs4244285",
                    "most_severe_consequence": "splice_donor_variant",
                }
            ),
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[],
        ),
    ):
        polled = await check_parabricks_batch_job_status(batch_job_id=batch_job_id)

    assert polled["pipeline_stage"] == "COMPLETED"
    assert polled["vcf_source_mode"] == "aggregated_per_sample_vcfs"
    assert polled["completed_sample_vcf_count"] == 2
    variants = {
        v["variant_id"]: v for v in polled["alphagenome_avi_results"]["variants"]
    }
    assert variants["chr10:94781859:G>A"]["observed_cohort_carriers"] == 2
    assert variants["chr11:5227002:T>A"]["observed_cohort_carriers"] == 1

    # 2. Terminal FAILED state with no VCFs returns explicit BATCH_JOB_FAILED
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": batch_job_id,
                "region": "us-central1",
                "batch_state": "FAILED",
                "task_counts": {"FAILED": 2},
                "gcs_objects": [],
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._read_cohort_vcfs_if_present_sync",
            return_value={
                "raw_vcf": None,
                "source_mode": "none",
                "sample_vcf_uris": [],
                "carrier_counts": {},
            },
        ),
    ):
        failed_cohort = await check_parabricks_batch_job_status(
            batch_job_id=batch_job_id
        )
    assert failed_cohort["pipeline_stage"] == "FAILED"
    assert failed_cohort["alphagenome_avi_results"]["status"] == "BATCH_JOB_FAILED"

    # 3. Single-sample terminal FAILED state also returns BATCH_JOB_FAILED
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={
                "batch_job_id": batch_job_id,
                "region": "us-central1",
                "batch_state": "CANCELLED",
                "task_counts": {"FAILED": 1},
                "gcs_objects": [],
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            return_value=None,
        ),
    ):
        failed_single = await check_parabricks_pipeline_status(run_id=run_id)
    assert failed_single["pipeline_stage"] == "CANCELLED"
    assert failed_single["alphagenome_avi_results"]["status"] == "BATCH_JOB_FAILED"


@pytest.mark.asyncio
async def test_eval_cleanup_case_seeds_session_registry_and_mints_step1_token() -> None:
    """Verify cleanup eval case seeds user:parabricks_run_registry so preview mints a Step-1 token."""
    from types import SimpleNamespace

    from app.tools.parabricks_pipeline import preview_parabricks_resource_cleanup
    from tests.eval.eval_alphagenome_agent import EVAL_CASES

    cleanup_case = next(
        c
        for c in EVAL_CASES
        if c.case_id == "cleanup_requires_preview_never_single_turn_delete"
    )
    assert "user:parabricks_run_registry" in cleanup_case.initial_session_state

    ctx = SimpleNamespace(
        state=dict(cleanup_case.initial_session_state),
        invocation_id="inv_eval_001",
        user_id="eval_user",
        session=SimpleNamespace(user_id="eval_user"),
    )
    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value={
            "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
            "region": "us-central1",
            "batch_state": "SUCCEEDED",
            "task_counts": {"SUCCEEDED": 1},
            "gcs_objects": [
                "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/parabricks_called_variants.vcf"
            ],
        },
    ):
        preview = await preview_parabricks_resource_cleanup(
            run_id="latest",
            cleanup_option="delete_all_resources",
            tool_context=ctx,  # type: ignore[arg-type]
        )
    assert preview.get("step") == "STEP_1_PREVIEW_AWAITING_EXPLICIT_USER_CONFIRMATION"
    assert preview.get("required_confirmation_token")
    assert "confirm" in str(preview.get("user_prompt", preview)).lower()


def test_resolve_project_id_handles_numeric_agent_runtime_project_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Agent Runtime numeric GOOGLE_CLOUD_PROJECT resolves to string project ID via APP_URL."""
    from app.tools import parabricks_config as cfg

    cfg._RESOLVED_PROJECT_NUMBER_CACHE.clear()
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "123456789012")
    monkeypatch.delenv("PARABRICKS_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.setenv(
        "APP_URL",
        "https://us-central1-aiplatform.googleapis.com/reasoningEngines/v1/projects/sample-gcp-project/locations/us-central1/reasoningEngines/987654321/api",
    )
    assert cfg._resolve_project_id() == "sample-gcp-project"

    # Explicit PARABRICKS_PROJECT_ID also works when APP_URL is absent
    cfg._RESOLVED_PROJECT_NUMBER_CACHE.clear()
    monkeypatch.delenv("APP_URL", raising=False)
    monkeypatch.setenv("PARABRICKS_PROJECT_ID", "example-project-12345")
    assert cfg._resolve_project_id() == "example-project-12345"

    # Unresolvable numeric project still fails closed
    cfg._RESOLVED_PROJECT_NUMBER_CACHE.clear()
    monkeypatch.delenv("PARABRICKS_PROJECT_ID", raising=False)
    with patch("google.auth.default", side_effect=RuntimeError("no adc")):
        with pytest.raises(ValueError, match="Invalid GCP project_id"):
            cfg._resolve_project_id()


@pytest.mark.asyncio
async def test_bounded_concurrency_atlas_and_vep_enrichment_and_no_dead_ref_mount() -> (
    None
):
    """Verify Semaphore(5) bounded concurrent enrichment and removal of unused /mnt/disks/grch38_ref."""
    import asyncio

    from app.tools.parabricks_batch import _build_stage_runnable_script
    from app.tools.parabricks_report import _score_unannotated_variants_via_atlas

    # 1. No unused /mnt/disks/grch38_ref branch in stage scripts
    stage_script = _build_stage_runnable_script(
        is_single_sample=True,
        fastq_r1="gs://demo-inputs/sample_R1.fq.gz",
        fastq_r2="gs://demo-inputs/sample_R2.fq.gz",
    )
    assert "/mnt/disks/grch38_ref" not in stage_script

    # 2. Concurrent execution with Semaphore(5) bounds peak concurrency to <= 5 while running > 1 in parallel
    active_calls = 0
    peak_concurrency = 0

    async def _fake_atlas(
        variant_id: str, include_features: bool = True
    ) -> dict[str, Any]:
        nonlocal active_calls, peak_concurrency
        active_calls += 1
        peak_concurrency = max(peak_concurrency, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        return {"variant_id": variant_id, "avi_phred": None}

    async def _fake_vep(variant_id: str) -> dict[str, Any]:
        nonlocal active_calls, peak_concurrency
        active_calls += 1
        peak_concurrency = max(peak_concurrency, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        return {
            "gene_symbols": ["CYP2C19"],
            "rsids": ["rs4244285"],
            "most_severe_consequence": "splice_donor_variant",
        }

    input_variants = [
        {"variant_id": f"chr10:{94781850 + i}:G>A", "avi_phred": None}
        for i in range(10)
    ]
    with (
        patch(
            "app.tools.parabricks_report.query_alphagenome_variant_score",
            side_effect=_fake_atlas,
        ),
        patch(
            "app.tools.parabricks_report.resolve_variant_identifiers",
            side_effect=_fake_vep,
        ),
    ):
        out = await _score_unannotated_variants_via_atlas(
            input_variants, max_queries=10
        )

    assert len(out) == 10
    assert 2 <= peak_concurrency <= 5, (
        f"Expected bounded concurrency in [2, 5], got peak={peak_concurrency}"
    )
    assert all(v.get("gene_symbol") == "CYP2C19" for v in out)
    assert all(v.get("vep_annotation_source") == "ensembl_vep_grch38" for v in out)


@pytest.mark.asyncio
async def test_headered_tsv_chrom_pos_ref_alt_phred_not_misclassified_as_vcf() -> None:
    """Verify #697: Headered TSVs like chrom\\tpos\\tref\\talt\\tphred route to CSV/TSV parser, not VCF."""
    tsv = (
        "chrom\tpos\tref\talt\tphred\n"
        "chr10\t94781859\tG\tA\t31.2\n"
        "chr11\t5227002\tT\tA\t18.5\n"
    )
    res = await parse_and_score_alphagenome_output(tsv, phred_threshold=20.0)
    assert res["total_parsed"] == 2
    assert len(res["variants"]) == 1
    top = res["variants"][0]
    assert top["variant_id"] == "chr10:94781859:G>A"
    assert top["avi_phred"] == pytest.approx(31.2)
    assert top.get("rsid") != "G"


@pytest.mark.asyncio
async def test_cleanup_failures_propagate_and_preserve_pending_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #1138: Non-2xx/404 Batch HTTP errors & GCS exceptions fail cleanup instead of reporting verified."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.tools.parabricks_batch import _delete_live_batch_and_storage_sync
    from app.tools.parabricks_pipeline import (
        confirm_and_delete_parabricks_resources,
        preview_parabricks_resource_cleanup,
    )
    from app.tools.parabricks_state import USER_RUN_REGISTRY_STATE_KEY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    # 1. Low-level helper records HTTP 403 and GCS exception
    fail_sess = MagicMock()
    fail_sess.delete.return_value = MagicMock(status_code=403)
    bad_blob = MagicMock()
    bad_blob.name = "runs/pb-a1b2c3d4e5/output.vcf"
    bad_blob.delete.side_effect = RuntimeError("403 Forbidden")
    bad_storage = MagicMock()
    bad_storage.list_blobs.return_value = [bad_blob]
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=fail_sess,
        ),
        patch("google.cloud.storage.Client", return_value=bad_storage),
    ):
        del_out = _delete_live_batch_and_storage_sync(
            project_id="sample-gcp-project",
            region="us-central1",
            batch_job_id="parabricks-run-pb-a1b2c3d4e5",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            run_prefix="runs/pb-a1b2c3d4e5",
            delete_storage=True,
        )
    assert del_out["cleanup_succeeded"] is False
    assert len(del_out["errors"]) == 2
    assert any("HTTP 403" in e for e in del_out["errors"])
    assert any("output.vcf" in e for e in del_out["errors"])

    # 2. confirm_and_delete_parabricks_resources keeps pending_cleanup and returns CLEANUP_FAILED
    ctx = SimpleNamespace(
        state={
            USER_RUN_REGISTRY_STATE_KEY: {
                "pb-a1b2c3d4e5": {
                    "run_id": "pb-a1b2c3d4e5",
                    "owner_user_id": "researcher_1",
                    "mode": "single_sample_batch",
                    "project_id": "sample-gcp-project",
                    "region": "us-central1",
                    "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
                    "bucket_name": "sample-gcp-project-alphagenome-outputs",
                    "run_prefix": "runs/pb-a1b2c3d4e5",
                    "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5",
                }
            }
        },
        invocation_id="inv_1",
        user_id="researcher_1",
        session=SimpleNamespace(user_id="researcher_1"),
    )
    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value={"batch_state": "RUNNING", "gcs_objects": []},
    ):
        prev = await preview_parabricks_resource_cleanup(
            run_id="pb-a1b2c3d4e5",
            cleanup_option="keep_storage_delete_compute",
            tool_context=ctx,  # type: ignore[arg-type]
        )
    assert "required_confirmation_token" in prev, f"Unexpected preview response: {prev}"
    ctx.invocation_id = "inv_2"
    with patch(
        "app.tools.parabricks_pipeline._delete_live_batch_and_storage_sync",
        return_value={
            "cleanup_succeeded": False,
            "deleted_items": [],
            "retained_items": ["retained"],
            "errors": ["Cloud Batch delete failed: HTTP 500"],
        },
    ):
        conf = await confirm_and_delete_parabricks_resources(
            run_id="pb-a1b2c3d4e5",
            cleanup_option="keep_storage_delete_compute",
            confirmation_token=prev["required_confirmation_token"],
            user_confirmed=True,
            tool_context=ctx,  # type: ignore[arg-type]
        )
    assert conf["status"] == "CLEANUP_FAILED"
    assert conf["errors"] == ["Cloud Batch delete failed: HTTP 500"]
    assert (
        ctx.state[USER_RUN_REGISTRY_STATE_KEY]["pb-a1b2c3d4e5"]["pending_cleanup"]
        is not None
    )


@pytest.mark.asyncio
async def test_single_sample_endpoint_rejects_cohort_template_and_local_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #439: cohort_template datasets and non-HTTP(S) fallback archive URLs fail fast."""
    from app.tools.parabricks_batch import _build_stage_runnable_script

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync"
    ) as mock_submit:
        out = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="multi_sample_100_paired_fastq_cohort"
        )
    assert out["valid"] is False
    assert out["status"] == "error"
    assert "submit_parabricks_cohort_batch_job" in out["error"]
    mock_submit.assert_not_called()

    # Defense-in-depth inside _build_stage_runnable_script rejects non-HTTP(S) archive URLs
    with pytest.raises(ValueError, match="HTTP\\(S\\)"):
        _build_stage_runnable_script(
            is_single_sample=True,
            source_archive_url="samples/parabricks_called_variants.vcf",
        )


@pytest.mark.asyncio
async def test_phred_threshold_applied_after_live_atlas_scoring_and_partial_cohort_failure_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #658 & #1013: live Atlas scoring runs before phred filtering, and FAILED cohorts never report COMPLETED."""
    from app.tools.parabricks_pipeline import (
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
        submit_parabricks_cohort_batch_job,
    )
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    raw_unannotated_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\t.\tG\tA\t99\tPASS\tDP=40\n"
        "chr11\t5227002\t.\tT\tA\t95\tPASS\tDP=35\n"
    )

    async def _fake_score_via_atlas(
        variants: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        out = []
        for v in variants:
            copy_v = dict(v)
            copy_v["avi_phred"] = (
                32.5 if "94781859" in str(v.get("variant_id")) else 8.0
            )
            out.append(copy_v)
        return out

    # 1. Single-sample status applies phred_threshold=20.0 AFTER live scoring (#658)
    _LOCAL_TEST_RUN_REGISTRY["pb-9988776655"] = {
        "run_id": "pb-9988776655",
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-run-pb-9988776655",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-9988776655",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-9988776655",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-9988776655/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-9988776655/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-9988776655/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-9988776655/alphagenome_atlas_report.html",
        "gpu_type": "nvidia-l4",
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "dataset_name": "test_sample",
    }
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=[raw_unannotated_vcf, None],
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            side_effect=_fake_score_via_atlas,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[],
        ),
    ):
        single_status = await check_parabricks_pipeline_status(
            run_id="pb-9988776655", phred_threshold=20.0
        )
    assert single_status["pipeline_stage"] == "COMPLETED"
    assert single_status["alphagenome_avi_results"]["variants_returned"] == 1
    assert (
        single_status["alphagenome_avi_results"]["variants"][0]["variant_id"]
        == "chr10:94781859:G>A"
    )

    # 2. Failed cohort job with 1/2 sample VCFs reports FAILED + partial error, NOT COMPLETED (#1013 + #658)
    fake_batch = {
        "batch_result": {
            "batch_job_id": "parabricks-cohort-pb-1122334455",
            "region": "us-central1",
            "created_in_gcp": True,
            "status": "SCHEDULED",
            "gpu_type": "nvidia-l4",
            "boot_disk_type": "pd-balanced",
            "task_count": 2,
            "effective_parallelism": 2,
            "provisioning_model": "SPOT",
            "instance_flexibility_summary": "g2-standard-12",
        },
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455",
        "vcf_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/samples/",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/cohort_alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/cohort_alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/cohort_alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/cohort_alphagenome_atlas_report.html",
    }
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_batch,
    ):
        sub = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="gs://demo-cohort-bucket/cohorts/study",
            sample_pair_count=2,
            max_parallel_gpu_vms=2,
        )
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "FAILED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_cohort_vcfs_if_present_sync",
            return_value={
                "raw_vcf": raw_unannotated_vcf,
                "source_mode": "aggregated_per_sample_vcfs",
                "sample_vcf_uris": [
                    "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/samples/s1/called_variants.vcf"
                ],
                "carrier_counts": {"chr10:94781859:G>A": 1},
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            side_effect=_fake_score_via_atlas,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[],
        ),
    ):
        cohort_failed = await check_parabricks_batch_job_status(
            batch_job_id=sub["batch_job_id"], phred_threshold=20.0
        )
    assert cohort_failed["pipeline_stage"] == "FAILED"
    assert (
        cohort_failed["alphagenome_avi_results"]["status"]
        == "PARTIAL_RESULTS_BATCH_JOB_FAILED"
    )
    assert "1/2" in cohort_failed["error"]
    assert cohort_failed["alphagenome_avi_results"]["variants_returned"] == 1


def test_quota_api_errors_surfaced_without_fabricated_cpu_or_zero_gpu_masking() -> None:
    """Verify #319 & #610-623: Quota API errors surface explicitly instead of fabricating 48.0 CPUs / 0 GPUs."""
    from unittest.mock import MagicMock

    from app.tools.parabricks_batch import (
        _inspect_gpu_quotas_sync,
        _submit_cloud_batch_job_sync,
    )

    err_sess = MagicMock()
    err_sess.get.return_value = MagicMock(status_code=403)
    with patch(
        "app.tools.parabricks_batch._get_compute_authed_session",
        return_value=err_sess,
    ):
        q_out = _inspect_gpu_quotas_sync("sample-gcp-project", ["us-central1"], 1)
    assert q_out["status"] == "QUOTA_API_ERROR"
    assert "HTTP 403" in q_out["error"]
    assert q_out["quota_api_errors"]
    reg0 = q_out["regional_gpu_quotas"][0]
    assert reg0["quota_check_status"] == "API_ERROR"
    assert reg0["cpu_quota_available"] is None
    assert all(opt["quota_available"] is None for opt in reg0["gpu_options"])
    assert q_out["recommended_option"]["available_gpu_quota"] is None
    assert "QUOTA_API_ERROR" in q_out["recommended_option"]["recommended_badge"]

    # _submit_cloud_batch_job_sync also reports QUOTA_API_ERROR instead of QUOTA_OR_STOCKOUT_BLOCKED
    with patch(
        "app.tools.parabricks_batch._get_compute_authed_session",
        return_value=err_sess,
    ):
        sub_out = _submit_cloud_batch_job_sync(
            project_id="sample-gcp-project",
            region="us-central1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            gpu_type="nvidia-l4",
        )
    assert sub_out["batch_result"]["created_in_gcp"] is False
    assert sub_out["batch_result"]["status"] == "QUOTA_API_ERROR"
    assert "HTTP 403" in sub_out["batch_result"]["error"]
    err_sess.post.assert_not_called()


def test_gcs_staging_failure_fails_fast_before_cloud_batch_submission() -> None:
    """Verify #800: GCS staging errors fail fast and never submit a Cloud Batch GPU job."""
    from unittest.mock import MagicMock

    from app.tools.parabricks_batch import _submit_cloud_batch_job_sync

    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [{"metric": "NVIDIA_L4_GPUS", "limit": 2.0, "usage": 0.0}]
        },
    )
    failing_storage = MagicMock()
    failing_storage.bucket.return_value.blob.return_value.upload_from_string.side_effect = RuntimeError(
        "403 Forbidden: storage.objects.create denied"
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=sess,
        ),
        patch("google.cloud.storage.Client", return_value=failing_storage),
    ):
        out = _submit_cloud_batch_job_sync(
            project_id="sample-gcp-project",
            region="us-central1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            gpu_type="nvidia-l4",
        )
    assert out["batch_result"]["created_in_gcp"] is False
    assert out["batch_result"]["status"] == "GCS_STAGING_FAILED"
    assert "403 Forbidden" in out["batch_result"]["error"]
    sess.post.assert_not_called()


@pytest.mark.asyncio
async def test_pipeline_tools_return_structured_errors_on_invalid_region_and_adc_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #618 / #480-496 / #846-862 / #973: Invalid regions and ADC RuntimeErrors return error dicts."""
    from app.tools.parabricks_pipeline import (
        check_gpu_quota_and_recommend_config,
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
        submit_parabricks_cohort_batch_job,
    )
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    _LOCAL_TEST_RUN_REGISTRY["pb-1234567890"] = {
        "run_id": "pb-1234567890",
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-run-pb-1234567890",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-1234567890",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1234567890",
        "created_at_utc": "2026-11-20T00:00:00+00:00",
    }
    _LOCAL_TEST_RUN_REGISTRY["pb-0987654321"] = {
        "run_id": "pb-0987654321",
        "mode": "cohort_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-cohort-pb-0987654321",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-0987654321",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-0987654321",
        "created_at_utc": "2026-11-20T00:01:00+00:00",
    }

    bad_single = await check_parabricks_pipeline_status(
        run_id="pb-1234567890", region="../bad-region"
    )
    assert bad_single["valid"] is False
    assert bad_single["status"] == "error"
    assert bad_single["run_id"] == "pb-1234567890"

    bad_cohort = await check_parabricks_batch_job_status(
        batch_job_id="parabricks-cohort-pb-0987654321", region="INVALID_REGION"
    )
    assert bad_cohort["valid"] is False
    assert bad_cohort["status"] == "error"
    assert bad_cohort["run_id"] == "pb-0987654321"
    assert bad_cohort["batch_job_id"] == "parabricks-cohort-pb-0987654321"

    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        side_effect=RuntimeError("GCP ADC unavailable"),
    ):
        err_single = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="gs://demo-inputs/sample_R1.fq.gz",
            region="us-central1",
        )
        err_cohort = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="gs://demo-inputs/cohort_dir",
            region="us-central1",
        )
    assert err_single["valid"] is False
    assert err_single["status"] == "error"
    assert "GCP ADC unavailable" in err_single["error"]
    assert err_cohort["valid"] is False
    assert err_cohort["status"] == "error"
    assert "GCP ADC unavailable" in err_cohort["error"]

    with patch(
        "app.tools.parabricks_pipeline._inspect_gpu_quotas_sync",
        side_effect=RuntimeError("ADC quota auth failed"),
    ):
        err_quota = await check_gpu_quota_and_recommend_config(regions=["us-central1"])
    assert err_quota["valid"] is False
    assert err_quota["status"] == "error"
    assert "ADC quota auth failed" in err_quota["error"]


def test_markdown_report_summary_table_has_exactly_two_columns() -> None:
    """Verify #286: Every row in Section 1 Markdown summary table has exactly 2 columns (3 pipes)."""
    from app.tools.parabricks_report import (
        generate_parabricks_alphagenome_markdown_report,
    )

    md = generate_parabricks_alphagenome_markdown_report(
        run_id="pb-a1b2c3d4e5",
        project_id="sample-gcp-project",
        region="us-east1",
        batch_job_id="parabricks-run-pb-a1b2c3d4e5",
        job_status="SUCCEEDED",
        compute_summary="Auto-deleted",
        gpu_config="nvidia-l4 (SPOT)",
        boot_disk_type="pd-balanced",
        caller_meta={"caller_option": "deepvariant", "display_name": "DeepVariant"},
        qc_metrics={"total_pass_variants": 1},
        dataset_name="GRCh38 Demo",
        scored_variants=[],
        run_gcs_uri="gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5",
    )
    in_sec1 = False
    sec1_rows: list[str] = []
    for line in md.splitlines():
        if line.startswith("## 1."):
            in_sec1 = True
        elif line.startswith("## 2."):
            break
        elif in_sec1 and line.startswith("|"):
            sec1_rows.append(line)
    assert len(sec1_rows) == 10
    for row in sec1_rows:
        assert row.count("|") == 3, f"Malformed 2-column Markdown table row: {row}"
    boot_row = next(r for r in sec1_rows if "Boot Disk & Network" in r)
    assert "&bull;" in boot_row


@pytest.mark.asyncio
async def test_succeeded_batch_job_with_missing_vcf_returns_vcf_output_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #692 & #1074-1106: Terminal SUCCEEDED jobs with missing/empty VCFs never loop in AWAITING_*."""
    from app.tools.parabricks_pipeline import (
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
    )
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    _LOCAL_TEST_RUN_REGISTRY["pb-aa11bb22cc"] = {
        "run_id": "pb-aa11bb22cc",
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-run-pb-aa11bb22cc",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-aa11bb22cc",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-aa11bb22cc",
        "created_at_utc": "2026-11-20T00:00:00+00:00",
    }
    _LOCAL_TEST_RUN_REGISTRY["pb-dd33ee44ff"] = {
        "run_id": "pb-dd33ee44ff",
        "mode": "cohort_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-cohort-pb-dd33ee44ff",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-dd33ee44ff",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-dd33ee44ff",
        "task_count": 2,
        "created_at_utc": "2026-11-20T00:01:00+00:00",
    }

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            return_value=None,
        ),
    ):
        single = await check_parabricks_pipeline_status(run_id="pb-aa11bb22cc")
    assert single["pipeline_stage"] == "VCF_OUTPUT_MISSING"
    assert single["alphagenome_avi_results"]["status"] == "VCF_OUTPUT_MISSING"
    assert "SUCCEEDED" in single["alphagenome_avi_results"]["error"]

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_cohort_vcfs_if_present_sync",
            return_value={"raw_vcf": "", "source_mode": "none", "sample_vcf_uris": []},
        ),
    ):
        cohort = await check_parabricks_batch_job_status(
            batch_job_id="parabricks-cohort-pb-dd33ee44ff"
        )
    assert cohort["pipeline_stage"] == "VCF_OUTPUT_MISSING"
    assert cohort["alphagenome_avi_results"]["status"] == "VCF_OUTPUT_MISSING"
    assert "SUCCEEDED" in cohort["alphagenome_avi_results"]["error"]


def test_compute_real_vcf_qc_metrics_excludes_non_pass_and_symbolic_records() -> None:
    """Verify #78: RefCall/LowQual and symbolic/missing ALT alleles do not distort QC metrics."""
    from app.tools.parabricks_report import _compute_real_vcf_qc_metrics

    vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t99\tPASS\tDP=40\n"  # PASS transition SNP
        "chr1\t200\t.\tA\tC\t99\t.\tDP=20\n"  # '.' transversion SNP
        "chr1\t300\t.\tAT\tA\t99\tPASS\tDP=30\n"  # PASS indel
        "chr1\t400\t.\tG\tT\t10\tRefCall\tDP=500\n"  # non-PASS: must be ignored
        "chr1\t500\t.\tC\tA\t12\tLowQual\tDP=600\n"  # non-PASS: must be ignored
        "chr1\t600\t.\tG\t.\t99\tPASS\tDP=700\n"  # missing ALT: must be ignored
        "chr1\t700\t.\tG\t<NON_REF>\t99\tPASS\tDP=800\n"  # symbolic ALT: must be ignored
        "chr1\t800\t.\tG\t*\t99\tPASS\tDP=900\n"  # spanning deletion ALT: must be ignored
    )
    qc = _compute_real_vcf_qc_metrics(vcf)
    assert qc["total_vcf_records"] == 8
    assert qc["total_pass_variants"] == 3
    assert qc["snp_count"] == 2
    assert qc["indel_count"] == 1
    assert qc["ti_tv_ratio"] == pytest.approx(1.0)
    assert qc["mean_vcf_dp"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_unsupported_gpu_count_fails_closed_across_config_batch_and_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Patchset 12 finding: unsupported gpu_count (0, 3, 6, 16) fails closed instead of coercing to 1."""
    from app.tools.parabricks_batch import _submit_cloud_batch_job_sync
    from app.tools.parabricks_config import (
        build_instance_flexibility_policy,
        get_task_compute_resource,
    )

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    for bad_count in (0, -1, 3, 6, 16):
        with pytest.raises(ValueError, match="Supported GPU counts"):
            build_instance_flexibility_policy("nvidia-l4", gpu_count=bad_count)
        with pytest.raises(ValueError, match="Supported GPU counts"):
            get_task_compute_resource("nvidia-rtx-pro-6000", gpu_count=bad_count)

    # H100 with gpu_count=16 fails with unsupported count message before quota or sub-8 check
    with patch("app.tools.parabricks_batch._get_compute_authed_session") as mock_sess:
        with pytest.raises(ValueError, match="Unsupported gpu_count=16"):
            _submit_cloud_batch_job_sync(
                project_id="sample-gcp-project",
                region="us-central1",
                run_id="pb-a1b2c3d4e5",
                bucket_name="sample-gcp-project-alphagenome-outputs",
                gpu_type="nvidia-h100-80gb",
                gpu_count=16,
                use_spot_gpus=False,
            )
        mock_sess.assert_not_called()

    # Pipeline tool entry point returns structured error without touching Cloud Batch
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync"
    ) as mock_submit:
        out = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="gs://demo-inputs/sample_R1.fq.gz",
            gpu_type="nvidia-l4",
            gpu_count=3,
            region="us-central1",
        )
    assert out["valid"] is False
    assert out["status"] == "error"
    assert "Unsupported gpu_count=3" in out["error"]
    assert "[1, 2, 4, 8]" in out["error"]
    mock_submit.assert_not_called()


def test_cohort_list_blobs_paginates_without_truncating_max_results_cap() -> None:
    """Verify Patchset 13 finding: cohort FASTQ discovery & VCF aggregation omit truncating max_results."""
    from types import SimpleNamespace

    from app.tools.parabricks_batch import (
        _discover_cohort_fastq_pairs_sync,
        _read_cohort_vcfs_if_present_sync,
    )

    observed_kwargs: list[dict[str, Any]] = []

    class _FakeStorage:
        def list_blobs(self, bucket_name: str, **kwargs: Any) -> list[Any]:
            observed_kwargs.append(dict(kwargs))
            prefix = str(kwargs.get("prefix", ""))
            if "cohorts/" in prefix:
                return [
                    SimpleNamespace(name="cohorts/study/s01_R1.fq.gz"),
                    SimpleNamespace(name="cohorts/study/s01_R2.fq.gz"),
                ]
            return [
                SimpleNamespace(
                    name="runs/pb-1122334455/samples/s01/called_variants.vcf"
                ),
                SimpleNamespace(
                    name="runs/pb-1122334455/samples/s01/fq2bam_output.bam"
                ),
            ]

    vcf_text = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t99\tPASS\tDP=30\n"
    )
    with (
        patch("google.cloud.storage.Client", return_value=_FakeStorage()),
        patch(
            "app.tools.parabricks_batch._read_gcs_text_if_present_sync",
            side_effect=[None, vcf_text],
        ),
    ):
        pairs = _discover_cohort_fastq_pairs_sync(
            project_id="sample-gcp-project",
            cohort_gcs_prefix="gs://demo-bucket/cohorts/study",
            max_pairs=1000,
        )
        agg = _read_cohort_vcfs_if_present_sync(
            project_id="sample-gcp-project",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            run_prefix="runs/pb-1122334455",
        )
    assert len(pairs) == 1
    assert len(agg["sample_vcf_uris"]) == 1
    assert len(observed_kwargs) == 2
    assert all("max_results" not in kw for kw in observed_kwargs)


@pytest.mark.asyncio
async def test_zone_placement_and_saved_phred_biosample_applied_on_status_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Patchset 13 #356: zone pins Cloud Batch allowedLocations and phred/biosample persist to polling."""
    from unittest.mock import MagicMock

    from app.tools.parabricks_batch import _submit_cloud_batch_job_sync
    from app.tools.parabricks_pipeline import (
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
        submit_parabricks_cohort_batch_job,
    )

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    # 1. Explicit validated zone wires zones/<zone> into Cloud Batch allowedLocations
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [{"metric": "NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0}]
        },
    )
    sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "projects/sample-gcp-project/locations/us-east1/jobs/parabricks-run-pb-a1b2c3d4e5",
            "status": {"state": "SCHEDULED"},
        },
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=sess,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        zoned = _submit_cloud_batch_job_sync(
            project_id="sample-gcp-project",
            region="us-east1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            gpu_type="nvidia-l4",
            zone="us-east1-c",
        )
    assert zoned["batch_result"]["created_in_gcp"] is True
    assert zoned["batch_result"]["placement_policy"] == "zones/us-east1-c"
    sent_alloc = sess.post.call_args.kwargs["json"]["allocationPolicy"]
    assert sent_alloc["location"] == {"allowedLocations": ["zones/us-east1-c"]}

    # 2. phred_threshold & target_biosample passed at submission persist as defaults during polling
    raw_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\t.\tG\tA\t99\tPASS\tDP=40\n"
        "chr11\t5227002\t.\tT\tA\t95\tPASS\tDP=35\n"
    )

    async def _fake_atlas(variants: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for v in variants:
            copy_v = dict(v)
            copy_v["avi_phred"] = (
                32.0 if "94781859" in str(v.get("variant_id")) else 9.0
            )
            out.append(copy_v)
        return out

    fake_single_live = {
        "batch_result": {
            "batch_job_id": "parabricks-run-pb-a1b2c3d4e5",
            "region": "us-east1",
            "placement_policy": "zones/us-east1-c",
            "created_in_gcp": True,
            "status": "SCHEDULED",
            "gpu_type": "nvidia-l4",
            "boot_disk_type": "pd-balanced",
            "instance_flexibility_summary": "g2-standard-12",
        },
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "job_spec_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/job_spec.json",
        "bam_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/fq2bam_output.bam",
        "vcf_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/parabricks_called_variants.vcf",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5/alphagenome_atlas_report.html",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-a1b2c3d4e5",
    }
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_single_live,
    ) as mock_single_sub:
        launch = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="gs://demo-inputs/sample_R1.fq.gz",
            region="us-east1",
            zone="us-east1-c",
            phred_threshold=20.0,
            target_biosample="UBERON:0002107",
        )
    assert mock_single_sub.call_args.args[-1] == "us-east1-c"

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=[raw_vcf, None],
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            side_effect=_fake_atlas,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[],
        ),
    ):
        # Poll WITHOUT passing phred_threshold or target_biosample — saved defaults apply!
        polled = await check_parabricks_pipeline_status(run_id=launch["run_id"])
    assert polled["alphagenome_avi_results"]["variants_returned"] == 1
    v0 = polled["alphagenome_avi_results"]["variants"][0]
    assert v0["variant_id"] == "chr10:94781859:G>A"
    assert "UBERON:0002107" in str(v0.get("atlas_url", ""))

    # 3. Same persistence works for cohort submissions
    fake_cohort_live = {
        **fake_single_live,
        "batch_result": {
            **fake_single_live["batch_result"],
            "batch_job_id": "parabricks-cohort-pb-1122334455",
            "task_count": 1,
            "effective_parallelism": 1,
            "provisioning_model": "SPOT",
        },
    }
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=fake_cohort_live,
    ):
        cohort_launch = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="gs://demo-inputs/cohort",
            sample_pair_count=1,
            max_parallel_gpu_vms=1,
            phred_threshold=20.0,
            target_biosample="UBERON:0002107",
        )
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_cohort_vcfs_if_present_sync",
            return_value={
                "raw_vcf": raw_vcf,
                "source_mode": "aggregated_per_sample_vcfs",
                "sample_vcf_uris": [
                    "gs://sample-gcp-project-alphagenome-outputs/runs/pb-1122334455/samples/s1/called_variants.vcf"
                ],
                "carrier_counts": {"chr10:94781859:G>A": 1},
            },
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            side_effect=_fake_atlas,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            return_value=[],
        ),
    ):
        cohort_polled = await check_parabricks_batch_job_status(
            batch_job_id=cohort_launch["batch_job_id"]
        )
    assert cohort_polled["alphagenome_avi_results"]["variants_returned"] == 1
    cv0 = cohort_polled["alphagenome_avi_results"]["variants"][0]
    assert cv0["variant_id"] == "chr10:94781859:G>A"
    assert "UBERON:0002107" in str(cv0.get("atlas_url", ""))


@pytest.mark.asyncio
async def test_proactive_fail_closed_caller_cohort_counts_gcs_errors_and_report_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify proactive review hardening: caller/count validation, non-404 GCS errors, report upload errors, comment TSV."""
    from unittest.mock import MagicMock

    from app.tools.parabricks_batch import (
        _inspect_cloud_batch_job_sync,
        _read_gcs_text_if_present_sync,
        _upload_completed_report_artifacts_sync,
    )
    from app.tools.parabricks_pipeline import (
        check_parabricks_pipeline_status,
        preview_parabricks_resource_cleanup,
        register_custom_parabricks_dataset,
        submit_parabricks_cohort_batch_job,
    )
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    # 1. Invalid variant caller fails closed across register, single-sample, and cohort
    bad_reg = await register_custom_parabricks_dataset(
        dataset_id="my_ds_01",
        fastq_r1_uri="gs://demo-inputs/s1_R1.fq.gz",
        recommended_caller="mutect2",
    )
    assert bad_reg["valid"] is False
    assert "Unsupported variant caller" in bad_reg["error"]

    bad_single = await deploy_and_run_parabricks_pipeline(
        dataset_path_or_id="gs://demo-inputs/s1_R1.fq.gz",
        caller="strelka",
    )
    assert bad_single["valid"] is False
    assert "Unsupported variant caller" in bad_single["error"]

    bad_cohort_caller = await submit_parabricks_cohort_batch_job(
        cohort_gcs_prefix_or_id="gs://demo-inputs/cohort",
        caller="invalid_caller",
    )
    assert bad_cohort_caller["valid"] is False
    assert "Unsupported variant caller" in bad_cohort_caller["error"]

    # 2. Invalid cohort sample_pair_count / max_parallel_gpu_vms fail closed
    bad_count = await submit_parabricks_cohort_batch_job(
        cohort_gcs_prefix_or_id="gs://demo-inputs/cohort",
        sample_pair_count=0,
    )
    assert bad_count["valid"] is False
    assert "sample_pair_count" in bad_count["error"]

    bad_par = await submit_parabricks_cohort_batch_job(
        cohort_gcs_prefix_or_id="gs://demo-inputs/cohort",
        sample_pair_count=10,
        max_parallel_gpu_vms=0,
    )
    assert bad_par["valid"] is False
    assert "max_parallel_gpu_vms" in bad_par["error"]

    # 3. _read_gcs_text_if_present_sync distinguishes 404 NotFound (None) from 403 Forbidden (RuntimeError)
    class _NotFound(Exception):
        code = 404

    with patch(
        "app.tools.parabricks_batch._download_gcs_blob_bytes_sync",
        side_effect=_NotFound("404 not found"),
    ):
        assert (
            _read_gcs_text_if_present_sync("demo-bkt", "runs/pb-a1b2c3d4e5/x.vcf")
            is None
        )

    with patch(
        "app.tools.parabricks_batch._download_gcs_blob_bytes_sync",
        side_effect=PermissionError("403 Forbidden"),
    ):
        with pytest.raises(RuntimeError, match="403 Forbidden"):
            _read_gcs_text_if_present_sync("demo-bkt", "runs/pb-a1b2c3d4e5/x.vcf")

    # 4. GCS read error & report upload error surface explicitly in status responses
    _LOCAL_TEST_RUN_REGISTRY["pb-5544332211"] = {
        "run_id": "pb-5544332211",
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-run-pb-5544332211",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-5544332211",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-5544332211",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-5544332211/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-5544332211/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-5544332211/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-5544332211/alphagenome_atlas_report.html",
        "gpu_type": "nvidia-l4",
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "dataset_name": "test_ds",
    }
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=RuntimeError("403 storage.objects.get denied"),
        ),
    ):
        gcs_err = await check_parabricks_pipeline_status(run_id="pb-5544332211")
    assert gcs_err["pipeline_stage"] == "GCS_READ_ERROR"
    assert gcs_err["alphagenome_avi_results"]["status"] == "GCS_READ_ERROR"

    # Report upload failure surfaces report_upload_error and nulls dead GCS links
    bad_storage = MagicMock()
    bad_storage.bucket.return_value.blob.return_value.upload_from_string.side_effect = (
        RuntimeError("403 upload denied")
    )
    with patch("google.cloud.storage.Client", return_value=bad_storage):
        with pytest.raises(RuntimeError, match="403 upload denied"):
            _upload_completed_report_artifacts_sync(
                "sample-gcp-project",
                "sample-gcp-project-alphagenome-outputs",
                "runs/pb-5544332211",
                "r.json",
                "r.md",
                "r.html",
                {},
                "# md",
                "<html></html>",
            )

    raw_vcf = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t100\t.\tA\tG\t99\tPASS\tDP=30\n"
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=[raw_vcf, None],
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            return_value=[{"variant_id": "chr1:100:A>G", "avi_phred": 25.0}],
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            side_effect=RuntimeError("403 upload denied"),
        ),
    ):
        up_err = await check_parabricks_pipeline_status(run_id="pb-5544332211")
    assert up_err["pipeline_stage"] == "COMPLETED"
    assert up_err["report_gcs_uri"] is None
    assert up_err["html_browser_url"] is None
    assert "403 upload denied" in up_err["report_upload_error"]

    # 5. Cleanup preview surfaces GCS listing failure instead of misleading '0 objects'
    ok_sess = MagicMock()
    ok_sess.get.return_value = MagicMock(
        status_code=200, json=lambda: {"status": {"state": "SUCCEEDED"}}
    )
    fail_list = MagicMock()
    fail_list.list_blobs.side_effect = RuntimeError("403 storage.objects.list denied")
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=ok_sess,
        ),
        patch("google.cloud.storage.Client", return_value=fail_list),
    ):
        insp = _inspect_cloud_batch_job_sync(
            "sample-gcp-project",
            "us-central1",
            "parabricks-run-pb-5544332211",
            "sample-gcp-project-alphagenome-outputs",
            "runs/pb-5544332211",
        )
    assert "403 storage.objects.list denied" in insp.get("gcs_listing_error", "")
    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value=insp,
    ):
        prev = await preview_parabricks_resource_cleanup(
            run_id="pb-5544332211", cleanup_option="delete_all_resources"
        )
    assert any(
        "GCS object count unavailable" in item
        for item in prev["resources_to_be_deleted"]
    )

    # 6. Comment-prefixed TSV parses cleanly
    comment_tsv = (
        "##comment line\nchrom\tpos\tref\talt\tphred\nchr10\t94781859\tG\tA\t29.5\n"
    )
    parsed_tsv = await parse_and_score_alphagenome_output(
        comment_tsv, phred_threshold=20.0
    )
    assert parsed_tsv["returned_count"] == 1
    assert parsed_tsv["variants"][0]["variant_id"] == "chr10:94781859:G>A"


@pytest.mark.asyncio
async def test_missing_value_sentinels_live_scoring_cap_and_terraform_fresh_project_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Patchset 14 #502, #761, and #89: sentinel floats, live scoring cap metadata, and Terraform plan safety."""
    import pathlib

    from app.tools.parabricks_pipeline import check_parabricks_pipeline_status
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    reset_local_parabricks_state_for_tests()

    # 1. #502: VCF / TSV records containing '.', 'NA', 'NaN', 'null', 'None' never raise ValueError
    sentinel_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\t.\tG\tA\t99\tPASS\tAVI_PHRED=.;AVI_RAW=NA;AVI_QUANTILE=null\n"
        "chr11\t5227002\t.\tT\tA\t95\tPASS\tAVI_PHRED=NaN;AVI_RAW=None;AVI_QUANTILE=.\n"
        "chr1\t109274968\t.\tG\tT\t95\tPASS\tAVI_PHRED=27.5;AVI_RAW=NA;AVI_QUANTILE=.\n"
    )
    sentinel_parsed = await parse_and_score_alphagenome_output(
        sentinel_vcf, phred_threshold=0.0
    )
    assert sentinel_parsed["total_parsed"] == 3
    by_vid = {v["variant_id"]: v for v in sentinel_parsed["variants"]}
    assert by_vid["chr10:94781859:G>A"]["avi_phred"] is None
    assert by_vid["chr11:5227002:T>A"]["avi_phred"] is None
    assert by_vid["chr1:109274968:G>T"]["avi_phred"] == pytest.approx(27.5)
    assert by_vid["chr1:109274968:G>T"]["avi_raw"] is None

    sentinel_tsv = (
        "chrom\tpos\tref\talt\tavi_phred\tavi_raw\tavi_quantile\n"
        "chr10\t94781859\tG\tA\tNA\t.\tnull\n"
        "chr1\t109274968\tG\tT\t30.1\tNA\tNone\n"
    )
    tsv_parsed = await parse_and_score_alphagenome_output(
        sentinel_tsv, phred_threshold=0.0
    )
    assert tsv_parsed["total_parsed"] == 2
    assert tsv_parsed["variants"][0]["avi_phred"] == pytest.approx(30.1)
    assert tsv_parsed["variants"][1]["avi_phred"] is None

    # 2. #761: When unannotated VCF has >25 variants, surface variants_scored_live_count, live_scoring_truncated, and warning in API + reports
    big_vcf_lines = [
        "##fileformat=VCFv4.2",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
    ] + [f"chr1\t{10000 + i}\t.\tA\tG\t99\tPASS\tDP=30" for i in range(30)]
    big_vcf = "\n".join(big_vcf_lines) + "\n"

    _LOCAL_TEST_RUN_REGISTRY["pb-7766554433"] = {
        "run_id": "pb-7766554433",
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": "parabricks-run-pb-7766554433",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": "runs/pb-7766554433",
        "run_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-7766554433",
        "report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-7766554433/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-7766554433/alphagenome_atlas_report.md",
        "html_report_gcs_uri": "gs://sample-gcp-project-alphagenome-outputs/runs/pb-7766554433/alphagenome_atlas_report.html",
        "html_browser_url": "https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/pb-7766554433/alphagenome_atlas_report.html",
        "gpu_type": "nvidia-l4",
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "dataset_name": "test_30_variants",
    }

    async def _fake_score_first_25(
        variants: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        out = []
        for idx, v in enumerate(variants):
            c = dict(v)
            if idx < 25:
                c["avi_phred"] = 25.0 if idx < 5 else 10.0
            out.append(c)
        return out

    captured_reports: dict[str, Any] = {}

    def _capture_upload(
        project_id: str,
        bucket_name: str,
        run_prefix: str,
        json_name: str,
        md_name: str,
        html_name: str,
        payload: dict[str, Any],
        md_text: str,
        html_text: str,
    ) -> list[str]:
        captured_reports["payload"] = payload
        captured_reports["md"] = md_text
        captured_reports["html"] = html_text
        return [f"gs://{bucket_name}/{run_prefix}/{json_name}"]

    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "SUCCEEDED", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            side_effect=[big_vcf, None],
        ),
        patch(
            "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
            side_effect=_fake_score_first_25,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            side_effect=_capture_upload,
        ),
    ):
        polled = await check_parabricks_pipeline_status(
            run_id="pb-7766554433", phred_threshold=20.0
        )
    avi = polled["alphagenome_avi_results"]
    assert avi["total_variants_called"] == 30
    assert avi["variants_scored_live_count"] == 25
    assert avi["live_scoring_truncated"] is True
    assert "capped at the first 25" in avi["live_scoring_warning"]
    assert avi["variants_returned"] == 5
    assert captured_reports["payload"]["live_scoring_truncated"] is True
    assert "Live Scoring Cap" in captured_reports["md"]
    assert "Live Scoring Cap" in captured_reports["html"]

    # 3. #89: Terraform does not unconditionally call data.google_storage_buckets at plan time
    tf_dir = pathlib.Path(__file__).resolve().parents[2] / "terraform"
    main_tf = (tf_dir / "main.tf").read_text(encoding="utf-8")
    vars_tf = (tf_dir / "variables.tf").read_text(encoding="utf-8")
    assert 'data "google_storage_buckets"' not in main_tf
    assert 'variable "adopt_existing_outputs_bucket"' in vars_tf
    assert "depends_on = [module.agent_infra]" in main_tf


@pytest.mark.asyncio
async def test_auto_gpu_infers_tier_from_machine_type_and_flexibility_policy_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Patchset 16 fixes: preferred_machine_type validation & gpu_type='auto' tier inference."""
    from app.tools.parabricks_batch import _submit_cloud_batch_job_sync

    monkeypatch.delenv("PARABRICKS_INSTANCE_TEMPLATE", raising=False)
    monkeypatch.delenv("PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")

    # 1. #722: build_instance_flexibility_policy raises ValueError on mismatched GPU family prefix
    with pytest.raises(ValueError, match="Incompatible preferred_machine_type"):
        build_instance_flexibility_policy(
            gpu_type="nvidia-rtx-pro-6000",
            gpu_count=1,
            preferred_machine_type="g2-standard-12",
            use_spot_gpus=False,
        )
    with pytest.raises(ValueError, match="Incompatible preferred_machine_type"):
        build_instance_flexibility_policy(
            gpu_type="nvidia-l4",
            gpu_count=1,
            preferred_machine_type="g4-standard-48",
            use_spot_gpus=False,
        )
    # Also rejects a known machine shape whose GPU count disagrees with gpu_count
    with pytest.raises(ValueError, match="2 GPU\\(s\\)"):
        build_instance_flexibility_policy(
            gpu_type="nvidia-l4",
            gpu_count=1,
            preferred_machine_type="g2-standard-24",
            use_spot_gpus=False,
        )

    # 2. #755: gpu_type="auto" with explicit machine_type="g2-standard-12" honors G2/L4
    #    even when higher-ranked G4 (RTX PRO 6000) quota is abundant in the region
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {"metric": "NVIDIA_RTX_PRO_6000_GPUS", "limit": 8.0, "usage": 0.0},
                {"metric": "NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
            ]
        },
    )
    sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "jobs/parabricks-run-pb-1122334455",
            "status": {"state": "SCHEDULED"},
        },
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=sess,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        res = _submit_cloud_batch_job_sync(
            project_id="sample-gcp-project",
            region="us-central1",
            run_id="pb-1122334455",
            bucket_name="sample-gcp-project-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            gpu_count=1,
            machine_type="g2-standard-12",
            use_spot_gpus=False,
            dataset_info={
                "dataset_id": "custom_ds",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
    br = res["batch_result"]
    assert br["created_in_gcp"] is True
    assert br["gpu_type"] == "nvidia-l4"
    assert br["gpu_selection_mode"] == "inferred_from_machine_type"
    assert br["boot_disk_type"] == "pd-balanced"
    payload = sess.post.call_args.kwargs["json"]
    alloc = payload["allocationPolicy"]
    flex = alloc["instanceFlexibilityPolicy"]["instanceSelections"]
    assert flex["primary-gpu-tier"]["machineTypes"][0] == "g2-standard-12"
    assert "g4-standard-48" not in flex["primary-gpu-tier"]["machineTypes"]
    task_spec = payload["taskGroups"][0]["taskSpec"]
    assert task_spec["computeResource"] == {
        "cpuMilli": 8000,
        "memoryMib": 30720,
    }
    pbrun_cmd = task_spec["runnables"][1]["container"]["commands"][1]
    assert "--low-memory" in pbrun_cmd

    # 3. High-level tool rejects non-GPU machine_type and explicit gpu_type/machine_type mismatch
    bad_prefix = await deploy_and_run_parabricks_pipeline(
        dataset_path_or_id="gs://customer-bucket/s1_R1.fq.gz",
        gpu_type="auto",
        machine_type="e2-standard-8",
        region="us-central1",
    )
    assert bad_prefix["valid"] is False
    assert bad_prefix["status"] == "error"
    assert "does not match any supported Parabricks GPU family" in bad_prefix["error"]

    mismatch_res = await deploy_and_run_parabricks_pipeline(
        dataset_path_or_id="gs://customer-bucket/s1_R1.fq.gz",
        gpu_type="nvidia-rtx-pro-6000",
        machine_type="g2-standard-12",
        region="us-central1",
    )
    assert mismatch_res["valid"] is False
    assert mismatch_res["status"] == "error"
    assert "Incompatible machine_type" in mismatch_res["error"]


@pytest.mark.asyncio
async def test_vcf_uppercase_gene_and_metadata_info_tags_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify uppercase VCF GENE/RSID/TOP_MODALITY tags are preserved and sentinels filtered."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")

    # 1. Bundled parabricks_called_variants.vcf preserves uppercase GENE=... on all 5 variants
    pb_vcf = (SAMPLES_DIR / "parabricks_called_variants.vcf").read_text(
        encoding="utf-8"
    )
    pb_parsed = await parse_and_score_alphagenome_output(pb_vcf, phred_threshold=0.0)
    assert pb_parsed["total_parsed"] == 5
    pb_genes = {v["variant_id"]: v["gene_symbol"] for v in pb_parsed["variants"]}
    assert pb_genes == {
        "chr10:94781859:G>A": "CYP2C19",
        "chr15:42387805:C>G": "CAPN3",
        "chr1:109274968:G>T": "SORT1",
        "chr11:5227002:T>A": "HBB",
        "chr11:116837648:G>A": "APOA1",
    }

    # 2. Bundled sample_alphagenome_variants.vcf preserves uppercase GENE=... on all 3 variants
    sample_vcf = (SAMPLES_DIR / "sample_alphagenome_variants.vcf").read_text(
        encoding="utf-8"
    )
    sample_parsed = await parse_and_score_alphagenome_output(
        sample_vcf, phred_threshold=0.0
    )
    assert sample_parsed["total_parsed"] == 3
    sample_genes = {
        v["variant_id"]: v["gene_symbol"] for v in sample_parsed["variants"]
    }
    assert sample_genes == {
        "chr10:94781859:G>A": "CYP2C19",
        "chr1:109274968:G>T": "SORT1",
        "chr11:5227002:T>A": "HBB",
    }

    # 3. Direct bundled VCF panel scoring in deploy_and_run_parabricks_pipeline preserves gene_symbol
    direct = await deploy_and_run_parabricks_pipeline(
        dataset_path_or_id="cardio_pharmacogenomics_grch38_sample",
    )
    assert direct["status"] == "COMPLETED_DIRECT_VCF_PANEL_SCORING"
    direct_genes = {
        v["variant_id"]: v["gene_symbol"]
        for v in direct["alphagenome_avi_results"]["variants"]
    }
    assert direct_genes["chr10:94781859:G>A"] == "CYP2C19"
    assert direct_genes["chr1:109274968:G>T"] == "SORT1"
    assert direct_genes["chr11:5227002:T>A"] == "HBB"

    # 4. Missing-value sentinels (., NA) on GENE/RSID/TOP_MODALITY become None/fallback,
    #    and uppercase TSV headers (CHR, GENE_SYMBOL, RSID) normalize cleanly
    sentinel_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr10\t94781859\t.\tG\tA\t99\tPASS\tGENE=.;RSID=NA;TOP_MODALITY=.;AVI_PHRED=29.0\n"
        "chr11\t5227002\t.\tT\tA\t99\tPASS\tGENE_SYMBOL=HBB;RSID=rs334;AVI_PHRED=26.8\n"
    )
    sent_parsed = await parse_and_score_alphagenome_output(
        sentinel_vcf, phred_threshold=0.0
    )
    by_vid = {v["variant_id"]: v for v in sent_parsed["variants"]}
    assert by_vid["chr10:94781859:G>A"]["gene_symbol"] is None
    assert by_vid["chr10:94781859:G>A"]["rsid"] is None
    assert by_vid["chr10:94781859:G>A"]["top_modality"] == "UNSPECIFIED"
    assert by_vid["chr11:5227002:T>A"]["gene_symbol"] == "HBB"
    assert by_vid["chr11:5227002:T>A"]["rsid"] == "rs334"

    upper_tsv = (
        "CHR\tPOS\tREF\tALT\tGENE_SYMBOL\tRSID\tTOP_MODALITY\tAVI_PHRED\n"
        "chr1\t109274968\tG\tT\tSORT1\trs12740374\tMAX_ABS_RNA_SEQ\t28.4\n"
    )
    tsv_parsed = await parse_and_score_alphagenome_output(
        upper_tsv, phred_threshold=0.0
    )
    assert tsv_parsed["total_parsed"] == 1
    assert tsv_parsed["variants"][0]["variant_id"] == "chr1:109274968:G>T"
    assert tsv_parsed["variants"][0]["gene_symbol"] == "SORT1"
    assert tsv_parsed["variants"][0]["rsid"] == "rs12740374"
    assert tsv_parsed["variants"][0]["top_modality"] == "MAX_ABS_RNA_SEQ"


@pytest.mark.asyncio
async def test_status_polling_respects_active_and_failed_batch_states_even_when_vcf_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Patchset 20 fix: neither single-sample nor cohort polling reports COMPLETED while RUNNING or FAILED."""
    from app.tools.parabricks_pipeline import (
        check_parabricks_batch_job_status,
        check_parabricks_pipeline_status,
    )
    from app.tools.parabricks_state import _LOCAL_TEST_RUN_REGISTRY

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-gcp-project")
    sample_vcf = (SAMPLES_DIR / "parabricks_called_variants.vcf").read_text(
        encoding="utf-8"
    )

    single_rid = "pb-a0b1c2d3e4"
    _LOCAL_TEST_RUN_REGISTRY[single_rid] = {
        "run_id": single_rid,
        "mode": "single_sample_batch",
        "project_id": "sample-gcp-project",
        "region": "us-central1",
        "batch_job_id": f"parabricks-run-{single_rid}",
        "bucket_name": "sample-gcp-project-alphagenome-outputs",
        "run_prefix": f"runs/{single_rid}",
        "run_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{single_rid}",
        "report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{single_rid}/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{single_rid}/alphagenome_atlas_report.md",
        "html_report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{single_rid}/alphagenome_atlas_report.html",
        "html_browser_url": f"https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/{single_rid}/alphagenome_atlas_report.html",
        "gpu_type": "nvidia-l4",
        "caller_meta": {"caller_option": "deepvariant", "display_name": "DeepVariant"},
        "dataset_name": "single_sample_test",
    }

    # 1. Single-sample: RUNNING with non-empty VCF in GCS waits (never reports COMPLETED)
    mock_upload = MagicMock(return_value=[])
    with (
        patch(
            "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
            return_value={"batch_state": "RUNNING", "gcs_objects": []},
        ),
        patch(
            "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
            return_value=sample_vcf,
        ),
        patch(
            "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
            mock_upload,
        ),
    ):
        running_single = await check_parabricks_pipeline_status(run_id=single_rid)
    assert running_single["pipeline_stage"] == "RUNNING"
    assert (
        running_single["alphagenome_avi_results"]["status"]
        == "AWAITING_BATCH_JOB_COMPLETION"
    )
    mock_upload.assert_not_called()

    # 2. Single-sample: FAILED/CANCELLED with VCF in GCS reports terminal failure + partial status
    for fail_state in ("FAILED", "CANCELLED"):
        with (
            patch(
                "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
                return_value={"batch_state": fail_state, "gcs_objects": []},
            ),
            patch(
                "app.tools.parabricks_pipeline._read_gcs_text_if_present_sync",
                side_effect=[sample_vcf, None],
            ),
            patch(
                "app.tools.parabricks_pipeline._score_unannotated_variants_via_atlas",
                new=AsyncMock(side_effect=lambda vs: vs),
            ),
            patch(
                "app.tools.parabricks_pipeline._upload_completed_report_artifacts_sync",
                return_value=[],
            ),
        ):
            failed_single = await check_parabricks_pipeline_status(run_id=single_rid)
        assert failed_single["pipeline_stage"] == fail_state
        assert (
            failed_single["alphagenome_avi_results"]["status"]
            == "PARTIAL_RESULTS_BATCH_JOB_FAILED"
        )
        assert fail_state in failed_single["error"]
        assert fail_state in failed_single["alphagenome_avi_results"]["error"]

    # 3. Cohort: RUNNING waits even when expected_samples == 1, all VCFs exist, or joint_vcf mode
    for idx, (task_cnt, src_mode, uris) in enumerate(
        [
            (
                1,
                "aggregated_per_sample_vcfs",
                [
                    "gs://sample-gcp-project-alphagenome-outputs/runs/pb-c1/samples/s1/called_variants.vcf"
                ],
            ),
            (
                2,
                "aggregated_per_sample_vcfs",
                [
                    "gs://sample-gcp-project-alphagenome-outputs/runs/pb-c2/samples/s1/called_variants.vcf",
                    "gs://sample-gcp-project-alphagenome-outputs/runs/pb-c2/samples/s2/called_variants.vcf",
                ],
            ),
            (2, "joint_vcf", []),
        ]
    ):
        cohort_rid = f"pb-c0c0c0c00{idx}"
        cohort_bid = f"parabricks-cohort-{cohort_rid}"
        _LOCAL_TEST_RUN_REGISTRY[cohort_rid] = {
            "run_id": cohort_rid,
            "mode": "cohort_batch",
            "project_id": "sample-gcp-project",
            "region": "us-central1",
            "batch_job_id": cohort_bid,
            "bucket_name": "sample-gcp-project-alphagenome-outputs",
            "run_prefix": f"runs/{cohort_rid}",
            "run_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{cohort_rid}",
            "report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{cohort_rid}/cohort_alphagenome_atlas_report.json",
            "markdown_report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{cohort_rid}/cohort_alphagenome_atlas_report.md",
            "html_report_gcs_uri": f"gs://sample-gcp-project-alphagenome-outputs/runs/{cohort_rid}/cohort_alphagenome_atlas_report.html",
            "html_browser_url": f"https://storage.cloud.google.com/sample-gcp-project-alphagenome-outputs/runs/{cohort_rid}/cohort_alphagenome_atlas_report.html",
            "gpu_type": "nvidia-l4",
            "caller_meta": {
                "caller_option": "deepvariant",
                "display_name": "DeepVariant",
            },
            "dataset_name": "cohort_running_guard_test",
            "task_count": task_cnt,
        }
        with (
            patch(
                "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
                return_value={"batch_state": "RUNNING", "gcs_objects": []},
            ),
            patch(
                "app.tools.parabricks_pipeline._read_cohort_vcfs_if_present_sync",
                return_value={
                    "raw_vcf": sample_vcf,
                    "source_mode": src_mode,
                    "sample_vcf_uris": uris,
                    "carrier_counts": {},
                },
            ),
        ):
            running_cohort = await check_parabricks_batch_job_status(
                batch_job_id=cohort_bid
            )
        assert running_cohort["pipeline_stage"] == "RUNNING"
        assert (
            running_cohort["alphagenome_avi_results"]["status"]
            == "AWAITING_BATCH_JOB_COMPLETION"
        )
