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

"""Adversarial security regression tests verifying unified Cloud Batch isolation, multi-turn cleanup, and hygiene."""

import gzip
import importlib
import json
import pathlib
import struct
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types
from pydantic import ValidationError

from app.agent import MAX_INJECTED_UPLOAD_CHARS, _inject_uploaded_artifacts
from app.app_utils.typing import Feedback
from app.tools.gcs_bucket import (
    MAX_GCS_DOWNLOAD_BYTES,
    _download_gcs_blob_bytes_sync,
    _safe_gunzip_bytes,
    import_alphagenome_from_gcs,
    list_alphagenome_bucket_files,
)
from app.tools.parabricks_pipeline import (
    BUILT_IN_SAMPLE_DATASETS,
    DEFAULT_GRCH38_REF_GCS_URI,
    DEFAULT_PARABRICKS_IMAGE,
    PARABRICKS_CALLER_OPTIONS,
    UNIFORM_RUN_NOT_FOUND_ERROR,
    _delete_live_batch_and_storage_sync,
    _inspect_cloud_batch_job_sync,
    _inspect_gpu_quotas_sync,
    _resolve_project_id,
    _submit_cloud_batch_job_sync,
    _use_tool_context_state,
    check_gpu_quota_and_recommend_config,
    check_parabricks_batch_job_status,
    check_parabricks_pipeline_status,
    confirm_and_delete_parabricks_resources,
    deploy_and_run_parabricks_pipeline,
    list_parabricks_datasets,
    preview_parabricks_resource_cleanup,
    register_custom_parabricks_dataset,
    submit_parabricks_cohort_batch_job,
)

AGENT_ROOT = pathlib.Path(__file__).resolve().parents[2]


@dataclass
class FakeToolContext:
    """Lightweight ADK ToolContext double mirroring `user_id`, `invocation_id`, and `state`."""

    user_id: str
    invocation_id: str
    state: dict[str, Any] = field(default_factory=dict)

    def next_turn(self, new_invocation_id: str) -> "FakeToolContext":
        return FakeToolContext(
            user_id=self.user_id,
            invocation_id=new_invocation_id,
            state=self.state,
        )


def _mock_live_batch_result(run_suffix: str = "a1b2c3d4e5") -> dict[str, Any]:
    rid = f"pb-{run_suffix}"
    return {
        "batch_result": {
            "batch_job_id": f"parabricks-run-{rid}",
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
            f"gs://example-alphagenome-outputs/runs/{rid}/job_spec.json",
        ],
        "job_spec_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/job_spec.json",
        "bam_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/fq2bam_output.bam",
        "vcf_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/parabricks_called_variants.vcf",
        "report_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.json",
        "markdown_report_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.md",
        "html_report_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.html",
        "html_browser_url": f"https://storage.cloud.google.com/example-alphagenome-outputs/runs/{rid}/alphagenome_atlas_report.html",
        "run_gcs_uri": f"gs://example-alphagenome-outputs/runs/{rid}",
    }


# ---------------------------------------------------------------------------
# 1. C-1 (CWE-22 / CWE-918): Path Traversal & Synthetic Run Record Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malicious_run_id",
    [
        "/../critical-job",
        "/../../../../global/firewalls/deny-rule",
        "pb-a1b2c3d4e5/../other-job",
        "pb-a1b2c3d4e5?alt=media",
        "pb-a1b2c3d4e5#fragment",
        "pb-a1b2c3d4e5%2f..%2fcritical",
        "PB-A1B2C3D4E5",
        "pb-zzzzzzzzzz",
        "*",
    ],
)
async def test_c1_path_traversal_run_ids_blocked_across_all_tools(
    malicious_run_id: str,
) -> None:
    with patch("app.tools.parabricks_batch._get_compute_authed_session") as mock_sess:
        p_res = await preview_parabricks_resource_cleanup(
            run_id=malicious_run_id,
            cleanup_option="keep_storage_delete_compute",
        )
        assert p_res["status"] == "error"
        assert p_res.get("valid") is False

        c_res = await confirm_and_delete_parabricks_resources(
            run_id=malicious_run_id,
            cleanup_option="keep_storage_delete_compute",
            confirmation_token="CONFIRM-KEEP-STORAGE-fake",
            user_confirmed=True,
        )
        assert c_res["status"] == "error"
        assert "expected_token" not in c_res
        assert "required_confirmation_token" not in c_res

        s_res = await check_parabricks_pipeline_status(run_id=malicious_run_id)
        assert s_res["status"] == "error"
        assert s_res["found"] is False

        b_res = await check_parabricks_batch_job_status(batch_job_id=malicious_run_id)
        assert b_res["status"] == "error"
        assert b_res["found"] is False

        mock_sess.assert_not_called()


@pytest.mark.asyncio
async def test_c1_unknown_valid_run_id_never_fabricates_synthetic_record() -> None:
    with patch("app.tools.parabricks_batch._get_compute_authed_session") as mock_sess:
        p_res = await preview_parabricks_resource_cleanup(
            run_id="pb-0123456789",
            cleanup_option="keep_storage_delete_compute",
        )
        assert p_res["status"] == "error"
        assert p_res["error"] == UNIFORM_RUN_NOT_FOUND_ERROR

        c_res = await confirm_and_delete_parabricks_resources(
            run_id="pb-0123456789",
            cleanup_option="keep_storage_delete_compute",
            confirmation_token="CONFIRM-KEEP-STORAGE-anything",
            user_confirmed=True,
        )
        assert c_res["status"] == "error"
        assert c_res["error"] == UNIFORM_RUN_NOT_FOUND_ERROR
        mock_sess.assert_not_called()


@pytest.mark.asyncio
async def test_c1_region_zone_gpu_machine_traversal_blocked_and_valid_regions_pass() -> (
    None
):
    bad_zone = await deploy_and_run_parabricks_pipeline(
        region="us-central1",
        zone="us-central1/../../global/firewalls/allow-ssh",
    )
    assert bad_zone["status"] == "error"

    mismatch_zone = await deploy_and_run_parabricks_pipeline(
        region="us-central1",
        zone="europe-west4-a",
    )
    assert mismatch_zone["status"] == "error"

    bad_gpu = await deploy_and_run_parabricks_pipeline(
        gpu_type="nvidia-rtx-pro-6000/../../zones"
    )
    assert bad_gpu["status"] == "error"

    bad_mtype = await deploy_and_run_parabricks_pipeline(
        machine_type="g4-standard-48/../foo"
    )
    assert bad_mtype["status"] == "error"

    bad_quota = await check_gpu_quota_and_recommend_config(
        regions=["us-central1", "us-east1/../../global/networks"]
    )
    assert bad_quota["status"] == "error"

    mock_http = MagicMock()
    mock_http.get.return_value = MagicMock(status_code=200, json=lambda: {"quotas": []})
    with patch(
        "app.tools.parabricks_batch._get_compute_authed_session",
        return_value=mock_http,
    ):
        ok_quota = await check_gpu_quota_and_recommend_config(
            regions=[
                "us-central1",
                "europe-west4",
                "northamerica-northeast1",
                "australia-southeast2",
            ]
        )
    assert ok_quota["project_id"] == "example-project"
    assert len(ok_quota["regional_gpu_quotas"]) == 4
    # Modern G4, A3, and G2 tiers are checked instead of legacy N1/A2
    gpu_types_checked = [
        g["gpu_type"] for g in ok_quota["regional_gpu_quotas"][0]["gpu_options"]
    ]
    assert gpu_types_checked == ["nvidia-rtx-pro-6000", "nvidia-h100-80gb", "nvidia-l4"]


