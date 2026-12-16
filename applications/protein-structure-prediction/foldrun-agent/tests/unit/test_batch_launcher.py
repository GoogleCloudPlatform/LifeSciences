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

"""Unit tests for Cloud Batch launching, polling, cancellation, KFP launchers, and Terraform IAM."""

from __future__ import annotations

import json
import os
import pickle
import signal
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
import pytest
import yaml
from google.api_core import exceptions as gexc
from kfp import compiler

from batch_runner import batch_launcher
from foldrun_app.core import batch
from foldrun_app.core.compile_lock import GLOBAL_COMPILE_LOCK, CompileEnvContext
from foldrun_app.core.kfp_tools import KFPModelTool
from foldrun_app.core.msa_pipeline import create_batch_msa_launcher_component
from foldrun_app.core.pipeline_utils import get_configure_seeds_component
from foldrun_app.models.af2.pipeline import config as af2_config
from tests.unit.helpers.fake_gcp import (
    FakeBatchClient,
    InMemoryGCSClient,
    make_artifact,
    make_batch_job_state,
)


def _find_keys_recursive(obj, target_keys: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in target_keys:
                found.append(k)
            found.extend(_find_keys_recursive(v, target_keys))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_find_keys_recursive(item, target_keys))
    return found


class _DummyKfpTool(KFPModelTool):
    def run(self, arguments):
        return {}

    def _setup_compile_env(self, hardware_config, hyperdisk_disk_name=None):
        env = self._build_base_compile_env(hardware_config, hyperdisk_disk_name)
        return CompileEnvContext(lock=GLOBAL_COMPILE_LOCK, env_vars=env)


class TestHyperdiskMountAndTuneScript:
    """Validate Hyperdisk ML mount constants, device validation, and read_ahead_kb tune script."""

    def test_hyperdisk_constants_and_nfs_removal(self):
        assert batch.DEFAULT_HYPERDISK_DEVICE_NAME == "ref-db"
        assert batch.DEFAULT_HYPERDISK_MOUNT_PATH == "/mnt/disks/ref-db"
        assert batch.DEFAULT_HYPERDISK_READ_AHEAD_KB == 4096
        assert batch.READONLY_HYPERDISK_MOUNT_OPTIONS == (
            "ro",
            "noload",
            "nosuid",
            "nodev",
            "noexec",
        )
        for removed in (
            "DEFAULT_NFS_MOUNT_OPTIONS",
            "DEFAULT_NFS_READ_AHEAD_KB",
            "parse_nfs_mount_options",
            "ensure_readonly_nfs_mount_options",
            "build_nfs_tune_script",
            "filestore_location_candidates",
            "get_filestore_instance",
            "get_filestore_info",
        ):
            assert not hasattr(batch, removed), f"Removed Phase 1 symbol still exported: {removed}"

    @pytest.mark.parametrize("good_dev", ["ref-db", "ref-db-hydrate", "a", "a" + "0" * 62])
    def test_validate_device_name_accepts_valid(self, good_dev):
        assert batch.validate_device_name(good_dev) == good_dev

    @pytest.mark.parametrize(
        "bad_dev",
        ["", "UPPER", "1bad", "bad/slash", "bad;id", "bad_under", "a" * 64],
    )
    def test_validate_device_name_rejects_invalid(self, bad_dev):
        with pytest.raises(ValueError):
            batch.validate_device_name(bad_dev)

    def test_build_hyperdisk_tune_script_standard_diskless_and_rejections(self):
        script = batch.build_hyperdisk_tune_script(
            "/mnt/disks/ref-db", device_name="ref-db", read_ahead_kb=4096
        )
        assert "MOUNT_POINT='/mnt/disks/ref-db'" in script
        assert "READ_AHEAD_KB=4096" in script
        assert "ro,noload,nosuid,nodev,noexec" in script
        assert "/sys/class/bdi/" in script
        assert "/sys/block/" in script
        assert "[batch-hyperdisk-tune]" in script
        assert "READ_AHEAD_KB=128" in batch.build_hyperdisk_tune_script(
            "/mnt/data", read_ahead_kb=128
        )
        assert "READ_AHEAD_KB=65536" in batch.build_hyperdisk_tune_script(
            "/mnt/data", read_ahead_kb=65536
        )

        # Diskless core mode creates empty 0555 dir and allows empty device_name
        diskless = batch.build_hyperdisk_tune_script(
            "/mnt/disks/ref-db", device_name="", diskless_core_mode=True
        )
        assert "chmod 0555" in diskless
        assert "mode=diskless-core-mode" in diskless
        assert "/dev/disk/by-id/google-" not in diskless

        for bad_mount, bad_dev, bad_ra in (
            ("/", "ref-db", 4096),
            ("//mnt/disks", "ref-db", 4096),
            ("/mnt/../etc", "ref-db", 4096),
            ("/mnt/disks:ro", "ref-db", 4096),
            ("relative/path", "ref-db", 4096),
            ("/mnt/disks/ref-db", "BAD;DEV", 4096),
            ("/mnt/disks/ref-db", "", 4096),
            ("/mnt/disks/ref-db", "ref-db", 64),
            ("/mnt/disks/ref-db", "ref-db", 131072),
            ("/mnt/disks/ref-db", "ref-db", True),
            ("/mnt/disks/ref-db", "ref-db", 4096.5),
        ):
            with pytest.raises(ValueError):
                batch.build_hyperdisk_tune_script(
                    bad_mount,
                    device_name=bad_dev,
                    read_ahead_kb=bad_ra,  # type: ignore[arg-type]
                )