def test_c1_low_level_sync_helpers_enforce_validators_directly() -> None:
    with pytest.raises(ValueError):
        _inspect_gpu_quotas_sync("example-project", ["us-central1/../bad"], 1)

    with pytest.raises(ValueError):
        _delete_live_batch_and_storage_sync(
            "example-project",
            "us-central1",
            "parabricks-run-pb-a1b2c3d4e5",
            "example-alphagenome-outputs",
            "runs/../../secret",
            True,
        )

    with pytest.raises(ValueError):
        _inspect_cloud_batch_job_sync(
            "example-project",
            "us-central1",
            "parabricks-cohort-pb-a1b2c3d4e5/../../other",
        )


# ---------------------------------------------------------------------------
# 2. C-2 (CWE-841 / CWE-285): Turn-Bound Ask-Twice Gate & Per-User Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c2a_single_turn_bypass_blocked_without_burning_token_and_multi_turn_succeeds() -> (
    None
):
    alice_t0 = FakeToolContext(user_id="alice@example.org", invocation_id="inv-turn-0")

    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=_mock_live_batch_result(),
    ):
        launch = await deploy_and_run_parabricks_pipeline(tool_context=alice_t0)

    for opt in launch["post_report_cleanup_options"]["options"]:
        assert "confirmation_token" not in opt

    run_id = launch["run_id"]

    alice_t1 = alice_t0.next_turn("inv-turn-1")
    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value={
            "batch_job_id": f"parabricks-run-{run_id}",
            "region": "us-central1",
            "batch_state": "SUCCEEDED",
            "task_counts": {"SUCCEEDED": 1},
            "gcs_objects": [],
        },
    ):
        preview = await preview_parabricks_resource_cleanup(
            run_id=run_id,
            cleanup_option="delete_all_resources",
            tool_context=alice_t1,
        )
    step1_token = preview["required_confirmation_token"]
    assert step1_token.startswith("CONFIRM-OUTPUT-ASK1-")

    same_turn_attempt = await confirm_and_delete_parabricks_resources(
        run_id=run_id,
        cleanup_option="delete_all_resources",
        confirmation_token=step1_token,
        user_confirmed=True,
        second_confirmation_verified=True,
        tool_context=alice_t1,
    )
    assert same_turn_attempt["status"] == "BLOCKED_SAME_TURN_CONFIRMATION_NOT_ALLOWED"

    alice_t2 = alice_t1.next_turn("inv-turn-2")
    ask1_res = await confirm_and_delete_parabricks_resources(
        run_id=run_id,
        cleanup_option="delete_all_resources",
        confirmation_token=step1_token,
        user_confirmed=True,
        second_confirmation_verified=True,
        tool_context=alice_t2,
    )
    assert "AWAITING_SECOND_FINAL_USER_CONFIRMATION" in ask1_res["status"]
    step2_token = ask1_res["required_second_confirmation_token"]
    assert step2_token.startswith("FINAL-OUTPUT-ASK2-")
    assert step2_token != step1_token

    same_turn_ask2 = await confirm_and_delete_parabricks_resources(
        run_id=run_id,
        cleanup_option="delete_all_resources",
        confirmation_token=step2_token,
        user_confirmed=True,
        second_confirmation_verified=True,
        tool_context=alice_t2,
    )
    assert same_turn_ask2["status"] == "BLOCKED_SAME_TURN_CONFIRMATION_NOT_ALLOWED"

    alice_t3 = alice_t2.next_turn("inv-turn-3")
    with patch(
        "app.tools.parabricks_pipeline._delete_live_batch_and_storage_sync",
        return_value={
            "deleted_items": [
                f"CANCELLED/DELETED Cloud Batch job `parabricks-run-{run_id}`",
                "DELETED 4 generated output objects",
            ],
            "retained_items": ["PROTECTED (IMMUTABLE)"],
        },
    ) as mock_del:
        final_res = await confirm_and_delete_parabricks_resources(
            run_id=run_id,
            cleanup_option="delete_all_resources",
            confirmation_token=step2_token,
            user_confirmed=True,
            second_confirmation_verified=True,
            tool_context=alice_t3,
        )
        mock_del.assert_called_once()
    assert final_res["status"] == "CLEANUP_COMPLETED_VERIFIED"
    assert (
        final_res["final_resource_state"]
        == "COMPUTE_AND_GENERATED_OUTPUTS_DELETED_INPUTS_PROTECTED"
    )
    assert final_res["confirmation_token_verified"] is True

    alice_t4 = alice_t3.next_turn("inv-turn-4")
    replay_res = await confirm_and_delete_parabricks_resources(
        run_id=run_id,
        cleanup_option="delete_all_resources",
        confirmation_token=step2_token,
        user_confirmed=True,
        second_confirmation_verified=True,
        tool_context=alice_t4,
    )
    assert replay_res["status"] == "BLOCKED_NO_ACTIVE_PREVIEW"


@pytest.mark.asyncio
async def test_c2b_cross_user_isolation_and_no_existence_oracle_and_prod_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice_ctx = FakeToolContext(user_id="alice@example.org", invocation_id="alice-1")
    bob_ctx = FakeToolContext(user_id="bob@example.org", invocation_id="bob-1")

    await register_custom_parabricks_dataset(
        dataset_id="alice_secret_panel",
        fastq_r1_uri="gs://alice-private-genomics/r1.fq.gz",
        tool_context=alice_ctx,
    )
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=_mock_live_batch_result(),
    ):
        alice_run = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="alice_secret_panel",
            tool_context=alice_ctx,
        )
    alice_run_id = alice_run["run_id"]

    bob_catalog = await list_parabricks_datasets(
        include_custom=True, tool_context=bob_ctx
    )
    assert bob_catalog["total_custom_datasets"] == 0
    assert bob_catalog["custom_user_datasets"] == []

    bob_latest = await preview_parabricks_resource_cleanup(
        run_id="latest",
        tool_context=bob_ctx,
    )
    bob_explicit = await preview_parabricks_resource_cleanup(
        run_id=alice_run_id,
        tool_context=bob_ctx,
    )
    bob_nonexistent = await preview_parabricks_resource_cleanup(
        run_id="pb-deadbeef99",
        tool_context=bob_ctx,
    )
    assert bob_latest == bob_explicit == bob_nonexistent
    assert bob_explicit["error"] == UNIFORM_RUN_NOT_FOUND_ERROR

    monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "1234567890")
    with pytest.raises(PermissionError):
        await list_parabricks_datasets(include_custom=True, tool_context=None)


@pytest.mark.asyncio
async def test_c2c_non_ascii_user_id_and_empty_whitespace_user_id_fail_closed() -> None:
    shared_state: dict[str, Any] = {}
    jose_t0 = FakeToolContext(
        user_id="josé@example.org",
        invocation_id="jose-turn-0",
        state=shared_state,
    )
    muller_t0 = FakeToolContext(
        user_id="müller@example.org",
        invocation_id="muller-turn-0",
        state=shared_state,
    )
    ascii_jose_t0 = FakeToolContext(
        user_id="jose@example.org",
        invocation_id="ascii-jose-0",
        state=shared_state,
    )

    reg_jose = await register_custom_parabricks_dataset(
        dataset_id="jose_panel",
        fastq_r1_uri="gs://jose-genomics/r1.fq.gz",
        tool_context=jose_t0,
    )
    assert reg_jose["status"] == "REGISTERED"

    reg_muller = await register_custom_parabricks_dataset(
        dataset_id="muller_panel",
        fastq_r1_uri="gs://muller-genomics/r1.fq.gz",
        tool_context=muller_t0,
    )
    assert reg_muller["status"] == "REGISTERED"

    jose_cat = await list_parabricks_datasets(include_custom=True, tool_context=jose_t0)
    assert [d["dataset_id"] for d in jose_cat["custom_user_datasets"]] == ["jose_panel"]

    muller_cat = await list_parabricks_datasets(
        include_custom=True, tool_context=muller_t0
    )
    assert [d["dataset_id"] for d in muller_cat["custom_user_datasets"]] == [
        "muller_panel"
    ]

    ascii_jose_cat = await list_parabricks_datasets(
        include_custom=True, tool_context=ascii_jose_t0
    )
    assert ascii_jose_cat["custom_user_datasets"] == []

    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync",
        return_value=_mock_live_batch_result("fedcba9876"),
    ):
        jose_launch = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="jose_panel",
            tool_context=jose_t0,
        )
    jose_run_id = jose_launch["run_id"]

    jose_t1 = jose_t0.next_turn("jose-turn-1")
    with patch(
        "app.tools.parabricks_pipeline._inspect_cloud_batch_job_sync",
        return_value={
            "batch_job_id": f"parabricks-run-{jose_run_id}",
            "region": "us-central1",
            "batch_state": "SUCCEEDED",
            "task_counts": {"SUCCEEDED": 1},
            "gcs_objects": [],
        },
    ):
        jose_prev = await preview_parabricks_resource_cleanup(
            run_id=jose_run_id,
            cleanup_option="keep_storage_delete_compute",
            tool_context=jose_t1,
        )
    assert jose_prev["required_confirmation_token"].startswith("CONFIRM-KEEP-STORAGE-")

    ascii_prev = await preview_parabricks_resource_cleanup(
        run_id=jose_run_id,
        cleanup_option="keep_storage_delete_compute",
        tool_context=ascii_jose_t0,
    )
    assert ascii_prev["status"] == "error"
    assert ascii_prev["error"] == UNIFORM_RUN_NOT_FOUND_ERROR

    jose_t2 = jose_t1.next_turn("jose-turn-2")
    with patch(
        "app.tools.parabricks_pipeline._delete_live_batch_and_storage_sync",
        return_value={
            "deleted_items": ["DELETED Cloud Batch job"],
            "retained_items": ["PROTECTED"],
        },
    ):
        jose_del = await confirm_and_delete_parabricks_resources(
            run_id=jose_run_id,
            cleanup_option="keep_storage_delete_compute",
            confirmation_token=jose_prev["required_confirmation_token"],
            user_confirmed=True,
            tool_context=jose_t2,
        )
    assert jose_del["status"] == "CLEANUP_COMPLETED_VERIFIED"

    for bad_uid in ("", "   "):
        bad_ctx = FakeToolContext(user_id=bad_uid, invocation_id="inv-empty")
        with pytest.raises(PermissionError, match="user_id"):
            _use_tool_context_state(bad_ctx)

        with patch(
            "app.tools.parabricks_batch._get_compute_authed_session"
        ) as mock_sess:
            for coro in (
                list_parabricks_datasets(include_custom=False, tool_context=bad_ctx),
                list_parabricks_datasets(include_custom=True, tool_context=bad_ctx),
                register_custom_parabricks_dataset(
                    dataset_id="d1",
                    fastq_r1_uri="gs://bkt/r1.fq.gz",
                    tool_context=bad_ctx,
                ),
                deploy_and_run_parabricks_pipeline(tool_context=bad_ctx),
                check_parabricks_pipeline_status(tool_context=bad_ctx),
                submit_parabricks_cohort_batch_job(tool_context=bad_ctx),
                check_parabricks_batch_job_status(
                    batch_job_id="latest", tool_context=bad_ctx
                ),
                preview_parabricks_resource_cleanup(
                    run_id="latest", tool_context=bad_ctx
                ),
                confirm_and_delete_parabricks_resources(
                    run_id="latest",
                    cleanup_option="keep_storage_delete_compute",
                    confirmation_token="tok",
                    user_confirmed=True,
                    tool_context=bad_ctx,
                ),
            ):
                err_out = await coro
                assert err_out["status"] == "error"
                assert err_out["valid"] is False
            mock_sess.assert_not_called()


# ---------------------------------------------------------------------------
# 3. C-3: Least-Privilege Terraform & Unified Cloud Batch API Schema Invariants
# ---------------------------------------------------------------------------


def test_c3_terraform_least_privilege_iam_drops_raw_gce_instance_admin() -> None:
    main_tf = (AGENT_ROOT / "terraform" / "main.tf").read_text(encoding="utf-8")

    # Over-privileged roles must be completely absent (including raw GCE instanceAdmin)
    assert "roles/compute.admin" not in main_tf
    assert "roles/compute.instanceAdmin.v1" not in main_tf
    assert "agent_identity_compute_and_storage" not in main_tf

    for api in (
        "compute.googleapis.com",
        "batch.googleapis.com",
        "iamcredentials.googleapis.com",
    ):
        assert api in main_tf

    assert 'display_name     = "FASTQ to AlphaGenome Atlas Agent"' in main_tf
    assert 'account_id   = "parabricks-orchestrator-sa"' in main_tf
    assert 'account_id   = "parabricks-worker-sa"' in main_tf
    assert '"roles/batch.jobsEditor"' in main_tf
    assert '"roles/compute.viewer"' in main_tf
    assert '"roles/batch.agentReporter"' in main_tf
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in main_tf
    assert 'role               = "roles/iam.serviceAccountUser"' in main_tf
    assert "${var.project_id}-alphagenome-fastq-outputs" in main_tf
    for forbidden_net_res in (
        "google_compute_network",
        "google_compute_subnetwork",
        "google_compute_router",
        "google_compute_router_nat",
        "roles/compute.networkAdmin",
    ):
        assert forbidden_net_res not in main_tf
    assert "import {" in main_tf
    assert "ignore_changes" in main_tf


def test_c3_network_and_default_bucket_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.tools.parabricks_config import (
        _resolve_output_bucket,
        _resolve_subnet,
        _resolve_vpc_network,
    )

    # 1. Default output bucket uses unique per-agent name when ALPHAGENOME_GCS_BUCKET is unset
    monkeypatch.delenv("ALPHAGENOME_GCS_BUCKET", raising=False)
    assert (
        _resolve_output_bucket("example-project")
        == "example-project-alphagenome-fastq-outputs"
    )

    # 2. Default VPC & subnet fall back to `default`
    monkeypatch.delenv("PARABRICKS_VPC_NETWORK", raising=False)
    monkeypatch.delenv("PARABRICKS_SUBNET", raising=False)
    assert _resolve_vpc_network() == "default"
    assert (
        _resolve_vpc_network("example-project")
        == "projects/example-project/global/networks/default"
    )
    assert _resolve_subnet("us-central1") == "default"
    assert (
        _resolve_subnet("us-central1", "example-project")
        == "projects/example-project/regions/us-central1/subnetworks/default"
    )

    # 3. Short names & {region} placeholder expansion
    monkeypatch.setenv("PARABRICKS_VPC_NETWORK", "custom-vpc")
    monkeypatch.setenv("PARABRICKS_SUBNET", "private-subnet-{region}")
    assert (
        _resolve_vpc_network("example-project")
        == "projects/example-project/global/networks/custom-vpc"
    )
    assert (
        _resolve_subnet("us-east1", "example-project")
        == "projects/example-project/regions/us-east1/subnetworks/private-subnet-us-east1"
    )

    # 4. Full Shared VPC paths (with {region} expansion on subnet)
    monkeypatch.setenv(
        "PARABRICKS_VPC_NETWORK",
        "projects/host-net-proj/global/networks/shared-vpc",
    )
    monkeypatch.setenv(
        "PARABRICKS_SUBNET",
        "projects/host-net-proj/regions/{region}/subnetworks/genomics-{region}",
    )
    assert (
        _resolve_vpc_network("example-project")
        == "projects/host-net-proj/global/networks/shared-vpc"
    )
    assert (
        _resolve_subnet("us-west1", "example-project")
        == "projects/host-net-proj/regions/us-west1/subnetworks/genomics-us-west1"
    )

    # 5. Cross-region mismatch rejected
    monkeypatch.setenv(
        "PARABRICKS_SUBNET",
        "projects/host-net-proj/regions/europe-west4/subnetworks/genomics-eu",
    )
    with pytest.raises(ValueError, match="does not match job region"):
        _resolve_subnet("us-central1", "example-project")

    # 6. Path traversal / invalid syntax rejected
    monkeypatch.setenv("PARABRICKS_VPC_NETWORK", "../evil-vpc")
    with pytest.raises(ValueError, match="Invalid PARABRICKS_VPC_NETWORK"):
        _resolve_vpc_network("example-project")

    monkeypatch.setenv(
        "PARABRICKS_SUBNET",
        "projects/host-net-proj/regions/us-central1/subnetworks/../../evil",
    )
    with pytest.raises(ValueError, match="Invalid PARABRICKS_SUBNET"):
        _resolve_subnet("us-central1", "example-project")