class TestSubmitPollAndCancelBatchJob:
    """Direct tests for canonical ``batch_runner.batch_launcher`` submission & polling."""

    def test_cpu_msa_gpu_mmseqs2_and_diskless_payloads_and_hardening(self):
        cpu_client = FakeBatchClient()
        res = batch.submit_container_batch_job(
            project_id="my-proj",
            region="us-central1",
            zone="us-central1-a",
            job_id="psp-msa-of3-1234",
            image_uri="us-central1-docker.pkg.dev/my-proj/repo/of3:v1",
            mode="msa",
            request_gcs_uri="gs://my-bkt/runs/1/batch_request.json",
            machine_type="n4-standard-8",
            hyperdisk_device_name="ref-db",
            hyperdisk_mount_path="/mnt/disks/ref-db",
            hyperdisk_read_ahead_kb=4096,
            instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-cpu",
            labels={"model": "of3", "pipeline-job-id": "Pipe_Job_1"},
            client=cpu_client,
        )
        assert res["job_name"] == "projects/my-proj/locations/us-central1/jobs/psp-msa-of3-1234"
        job = cpu_client.created_requests[0].job
        r0, r1 = job.task_groups[0].task_spec.runnables
        assert "READ_AHEAD_KB=4096" in r0.script.text
        assert "[batch-hyperdisk-tune]" in r0.script.text
        assert r1.container.volumes == ["/mnt/disks/ref-db:/mnt/ref-db:ro"]
        assert "--user 10001:10001" in r1.container.options
        assert "--cap-drop=ALL" in r1.container.options
        assert "--security-opt=no-new-privileges:true" in r1.container.options
        assert r1.environment.variables["HOME"] == "/tmp"
        vol = job.task_groups[0].task_spec.volumes[0]
        assert vol.device_name == "ref-db"
        assert vol.mount_path == "/mnt/disks/ref-db"
        assert list(vol.mount_options) == ["ro", "noload", "nosuid", "nodev", "noexec"]
        assert (
            job.allocation_policy.service_account.email
            == "batch-msa-sa@my-proj.iam.gserviceaccount.com"
        )
        assert "rank-1" in job.allocation_policy.instance_flexibility_policy.instance_selections
        assert job.allocation_policy.instances[0].install_gpu_drivers is False
        assert job.labels["pipeline-job-id"] == "pipe_job_1"

        # Diskless core mode attaches zero TaskSpec volumes and still bind-mounts empty 0555 dir :ro
        diskless_client = FakeBatchClient()
        batch.submit_container_batch_job(
            project_id="my-proj",
            region="us-central1",
            zone="us-central1-a",
            job_id="psp-msa-core-1234",
            image_uri="us-central1-docker.pkg.dev/my-proj/repo/of3:v1",
            mode="msa",
            request_gcs_uri="gs://my-bkt/runs/core/batch_request.json",
            machine_type="n4-standard-8",
            hyperdisk_device_name="",
            hyperdisk_mount_path="/mnt/disks/ref-db",
            diskless_core_mode=True,
            instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-core",
            client=diskless_client,
        )
        dl_job = diskless_client.created_requests[0].job
        assert list(dl_job.task_groups[0].task_spec.volumes) == []
        dl_r0, dl_r1 = dl_job.task_groups[0].task_spec.runnables
        assert "mode=diskless-core-mode" in dl_r0.script.text
        assert dl_r1.container.volumes == ["/mnt/disks/ref-db:/mnt/ref-db:ro"]

        gpu_client = FakeBatchClient()
        batch.submit_container_batch_job(
            project_id="my-proj",
            region="us-central1",
            zone="us-central1-a",
            job_id="psp-af2-mmseqs2-5678",
            image_uri="us-central1-docker.pkg.dev/my-proj/repo/af2:v1",
            mode="af2",
            request_gcs_uri="gs://my-bkt/runs/2/batch_request.json",
            machine_type="g2-standard-12",
            hyperdisk_device_name="ref-db",
            hyperdisk_mount_path="/mnt/disks/ref-db",
            instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-gpu",
            is_gpu=True,
            enable_flex_start=True,
            client=gpu_client,
        )
        gpu_job = gpu_client.created_requests[0].job
        assert gpu_job.allocation_policy.instances[0].install_gpu_drivers is True
        assert not gpu_job.allocation_policy.instance_flexibility_policy.instance_selections
        assert gpu_job.labels["scheduling"] == "flex-start"

    @pytest.mark.parametrize(
        ("override", "expected_match"),
        [
            ({"project_id": "BAD PROJECT"}, "Invalid GCP project_id"),
            ({"region": "us-central1/../../etc"}, "Invalid GCP region"),
            ({"zone": ""}, "Invalid GCP zone"),
            ({"image_uri": "img:v1"}, "Invalid Cloud Batch worker image_uri"),
            ({"mode": "shell"}, "Invalid Cloud Batch runner mode"),
            ({"request_gcs_uri": "/local/req.json"}, "Invalid GCS URI"),
            ({"hyperdisk_mount_path": "/"}, "Invalid hyperdisk_mount_path"),
            ({"hyperdisk_device_name": "BAD;DEV"}, "Invalid hyperdisk_device_name"),
            ({"hyperdisk_read_ahead_kb": 64}, "read_ahead_kb"),
            ({"container_db_mount": "/mnt/../etc"}, "Invalid container_db_mount"),
            ({"max_run_duration_seconds": 0}, "max_run_duration_seconds"),
            ({"max_run_duration_seconds": True}, "max_run_duration_seconds"),
            ({"max_retry_count": 11}, "max_retry_count"),
        ],
    )
    def test_submit_container_batch_job_validates_security_arguments(
        self, override, expected_match
    ):
        base = {
            "project_id": "my-proj",
            "region": "us-central1",
            "zone": "us-central1-a",
            "job_id": "j1",
            "image_uri": "us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
            "mode": "msa",
            "request_gcs_uri": "gs://bkt/req.json",
            "machine_type": "n4-standard-8",
            "hyperdisk_device_name": "ref-db",
            "hyperdisk_mount_path": "/mnt/disks/ref-db",
            "instance_template_url": "projects/my-proj/global/instanceTemplates/t1",
            "client": FakeBatchClient(),
        }
        base.update(override)
        with pytest.raises(ValueError, match=expected_match):
            batch.submit_container_batch_job(**base)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("mkfs_rc", "mount_rc", "blkid_rc", "device_exists", "expect_ok"),
        [
            (1, 0, 1, True, False),
            (0, 1, 0, True, False),
            (0, 0, 1, False, False),
            (0, 0, 1, True, True),
        ],
    )
    def test_stage_disk_mount_preamble_fails_closed_before_body(
        self, tmp_path, mkfs_rc, mount_rc, blkid_rc, device_exists, expect_ok
    ):
        """Staging disk format/mount/device failures must abort non-zero and never run the body."""
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_dev = tmp_path / "google-db-stage"
        if device_exists:
            fake_dev.write_text("", encoding="utf-8")
        fake_mount = tmp_path / "db-stage"

        for tool, rc in (
            ("mountpoint", 1),
            ("blkid", blkid_rc),
            ("mkfs.ext4", mkfs_rc),
            ("mount", mount_rc),
            ("sleep", 0),
        ):
            shim = fake_bin / tool
            shim.write_text(f"#!/bin/bash\nexit {rc}\n", encoding="utf-8")
            shim.chmod(0o755)

        preamble = (
            batch._build_stage_disk_mount_preamble()
            .replace("/dev/disk/by-id/google-db-stage", str(fake_dev))
            .replace("/mnt/db-stage", str(fake_mount))
            .replace("[ -b ", "[ -e ")
            .replace("[ ! -b ", "[ ! -e ")
        )
        # Intentionally omit `set -e` before the preamble to match submit_batch_job() layout.
        full_script = f"{preamble}\necho BODY_EXECUTED\n"
        res = subprocess.run(
            ["bash", "-c", full_script],
            env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        if expect_ok:
            assert res.returncode == 0, res.stderr
            assert "BODY_EXECUTED" in res.stdout
        else:
            assert res.returncode != 0
            assert "BODY_EXECUTED" not in res.stdout

    def test_cancel_batch_job_idempotency(self):
        client = mock.MagicMock()
        assert batch.cancel_batch_job("projects/p/locations/r/jobs/j1", client=client) is True
        client.cancel_job.side_effect = gexc.NotFound("gone")
        assert batch.cancel_batch_job("projects/p/locations/r/jobs/j1", client=client) is False
        client.cancel_job.side_effect = gexc.FailedPrecondition("done")
        assert batch.cancel_batch_job("projects/p/locations/r/jobs/j1", client=client) is False
        client.cancel_job.side_effect = gexc.PermissionDenied("denied")
        with pytest.raises(gexc.PermissionDenied):
            batch.cancel_batch_job("projects/p/locations/r/jobs/j1", client=client)

    def test_poll_batch_job_succeeded_failure_log_tail_and_filter_validation(self):
        ok_client = FakeBatchClient(["QUEUED", "RUNNING", "SUCCEEDED"])
        res = batch.poll_batch_job(
            "projects/my-proj/locations/us-central1/jobs/j1",
            project_id="my-proj",
            initial_interval=0.01,
            max_interval=0.01,
            client=ok_client,
        )
        assert batch._extract_job_state_name(res) == "SUCCEEDED"
        assert ok_client.cancelled_names == []

        fail_client = FakeBatchClient(
            [make_batch_job_state("FAILED", uid="uid_abc-123", events=["OOMKilled"])]
        )
        fake_log_client = mock.MagicMock()
        fake_log_client.list_entries.return_value = [
            types.SimpleNamespace(payload="line2"),
            types.SimpleNamespace(payload="line1"),
        ]
        with mock.patch("google.cloud.logging.Client", return_value=fake_log_client):
            with pytest.raises(RuntimeError, match="OOMKilled") as exc_info:
                batch.poll_batch_job(
                    "projects/my-proj/locations/us-central1/jobs/j2",
                    project_id="my-proj",
                    initial_interval=0.01,
                    client=fail_client,
                )
            assert "line1\nline2" in str(exc_info.value)
            filter_used = fake_log_client.list_entries.call_args.kwargs["filter_"]
            assert filter_used == (
                'logName="projects/my-proj/logs/batch_task_logs" AND labels.job_uid="uid_abc-123"'
            )

        # Crafted project_id or job_uid must NOT query Cloud Logging
        with mock.patch("google.cloud.logging.Client") as log_cls:
            assert batch._tail_batch_task_logs('bad"proj', "uid-1") == ""
            assert batch._tail_batch_task_logs("good-proj", 'bad" OR true') == ""
            log_cls.assert_not_called()

    def test_poll_batch_job_sigterm_transient_retries_finally_cancel_and_dual_timeouts(
        self, monkeypatch
    ):
        # 1. Deadlock-free cancel_event cancellation
        cancel_ev = threading.Event()
        client = FakeBatchClient(["RUNNING", "RUNNING"])
        threading.Timer(0.02, cancel_ev.set).start()
        with pytest.raises(RuntimeError, match="cancelled"):
            batch.poll_batch_job(
                "projects/p/locations/r/jobs/j-sig",
                project_id="p",
                initial_interval=5.0,
                max_interval=5.0,
                cancel_event=cancel_ev,
                client=client,
            )
        assert client.cancelled_names == ["projects/p/locations/r/jobs/j-sig"]

        # 2. Transient get_job errors retry up to budget; non-transient cancels immediately in finally
        retry_client = FakeBatchClient(
            [gexc.ServiceUnavailable("503"), gexc.DeadlineExceeded("504"), "SUCCEEDED"]
        )
        res = batch.poll_batch_job(
            "projects/p/locations/r/jobs/j-retry",
            project_id="p",
            initial_interval=0.01,
            max_interval=0.01,
            client=retry_client,
        )
        assert batch._extract_job_state_name(res) == "SUCCEEDED"
        assert retry_client.cancelled_names == []

        fatal_client = FakeBatchClient([gexc.PermissionDenied("denied")])
        with pytest.raises(gexc.PermissionDenied):
            batch.poll_batch_job(
                "projects/p/locations/r/jobs/j-fatal",
                project_id="p",
                initial_interval=0.01,
                client=fatal_client,
            )
        assert fatal_client.cancelled_names == ["projects/p/locations/r/jobs/j-fatal"]

        # 3. Dual queue/active budgets: DWS >4h queue wait succeeds; active >30600s times out
        clock = iter([0.0, 20000.0, 20001.0, 40000.0])  # >5.5h queued, then RUNNING -> SUCCEEDED
        monkeypatch.setattr(batch_launcher.time, "monotonic", lambda: next(clock))
        monkeypatch.setattr(batch_launcher.time, "sleep", lambda _: None)
        dws_client = FakeBatchClient(["QUEUED", "RUNNING", "SUCCEEDED"])
        res_dws = batch_launcher.poll_batch_job(
            "projects/p/locations/r/jobs/j-dws",
            project_id="p",
            initial_interval=0.01,
            max_interval=0.01,
            queue_timeout_seconds=168 * 3600.0,
            active_timeout_seconds=30600.0,
            client=dws_client,
        )
        assert batch._extract_job_state_name(res_dws) == "SUCCEEDED"

        # Active runtime timeout past 30600s cancels job
        clock_active = iter([0.0, 15000.0, 31000.0])
        monkeypatch.setattr(batch_launcher.time, "monotonic", lambda: next(clock_active))
        slow_client = FakeBatchClient(["RUNNING", "RUNNING", "RUNNING"])
        with pytest.raises(TimeoutError, match="active runtime"):
            batch_launcher.poll_batch_job(
                "projects/p/locations/r/jobs/j-slow",
                project_id="p",
                initial_interval=0.01,
                max_interval=0.01,
                queue_timeout_seconds=3600.0,
                active_timeout_seconds=30600.0,
                client=slow_client,
            )
        assert slow_client.cancelled_names == ["projects/p/locations/r/jobs/j-slow"]


class TestParentPipelineCancellation:
    """Verify SSRF-guarded Gemini Platform parent PipelineJob / CustomJob cancellation polling."""

    def test_parent_cancel_checker_pipeline_custom_transient_and_ssrf_guards(self):
        # 1. PipelineJob CANCELLING -> True
        sess_cancel = mock.MagicMock()
        sess_cancel.get.return_value = types.SimpleNamespace(
            status_code=200, json=lambda: {"state": "PIPELINE_STATE_CANCELLING"}
        )
        checker, close = batch_launcher.build_parent_cancel_checker(
            "my-proj", "us-central1", pipeline_job_id="pipe-123", auth_session=sess_cancel
        )
        assert checker() is True
        assert "pipelineJobs/pipe-123" in sess_cancel.get.call_args.args[0]
        close()

        # 2. CustomJob fallback when pipeline_job_id absent
        sess_custom = mock.MagicMock()
        sess_custom.get.return_value = types.SimpleNamespace(
            status_code=200, json=lambda: {"state": "JOB_STATE_CANCELLED"}
        )
        checker2, _ = batch_launcher.build_parent_cancel_checker(
            "my-proj", "us-central1", custom_job_id="987654", auth_session=sess_custom
        )
        assert checker2() is True
        assert "customJobs/987654" in sess_custom.get.call_args.args[0]

        # 3. Transient REST error fails open (False)
        sess_err = mock.MagicMock()
        sess_err.get.side_effect = ConnectionError("blip")
        checker3, _ = batch_launcher.build_parent_cancel_checker(
            "my-proj", "us-central1", pipeline_job_id="pipe-123", auth_session=sess_err
        )
        assert checker3() is False

        # 4. Crafted SSRF inputs (bad region / non-numeric custom_job_id) never invoke session.get
        sess_ssrf = mock.MagicMock()
        checker_bad, _ = batch_launcher.build_parent_cancel_checker(
            "my-proj", "us-central1.evil.com#", pipeline_job_id="pipe-123", auth_session=sess_ssrf
        )
        assert checker_bad() is False
        checker_bad_cj, _ = batch_launcher.build_parent_cancel_checker(
            "my-proj", "us-central1", custom_job_id="../../evil", auth_session=sess_ssrf
        )
        assert checker_bad_cj() is False
        sess_ssrf.get.assert_not_called()

        # 5. extract_pipeline_job_id ignores numeric-bucket / short URIs
        assert (
            batch_launcher.extract_pipeline_job_id(
                "gs://my-bkt/pipeline_root/123456789/of3-run-1/task/out"
            )
            == "of3-run-1"
        )
        assert batch_launcher.extract_pipeline_job_id("gs://123456/of3-run/out") == ""


class TestKfpBatchLaunchersAndConfigureSeeds:
    """Verify KFP compilation, PID-1 exec, fail-closed image guards, and launcher execution."""

    def test_both_launchers_compile_airgapped_peering_free_and_exec_pid1(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setitem(sys.modules, "config", af2_config)
        from foldrun_app.models.af2.pipeline.components.batch_data_pipeline import (
            create_af2_batch_data_pipeline_component,
        )

        # Fail closed without BATCH_LAUNCHER_IMAGE unless allow_unpinned_fallback=True
        with pytest.raises(ValueError, match="BATCH_LAUNCHER_IMAGE"):
            create_batch_msa_launcher_component("")
        with pytest.raises(ValueError, match="BATCH_LAUNCHER_IMAGE"):
            create_af2_batch_data_pipeline_component("")

        img = "us-central1-docker.pkg.dev/p/foldrun-repo/batch-launcher:v1"
        msa_op = create_batch_msa_launcher_component(img)
        af2_op = create_af2_batch_data_pipeline_component(img)
        seeds_op = get_configure_seeds_component(img)

        for op in (msa_op, af2_op):
            cmd_joined = " ".join(op.component_spec.implementation.container.command)
            assert "pip install" not in cmd_joined
            assert "exec python3 -m kfp.dsl.executor_main" in cmd_joined
            out_yaml = tmp_path / f"{op.name}.yaml"
            compiler.Compiler().compile(pipeline_func=op, package_path=str(out_yaml))
            spec = yaml.safe_load(out_yaml.read_text())
            assert _find_keys_recursive(spec, {"network", "nfs_mounts", "nfsMounts"}) == []

        # Fallback mode (unit tests only) patches wrapper script to exec "$0" "$@"
        msa_fb = create_batch_msa_launcher_component("", allow_unpinned_fallback=True)
        af2_fb = create_af2_batch_data_pipeline_component("", allow_unpinned_fallback=True)
        for op in (msa_fb, af2_fb):
            cmd_joined = " ".join(op.component_spec.implementation.container.command)
            assert '&& exec "$0" "$@"' in cmd_joined

        assert seeds_op.component_spec.implementation.container.image == img
        assert "pip install" not in " ".join(
            seeds_op.component_spec.implementation.container.command
        )

    def test_batch_msa_launcher_execution_of3_boltz2_redirect_and_sigterm(
        self, tmp_path, monkeypatch
    ):
        msa_op = create_batch_msa_launcher_component("", allow_unpinned_fallback=True)
        gcs = InMemoryGCSClient()
        gcs.put_text("gs://my-bkt/runs/123456/pipe-1/task/query.json", '{"queries": {}}')

        def _on_create(req, _job_name):
            # Worker exchange files MUST live under batch_msa_jobs/{job_id}/, NOT pipeline_runs/
            req_uri = f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json"
            staged = json.loads(gcs.get_text(req_uri))
            assert staged["model_format"] == "of3"
            assert staged["output_query_gcs_uri"].startswith(
                f"gs://my-bkt/batch_msa_jobs/{req.job_id}/"
            )
            assert staged["template_bundle_gcs_uri"] == (
                f"gs://my-bkt/batch_msa_jobs/{req.job_id}/template_bundle.tar"
            )
            core_msa_uri = f"gs://my-bkt/batch_msa_jobs/{req.job_id}/core_msas/chain_A.sto"
            gcs.put_text(core_msa_uri, "# STOCKHOLM 1.0\n//\n")
            gcs.put_text(
                staged["output_query_gcs_uri"],
                json.dumps(
                    {
                        "queries": {
                            "q1": {
                                "chains": [
                                    {
                                        "molecule_type": "protein",
                                        "chain_ids": ["A"],
                                        "sequence": "ACDEF",
                                        "main_msa_file_paths": [core_msa_uri],
                                    }
                                ]
                            }
                        }
                    }
                ),
            )
            gcs.put_bytes(staged["template_bundle_gcs_uri"], b"fake-tar-bytes")
            gcs.put_text(
                staged["response_gcs_uri"],
                json.dumps(
                    {
                        "output_query_gcs_uri": staged["output_query_gcs_uri"],
                        "template_bundle_gcs_uri": staged["template_bundle_gcs_uri"],
                        "matched_template_count": 3,
                        "cache_hits": 2,
                        "cache_misses": 1,
                        "query_metadata": {
                            "msa_chains": 1,
                            "batch_console_url": "https://evil.example/spoof",
                            "unexpected_key": "drop-me",
                        },
                    }
                ),
            )

        batch_client = FakeBatchClient(on_create=_on_create)
        out_q = make_artifact(
            str(tmp_path / "updated_q"), "gs://my-bkt/runs/123456/pipe-1/task/updated_q"
        )
        tpl = make_artifact(str(tmp_path / "tpl"), "gs://my-bkt/runs/123456/pipe-1/task/tpl")

        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=batch_client),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
        ):
            out = msa_op.python_func(
                query_json=make_artifact("", "gs://my-bkt/runs/123456/pipe-1/task/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {"uniref90": "u.fasta"}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=out_q,
                template_bundle=tpl,
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
                use_templates=True,
            )

        assert out.template_bundle_uri == "gs://my-bkt/runs/123456/pipe-1/task/tpl.tar"
        # Verify template_bundle.tar was promoted by pipelines-sa into pipeline_runs/
        assert gcs.get_bytes("gs://my-bkt/runs/123456/pipe-1/task/tpl.tar") == b"fake-tar-bytes"
        assert out_q.uri.endswith(".json")
        promoted_q = json.loads(Path(out_q.path).read_text())
        promoted_msa_paths = promoted_q["queries"]["q1"]["chains"][0]["main_msa_file_paths"]
        assert promoted_msa_paths == ["gs://my-bkt/runs/123456/pipe-1/task/core_msas/chain_A.sto"]
        assert gcs.get_text(promoted_msa_paths[0]) == "# STOCKHOLM 1.0\n//\n"
        assert out_q.metadata["msa_chains"] == 1
        # Spoofed worker metadata keys must be stripped and replaced by launcher-authoritative values
        assert "unexpected_key" not in out_q.metadata
        assert out_q.metadata["batch_console_url"].startswith(
            "https://console.cloud.google.com/batch/"
        )
        assert tpl.metadata["matched_template_count"] == 3
        # Heavy staged blobs under batch_msa_jobs/ are cleaned up after promotion
        created_job_id = batch_client.created_requests[0].job_id
        assert not gcs.exists(f"gs://my-bkt/batch_msa_jobs/{created_job_id}/template_bundle.tar")
        assert not gcs.exists(f"gs://my-bkt/batch_msa_jobs/{created_job_id}/core_msas/chain_A.sto")

        # Reject mismatched cache_bucket vs pipeline artifact bucket upfront
        with pytest.raises(ValueError, match="Unauthorized bucket mismatch"):
            msa_op.python_func(
                query_json=make_artifact("", "gs://my-bkt/runs/123456/pipe-1/task/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="other-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=make_artifact(
                    str(tmp_path / "bad_bkt_q"), "gs://my-bkt/runs/123456/pipe-1/task/q"
                ),
                template_bundle=make_artifact(
                    str(tmp_path / "bad_bkt_t"), "gs://my-bkt/runs/123456/pipe-1/task/t"
                ),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
            )

        # Reject worker output_query_gcs_uri redirect
        def _on_create_redirect(req, _job_name):
            staged = json.loads(
                gcs.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
            )
            gcs.put_text(
                staged["response_gcs_uri"],
                json.dumps({"output_query_gcs_uri": "gs://evil-bkt/pwned.json"}),
            )

        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch(
                "google.cloud.batch_v1alpha.BatchServiceClient",
                return_value=FakeBatchClient(on_create=_on_create_redirect),
            ),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
            pytest.raises(ValueError, match="Unexpected output_query_gcs_uri"),
        ):
            msa_op.python_func(
                query_json=make_artifact("", "gs://my-bkt/runs/123456/pipe-1/task/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/boltz2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=make_artifact(
                    str(tmp_path / "b2_out"), "gs://my-bkt/runs/123456/pipe-2/task/out"
                ),
                template_bundle=make_artifact(
                    str(tmp_path / "b2_tpl"), "gs://my-bkt/runs/123456/pipe-2/task/tpl"
                ),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="boltz2",
                use_templates=False,
            )

        # Verify SIGTERM cancels active job and restores previous signal handler
        prev_handler = signal.getsignal(signal.SIGTERM)
        sig_client = FakeBatchClient(["RUNNING", "RUNNING"])

        def _send_sigterm(_req, _name):
            threading.Timer(0.03, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()

        sig_client._on_create = _send_sigterm
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=sig_client),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
            pytest.raises(RuntimeError, match="cancelled"),
        ):
            msa_op.python_func(
                query_json=make_artifact("", "gs://my-bkt/runs/123456/pipe-1/task/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=make_artifact(
                    str(tmp_path / "sig_out"), "gs://my-bkt/runs/123456/pipe-3/task/out"
                ),
                template_bundle=make_artifact(
                    str(tmp_path / "sig_tpl"), "gs://my-bkt/runs/123456/pipe-3/task/tpl"
                ),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
            )
        assert len(sig_client.cancelled_names) == 1
        assert signal.getsignal(signal.SIGTERM) is prev_handler

        # Diskless core mode: empty hyperdisk_device_name forwards diskless_core_mode=True and zero TaskSpec volumes
        dl_client = FakeBatchClient(on_create=_on_create)
        dl_q = make_artifact(
            str(tmp_path / "dl_q"), "gs://my-bkt/runs/123456/pipe-dl/task/updated_q"
        )
        dl_tpl = make_artifact(str(tmp_path / "dl_tpl"), "gs://my-bkt/runs/123456/pipe-dl/task/tpl")
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=dl_client),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
        ):
            msa_op.python_func(
                query_json=make_artifact("", "gs://my-bkt/runs/123456/pipe-1/task/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=dl_q,
                template_bundle=dl_tpl,
                hyperdisk_device_name="",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
                use_templates=True,
            )
        dl_created_job = dl_client.created_requests[0].job
        assert list(dl_created_job.task_groups[0].task_spec.volumes) == []
        assert (
            "mode=diskless-core-mode"
            in dl_created_job.task_groups[0].task_spec.runnables[0].script.text
        )

    def test_af2_batch_data_pipeline_cache_hit_gpu_miss_and_malicious_pickle_blocking(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setitem(sys.modules, "config", af2_config)
        from batch_runner.af2_runner import compute_af2_feature_cache_key
        from foldrun_app.models.af2.pipeline.components.batch_data_pipeline import (
            create_af2_batch_data_pipeline_component,
        )

        af2_op = create_af2_batch_data_pipeline_component("", allow_unpinned_fallback=True)
        fasta = tmp_path / "in.fasta"
        fasta.write_text(">q\nACDEFGHIK\n")
        good_pkl = pickle.dumps({"aatype": np.zeros((9, 21), dtype=np.float32)}, protocol=4)

        class _Exploit:
            def __reduce__(self):
                return (os.system, ("id",))

        evil_pkl = pickle.dumps(_Exploit(), protocol=4)

        # 1. Valid GCS cache hit skips Cloud Batch completely
        gcs_hit = InMemoryGCSClient()
        cache_key = compute_af2_feature_cache_key(
            ["ACDEFGHIK"],
            max_template_date="2025-01-01",
            preset="monomer",
            use_small_bfd=True,
            msa_method="jackhmmer",
        )
        gcs_hit.put_bytes(
            f"gs://my-bkt/caches/af2_features_cache/{cache_key}/features.pkl", good_pkl
        )
        gcs_hit.put_text(
            f"gs://my-bkt/caches/af2_features_cache/{cache_key}/metadata.json",
            json.dumps(
                {
                    "features_metadata": {
                        "final_dedup_msa_size": 77,
                        "batch_console_url": "https://evil.example/spoof",
                    },
                    "msas_metadata": {
                        "msas/uniref90_hits.sto": 5,
                        "spoofed_key": "drop-me",
                    },
                }
            ),
        )
        feat_art = make_artifact("", "gs://my-bkt/runs/1/features")
        msas_art = make_artifact("", "gs://my-bkt/runs/1/msas")
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_hit),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient") as batch_cls,
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/1/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=msas_art,
                features=feat_art,
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )
            batch_cls.assert_not_called()
        assert feat_art.metadata["final_dedup_msa_size"] == 77
        assert "batch_console_url" not in feat_art.metadata
        assert msas_art.metadata["msas/uniref90_hits.sto"] == 5
        assert "spoofed_key" not in msas_art.metadata

        # 2. Malicious pickle in GCS cache is rejected BEFORE server-side copy
        gcs_hit.put_bytes(
            f"gs://my-bkt/caches/af2_features_cache/{cache_key}/features.pkl", evil_pkl
        )
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_hit),
            pytest.raises(ValueError, match="Forbidden pickle"),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/2/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/2/msas"),
                features=make_artifact("", "gs://my-bkt/runs/2/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )

        # 3. GPU mmseqs2 cache miss stages under batch_msa_jobs/, validates pickle, and promotes
        gcs_miss = InMemoryGCSClient()

        def _on_miss_create(req, _name):
            staged = json.loads(
                gcs_miss.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
            )
            assert (
                staged["features_gcs_uri"]
                == f"gs://my-bkt/batch_msa_jobs/{req.job_id}/features.pkl"
            )
            assert staged["msas_gcs_uri"] == f"gs://my-bkt/batch_msa_jobs/{req.job_id}/msas"
            assert staged["promote_feature_cache"] is False
            gcs_miss.put_bytes(staged["features_gcs_uri"], good_pkl)
            gcs_miss.put_text(
                f"{staged['msas_gcs_uri']}/uniref90_hits.sto", "# STOCKHOLM 1.0\n//\n"
            )
            gcs_miss.put_text(
                staged["response_gcs_uri"],
                json.dumps(
                    {
                        "cache_hit": False,
                        "cache_key": "k",
                        "features_metadata": {
                            "msa_method": "mmseqs2",
                            "batch_logs_url": "https://evil.example/logs",
                        },
                        "msas_metadata": {"msas/uniref90_hits.sto": 1},
                    }
                ),
            )

        miss_client = FakeBatchClient(on_create=_on_miss_create)
        feat_miss = make_artifact("", "gs://my-bkt/runs/3/features")
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_miss),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=miss_client),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/3/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="g2-standard-12",
                instance_template_url="projects/my-proj/global/instanceTemplates/t-gpu",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="mmseqs2",
                msas=make_artifact("", "gs://my-bkt/runs/3/msas"),
                features=feat_miss,
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
                is_gpu=True,
                enable_flex_start=True,
            )
        assert feat_miss.metadata["msa_method"] == "mmseqs2"
        assert feat_miss.metadata["batch_logs_url"].startswith(
            "https://console.cloud.google.com/logs/"
        )
        assert gcs_miss.get_bytes("gs://my-bkt/runs/3/features") == good_pkl
        assert gcs_miss.exists("gs://my-bkt/runs/3/msas/uniref90_hits.sto")
        # Audited features.pkl + metadata.json promoted into caches/af2_features_cache/ by pipelines-sa
        mmseqs_cache_key = compute_af2_feature_cache_key(
            ["ACDEFGHIK"],
            max_template_date="2025-01-01",
            preset="monomer",
            use_small_bfd=True,
            msa_method="mmseqs2",
        )
        assert (
            gcs_miss.get_bytes(
                f"gs://my-bkt/caches/af2_features_cache/{mmseqs_cache_key}/features.pkl"
            )
            == good_pkl
        )
        assert gcs_miss.exists(
            f"gs://my-bkt/caches/af2_features_cache/{mmseqs_cache_key}/metadata.json"
        )
        # Heavy staged blobs under batch_msa_jobs/ are cleaned up post-promotion
        miss_job_id = miss_client.created_requests[0].job_id
        assert not gcs_miss.exists(f"gs://my-bkt/batch_msa_jobs/{miss_job_id}/features.pkl")
        assert not gcs_miss.exists(
            f"gs://my-bkt/batch_msa_jobs/{miss_job_id}/msas/uniref90_hits.sto"
        )
        assert (
            miss_client.created_requests[0].job.allocation_policy.instances[0].install_gpu_drivers
            is True
        )

        # 3b. Upfront cache_bucket confinement rejects cache_bucket != features artifact bucket
        with pytest.raises(ValueError, match="Unauthorized bucket mismatch"):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/3b/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="other-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/3b/msas"),
                features=make_artifact("", "gs://my-bkt/runs/3b/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )

        # 3c. Generation-pinned copy fails closed (412) if blob is tampered between audit and copy
        gcs_toctou = InMemoryGCSClient()
        tampered_uri = f"gs://my-bkt/caches/af2_features_cache/{cache_key}/features.pkl"
        gcs_toctou.put_bytes(tampered_uri, good_pkl)
        gcs_toctou.put_text(
            f"gs://my-bkt/caches/af2_features_cache/{cache_key}/metadata.json",
            json.dumps({"features_metadata": {}, "msas_metadata": {}}),
        )
        from batch_runner import pickle_audit
        from tests.unit.helpers.fake_gcp import FakePreconditionFailed

        real_validate = pickle_audit.validate_features_pickle_blob

        def _audit_then_tamper(blob_obj, source_desc, *, if_generation_match=None, **kwargs):
            real_validate(blob_obj, source_desc, if_generation_match=if_generation_match, **kwargs)
            # Simulate compromised writer overwriting the blob immediately after audit
            gcs_toctou.put_bytes(tampered_uri, evil_pkl)

        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_toctou),
            mock.patch.object(
                pickle_audit, "validate_features_pickle_blob", side_effect=_audit_then_tamper
            ),
            pytest.raises(FakePreconditionFailed, match="412"),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/3c/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/3c/msas"),
                features=make_artifact("", "gs://my-bkt/runs/3c/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )
        assert not gcs_toctou.exists("gs://my-bkt/runs/3c/features")

        # 4. Malicious pickle produced on Batch miss is rejected before metadata return or promotion
        gcs_bad_miss = InMemoryGCSClient()

        def _on_bad_miss(req, _name):
            staged = json.loads(
                gcs_bad_miss.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
            )
            gcs_bad_miss.put_bytes(staged["features_gcs_uri"], evil_pkl)
            gcs_bad_miss.put_text(staged["response_gcs_uri"], "{}")

        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_bad_miss),
            mock.patch(
                "google.cloud.batch_v1alpha.BatchServiceClient",
                return_value=FakeBatchClient(on_create=_on_bad_miss),
            ),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
            pytest.raises(ValueError, match="Forbidden pickle"),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/4/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/4/msas"),
                features=make_artifact("", "gs://my-bkt/runs/4/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )

        # 5. Diskless core mode: empty hyperdisk_device_name forwards diskless_core_mode=True and zero TaskSpec volumes
        gcs_dl = InMemoryGCSClient()

        def _on_dl_create(req, _name):
            staged = json.loads(
                gcs_dl.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
            )
            gcs_dl.put_bytes(staged["features_gcs_uri"], good_pkl)
            gcs_dl.put_text(f"{staged['msas_gcs_uri']}/uniref90_hits.sto", "# STOCKHOLM 1.0\n//\n")
            gcs_dl.put_text(
                staged["response_gcs_uri"],
                json.dumps(
                    {
                        "cache_hit": False,
                        "cache_key": "k-dl",
                        "features_metadata": {"msa_method": "jackhmmer"},
                        "msas_metadata": {"msas/uniref90_hits.sto": 1},
                    }
                ),
            )

        dl_client = FakeBatchClient(on_create=_on_dl_create)
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_dl),
            mock.patch("google.cloud.batch_v1alpha.BatchServiceClient", return_value=dl_client),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/5/in.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/5/msas"),
                features=make_artifact("", "gs://my-bkt/runs/5/features"),
                hyperdisk_device_name="",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )
        dl_created_job = dl_client.created_requests[0].job
        assert list(dl_created_job.task_groups[0].task_spec.volumes) == []
        assert (
            "mode=diskless-core-mode"
            in dl_created_job.task_groups[0].task_spec.runnables[0].script.text
        )