def test_c3_unified_cloud_batch_payload_uses_hyperdisk_flexibility_and_valid_v1_schema() -> (
    None
):
    # 1. Single-sample (`taskCount=1`) G4/A3 job uses Hyperdisk Balanced + Instance Flexibility + regional placement
    single_sess = MagicMock()
    single_sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {"metric": "NVIDIA_RTX_PRO_6000_GPUS", "limit": 2.0, "usage": 0.0}
            ]
        },
    )
    single_sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "projects/example-project/locations/us-central1/jobs/parabricks-run-pb-a1b2c3d4e5",
            "status": {"state": "SCHEDULED"},
        },
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=single_sess,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        single_out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-central1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="nvidia-rtx-pro-6000",
            is_cohort=False,
            dataset_info={
                "dataset_id": "custom",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
    assert single_out["batch_result"]["created_in_gcp"] is True
    assert single_out["batch_result"]["task_count"] == 1
    body = single_sess.post.call_args.kwargs["json"]
    alloc = body["allocationPolicy"]
    assert alloc["location"] == {"allowedLocations": ["regions/us-central1"]}
    assert alloc["serviceAccount"]["email"] == (
        "parabricks-worker-sa@example-project.iam.gserviceaccount.com"
    )
    assert alloc["network"]["networkInterfaces"][0]["noExternalIpAddress"] is True
    assert alloc["instances"][0]["installGpuDrivers"] is True
    assert alloc["instances"][0]["blockProjectSshKeys"] is True
    assert "shieldedVm" not in alloc["instances"][0]["policy"]
    assert alloc["instances"][0]["policy"]["accelerators"] == [
        {"type": "nvidia-rtx-pro-6000", "count": 1}
    ]
    assert alloc["instances"][0]["policy"]["bootDisk"] == {
        "type": "hyperdisk-balanced",
        "sizeGb": 200,
    }
    assert body["taskGroups"][0]["taskCountPerNode"] == 1
    assert body["taskGroups"][0]["taskSpec"]["computeResource"] == {
        "cpuMilli": 32000,
        "memoryMib": 122880,
    }
    selections = alloc["instanceFlexibilityPolicy"]["instanceSelections"]
    assert selections["primary-gpu-tier"]["rank"] == 0
    assert selections["primary-gpu-tier"]["machineTypes"] == ["g4-standard-48"]
    # STANDARD (On-Demand) 1-GPU G4 pool must exclude fractional g4-standard-24 and cross-family A3
    all_single_mts = [m for s in selections.values() for m in s["machineTypes"]]
    assert "g4-standard-24" not in all_single_mts
    assert "a3-highgpu-1g" not in all_single_mts
    runnables = body["taskGroups"][0]["taskSpec"]["runnables"]
    assert len(runnables) == 3
    assert all("container" in r and "script" not in r for r in runnables)
    assert "unset CLOUDSDK_PYTHON;" in runnables[0]["container"]["commands"][1]
    assert DEFAULT_GRCH38_REF_GCS_URI in runnables[0]["container"]["commands"][1]
    assert runnables[1]["container"]["imageUri"] == DEFAULT_PARABRICKS_IMAGE
    assert "--low-memory" not in runnables[1]["container"]["commands"][1]
    assert "unset CLOUDSDK_PYTHON;" in runnables[2]["container"]["commands"][1]

    # 2. Cohort (`taskCount=N`) G2 L4 job uses pd-balanced + G2 flexibility pool
    cohort_sess = MagicMock()
    cohort_sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {"metric": "PREEMPTIBLE_NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0}
            ]
        },
    )
    cohort_sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "jobs/parabricks-cohort-pb-a1b2c3d4e5",
            "status": {"state": "SCHEDULED"},
        },
    )
    fake_pairs = [
        (
            "sample_001",
            "gs://example-alphagenome-outputs/cohorts/c10/sample_001_R1.fq.gz",
            "gs://example-alphagenome-outputs/cohorts/c10/sample_001_R2.fq.gz",
        ),
        (
            "sample_002",
            "gs://example-alphagenome-outputs/cohorts/c10/sample_002_R1.fq.gz",
            "gs://example-alphagenome-outputs/cohorts/c10/sample_002_R2.fq.gz",
        ),
    ]
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=cohort_sess,
        ),
        patch(
            "app.tools.parabricks_batch._discover_cohort_fastq_pairs_sync",
            return_value=fake_pairs,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        batch_out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-central1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="nvidia-l4",
            use_spot_gpus=True,
            is_cohort=True,
            sample_count=10,
            max_parallel_vms=2,
            cohort_gcs_prefix="gs://example-alphagenome-outputs/cohorts/c10",
        )
    assert batch_out["batch_result"]["created_in_gcp"] is True
    assert batch_out["batch_result"]["task_count"] == 2
    c_body = cohort_sess.post.call_args.kwargs["json"]
    c_alloc = c_body["allocationPolicy"]
    assert c_alloc["instances"][0]["policy"]["bootDisk"]["type"] == "pd-balanced"
    assert c_alloc["instances"][0]["policy"]["provisioningModel"] == "SPOT"
    assert c_alloc["instances"][0]["policy"]["accelerators"] == [
        {"type": "nvidia-l4", "count": 1}
    ]
    assert c_body["taskGroups"][0]["taskCountPerNode"] == 1
    assert c_body["taskGroups"][0]["taskSpec"]["computeResource"] == {
        "cpuMilli": 8000,
        "memoryMib": 30720,
    }
    c_mts = [
        m
        for sel in c_alloc["instanceFlexibilityPolicy"]["instanceSelections"].values()
        for m in sel["machineTypes"]
    ]
    assert all(m.startswith("g2-") for m in c_mts)
    c_runnables = c_body["taskGroups"][0]["taskSpec"]["runnables"]
    assert "unset CLOUDSDK_PYTHON;" in c_runnables[0]["container"]["commands"][1]
    assert "--low-memory" in c_runnables[1]["container"]["commands"][1]
    assert "unset CLOUDSDK_PYTHON;" in c_runnables[2]["container"]["commands"][1]


@pytest.mark.asyncio
async def test_cohort_input_guard_zero_gpu_fail_closed_and_direct_vcf_panel_scoring() -> (
    None
):
    # 1. Cloud Batch fails closed (COHORT_INPUTS_NOT_FOUND_IN_GCS) when 0 FASTQs exist in GCS
    empty_cohort_sess = MagicMock()
    empty_cohort_sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {
                    "metric": "PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",
                    "limit": 8.0,
                    "usage": 0.0,
                }
            ]
        },
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=empty_cohort_sess,
        ),
        patch(
            "app.tools.parabricks_batch._discover_cohort_fastq_pairs_sync",
            return_value=[],
        ),
    ):
        no_inputs_res = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="multi_sample_100_paired_fastq_cohort",
            sample_pair_count=100,
        )
    assert no_inputs_res["status"] == "COHORT_INPUTS_NOT_FOUND_IN_GCS"
    assert no_inputs_res["cloud_batch_deployment"]["batch_job_created_in_gcp"] is False
    empty_cohort_sess.post.assert_not_called()

    # 2. Bundled VCF benchmark panels score directly without submitting Cloud Batch jobs
    with patch(
        "app.tools.parabricks_pipeline._submit_cloud_batch_job_sync"
    ) as mock_batch:
        direct_panel = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="splicing_regulatory_grch38_sample",
            caller="deepvariant",
        )
        mock_batch.assert_not_called()
    assert direct_panel["status"] == "COMPLETED_DIRECT_VCF_PANEL_SCORING"
    assert direct_panel["deployment_and_pipeline"]["batch_job_created_in_gcp"] is False
    assert direct_panel["alphagenome_avi_results"]["total_variants_called"] == 5

    # 3. Zero GPU quota fails closed (no CPU fallback) for both single-sample and cohort
    zero_sess = MagicMock()
    zero_sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {"metric": "NVIDIA_RTX_PRO_6000_GPUS", "limit": 0.0, "usage": 0.0}
            ]
        },
    )
    with patch(
        "app.tools.parabricks_batch._get_compute_authed_session",
        return_value=zero_sess,
    ):
        res_single = await deploy_and_run_parabricks_pipeline(
            dataset_path_or_id="gs://customer-bucket/patient_99_R1.fq.gz",
            caller="deepvariant",
        )
        res_cohort = await submit_parabricks_cohort_batch_job(
            cohort_gcs_prefix_or_id="gs://customer-bucket/cohort_custom",
            sample_pair_count=10,
            use_spot_gpus=False,
        )
    assert res_single["status"] == "QUOTA_OR_STOCKOUT_BLOCKED"
    assert res_single["deployment_and_pipeline"]["batch_job_created_in_gcp"] is False
    assert res_cohort["status"] == "QUOTA_OR_STOCKOUT_BLOCKED"
    assert res_cohort["cloud_batch_deployment"]["batch_job_created_in_gcp"] is False
    zero_sess.post.assert_not_called()


# ---------------------------------------------------------------------------
# 4. GCS Path Traversal, Agent Logs Misconfiguration, & Bounded Download / Gzip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_uri",
    [
        "gs://example-project-alphagenome-fastq-to-atlas-agent-logs/app/other_user/file.vcf",
        "gs://customer-bucket/runs/../../etc/passwd",
        "gs://customer-bucket/runs/%2e%2e/%2e%2e/etc/passwd",
        "gs://customer-bucket/runs/file.vcf?alt=media",
    ],
)
async def test_c4_gcs_path_traversal_and_logs_bucket_guard(
    forbidden_uri: str,
) -> None:
    list_res = await list_alphagenome_bucket_files(forbidden_uri)
    assert list_res.get("valid") is False or list_res.get("status") == "error"

    imp_res = await import_alphagenome_from_gcs(forbidden_uri)
    assert imp_res.get("valid") is False or imp_res.get("status") == "error"


@pytest.mark.asyncio
async def test_c4a_gzip_bomb_and_oversized_blob_rejected_in_bounded_memory() -> None:
    bomb_compressed = gzip.compress(b"0" * (2 * 1024 * 1024), compresslevel=9)
    assert len(bomb_compressed) < 10_000
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _safe_gunzip_bytes(bomb_compressed, max_decompressed_bytes=512 * 1024)

    member1 = gzip.compress(b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n")
    member2 = gzip.compress(b"chr10\t94781859\trs4244285\tG\tA\n")
    assert _safe_gunzip_bytes(
        member1 + member2, max_decompressed_bytes=1024 * 1024
    ).startswith(b"##fileformat=VCFv4.2")

    with (
        patch("app.tools.gcs_bucket.MAX_DECOMPRESSED_BYTES", 256 * 1024),
        patch(
            "app.tools.gcs_bucket._download_gcs_blob_bytes_sync",
            return_value=bomb_compressed,
        ),
    ):
        res = await import_alphagenome_from_gcs("gs://customer-bucket/runs/bomb.vcf.gz")
    assert res["status"] == "error"
    assert "exceeds maximum allowed size" in res["error"]

    fake_blob = MagicMock()
    fake_blob.size = 100 * 1024 * 1024
    fake_client = MagicMock()
    fake_client.bucket.return_value.blob.return_value = fake_blob
    with patch("google.cloud.storage.Client", return_value=fake_client):
        with pytest.raises(ValueError, match="exceeds maximum allowed import size"):
            _download_gcs_blob_bytes_sync("customer-bucket", "runs/huge.vcf.gz")
    fake_blob.download_as_bytes.assert_not_called()

    valid_blob = MagicMock()
    valid_blob.size = len(bomb_compressed)
    valid_blob.download_as_bytes.return_value = bomb_compressed
    valid_client = MagicMock()
    valid_client.bucket.return_value.blob.return_value = valid_blob
    with patch("google.cloud.storage.Client", return_value=valid_client):
        got_raw = _download_gcs_blob_bytes_sync("customer-bucket", "runs/encoded.vcf")
    valid_blob.download_as_bytes.assert_called_once_with(
        start=0,
        end=MAX_GCS_DOWNLOAD_BYTES,
        raw_download=True,
    )
    assert got_raw == bomb_compressed

    with (
        patch("google.cloud.storage.Client", return_value=valid_client),
        patch("app.tools.gcs_bucket.MAX_DECOMPRESSED_BYTES", 256 * 1024),
    ):
        ce_res = await import_alphagenome_from_gcs(
            "gs://customer-bucket/runs/encoded.vcf"
        )
    assert ce_res["status"] == "error"
    assert "exceeds maximum allowed size" in ce_res["error"]


@pytest.mark.asyncio
async def test_c4_upload_artifact_traversal_blocked_and_text_capped() -> None:
    huge_text = ("A" * (MAX_INJECTED_UPLOAD_CHARS + 5000)).encode("utf-8")

    async def fake_load(name: str) -> types.Part:
        return types.Part(
            inline_data=types.Blob(mime_type="text/plain", data=huge_text)
        )

    cb_ctx = MagicMock()
    cb_ctx.load_artifact.side_effect = fake_load

    req = MagicMock()
    req.contents = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=(
                        "<start_of_user_uploaded_file: ../secret.vcf>x<end_of_user_uploaded_file: ../secret.vcf>"
                        "<start_of_user_uploaded_file: sample.vcf>x<end_of_user_uploaded_file: sample.vcf>"
                    )
                )
            ],
        )
    ]
    await _inject_uploaded_artifacts(cb_ctx, req)
    cb_ctx.load_artifact.assert_called_once_with("sample.vcf")
    assert req.contents[0].parts is not None
    injected = req.contents[0].parts[-1].text or ""
    assert "Truncated at" in injected
    assert len(injected) < MAX_INJECTED_UPLOAD_CHARS + 300


# ---------------------------------------------------------------------------
# 5. Identifier Hygiene, Pure 3-Chunk PNG, & Naming / Config Parity
# ---------------------------------------------------------------------------