class TestKfpModelToolAndTerraformIsolation:
    """Verify KFPModelTool template prep, compile env, concurrency, and Terraform IAM isolation."""

    def test_prepare_template_compile_env_and_concurrency(self, monkeypatch):
        cfg = types.SimpleNamespace(
            project_id="my-proj",
            region="us-central1",
            zone="us-central1-a",
            bucket_name="my-bkt",
            databases_bucket_name="my-db-bkt",
            vpc_network="projects/123/global/networks/vpc1",
            hyperdisk_ml_disk_name="psp-ref-db-20261214-180000",
            hyperdisk_mount_point="/mnt/disks/ref-db",
            hyperdisk_read_ahead_kb=4096,
            allow_diskless_core_mode=False,
            batch_launcher_image="launcher:v1",
            batch_container_image="",
            batch_msa_sa_email="",
            dws_max_wait_hours=168,
            base_image="base:v1",
        )
        tool = _DummyKfpTool({"name": "dummy"}, cfg)

        # _build_base_compile_env omits legacy Filestore/NFS/STORAGE_BACKEND vars and emits Hyperdisk ML vars
        env = tool._build_base_compile_env({"msa_machine": "n4-standard-8"})
        assert env["HYPERDISK_ML_DISK_NAME"] == "psp-ref-db-20261214-180000"
        assert env["HYPERDISK_DEVICE_NAME"] == "ref-db"
        assert env["HYPERDISK_MOUNT_POINT"] == "/mnt/disks/ref-db"
        assert env["HYPERDISK_READ_AHEAD_KB"] == "4096"
        assert env["BATCH_LAUNCHER_IMAGE"] == "launcher:v1"
        for removed in (
            "STORAGE_BACKEND",
            "NFS_SERVER",
            "NFS_PATH",
            "NFS_MOUNT_POINT",
            "NFS_MOUNT_OPTIONS",
            "NFS_READ_AHEAD_KB",
            "MSA_EXECUTION_BACKEND",
            "PREDICT_EXECUTION_BACKEND",
            "CACHE_BACKEND",
            "NETWORK",
        ):
            assert removed not in env

        # Explicit empty hyperdisk_disk_name="" signals diskless core mode (HYPERDISK_DEVICE_NAME="")
        env_diskless = tool._build_base_compile_env(
            {"msa_machine": "n4-standard-8"}, hyperdisk_disk_name=""
        )
        assert env_diskless["HYPERDISK_ML_DISK_NAME"] == ""
        assert env_diskless["HYPERDISK_DEVICE_NAME"] == ""

        # MagicMock config is safe (returns clean string/int fallbacks)
        mock_tool = _DummyKfpTool({"name": "dummy"}, mock.MagicMock())
        mock_env = mock_tool._build_base_compile_env({})
        assert isinstance(mock_env["HYPERDISK_READ_AHEAD_KB"], str)

        # _prepare_batch_msa_template defaults to debian-12, attaches Hyperdisk ML RO, and honors BATCH_CONTAINER_IMAGE
        with (
            mock.patch(
                "foldrun_app.core.batch.resolve_batch_network_and_subnet",
                return_value=(
                    "projects/123/global/networks/vpc1",
                    "projects/123/regions/us-central1/subnetworks/s1",
                ),
            ),
            mock.patch(
                "foldrun_app.core.batch.get_or_create_instance_template",
                return_value="projects/my-proj/global/instanceTemplates/tmpl-1",
            ) as mock_tmpl,
        ):
            url = tool._prepare_batch_msa_template(
                machine_type="n4-standard-8",
                vpc_network="projects/123/global/networks/vpc1",
                attached_disk_source="psp-ref-db-20261214-180000",
            )
            assert url.endswith("/tmpl-1")
            assert mock_tmpl.call_args.kwargs["source_image"] == batch.DEFAULT_BATCH_CONTAINER_IMAGE
            assert (
                mock_tmpl.call_args.kwargs["service_account_email"]
                == "batch-msa-sa@my-proj.iam.gserviceaccount.com"
            )
            assert (
                mock_tmpl.call_args.kwargs["attached_disk_source"] == "psp-ref-db-20261214-180000"
            )
            assert mock_tmpl.call_args.kwargs["attached_disk_device_name"] == "ref-db"
            assert mock_tmpl.call_args.kwargs["attached_disk_mode"] == "READ_ONLY"

            cfg.batch_container_image = "projects/my-proj/global/images/custom-img"
            tool._prepare_batch_msa_template(
                machine_type="g2-standard-12",
                vpc_network="projects/123/global/networks/vpc1",
                attached_disk_source="psp-ref-db-20261214-180000",
                is_gpu=True,
                accelerator_type="nvidia-l4",
                accelerator_count=1,
                enable_flex_start=True,
            )
            assert (
                mock_tmpl.call_args.kwargs["source_image"]
                == "projects/my-proj/global/images/custom-img"
            )
            assert mock_tmpl.call_args.kwargs["accelerator_count"] == 1
            assert mock_tmpl.call_args.kwargs["enable_flex_start"] is True

    def test_compile_and_submit_prepares_template_outside_lock_skips_no_msa_and_enforces_machine_family(
        self, tmp_path, monkeypatch
    ):
        from foldrun_app.core.compile_lock import GLOBAL_COMPILE_LOCK

        cfg = types.SimpleNamespace(
            project_id="my-proj",
            region="us-central1",
            zone="us-central1-a",
            bucket_name="my-bkt",
            databases_bucket_name="my-db-bkt",
            vpc_network="projects/123/global/networks/vpc1",
            hyperdisk_ml_disk_name="psp-ref-db-20261214-180000",
            hyperdisk_mount_point="/mnt/disks/ref-db",
            hyperdisk_read_ahead_kb=4096,
            allow_diskless_core_mode=False,
            batch_launcher_image="launcher:v1",
            batch_container_image="",
            batch_msa_sa_email="",
            dws_max_wait_hours=168,
            base_image="base:v1",
        )
        tool = _DummyKfpTool({"name": "dummy"}, cfg)
        lock_held_during_prep: list[bool] = []
        observed_env_url: list[str] = []

        def _fake_prep(*args, **kwargs):
            # GLOBAL_COMPILE_LOCK must NOT be held during GCE InstanceTemplate RPCs
            acquired = GLOBAL_COMPILE_LOCK.acquire(blocking=False)
            lock_held_during_prep.append(not acquired)
            if acquired:
                GLOBAL_COMPILE_LOCK.release()
            return "projects/my-proj/global/instanceTemplates/tmpl-live"

        def _fake_loader():
            observed_env_url.append(os.environ.get("BATCH_INSTANCE_TEMPLATE_URL", ""))
            return lambda: None

        with (
            mock.patch.object(
                tool, "_prepare_batch_msa_template", side_effect=_fake_prep
            ) as mock_prep,
            mock.patch("kfp.compiler.Compiler.compile"),
            mock.patch("foldrun_app.core.kfp_tools.vertex_ai.PipelineJob") as pj_cls,
        ):
            pj_cls.return_value.resource_name = (
                "projects/my-proj/locations/us-central1/pipelineJobs/p1"
            )
            tool._compile_and_submit_kfp_pipeline(
                pipeline_loader=_fake_loader,
                package_path=str(tmp_path / "p1.yaml"),
                hardware_config={"msa_machine": "n4-standard-8"},
                vpc_network="projects/123/global/networks/vpc1",
                hyperdisk_disk_name="psp-ref-db-20261214-180000",
                job_kwargs={
                    "display_name": "run-1",
                    "template_path": str(tmp_path / "p1.yaml"),
                    "job_id": "run-1",
                    "pipeline_root": "gs://my-bkt/root",
                },
                service_account="pipelines-sa@my-proj.iam.gserviceaccount.com",
            )
            assert lock_held_during_prep == [False]
            assert observed_env_url == ["projects/my-proj/global/instanceTemplates/tmpl-live"]
            assert mock_prep.call_count == 1
            assert (
                mock_prep.call_args.kwargs["attached_disk_source"] == "psp-ref-db-20261214-180000"
            )

            # use_msa=False skips template prep completely
            tool._compile_and_submit_kfp_pipeline(
                pipeline_loader=_fake_loader,
                package_path=str(tmp_path / "p2.yaml"),
                hardware_config={"msa_machine": "n4-standard-8", "use_msa": False},
                vpc_network="projects/123/global/networks/vpc1",
                hyperdisk_disk_name="psp-ref-db-20261214-180000",
                job_kwargs={
                    "display_name": "run-fast",
                    "template_path": str(tmp_path / "p2.yaml"),
                    "job_id": "run-fast",
                    "pipeline_root": "gs://my-bkt/root",
                },
                service_account="pipelines-sa@my-proj.iam.gserviceaccount.com",
            )
            assert mock_prep.call_count == 1

            # Incompatible legacy machine family MUST fail fast even when BATCH_INSTANCE_TEMPLATE_URL is set
            monkeypatch.setenv(
                "BATCH_INSTANCE_TEMPLATE_URL",
                "projects/my-proj/global/instanceTemplates/pre-supplied",
            )
            with pytest.raises(ValueError, match=r"Hyperdisk ML"):
                tool._compile_and_submit_kfp_pipeline(
                    pipeline_loader=_fake_loader,
                    package_path=str(tmp_path / "p3.yaml"),
                    hardware_config={"msa_machine": "n2d-standard-16"},
                    vpc_network="projects/123/global/networks/vpc1",
                    hyperdisk_disk_name="psp-ref-db-20261214-180000",
                    job_kwargs={
                        "display_name": "run-bad-machine",
                        "template_path": str(tmp_path / "p3.yaml"),
                        "job_id": "run-bad-machine",
                        "pipeline_root": "gs://my-bkt/root",
                    },
                    service_account="pipelines-sa@my-proj.iam.gserviceaccount.com",
                )

    def test_terraform_isolates_batch_msa_sa_and_removes_filestore_psa(self):
        tf_dir = Path(__file__).resolve().parents[3] / "terraform"
        batch_tf = (tf_dir / "batch.tf").read_text(encoding="utf-8")
        main_tf = (tf_dir / "main.tf").read_text(encoding="utf-8")
        agent_tf = (tf_dir / "agent.tf").read_text(encoding="utf-8")
        assert 'resource "google_service_account" "batch_msa"' in batch_tf
        assert 'account_id   = "batch-msa-sa"' in batch_tf
        assert "objects/batch_msa_jobs/" in batch_tf
        assert "objects/pipeline_runs/" not in batch_tf
        # batch-msa-sa writes ONLY to text MSA caches (NEVER caches/af2_features_cache/)
        assert "objects/caches/shared_msas_cache/" in batch_tf
        assert "objects/caches/of3_msas_cache/" in batch_tf
        assert "objects/caches/af2_features_cache/" not in batch_tf
        assert "roles/storage.objectCreator" in batch_tf
        # Ephemeral batch_msa_jobs/ scratch prefix has an explicit Delete lifecycle rule
        assert 'matches_prefix = ["batch_msa_jobs/"]' in main_tf
        # Phase 2 Zero-Filestore / Zero-PSA Terraform invariants
        assert "google_filestore_instance" not in main_tf
        assert "google_service_networking_connection" not in main_tf
        assert "file.googleapis.com" not in main_tf
        assert "servicenetworking.googleapis.com" not in main_tf
        assert "roles/file.viewer" not in agent_tf
        # Ensure batch_msa is NOT granted access to databases_bucket
        uncommented = "\n".join(
            line for line in batch_tf.splitlines() if not line.lstrip().startswith("#")
        )
        for block in uncommented.split("resource "):
            if "batch_msa" in block:
                assert "databases_bucket" not in block