def test_a1_missing_project_id_fails_closed_without_hardcoded_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with patch("google.auth.default", return_value=(MagicMock(), None)):
        with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
            _resolve_project_id()


def test_b3_architecture_png_is_pure_png_with_zero_metadata_chunks() -> None:
    arch = AGENT_ROOT / "assets" / "architecture.png"
    raw = arch.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"

    pos = 8
    chunk_types: list[str] = []
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8].decode("ascii")
        chunk_types.append(ctype)
        pos += 12 + length

    assert chunk_types == ["IHDR", "IDAT", "IEND"]


@pytest.mark.asyncio
async def test_c5_dockerfile_env_readme_hygiene_and_catalog_integrity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dockerfile = (AGENT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.13-slim" in dockerfile
    assert "uv sync --frozen --no-dev" in dockerfile
    assert "USER appuser" in dockerfile
    assert (AGENT_ROOT / ".gcloudignore").is_file()
    assert (AGENT_ROOT / "uv.lock").is_file()
    assert not (AGENT_ROOT / "LICENSE").exists()
    assert not (AGENT_ROOT / "app" / "sub_agents").exists()

    env_example = (AGENT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "GOOGLE_GENAI_USE_ENTERPRISE=1" in env_example
    assert "GOOGLE_GENAI_USE_VERTEXAI" not in env_example
    assert "GEMINI_PRO_MODEL" not in env_example
    assert "GEMINI_FLASH_MODEL" not in env_example
    assert "ALPHAGENOME_ATLAS_API_BASE" in env_example

    readme = (AGENT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "gemini-4-argon" not in readme.lower()
    assert "hipaa" not in readme.lower()
    assert "gdpr" not in readme.lower()
    assert "a/b/c/f" not in readme
    assert "vertex" not in readme.lower()

    ok_fb = Feedback(score=5, text="x" * 4000)
    assert len(ok_fb.text or "") == 4000
    with pytest.raises(ValidationError):
        Feedback(score=5, text="x" * 4001)

    for ds in BUILT_IN_SAMPLE_DATASETS.values():
        src = str(ds.get("source_archive_url", ""))
        assert src.startswith(
            ("https://s3.amazonaws.com/parabricks.sample/", "samples/")
        )
        assert not str(ds.get("fastq_r1", "")).startswith("gs://")
        assert not str(ds.get("fastq_r2", "")).startswith("gs://")

    catalog_json = json.loads(
        (AGENT_ROOT / "samples" / "parabricks_datasets_catalog.json").read_text(
            encoding="utf-8"
        )
    )
    for item in catalog_json["built_in_datasets"]:
        assert str(item["source_archive_url"]).startswith(
            ("https://s3.amazonaws.com/parabricks.sample/", "samples/")
        )

    with (
        patch("google.auth.default", return_value=(MagicMock(), "example-project")),
        patch("google.cloud.logging.Client", return_value=MagicMock()),
        patch("google.adk.cli.fast_api.get_fast_api_app") as mock_get_app,
    ):
        import app.fast_api_app as fapp

        mock_get_app.return_value = MagicMock()
        monkeypatch.delenv("ENABLE_ADK_WEB_UI", raising=False)
        importlib.reload(fapp)
        assert mock_get_app.call_args.kwargs["web"] is False

        monkeypatch.setenv("ENABLE_ADK_WEB_UI", "true")
        importlib.reload(fapp)
        assert mock_get_app.call_args.kwargs["web"] is True


def test_optional_shielded_instance_template_validation_and_batch_oneof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PARABRICKS_INSTANCE_TEMPLATE uses official Cloud Batch instanceTemplate oneof safely."""
    from app.tools.parabricks_config import _resolve_instance_template

    # Unset -> empty string (inline policy default)
    monkeypatch.delenv("PARABRICKS_INSTANCE_TEMPLATE", raising=False)
    assert _resolve_instance_template("example-project") == ""

    # Bare template name expands to same-project global template URL
    monkeypatch.setenv(
        "PARABRICKS_INSTANCE_TEMPLATE", "alphagenome-parabricks-shielded-l4"
    )
    assert (
        _resolve_instance_template("example-project")
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4"
    )

    # Full same-project global template URL is accepted
    full_tpl = "projects/example-project/global/instanceTemplates/shielded-gpu-v1"
    monkeypatch.setenv("PARABRICKS_INSTANCE_TEMPLATE", full_tpl)
    assert _resolve_instance_template("example-project") == full_tpl

    # Cross-project, regional, or traversal templates are rejected
    for bad in (
        "projects/other-project/global/instanceTemplates/shielded-gpu-v1",
        "projects/example-project/regions/us-central1/instanceTemplates/shielded-gpu-v1",
        "../evil-template",
        "shielded-gpu?alt=media",
    ):
        monkeypatch.setenv("PARABRICKS_INSTANCE_TEMPLATE", bad)
        with pytest.raises(ValueError, match="PARABRICKS_INSTANCE_TEMPLATE"):
            _resolve_instance_template("example-project")

    # End-to-end Cloud Batch payload uses official instanceTemplate oneof (no inline policy/network)
    monkeypatch.setenv(
        "PARABRICKS_INSTANCE_TEMPLATE", "alphagenome-parabricks-shielded-l4"
    )
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [{"metric": "NVIDIA_L4_GPUS", "limit": 2.0, "usage": 0.0}]
        },
    )
    sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "jobs/parabricks-run-pb-a1b2c3d4e5",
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
        out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-central1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="nvidia-l4",
            use_spot_gpus=False,
            dataset_info={
                "dataset_id": "custom_ds",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
    assert out["batch_result"]["created_in_gcp"] is True
    alloc = sess.post.call_args.kwargs["json"]["allocationPolicy"]
    inst0 = alloc["instances"][0]
    assert (
        inst0["instanceTemplate"]
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4"
    )
    assert "policy" not in inst0
    assert inst0["installGpuDrivers"] is True
    assert inst0["blockProjectSshKeys"] is True
    assert "network" not in alloc
    assert (
        alloc["serviceAccount"]["email"]
        == "parabricks-worker-sa@example-project.iam.gserviceaccount.com"
    )
    # instanceFlexibilityPolicy MUST be omitted when instanceTemplate is configured
    assert "instanceFlexibilityPolicy" not in alloc
    assert out["batch_result"]["instance_flexibility_policy"] is None
    assert (
        out["batch_result"]["instance_template"]
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4"
    )

    # With PARABRICKS_INSTANCE_TEMPLATE set to an L4 template and gpu_type="auto",
    # even when G4 and H100 quotas are available in the region, submission MUST pin
    # to nvidia-l4 (L4 computeResource + --low-memory) and omit instanceFlexibilityPolicy.
    monkeypatch.delenv("PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE", raising=False)
    monkeypatch.setenv("PARABRICKS_REGION", "us-east1")
    monkeypatch.setenv(
        "PARABRICKS_INSTANCE_TEMPLATE",
        "alphagenome-parabricks-shielded-l4-{region}-spot",
    )
    sess_auto = MagicMock()
    sess_auto.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "quotas": [
                {
                    "metric": "PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS",
                    "limit": 8.0,
                    "usage": 0.0,
                },
                {
                    "metric": "PREEMPTIBLE_NVIDIA_H100_80GB_GPUS",
                    "limit": 8.0,
                    "usage": 0.0,
                },
                {"metric": "PREEMPTIBLE_NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
            ]
        },
    )
    sess_auto.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "jobs/parabricks-run-pb-b2c3d4e5f6",
            "status": {"state": "SCHEDULED"},
        },
    )
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=sess_auto,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        auto_out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-b2c3d4e5f6",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            use_spot_gpus=True,
            dataset_info={
                "dataset_id": "custom_ds",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
    assert auto_out["batch_result"]["created_in_gcp"] is True
    assert auto_out["batch_result"]["gpu_type"] == "nvidia-l4"
    assert (
        auto_out["batch_result"]["gpu_selection_mode"] == "pinned_to_instance_template"
    )
    assert auto_out["batch_result"]["instance_flexibility_policy"] is None
    auto_payload = sess_auto.post.call_args.kwargs["json"]
    assert "instanceFlexibilityPolicy" not in auto_payload["allocationPolicy"]
    auto_task_spec = auto_payload["taskGroups"][0]["taskSpec"]
    assert auto_task_spec["computeResource"] == {
        "cpuMilli": 8000,
        "memoryMib": 30720,
    }
    pbrun_cmd = auto_task_spec["runnables"][1]["container"]["commands"][1]
    assert "--low-memory" in pbrun_cmd

    # Explicit gpu_type or machine_type conflicting with the template's GPU tier fails fast
    with pytest.raises(
        ValueError, match="conflicts with configured PARABRICKS_INSTANCE_TEMPLATE"
    ):
        _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-b2c3d4e5f6",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="nvidia-rtx-pro-6000",
            use_spot_gpus=True,
        )
    with pytest.raises(
        ValueError, match="conflicts with configured PARABRICKS_INSTANCE_TEMPLATE"
    ):
        _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-b2c3d4e5f6",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            machine_type="g4-standard-48",
            use_spot_gpus=True,
        )

    # Template without inferrable GPU token fails closed under gpu_type="auto" unless
    # PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE is set
    monkeypatch.setenv("PARABRICKS_INSTANCE_TEMPLATE", "custom-shielded-worker")
    with pytest.raises(ValueError, match="PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE"):
        _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-b2c3d4e5f6",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            use_spot_gpus=True,
        )

    # Setting PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE explicitly pins the template cleanly
    monkeypatch.setenv("PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE", "nvidia-l4")
    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=sess_auto,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        env_pinned_out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-b2c3d4e5f6",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="auto",
            use_spot_gpus=True,
            dataset_info={
                "dataset_id": "custom_ds",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
    assert env_pinned_out["batch_result"]["created_in_gcp"] is True
    assert env_pinned_out["batch_result"]["gpu_type"] == "nvidia-l4"
    monkeypatch.delenv("PARABRICKS_INSTANCE_TEMPLATE_GPU_TYPE", raising=False)

    # Parameterized `{region}` template resolves cleanly per target region
    monkeypatch.setenv("PARABRICKS_REGION", "us-east1")
    monkeypatch.setenv(
        "PARABRICKS_INSTANCE_TEMPLATE",
        "alphagenome-parabricks-shielded-l4-{region}-spot",
    )
    assert (
        _resolve_instance_template("example-project", "us-east1")
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4-us-east1-spot"
    )
    assert (
        _resolve_instance_template("example-project", "us-west1")
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4-us-west1-spot"
    )

    # Static template bound to PARABRICKS_REGION rejects mismatched target region
    monkeypatch.setenv(
        "PARABRICKS_INSTANCE_TEMPLATE",
        "alphagenome-parabricks-shielded-l4-us-east1-spot",
    )
    with pytest.raises(ValueError, match="bound to PARABRICKS_REGION='us-east1'"):
        _resolve_instance_template("example-project", "us-central1")
    assert (
        _resolve_instance_template("example-project", "us-east1")
        == "projects/example-project/global/instanceTemplates/alphagenome-parabricks-shielded-l4-us-east1-spot"
    )


@pytest.mark.asyncio
async def test_quota_recommendation_prioritizes_configured_parabricks_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify check_gpu_quota_and_recommend_config puts PARABRICKS_REGION first."""
    from app.tools.parabricks_pipeline import check_gpu_quota_and_recommend_config

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-project")
    monkeypatch.setenv("PARABRICKS_REGION", "us-east1")
    captured_regions: list[str] = []

    def _fake_inspect(
        project_id: str, regions: list[str], sample_count: int
    ) -> dict[str, Any]:
        captured_regions.extend(regions)
        return {"project_id": project_id, "recommended_option": {"region": regions[0]}}

    with patch(
        "app.tools.parabricks_pipeline._inspect_gpu_quotas_sync",
        side_effect=_fake_inspect,
    ):
        res = await check_gpu_quota_and_recommend_config()

    assert captured_regions[0] == "us-east1"
    assert res["recommended_option"]["region"] == "us-east1"


def test_ps26_feedback_service_name_and_cohort_chrom_normalization() -> None:
    """Verify Feedback.service_name and MT/lowercase cohort carrier key parity."""
    from app.tools.alphagenome_scoring import normalize_variant_id
    from app.tools.parabricks_batch import _read_cohort_vcfs_if_present_sync

    fb = Feedback(score=5)
    assert fb.service_name == "alphagenome-fastq-to-atlas-agent"

    vcf_s1 = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "MT\t3243\t.\tA\tG\t99\tPASS\t.\n"
        "chrx\t154031300\t.\tC\tT\t99\tPASS\t.\n"
    )
    vcf_s2 = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrMT\t3243\t.\tA\tG\t99\tPASS\t.\n"
    )

    class _FakeBlob:
        def __init__(self, name: str) -> None:
            self.name = name

    vcf_map = {
        "runs/pb-a1b2c3d4e5/samples/s1/called_variants.vcf": vcf_s1,
        "runs/pb-a1b2c3d4e5/samples/s2/called_variants.vcf": vcf_s2,
    }
    fake_client = MagicMock()
    fake_client.list_blobs.return_value = [_FakeBlob(k) for k in vcf_map]

    with (
        patch("google.cloud.storage.Client", return_value=fake_client),
        patch(
            "app.tools.parabricks_batch._read_gcs_text_if_present_sync",
            side_effect=lambda _b, obj: vcf_map.get(obj),
        ),
    ):
        res = _read_cohort_vcfs_if_present_sync(
            "example-project", "example-alphagenome-outputs", "runs/pb-a1b2c3d4e5"
        )

    assert res["raw_vcf"] is not None
    assert len(res["sample_vcf_uris"]) == 2
    carrier_counts = res["carrier_counts"]
    mt_norm = normalize_variant_id("MT:3243:A>G")["canonical"]
    chrx_norm = normalize_variant_id("chrx:154031300:C>T")["canonical"]
    assert mt_norm == "chrM:3243:A>G"
    assert chrx_norm == "chrX:154031300:C>T"
    assert carrier_counts[mt_norm] == 2
    assert carrier_counts[chrx_norm] == 1


def test_ps27_service_usage_gpu_quota_backfill_for_g4_and_a3() -> None:
    """Verify Service Usage backfills G4/A3 quotas omitted by legacy compute/v1."""
    from app.tools.parabricks_batch import _inspect_gpu_quotas_sync

    su_responses = {
        "preemptible_nvidia_rtx_pro_6000_gpus": {
            "consumerQuotaLimits": [
                {
                    "unit": "1/{project}/{zone}",
                    "quotaBuckets": [{"effectiveLimit": "-1"}],
                },
                {
                    "unit": "1/{project}/{region}",
                    "quotaBuckets": [
                        {"effectiveLimit": "8"},
                        {"effectiveLimit": "16", "dimensions": {"region": "us-east1"}},
                    ],
                },
            ]
        },
        "preemptible_nvidia_h100_gpus": {
            "consumerQuotaLimits": [
                {
                    "unit": "1/{project}/{region}",
                    "quotaBuckets": [
                        {"effectiveLimit": "64", "dimensions": {"region": "us-east1"}}
                    ],
                }
            ]
        },
        "gpus_per_gpu_family": {
            "consumerQuotaLimits": [
                {
                    "unit": "1/{project}/{zone}/{gpu_family}",
                    "quotaBuckets": [
                        {
                            "effectiveLimit": "-1",
                            "dimensions": {"gpu_family": "NVIDIA_RTX_PRO_6000"},
                        }
                    ],
                },
                {
                    "unit": "1/{project}/{region}/{gpu_family}",
                    "quotaBuckets": [
                        {
                            "effectiveLimit": "4",
                            "dimensions": {
                                "gpu_family": "NVIDIA_RTX_PRO_6000",
                                "region": "us-east1",
                            },
                        },
                        {
                            "effectiveLimit": "8",
                            "dimensions": {"gpu_family": "NVIDIA_H100"},
                        },
                    ],
                },
            ]
        },
    }

    def _fake_get(url: str, timeout: int = 15) -> MagicMock:
        if "compute.googleapis.com/compute/v1" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "quotas": [
                        {"metric": "CPUS", "limit": 200.0, "usage": 0.0},
                        {"metric": "NVIDIA_L4_GPUS", "limit": 4.0, "usage": 0.0},
                    ]
                },
            )
        for key, payload in su_responses.items():
            if key in url:
                return MagicMock(status_code=200, json=lambda p=payload: p)
        return MagicMock(status_code=404, json=lambda: {})

    fake_sess = MagicMock()
    fake_sess.get.side_effect = _fake_get
    fake_sess.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "name": "projects/example-project/locations/us-east1/jobs/parabricks-run-pb-a1b2c3d4e5",
            "status": {"state": "SCHEDULED"},
        },
    )

    with (
        patch(
            "app.tools.parabricks_batch._get_compute_authed_session",
            return_value=fake_sess,
        ),
        patch("google.cloud.storage.Client", return_value=MagicMock()),
    ):
        report = _inspect_gpu_quotas_sync("example-project", ["us-east1"], 1)
        opts = {
            o["gpu_type"]: o for o in report["regional_gpu_quotas"][0]["gpu_options"]
        }
        assert opts["nvidia-rtx-pro-6000"]["spot_quota_available"] == 16.0
        assert opts["nvidia-rtx-pro-6000"]["quota_available"] == 4.0
        assert opts["nvidia-h100-80gb"]["spot_quota_available"] == 64.0
        assert opts["nvidia-h100-80gb"]["quota_available"] == 8.0
        assert opts["nvidia-l4"]["quota_available"] == 4.0

        # Verify _submit_cloud_batch_job_sync submits Spot G4 using Service Usage backfill
        out = _submit_cloud_batch_job_sync(
            project_id="example-project",
            region="us-east1",
            run_id="pb-a1b2c3d4e5",
            bucket_name="example-alphagenome-outputs",
            caller="deepvariant",
            gpu_type="nvidia-rtx-pro-6000",
            use_spot_gpus=True,
            is_cohort=False,
            dataset_info={
                "dataset_id": "custom",
                "fastq_r1": "gs://customer-bucket/s1_R1.fq.gz",
                "fastq_r2": "gs://customer-bucket/s1_R2.fq.gz",
            },
        )
        assert out["batch_result"]["created_in_gcp"] is True
        assert out["batch_result"]["gpu_type"] == "nvidia-rtx-pro-6000"
        assert out["batch_result"]["provisioning_model"] == "SPOT"


def test_ps29_vcf_qc_parses_format_dp_and_preserves_cohort_dp() -> None:
    """PS29: _compute_real_vcf_qc_metrics parses FORMAT/DP and cohort merge preserves DP."""
    from pathlib import Path

    from app.tools.parabricks_batch import _read_cohort_vcfs_if_present_sync
    from app.tools.parabricks_report import _compute_real_vcf_qc_metrics

    # 1. Bundled sample VCF stores DP in FORMAT (GT:DP:GQ -> 0/1:64:99)
    sample_vcf_path = (
        Path(__file__).resolve().parents[2]
        / "samples"
        / "parabricks_called_variants.vcf"
    )
    sample_qc = _compute_real_vcf_qc_metrics(sample_vcf_path.read_text())
    assert sample_qc["mean_vcf_dp"] is not None
    assert sample_qc["mean_vcf_dp"] > 0

    # 2. INFO/DP still takes precedence when present; FORMAT/DP used as fallback
    mixed_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chr1\t100\t.\tA\tG\t99\tPASS\tDP=40\tGT:DP\t0/1:10\t0/1:20\n"
        "chr1\t200\t.\tC\tT\t99\tPASS\t.\tGT:DP:GQ\t0/1:50:99\t1/1:70:99\n"
    )
    mixed_qc = _compute_real_vcf_qc_metrics(mixed_vcf)
    # Record 1 -> 40 (from INFO), Record 2 -> mean(50, 70) = 60 (from FORMAT) -> avg = 50.0
    assert mixed_qc["mean_vcf_dp"] == pytest.approx(50.0)

    # 3. Cohort merge preserves aggregated FORMAT/DP in INFO so cohort mean_vcf_dp populates
    s1_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr10\t94781859\trs4244285\tG\tA\t99\tPASS\t.\tGT:DP:GQ\t0/1:60:99\n"
    )
    s2_vcf = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS2\n"
        "chr10\t94781859\trs4244285\tG\tA\t99\tPASS\t.\tGT:DP:GQ\t0/1:80:99\n"
    )

    b1 = MagicMock()
    b1.name = "runs/pb-a1b2c3d4e5/samples/S1/called_variants.vcf"
    b2 = MagicMock()
    b2.name = "runs/pb-a1b2c3d4e5/samples/S2/called_variants.vcf"
    fake_client = MagicMock()
    fake_client.list_blobs.return_value = [b1, b2]

    def _fake_read(bucket: str, obj: str) -> str | None:
        if obj.endswith("S1/called_variants.vcf"):
            return s1_vcf
        if obj.endswith("S2/called_variants.vcf"):
            return s2_vcf
        return None

    with (
        patch("google.cloud.storage.Client", return_value=fake_client),
        patch(
            "app.tools.parabricks_batch._read_gcs_text_if_present_sync",
            side_effect=_fake_read,
        ),
    ):
        merged = _read_cohort_vcfs_if_present_sync(
            "example-project", "example-bucket", "runs/pb-a1b2c3d4e5"
        )
    assert merged["raw_vcf"] is not None
    cohort_qc = _compute_real_vcf_qc_metrics(merged["raw_vcf"])
    assert cohort_qc["mean_vcf_dp"] == pytest.approx(70.0)


@pytest.mark.asyncio
async def test_ps30_dataset_uri_rejects_bare_and_bucket_only_uris() -> None:
    """PS30: Require explicit gs:// and non-empty object_path in dataset & deploy URIs."""
    from app.tools.parabricks_config import _validate_dataset_uri_field
    from app.tools.parabricks_pipeline import deploy_and_run_parabricks_pipeline

    for bad_uri in (
        "not-a-uri",
        "dir/reads.fq.gz",
        "gs://only-bucket",
        "gs://only-bucket/",
    ):
        with pytest.raises(ValueError):
            _validate_dataset_uri_field(bad_uri, "fastq_r1")

    assert (
        _validate_dataset_uri_field(
            "gs://customer-bucket/path/reads_R1.fq.gz", "fastq_r1"
        )
        == "gs://customer-bucket/path/reads_R1.fq.gz"
    )

    resp = await deploy_and_run_parabricks_pipeline(
        dataset_path_or_id="gs://only-bucket",
        region="us-east1",
    )
    assert resp.get("status") == "error"
    assert "gs://bucket/object" in str(resp.get("error", ""))