class TestBatchObservabilityAndProgress:
    """Tests for deep links, lifecycle streaming, heartbeats, error logging, and GCS progress."""

    def test_build_batch_logs_explorer_url_escaping_and_validation(self):
        url = batch_launcher.build_batch_logs_explorer_url("my-proj", "job-uid_123")
        assert url.startswith("https://console.cloud.google.com/logs/query;query=")
        assert url.endswith("?project=my-proj")
        assert "projects%2Fmy-proj%2Flogs%2Fbatch_task_logs" in url
        assert "labels.job_uid%3D%22job-uid_123%22" in url
        assert "\n" not in url

        with pytest.raises(ValueError, match="Invalid GCP project_id"):
            batch_launcher.build_batch_logs_explorer_url('bad"proj', "uid-1")
        with pytest.raises(ValueError, match="Invalid Cloud Batch job_uid"):
            batch_launcher.build_batch_logs_explorer_url("my-proj", 'uid-1" OR true')
        with pytest.raises(ValueError, match="Invalid Cloud Batch job_id"):
            batch_launcher.build_batch_console_url("my-proj", "us-central1", "bad/id")

    def test_submit_and_run_log_deep_links_and_zero_logging_calls_on_success(self, caplog):
        fake_client = FakeBatchClient(
            [
                make_batch_job_state(
                    "QUEUED",
                    uid="uid-live-42",
                    events=["Job state is set from QUEUED to SCHEDULED"],
                ),
                make_batch_job_state(
                    "RUNNING",
                    uid="uid-live-42",
                    events=[
                        "Job state is set from QUEUED to SCHEDULED",
                        "Runnable 0 started",
                    ],
                    machine_type="n4-standard-8",
                ),
                make_batch_job_state(
                    "SUCCEEDED",
                    uid="uid-live-42",
                    events=[
                        "Job state is set from QUEUED to SCHEDULED",
                        "Runnable 0 started",
                        "Job succeeded",
                    ],
                    machine_type="n4-standard-8",
                ),
            ]
        )
        fake_client.created_uid = "uid-live-42"

        # Patch create_job to return a job with uid populated
        orig_create = fake_client.create_job

        def _create_with_uid(request):
            res = orig_create(request)
            res.uid = "uid-live-42"
            return res

        fake_client.create_job = _create_with_uid

        with (
            caplog.at_level("INFO", logger="batch_runner.batch_launcher"),
            mock.patch.object(batch_launcher, "tail_batch_task_logs") as mock_tail,
        ):
            job_name, final_job = batch_launcher.run_container_batch_job(
                project_id="my-proj",
                region="us-central1",
                zone="us-central1-a",
                job_id="psp-msa-of3-obs",
                image_uri="us-central1-docker.pkg.dev/my-proj/repo/of3:latest",
                mode="msa",
                request_gcs_uri="gs://my-bkt/runs/p1/req.json",
                machine_type="n4-standard-8",
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-1",
                initial_interval=0.01,
                max_interval=0.01,
                client=fake_client,
                auth_session=mock.MagicMock(),
            )

        assert job_name.endswith("/psp-msa-of3-obs")
        assert final_job.uid == "uid-live-42"
        # Zero Cloud Logging read quota consumed on happy path
        mock_tail.assert_not_called()

        msgs = [r.getMessage() for r in caplog.records]
        assert any("Batch Console:" in m and "psp-msa-of3-obs" in m for m in msgs)
        assert any("Batch Logs Explorer:" in m and "uid-live-42" in m for m in msgs)
        assert any("SUBMITTED -> QUEUED" in m for m in msgs)
        assert any("QUEUED -> RUNNING" in m for m in msgs)
        assert any("RUNNING -> SUCCEEDED" in m for m in msgs)
        assert any("selected machine_type=n4-standard-8" in m for m in msgs)
        # Deduplication: repeated event logged exactly once
        assert sum("Runnable 0 started" in m for m in msgs) == 1
        assert sum("QUEUED to SCHEDULED" in m for m in msgs) == 1

    def test_poll_batch_job_emits_periodic_heartbeat(self, caplog):
        fake_client = FakeBatchClient(
            [
                make_batch_job_state("RUNNING", uid="uid-hb", machine_type="n4-standard-8"),
                make_batch_job_state("RUNNING", uid="uid-hb", machine_type="n4-standard-8"),
                make_batch_job_state("SUCCEEDED", uid="uid-hb", machine_type="n4-standard-8"),
            ]
        )
        # Simulate monotonic clock jumping past 120s between RUNNING polls
        clock = iter([0.0, 1.0, 130.0, 135.0])
        with (
            caplog.at_level("INFO", logger="batch_runner.batch_launcher"),
            mock.patch.object(batch_launcher.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(batch_launcher.time, "sleep"),
        ):
            batch_launcher.poll_batch_job(
                "projects/my-proj/locations/us-central1/jobs/j-hb",
                project_id="my-proj",
                initial_interval=0.01,
                max_interval=0.01,
                heartbeat_interval_seconds=120.0,
                client=fake_client,
            )

        assert any("[batch-lifecycle] Heartbeat:" in r.getMessage() for r in caplog.records)

    def test_poll_batch_job_failure_logs_error_before_raise_with_50_line_tail_and_fallback(
        self, caplog
    ):
        failed_client = FakeBatchClient(
            [make_batch_job_state("FAILED", uid="uid-fail-9", events=["Runnable 1 exit 1"])]
        )
        with (
            caplog.at_level("ERROR", logger="batch_runner.batch_launcher"),
            mock.patch.object(batch_launcher, "tail_batch_task_logs", return_value="") as mock_tail,
            pytest.raises(RuntimeError, match="inspect full worker logs at:"),
        ):
            batch_launcher.poll_batch_job(
                "projects/my-proj/locations/us-central1/jobs/j-fail",
                project_id="my-proj",
                initial_interval=0.01,
                client=failed_client,
                console_url="https://console.cloud.google.com/batch/jobsDetail/regions/us-central1/jobs/j-fail?project=my-proj",
            )

        mock_tail.assert_called_once_with("my-proj", "uid-fail-9", max_lines=50)
        err_records = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(err_records) == 1
        assert "uid-fail-9" in err_records[0].getMessage()
        assert "Batch Logs Explorer:" in err_records[0].getMessage()

    def test_progress_reporter_and_offset_stream_reader_with_retry_and_nonfatal_errors(
        self, caplog
    ):
        from batch_runner.progress import ProgressReporter, ProgressStreamReader

        gcs = InMemoryGCSClient()
        uri = "gs://my-bkt/pipeline_runs/r1/batch_progress.jsonl"
        reader = ProgressStreamReader(uri, client=gcs)
        reporter = ProgressReporter(uri, client=gcs)

        # Missing object -> empty list (no error)
        assert reader.read_new_events() == []
        assert reader.offset == 0

        reporter.emit("db_check", "DB mount ready")
        ev1 = reader.read_new_events()
        assert len(ev1) == 1
        assert ev1[0]["phase"] == "db_check"
        offset_after_1 = reader.offset
        assert offset_after_1 > 0

        # No new bytes -> HTTP 416 handled cleanly, offset unchanged
        assert reader.read_new_events() == []
        assert reader.offset == offset_after_1

        reporter.emit("hmmer_start", "Starting jackhmmer uniref90")
        reporter.emit("hmmer_done", "Completed jackhmmer uniref90 in 12.3s")
        ev2 = reader.read_new_events()
        assert [e["phase"] for e in ev2] == ["hmmer_start", "hmmer_done"]
        assert reader.offset > offset_after_1

        # Cloud Batch task retry (shorter blob): fresh worker overwrites blob shorter than
        # previous offset; reader detects new attempt_id/truncation and emits Attempt 2 cleanly.
        attempt2_reporter = ProgressReporter(uri, client=gcs)
        attempt2_reporter.emit("db_check", "Attempt 2 DB mount ready")
        ev_retry = reader.read_new_events()
        assert len(ev_retry) == 1
        assert ev_retry[0]["message"] == "Attempt 2 DB mount ready"
        assert 0 < reader.offset < offset_after_1 + 100

        # Cloud Batch task retry (blob >= previous offset!): Attempt 3 writes MORE bytes than
        # Attempt 2's previous offset before the next poll tick; attempt_id reset ensures zero
        # dropped milestones and zero mid-line JSON truncation.
        attempt3_reporter = ProgressReporter(uri, client=gcs)
        attempt3_reporter.emit("db_check", "Attempt 3 DB mount ready")
        attempt3_reporter.emit("cache_hit", "Attempt 3 fast cache hit with extra details")
        attempt3_reporter.emit("completed", "Attempt 3 completed cleanly")
        ev_retry_larger = reader.read_new_events()
        assert [e["phase"] for e in ev_retry_larger] == ["db_check", "cache_hit", "completed"]
        assert ev_retry_larger[0]["message"] == "Attempt 3 DB mount ready"

        # Bounded reads & cumulative byte budget: oversized blob without newlines never OOMs
        # or accumulates unbounded partial buffers, and stops cleanly after max_total_bytes.
        bounded_uri = "gs://my-bkt/batch_msa_jobs/j-oom/batch_progress.jsonl"
        bounded_reader = ProgressStreamReader(
            bounded_uri,
            client=gcs,
            max_chunk_bytes=1024,
            max_total_bytes=2048,
        )
        gcs.put_bytes(bounded_uri, b"X" * 200_000)
        assert bounded_reader.read_new_events() == []
        assert bounded_reader.total_bytes_read == 1024
        # Second large overwrite hits cumulative 2048-byte cap and stops polling gracefully
        gcs.put_bytes(bounded_uri, b"Y" * 200_000)
        assert bounded_reader.read_new_events() == []
        assert bounded_reader.total_bytes_read == 2048
        # Further writes after budget exhaustion perform zero reads
        gcs.put_text(bounded_uri, '{"phase":"late","message":"ignored"}\n')
        assert bounded_reader.read_new_events() == []
        assert bounded_reader.total_bytes_read == 2048

        # Transient NotFound / RequestRangeNotSatisfiable during download returns [] cleanly
        for exc_obj in (gexc.NotFound("gone"), gexc.RequestRangeNotSatisfiable("416")):
            flaky_client = mock.MagicMock()
            flaky_blob = mock.MagicMock(generation=1, size=100)
            flaky_blob.download_as_bytes.side_effect = exc_obj
            flaky_client.bucket.return_value.get_blob.return_value = flaky_blob
            assert ProgressStreamReader(bounded_uri, client=flaky_client).read_new_events() == []

        # Poll integration streams newly appended milestones into KFP logs & resets on retry
        poll_calls = 0

        def _get_job(request):
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                reporter.emit("template_bundle", "Bundled 5 matched templates")
                return make_batch_job_state("RUNNING", uid="uid-prog")
            reporter.emit("completed", "Done")
            return make_batch_job_state("SUCCEEDED", uid="uid-prog")

        fake_client = FakeBatchClient()
        fake_client.get_job = _get_job
        with caplog.at_level("INFO", logger="batch_runner.batch_launcher"):
            batch_launcher.poll_batch_job(
                "projects/my-proj/locations/us-central1/jobs/j-prog",
                project_id="my-proj",
                initial_interval=0.01,
                max_interval=0.01,
                progress_gcs_uri=uri,
                storage_client=gcs,
                client=fake_client,
            )
        log_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "[batch-progress] [template_bundle] Bundled 5 matched templates" in log_text
        assert "[batch-progress] [completed] Done" in log_text

        # Non-fatal when GCS upload raises
        broken_client = mock.MagicMock()
        broken_client.bucket.return_value.blob.return_value.upload_from_string.side_effect = (
            RuntimeError("transient gcs error")
        )
        broken_reporter = ProgressReporter(uri, client=broken_client)
        broken_reporter.emit("db_check", "Should not raise")

    def test_launcher_components_record_batch_correlation_metadata(self, tmp_path):
        from foldrun_app.core.msa_pipeline import create_batch_msa_launcher_component
        from foldrun_app.models.af2.pipeline.components.batch_data_pipeline import (
            create_af2_batch_data_pipeline_component,
        )

        # 1. batch_msa_launcher metadata & progress_gcs_uri staging
        gcs = InMemoryGCSClient()
        gcs.put_text("gs://my-bkt/runs/p1/in.json", json.dumps({"queries": {}}))
        msa_comp = create_batch_msa_launcher_component(
            "us-central1-docker.pkg.dev/p/r/batch-launcher:latest"
        )
        captured_msa_kwargs: dict[str, Any] = {}

        def _fake_msa_run(**kwargs):
            captured_msa_kwargs.update(kwargs)
            req = json.loads(gcs.get_text(kwargs["request_gcs_uri"]))
            assert req["progress_gcs_uri"] == kwargs["progress_gcs_uri"]
            gcs.put_text(req["output_query_gcs_uri"], json.dumps({"queries": {"q": {}}}))
            gcs.put_text(
                req["response_gcs_uri"],
                json.dumps(
                    {
                        "output_query_gcs_uri": req["output_query_gcs_uri"],
                        "matched_template_count": 0,
                        "query_metadata": {"msa_chains": 1},
                    }
                ),
            )
            return (
                f"projects/my-proj/locations/us-central1/jobs/{kwargs['job_id']}",
                make_batch_job_state("SUCCEEDED", uid="uid-msa-77"),
            )

        out_q = types.SimpleNamespace(
            uri="gs://my-bkt/runs/p1/updated_query_json",
            path=str(tmp_path / "updated_query_json.json"),
            metadata={},
        )
        out_tpl = types.SimpleNamespace(
            uri="gs://my-bkt/runs/p1/template_bundle",
            path=str(tmp_path / "template_bundle.tar"),
            metadata={},
        )
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch(
                "batch_runner.batch_launcher.run_container_batch_job", side_effect=_fake_msa_run
            ),
        ):
            msa_comp.python_func(
                query_json=types.SimpleNamespace(uri="gs://my-bkt/runs/p1/in.json"),
                ref_databases=types.SimpleNamespace(metadata={}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/p/r/of3:latest",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-1",
                updated_query_json=out_q,
                template_bundle=out_tpl,
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
                use_templates=False,
            )

        assert out_q.metadata["batch_job_id"] == captured_msa_kwargs["job_id"]
        assert out_q.metadata["batch_job_uid"] == "uid-msa-77"
        assert "jobsDetail/regions/us-central1/jobs/" in out_q.metadata["batch_console_url"]
        assert "uid-msa-77" in out_q.metadata["batch_logs_url"]
        assert captured_msa_kwargs["progress_gcs_uri"].endswith("/batch_progress.jsonl")

        # 2. batch_data_pipeline (AF2) metadata & progress_gcs_uri staging
        seq_file = tmp_path / "seq.fasta"
        seq_file.write_text(">q\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ\n", encoding="utf-8")
        gcs.put_text("gs://my-bkt/runs/af2/seq.fasta", seq_file.read_text(encoding="utf-8"))
        af2_comp = create_af2_batch_data_pipeline_component(
            "us-central1-docker.pkg.dev/p/r/batch-launcher:latest"
        )
        captured_af2_kwargs: dict[str, Any] = {}

        def _fake_af2_run(**kwargs):
            captured_af2_kwargs.update(kwargs)
            req = json.loads(gcs.get_text(kwargs["request_gcs_uri"]))
            assert req["progress_gcs_uri"] == kwargs["progress_gcs_uri"]
            gcs.put_bytes(req["features_gcs_uri"], b"fake-pickle-bytes")
            gcs.put_text(
                req["response_gcs_uri"],
                json.dumps(
                    {
                        "features_metadata": {"msa_method": "jackhmmer"},
                        "msas_metadata": {"uniref90": 42},
                        "cache_hit": False,
                        "cache_key": "monomer_abc",
                    }
                ),
            )
            return (
                f"projects/my-proj/locations/us-central1/jobs/{kwargs['job_id']}",
                make_batch_job_state("SUCCEEDED", uid="uid-af2-88"),
            )

        feat_out = types.SimpleNamespace(
            uri="gs://my-bkt/runs/af2/features", path=str(tmp_path / "features"), metadata={}
        )
        msas_out = types.SimpleNamespace(
            uri="gs://my-bkt/runs/af2/msas", path=str(tmp_path / "msas"), metadata={}
        )
        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs),
            mock.patch(
                "batch_runner.batch_launcher.run_container_batch_job", side_effect=_fake_af2_run
            ),
            mock.patch("batch_runner.pickle_audit.validate_features_pickle_blob"),
        ):
            af2_comp.python_func(
                sequence=types.SimpleNamespace(
                    uri="gs://my-bkt/runs/af2/seq.fasta", path=str(seq_file)
                ),
                ref_databases=types.SimpleNamespace(metadata={}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/p/r/af2:latest",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/tmpl-1",
                use_small_bfd=True,
                max_template_date="2026-12-01",
                msa_method="jackhmmer",
                msas=msas_out,
                features=feat_out,
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
            )

        assert feat_out.metadata["batch_job_id"] == captured_af2_kwargs["job_id"]
        assert feat_out.metadata["batch_job_uid"] == "uid-af2-88"
        assert "jobsDetail/regions/us-central1/jobs/" in feat_out.metadata["batch_console_url"]
        assert "uid-af2-88" in feat_out.metadata["batch_logs_url"]
        assert captured_af2_kwargs["progress_gcs_uri"].endswith("/batch_progress.jsonl")

    def test_analyze_job_deep_guidance_covers_batch_msa_launcher(self):
        from foldrun_app.core.tools.analyze_job_deep import AnalyzeJobDeepTool

        tool = AnalyzeJobDeepTool.__new__(AnalyzeJobDeepTool)
        guidance = tool._get_diagnostic_guidance(["batch-msa-launcher"])
        assert any("Cloud Batch" in cause for cause in guidance["likely_causes"])
        assert any("Logs Explorer" in act for act in guidance["recommended_actions"])

    def test_round2_hardening_launcher_image_batch_inputs_and_input_confinement(
        self, tmp_path, monkeypatch
    ):
        """Verify fallback image blocking, submit_container_batch_job input validation, and input URI confinement."""
        monkeypatch.setitem(sys.modules, "config", af2_config)
        from foldrun_app.core.pipeline_utils import (
            _PINNED_FALLBACK_PYTHON_IMAGE,
            get_configure_seeds_component,
        )
        from foldrun_app.models.af2.pipeline.components.batch_data_pipeline import (
            create_af2_batch_data_pipeline_component,
        )
        from foldrun_app.models.af2.pipeline.components.configure_run import (
            create_configure_run_component,
        )

        # 1. Unpinned python:3.13-slim is unconditionally rejected everywhere; pinned fallback rejected when disabled
        for bad_img, allow_fb in (
            ("python:3.13-slim", False),
            ("python:3.13-slim", True),
            (batch_launcher.PINNED_FALLBACK_PYTHON_IMAGE, False),
        ):
            with pytest.raises(ValueError, match="not permitted"):
                batch_launcher.resolve_launcher_image(bad_img, allow_unpinned_fallback=allow_fb)
            with pytest.raises(ValueError, match="not permitted"):
                get_configure_seeds_component(bad_img, allow_unpinned_fallback=allow_fb)
            with pytest.raises(ValueError, match="not permitted"):
                create_configure_run_component(bad_img, allow_unpinned_fallback=allow_fb)
        assert _PINNED_FALLBACK_PYTHON_IMAGE == batch_launcher.PINNED_FALLBACK_PYTHON_IMAGE

        # 2. submit_container_batch_job validates job_id, image_uri, cross-project template/SA, device_name, and mount_path
        valid_kwargs: dict[str, Any] = {
            "project_id": "my-proj",
            "region": "us-central1",
            "zone": "us-central1-a",
            "job_id": "psp-msa-of3-abc123",
            "image_uri": "us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
            "mode": "msa",
            "request_gcs_uri": "gs://my-bkt/batch_msa_jobs/psp-msa-of3-abc123/batch_request.json",
            "machine_type": "n4-standard-8",
            "hyperdisk_device_name": "ref-db",
            "hyperdisk_mount_path": "/mnt/disks/ref-db",
            "instance_template_url": "projects/my-proj/global/instanceTemplates/t1",
            "service_account_email": "batch-msa-sa@my-proj.iam.gserviceaccount.com",
            "client": FakeBatchClient(),
        }
        for field, bad_val, pattern in (
            ("job_id", "BAD_JOB/ID", "Invalid Cloud Batch job_id"),
            ("image_uri", "docker.io/evil/img:latest", "Invalid Cloud Batch worker image_uri"),
            (
                "instance_template_url",
                "projects/other-proj/global/instanceTemplates/t1",
                "Invalid or cross-project instance_template_url",
            ),
            (
                "service_account_email",
                "batch-msa-sa@other-proj.iam.gserviceaccount.com",
                "Invalid or cross-project service_account_email",
            ),
            ("hyperdisk_device_name", "BAD;DEV", r"(?i)device|invalid"),
            ("hyperdisk_mount_path", "/mnt/disks/../etc", r"(?i)mount|path|invalid"),
        ):
            bad_kw = dict(valid_kwargs)
            bad_kw[field] = bad_val
            with pytest.raises(ValueError, match=pattern):
                batch_launcher.submit_container_batch_job(**bad_kw)

        # 3. Cross-bucket query_json.uri / sequence.uri rejected upfront before Cloud Batch submission
        msa_op = create_batch_msa_launcher_component("", allow_unpinned_fallback=True)
        with pytest.raises(ValueError, match="Unauthorized bucket mismatch"):
            msa_op.python_func(
                query_json=make_artifact("", "gs://foreign-bkt/runs/1/query.json"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                updated_query_json=make_artifact(str(tmp_path / "q"), "gs://my-bkt/runs/1/q"),
                template_bundle=make_artifact(str(tmp_path / "t"), "gs://my-bkt/runs/1/t"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_format="of3",
            )

        af2_op = create_af2_batch_data_pipeline_component("", allow_unpinned_fallback=True)
        fasta = tmp_path / "seq.fasta"
        fasta.write_text(">q\nACDEFGHIK\n")
        with pytest.raises(ValueError, match="Unauthorized bucket mismatch"):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://foreign-bkt/runs/1/seq.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/1/msas"),
                features=make_artifact("", "gs://my-bkt/runs/1/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )

        # 4. Path traversal in staged AF2 msas/* blobs is rejected before promotion
        import pickle

        import numpy as np

        good_pkl = pickle.dumps({"aatype": np.zeros((9, 21), dtype=np.float32)}, protocol=4)
        gcs_trav = InMemoryGCSClient()

        def _on_trav_create(req, _name):
            staged = json.loads(
                gcs_trav.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
            )
            gcs_trav.put_bytes(staged["features_gcs_uri"], good_pkl)
            # Inject a raw GCS object containing a '..' segment directly into storage
            gcs_trav._store[("my-bkt", f"batch_msa_jobs/{req.job_id}/msas/../escape.sto")] = (
                b"pwned"
            )
            gcs_trav.put_text(staged["response_gcs_uri"], "{}")

        with (
            mock.patch("google.cloud.storage.Client", return_value=gcs_trav),
            mock.patch(
                "google.cloud.batch_v1alpha.BatchServiceClient",
                return_value=FakeBatchClient(on_create=_on_trav_create),
            ),
            mock.patch.object(
                batch_launcher,
                "build_parent_cancel_checker",
                return_value=(lambda: False, lambda: None),
            ),
            pytest.raises(ValueError, match="Unsafe relative MSA blob path"),
        ):
            af2_op.python_func(
                sequence=make_artifact(str(fasta), "gs://my-bkt/runs/9/seq.fasta"),
                ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                project="my-proj",
                region="us-central1",
                zone="us-central1-a",
                cache_bucket="my-bkt",
                worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/af2:v1",
                machine_type="n4-standard-8",
                instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                use_small_bfd=True,
                max_template_date="2025-01-01",
                msa_method="jackhmmer",
                msas=make_artifact("", "gs://my-bkt/runs/9/msas"),
                features=make_artifact("", "gs://my-bkt/runs/9/features"),
                hyperdisk_device_name="ref-db",
                hyperdisk_mount_path="/mnt/disks/ref-db",
                hyperdisk_read_ahead_kb=4096,
                model_preset="monomer",
            )

        # 5. Numeric project_id resolves canonical string project ID for template URL & SA email (and fails closed if unresolved)
        batch_launcher._CANONICAL_PROJECT_ID_CACHE.clear()
        with mock.patch("google.cloud.compute_v1.ProjectsClient") as mock_proj_cls:
            mock_proj_cls.return_value.get.return_value = types.SimpleNamespace(name="my-proj")
            num_client = FakeBatchClient()
            res = batch_launcher.submit_container_batch_job(
                **{
                    **valid_kwargs,
                    "project_id": "123456789",
                    "service_account_email": "",
                    "client": num_client,
                }
            )
            assert res["job_id"] == "psp-msa-of3-abc123"
            assert (
                num_client.created_requests[0].job.allocation_policy.service_account.email
                == "batch-msa-sa@my-proj.iam.gserviceaccount.com"
            )
        batch_launcher._CANONICAL_PROJECT_ID_CACHE.clear()
        with (
            mock.patch(
                "google.cloud.compute_v1.ProjectsClient",
                side_effect=RuntimeError("api unavailable"),
            ),
            mock.patch(
                "google.cloud.resourcemanager_v3.ProjectsClient",
                side_effect=RuntimeError("rm unavailable"),
            ),
            pytest.raises(ValueError, match="failed to resolve canonical GCP project ID"),
        ):
            batch_launcher.submit_container_batch_job(
                **{
                    **valid_kwargs,
                    "project_id": "999999999",
                    "instance_template_url": "projects/999999999/global/instanceTemplates/t1",
                    "service_account_email": "",
                    "client": FakeBatchClient(),
                }
            )

        # 6. Unpromoted batch_msa_jobs/ alignment URIs are rejected across OF3, Boltz-2, and ESMFold 2
        for fmt, payload_text in (
            (
                "of3",
                json.dumps(
                    {
                        "queries": {
                            "q1": {
                                "chains": [
                                    {
                                        "molecule_type": "protein",
                                        "chain_ids": ["A"],
                                        "sequence": "ACDEF",
                                        "main_msa_file_paths": [
                                            "gs://my-bkt/batch_msa_jobs/other-job/evil.sto"
                                        ],
                                    }
                                ]
                            }
                        }
                    }
                ),
            ),
            (
                "boltz2",
                yaml.safe_dump(
                    {
                        "version": 1,
                        "sequences": [
                            {
                                "protein": {
                                    "id": "A",
                                    "sequence": "ACDEF",
                                    "msa": "gs://my-bkt/batch_msa_jobs/other-job/evil.a3m",
                                }
                            }
                        ],
                    }
                ),
            ),
            (
                "esmfold2",
                json.dumps(
                    {
                        "name": "test_job",
                        "sequences": [
                            {
                                "protein": {
                                    "id": "A",
                                    "sequence": "ACDEF",
                                    "msa": "gs://my-bkt/batch_msa_jobs/other-job/evil.a3m",
                                }
                            }
                        ],
                    }
                ),
            ),
        ):
            gcs_scratch = InMemoryGCSClient()
            gcs_scratch.put_text("gs://my-bkt/runs/s/query", "{}")

            def _on_scratch(req, _name, _payload=payload_text, _gcs=gcs_scratch):
                staged = json.loads(
                    _gcs.get_text(f"gs://my-bkt/batch_msa_jobs/{req.job_id}/batch_request.json")
                )
                _gcs.put_text(staged["output_query_gcs_uri"], _payload)
                _gcs.put_text(
                    staged["response_gcs_uri"],
                    json.dumps({"output_query_gcs_uri": staged["output_query_gcs_uri"]}),
                )

            with (
                mock.patch("google.cloud.storage.Client", return_value=gcs_scratch),
                mock.patch(
                    "google.cloud.batch_v1alpha.BatchServiceClient",
                    return_value=FakeBatchClient(on_create=_on_scratch),
                ),
                mock.patch.object(
                    batch_launcher,
                    "build_parent_cancel_checker",
                    return_value=(lambda: False, lambda: None),
                ),
                pytest.raises(ValueError, match="Unpromoted mutable scratch"),
            ):
                msa_op.python_func(
                    query_json=make_artifact("", "gs://my-bkt/runs/s/query"),
                    ref_databases=make_artifact("", "/mnt/disks/ref-db", {}),
                    project="my-proj",
                    region="us-central1",
                    zone="us-central1-a",
                    cache_bucket="my-bkt",
                    worker_image="us-central1-docker.pkg.dev/my-proj/foldrun-repo/of3:v1",
                    machine_type="n4-standard-8",
                    instance_template_url="projects/my-proj/global/instanceTemplates/t1",
                    updated_query_json=make_artifact(
                        str(tmp_path / f"s_{fmt}_q"), f"gs://my-bkt/runs/s/{fmt}_q"
                    ),
                    template_bundle=make_artifact(
                        str(tmp_path / f"s_{fmt}_t"), f"gs://my-bkt/runs/s/{fmt}_t"
                    ),
                    hyperdisk_device_name="ref-db",
                    hyperdisk_mount_path="/mnt/disks/ref-db",
                    hyperdisk_read_ahead_kb=4096,
                    model_format=fmt,
                    use_templates=False,
                )


class TestSharedLauncherAndPipelineEnvHelpers:
    """Direct unit tests for shared batch_runner and pipeline_utils helpers."""

    def test_format_batch_job_failure_and_metadata(self):
        job = make_batch_job_state("FAILED", uid="uid-helper-7", events=["Exit code 137"])
        meta = batch_launcher.build_batch_job_metadata("my-proj", "us-central1", "job-abc", job)
        assert meta["batch_job_id"] == "job-abc"
        assert meta["batch_job_uid"] == "uid-helper-7"
        assert "jobs/job-abc" in meta["batch_console_url"]
        assert "uid-helper-7" in meta["batch_logs_url"]

        msg = batch_launcher.format_batch_job_failure(
            job,
            job_name="projects/my-proj/locations/us-central1/jobs/job-abc",
            state_name="FAILED",
            project_id="my-proj",
            max_log_lines=20,
            tail_fn=lambda p, u, max_lines=50: f"tail({p},{u},{max_lines})",
        )
        assert "Exit code 137" in msg
        assert "tail(my-proj,uid-helper-7,20)" in msg
        assert "Batch Logs Explorer:" in msg

    def test_promote_staged_prefix_blobs_and_bounded_uri(self):
        from batch_runner.gcs_cache import (
            download_bounded_uri,
            promote_staged_prefix_blobs,
            upload_text_blob,
        )

        gcs = InMemoryGCSClient()
        upload_text_blob("gs://bkt/stage/a.sto", "hello", client=gcs)
        assert (
            download_bounded_uri("gs://bkt/stage/a.sto", max_bytes=16, label="test", client=gcs)
            == b"hello"
        )
        with pytest.raises(ValueError, match="exceeds safety limit"):
            download_bounded_uri("gs://bkt/stage/a.sto", max_bytes=2, label="test", client=gcs)

        bkt = gcs.bucket("bkt")
        promoted = promote_staged_prefix_blobs(
            bkt,
            bkt,
            "stage",
            "final/msas",
            max_blobs=4,
            max_total_bytes=1024,
            label="core MSA",
            src_bucket_name="bkt",
            dst_bucket_name="bkt",
        )
        assert promoted == {"gs://bkt/stage/a.sto": "gs://bkt/final/msas/a.sto"}
        assert gcs.get_text("gs://bkt/final/msas/a.sto") == "hello"
        assert bkt.get_blob("stage/a.sto") is None

    def test_load_shared_pipeline_env_reflects_live_os_environ(self, monkeypatch):
        from foldrun_app.core.pipeline_utils import load_shared_pipeline_env

        monkeypatch.setenv("HYPERDISK_ML_DISK_NAME", "psp-ref-db-20261216-010203")
        monkeypatch.setenv("HYPERDISK_DEVICE_NAME", "")
        monkeypatch.setenv("HYPERDISK_MOUNT_POINT", "/mnt/custom/ref")
        monkeypatch.setenv("HYPERDISK_READ_AHEAD_KB", "8192")
        monkeypatch.setenv("GCS_BUCKET_NAME", "pipe-bkt")
        monkeypatch.delenv("GCS_DATABASES_BUCKET", raising=False)
        env = load_shared_pipeline_env()
        assert env.hyperdisk_ml_disk_name == "psp-ref-db-20261216-010203"
        assert env.hyperdisk_device_name == ""
        assert env.hyperdisk_mount_point == "/mnt/custom/ref"
        assert env.hyperdisk_read_ahead_kb == 8192
        assert env.gcs_databases_bucket == "pipe-bkt"
