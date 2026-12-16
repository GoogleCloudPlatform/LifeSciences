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

"""Unit tests for Zonal Hyperdisk ML lifecycle, discovery, sizing, and blue/green hydration."""

from __future__ import annotations

import builtins
import logging
import math
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from google.api_core import exceptions as api_exceptions
from google.cloud import compute_v1

from foldrun_app.core import hyperdisk


class _FakeOperation:
    """Minimal GCE LRO fake supporting .result()."""

    def __init__(self, callback=None):
        self._callback = callback

    def result(self, timeout=None):
        if self._callback:
            return self._callback()
        return None


def _make_disk(
    name: str,
    *,
    zone: str = "us-central1-a",
    disk_type: str = "hyperdisk-ml",
    size_gb: int = 2000,
    provisioned_throughput: int = 1200,
    access_mode: str = "READ_ONLY_MANY",
    status: str = "READY",
    labels: dict[str, str] | None = None,
    label_fingerprint: str = "fp-initial",
    users: list[str] | None = None,
    creation_timestamp: str = "2026-12-14T18:00:00.000-08:00",
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        type_=f"https://www.googleapis.com/compute/v1/projects/test-project/zones/{zone}/diskTypes/{disk_type}",
        size_gb=size_gb,
        provisioned_throughput=provisioned_throughput,
        access_mode=access_mode,
        status=status,
        labels=dict(labels or {}),
        label_fingerprint=label_fingerprint,
        users=list(users or []),
        creation_timestamp=creation_timestamp,
        self_link=f"https://www.googleapis.com/compute/v1/projects/test-project/zones/{zone}/disks/{name}",
    )


class _FakeDisksClient:
    """In-memory compute_v1.DisksClient fake enforcing exact SDK 1.51.0 signatures."""

    def __init__(self, disks: builtins.list[SimpleNamespace] | None = None):
        self.disks: dict[str, SimpleNamespace] = {d.name: d for d in (disks or [])}
        self.calls: list[tuple[str, Any]] = []
        self.list_requests: list[compute_v1.ListDisksRequest] = []
        self.update_requests: list[compute_v1.UpdateDiskRequest] = []
        self.set_labels_calls: list[dict[str, Any]] = []
        self.deleted_names: list[str] = []
        self.delete_errors: dict[str, Exception] = {}
        self.set_labels_errors: dict[tuple[str, str], Exception] = {}
        self.set_labels_commit_before_error: set[tuple[str, str]] = set()
        self.users_sequence: dict[str, list[list[str]]] = {}
        self._fp_counter = 0

    def _next_fp(self) -> str:
        self._fp_counter += 1
        return f"fp-{self._fp_counter}"

    def insert(
        self,
        *,
        project: str,
        zone: str,
        disk_resource: compute_v1.Disk,
    ) -> _FakeOperation:
        self.calls.append(("insert", disk_resource.name))
        disk_type = (disk_resource.type_ or "").rsplit("/", 1)[-1]
        disk = _make_disk(
            disk_resource.name,
            zone=zone,
            disk_type=disk_type,
            size_gb=int(disk_resource.size_gb),
            provisioned_throughput=int(disk_resource.provisioned_throughput),
            access_mode=str(disk_resource.access_mode),
            status="READY",
            labels=dict(disk_resource.labels),
            label_fingerprint=self._next_fp(),
            users=[],
            creation_timestamp="2026-12-14T20:00:00.000-08:00",
        )
        self.disks[disk.name] = disk
        return _FakeOperation()

    def get(self, *, project: str, zone: str, disk: str) -> SimpleNamespace:
        self.calls.append(("get", disk))
        if disk not in self.disks:
            raise api_exceptions.NotFound(f"Disk {disk} not found")
        obj = self.disks[disk]
        if self.users_sequence.get(disk):
            obj.users = list(self.users_sequence[disk].pop(0))
        return obj

    def list(self, *, request: compute_v1.ListDisksRequest) -> builtins.list[SimpleNamespace]:
        # Enforce SDK 1.51.0 contract: filter MUST be passed via ListDisksRequest, not direct kwarg.
        assert isinstance(request, compute_v1.ListDisksRequest)
        self.list_requests.append(request)
        self.calls.append(("list", request.filter))
        flt = request.filter or ""
        matched: list[SimpleNamespace] = []
        for disk in self.disks.values():
            ok = True
            for clause in [c.strip() for c in flt.split("AND") if c.strip()]:
                if clause.startswith("labels.") and "=" in clause:
                    lhs, rhs = clause.split("=", 1)
                    key = lhs.removeprefix("labels.").strip()
                    val = rhs.strip().strip('"').strip("'")
                    if disk.labels.get(key) != val:
                        ok = False
                        break
            if ok:
                matched.append(disk)
        return matched

    def update(self, *, request: compute_v1.UpdateDiskRequest) -> _FakeOperation:
        # Enforce SDK 1.51.0 contract: UpdateDiskRequest.paths is str ("accessMode"), not FieldMask.
        assert isinstance(request, compute_v1.UpdateDiskRequest)
        assert isinstance(request.paths, str)
        self.update_requests.append(request)
        self.calls.append(
            ("update", request.disk, request.paths, request.disk_resource.access_mode)
        )

        def _apply():
            if request.disk not in self.disks:
                raise api_exceptions.NotFound(f"Disk {request.disk} not found")
            d = self.disks[request.disk]
            if request.paths == "accessMode":
                d.access_mode = request.disk_resource.access_mode
            # Simulate GCE rotating label_fingerprint after disk mutation.
            d.label_fingerprint = self._next_fp()

        return _FakeOperation(_apply)

    def set_labels(
        self,
        *,
        project: str,
        zone: str,
        resource: str,
        zone_set_labels_request_resource: compute_v1.ZoneSetLabelsRequest,
    ) -> _FakeOperation:
        # Enforce SDK 1.51.0 contract: parameter is resource= (NOT disk=).
        assert isinstance(zone_set_labels_request_resource, compute_v1.ZoneSetLabelsRequest)
        self.calls.append(("set_labels", resource, dict(zone_set_labels_request_resource.labels)))
        self.set_labels_calls.append(
            {
                "project": project,
                "zone": zone,
                "resource": resource,
                "labels": dict(zone_set_labels_request_resource.labels),
                "label_fingerprint": zone_set_labels_request_resource.label_fingerprint,
            }
        )

        def _apply():
            d = self.disks[resource]
            target_state = str(zone_set_labels_request_resource.labels.get("psp-state", ""))
            err_key: tuple[str, str] | None = None
            if (resource, target_state) in self.set_labels_errors:
                err_key = (resource, target_state)
            elif ("*", target_state) in self.set_labels_errors:
                err_key = ("*", target_state)

            if err_key is not None:
                if err_key in self.set_labels_commit_before_error:
                    d.labels = dict(zone_set_labels_request_resource.labels)
                    d.label_fingerprint = self._next_fp()
                raise self.set_labels_errors[err_key]

            # Fail if caller reused a stale label_fingerprint!
            if zone_set_labels_request_resource.label_fingerprint != d.label_fingerprint:
                raise api_exceptions.PreconditionFailed(
                    f"Stale label_fingerprint for {resource}: "
                    f"got {zone_set_labels_request_resource.label_fingerprint!r}, "
                    f"expected {d.label_fingerprint!r}"
                )
            d.labels = dict(zone_set_labels_request_resource.labels)
            d.label_fingerprint = self._next_fp()

        return _FakeOperation(_apply)

    def delete(self, *, project: str, zone: str, disk: str) -> _FakeOperation:
        self.calls.append(("delete", disk))
        if disk in self.delete_errors:
            raise self.delete_errors[disk]
        if disk not in self.disks:
            raise api_exceptions.NotFound(f"Disk {disk} not found")
        del self.disks[disk]
        self.deleted_names.append(disk)
        return _FakeOperation()


def _make_fake_storage_client(blobs_by_prefix: dict[str, list[int]]) -> MagicMock:
    """Create a mock google.cloud.storage.Client keyed by exact normalized prefix."""
    client = MagicMock()
    bucket = MagicMock()

    def _list_blobs(*, prefix: str = "", max_results: int | None = None, fields: str | None = None):
        _ = fields
        sizes = blobs_by_prefix.get(prefix, [])
        if max_results is not None:
            sizes = sizes[:max_results]
        return [SimpleNamespace(name=f"{prefix}obj_{i}", size=sz) for i, sz in enumerate(sizes)]

    bucket.list_blobs.side_effect = _list_blobs
    client.bucket.return_value = bucket
    return client


class TestHyperdiskValidation:
    """Disk name, device name, size, and throughput formula validation."""

    @pytest.mark.parametrize(
        "name",
        [
            "a",
            "ref-db",
            "psp-ref-db-20261214-180000",
            "a" + "b0-" * 20 + "cd",  # 63 chars
        ],
    )
    def test_validate_hyperdisk_disk_name_accepts_valid_rfc1035(self, name: str):
        assert hyperdisk.validate_hyperdisk_disk_name(name) == name

    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            "   ",
            "UPPERCASE",
            "1starts-with-digit",
            "ends-with-hyphen-",
            "has_underscore",
            "zones/us-central1-a/disks/ref-db",
            "https://www.googleapis.com/compute/v1/projects/p/zones/z/disks/d",
            "../etc/passwd",
            "disk;rm -rf /",
            "disk\nname",
            "a" * 64,
        ],
    )
    def test_validate_hyperdisk_disk_name_rejects_invalid(self, bad_name: str):
        with pytest.raises(ValueError):
            hyperdisk.validate_hyperdisk_disk_name(bad_name)

    @pytest.mark.parametrize("name", ["a", "ref-db", "ref-db-hydrate", "a" + "0" * 62])
    def test_validate_hyperdisk_device_name_accepts_valid(self, name: str):
        assert hyperdisk.validate_hyperdisk_device_name(name) == name

    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            "UPPER",
            "1bad",
            "bad/slash",
            "bad;cmd",
            "bad_under",
            "bad\nline",
            "a" * 64,
        ],
    )
    def test_validate_hyperdisk_device_name_rejects_invalid(self, bad_name: str):
        with pytest.raises(ValueError):
            hyperdisk.validate_hyperdisk_device_name(bad_name)

    @pytest.mark.parametrize(
        ("size_gb", "throughput_mbps"),
        [
            (4, 400),
            (4, 6400),
            (2000, 400),
            (2000, 1200),
            (2000, 2097152),
            (3333, 400),
            (3342, math.ceil(0.12 * 3342)),  # 402
            (10000, 1200),
            (65536, math.ceil(0.12 * 65536)),  # 7865
            (65536, 2097152),
        ],
    )
    def test_validate_hyperdisk_throughput_accepts_valid_bounds(
        self, size_gb: int, throughput_mbps: int
    ):
        assert hyperdisk.validate_hyperdisk_throughput(size_gb, throughput_mbps) == (
            size_gb,
            throughput_mbps,
        )

    @pytest.mark.parametrize(
        ("size_gb", "throughput_mbps"),
        [
            (True, 1200),
            (2000, False),
            (3, 400),
            (0, 400),
            (-10, 400),
            (65537, 8000),
            (4, 399),
            (4, 6401),  # exceeds 1600 * size_gb
            (3342, 401),  # below ceil(0.12 * 3342) == 402
            (10000, 1199),  # below ceil(0.12 * 10000) == 1200
            (65536, 2097153),  # exceeds global cap 2,097,152
        ],
    )
    def test_validate_hyperdisk_throughput_rejects_invalid_bounds_and_bools(
        self, size_gb: Any, throughput_mbps: Any
    ):
        with pytest.raises(ValueError):
            hyperdisk.validate_hyperdisk_throughput(size_gb, throughput_mbps)


class TestManifestPrefixesAndAutoSizing:
    """resolve_hyperdisk_db_prefixes() and compute_auto_hyperdisk_size_gb()."""

    def test_resolve_hyperdisk_db_prefixes_excludes_gcs_only_weights_and_deduplicates(self):
        manifest = {
            "databases": {
                "boltz2_cache": {"db_path": "boltz2/cache", "hydrate_to_hyperdisk": False},
                "alphafold_params": {"db_path": "params", "hydrate_to_hyperdisk": False},
                "uniref90": {"db_path": "uniref90", "hydrate_to_hyperdisk": True},
                "mgnify": {"db_path": "mgnify"},  # defaults to True when omitted
                "mgnify_dup": {"db_path": "mgnify"},  # duplicate db_path deduplicated
            }
        }
        prefixes = hyperdisk.resolve_hyperdisk_db_prefixes(manifest)
        assert prefixes == [("uniref90", "uniref90"), ("mgnify", "mgnify")]

    def test_resolve_hyperdisk_db_prefixes_respects_db_names_filter(self):
        manifest = {
            "databases": {
                "boltz2_cache": {"db_path": "boltz2/cache", "hydrate_to_hyperdisk": False},
                "uniref90": {"db_path": "uniref90"},
                "mgnify": {"db_path": "mgnify"},
            }
        }
        assert hyperdisk.resolve_hyperdisk_db_prefixes(manifest, ["boltz2_cache"]) == []
        assert hyperdisk.resolve_hyperdisk_db_prefixes(manifest, ["mgnify"]) == [
            ("mgnify", "mgnify")
        ]

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../escape",
            "foo/../bar",
            "/abs/path",
            "has space",
            "semi;colon",
            "sub$(id)",
            "pipe|cmd",
        ],
    )
    def test_resolve_hyperdisk_db_prefixes_rejects_unsafe_paths(self, bad_path: str):
        manifest = {"databases": {"evil": {"db_path": bad_path}}}
        with pytest.raises(ValueError):
            hyperdisk.resolve_hyperdisk_db_prefixes(manifest)

    def test_resolve_hyperdisk_db_prefixes_real_databases_yaml_excludes_weights(self):
        from pathlib import Path

        import yaml

        yaml_path = Path(__file__).resolve().parents[2] / "databases.yaml"
        manifest = yaml.safe_load(yaml_path.read_text())
        prefixes = dict(hyperdisk.resolve_hyperdisk_db_prefixes(manifest))

        # GCS-only GPU weights / CCD caches must NEVER be hydrated onto Hyperdisk ML
        for gcs_only in (
            "boltz2_cache",
            "esmfold2_fast_cache",
            "esmfold2_cache",
            "alphafold_params",
            "of3_params",
            "of3_ccd",
        ):
            assert gcs_only not in prefixes, f"{gcs_only} must be excluded from Hyperdisk ML"

        # Core MSA / template reference databases must be included
        for ref_db in ("uniref90", "mgnify", "pdb_mmcif"):
            assert ref_db in prefixes, f"{ref_db} must be included in Hyperdisk ML hydration"

    def test_compute_auto_hyperdisk_size_gb_applies_headroom_floor_step_and_trailing_slash(self):
        gib = 1024**3
        # Distinct prefixes 'pdb/' and 'pdb_mmcif/' verify trailing '/' prevents prefix collision.
        storage = _make_fake_storage_client(
            {
                "pdb/": [100 * gib],
                "pdb_mmcif/": [500 * gib],
            }
        )
        # 600 GiB * 1.20 = 720 GiB -> rounded up to step 100 => 800 GiB.
        size = hyperdisk.compute_auto_hyperdisk_size_gb(
            "test-db-bucket",
            ["pdb", "pdb_mmcif"],
            headroom_ratio=0.20,
            min_size_gb=500,
            step_gb=100,
            storage_client=storage,
        )
        assert size == 800
        called_prefixes = [
            c.kwargs["prefix"] for c in storage.bucket.return_value.list_blobs.call_args_list
        ]
        assert called_prefixes == ["pdb/", "pdb_mmcif/"]
        called_fields = [
            c.kwargs.get("fields") for c in storage.bucket.return_value.list_blobs.call_args_list
        ]
        assert called_fields == [
            "items(name,size),nextPageToken",
            "items(name,size),nextPageToken",
        ]

    def test_compute_auto_hyperdisk_size_gb_enforces_min_floor_and_max_clamp(self):
        gib = 1024**3
        small_storage = _make_fake_storage_client({"small/": [10 * gib]})
        assert (
            hyperdisk.compute_auto_hyperdisk_size_gb(
                "test-db-bucket",
                ["small"],
                headroom_ratio=0.20,
                min_size_gb=500,
                step_gb=100,
                storage_client=small_storage,
            )
            == 500
        )

        huge_storage = _make_fake_storage_client({"huge/": [60000 * gib]})
        assert (
            hyperdisk.compute_auto_hyperdisk_size_gb(
                "test-db-bucket",
                ["huge"],
                headroom_ratio=0.20,
                min_size_gb=500,
                step_gb=100,
                storage_client=huge_storage,
            )
            == hyperdisk.MAX_HYPERDISK_SIZE_GB
        )

    @pytest.mark.parametrize(
        "bad_ratio",
        [float("nan"), float("inf"), float("-inf"), True, False, -0.1],
    )
    def test_compute_auto_hyperdisk_size_gb_rejects_non_finite_and_bool_headroom_ratio(
        self, bad_ratio: Any
    ):
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        with pytest.raises(ValueError):
            hyperdisk.compute_auto_hyperdisk_size_gb(
                "test-db-bucket",
                ["uniref90"],
                headroom_ratio=bad_ratio,
                storage_client=storage,
            )


class TestActiveDiskDiscovery:
    """list_hyperdisk_ref_disks() and resolve_active_hyperdisk()."""

    def test_explicit_pin_returns_valid_ready_readonly_many_hyperdisk_ml(self):
        disk = _make_disk("psp-ref-db-pinned")
        client = _FakeDisksClient([disk])
        info = hyperdisk.resolve_active_hyperdisk(
            "test-project",
            "us-central1-a",
            explicit_disk_name="psp-ref-db-pinned",
            disks_client=client,
        )
        assert info is not None
        assert info["name"] == "psp-ref-db-pinned"
        assert info["access_mode"] == "READ_ONLY_MANY"
        assert info["disk_type"] == "hyperdisk-ml"

    @pytest.mark.parametrize(
        "disk_kwargs",
        [
            {"status": "CREATING"},
            {"access_mode": "READ_WRITE_SINGLE"},
            {"disk_type": "hyperdisk-balanced"},
            {"disk_type": "pd-ssd"},
        ],
    )
    def test_explicit_pin_fails_closed_even_when_allow_missing_true(
        self, disk_kwargs: dict[str, Any]
    ):
        disk = _make_disk("psp-ref-db-bad", **disk_kwargs)
        client = _FakeDisksClient([disk])
        with pytest.raises((RuntimeError, ValueError)):
            hyperdisk.resolve_active_hyperdisk(
                "test-project",
                "us-central1-a",
                explicit_disk_name="psp-ref-db-bad",
                allow_missing=True,
                disks_client=client,
            )

    def test_explicit_pin_missing_disk_fails_closed_even_when_allow_missing_true(self):
        client = _FakeDisksClient([])
        with pytest.raises((RuntimeError, api_exceptions.NotFound)):
            hyperdisk.resolve_active_hyperdisk(
                "test-project",
                "us-central1-a",
                explicit_disk_name="psp-ref-db-missing",
                allow_missing=True,
                disks_client=client,
            )

    def test_auto_discovery_picks_newest_ready_readonly_many_active_disk(self):
        older = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-01T00:00:00.000-08:00",
        )
        newest = _make_disk(
            "psp-ref-db-20261214-180000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-14T18:00:00.000-08:00",
        )
        not_ready = _make_disk(
            "psp-ref-db-20261215-000000",
            status="CREATING",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-15T00:00:00.000-08:00",
        )
        wrong_mode = _make_disk(
            "psp-ref-db-20261215-010000",
            access_mode="READ_WRITE_SINGLE",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-15T01:00:00.000-08:00",
        )
        retired = _make_disk(
            "psp-ref-db-20261216-000000",
            labels={"psp-role": "ref-db", "psp-state": "retired"},
            creation_timestamp="2026-12-16T00:00:00.000-08:00",
        )
        client = _FakeDisksClient([older, newest, not_ready, wrong_mode, retired])

        info = hyperdisk.resolve_active_hyperdisk(
            "test-project", "us-central1-a", disks_client=client
        )
        assert info is not None
        assert info["name"] == "psp-ref-db-20261214-180000"
        assert len(client.list_requests) == 1
        assert 'labels.psp-role="ref-db"' in client.list_requests[0].filter
        assert 'labels.psp-state="active"' in client.list_requests[0].filter

    def test_auto_discovery_tie_breaks_by_name_descending(self):
        ts = "2026-12-14T18:00:00.000-08:00"
        d_a = _make_disk(
            "psp-ref-db-20261214-180000-a",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp=ts,
        )
        d_b = _make_disk(
            "psp-ref-db-20261214-180000-b",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp=ts,
        )
        client = _FakeDisksClient([d_a, d_b])
        info = hyperdisk.resolve_active_hyperdisk(
            "test-project", "us-central1-a", disks_client=client
        )
        assert info is not None
        assert info["name"] == "psp-ref-db-20261214-180000-b"

    def test_auto_discovery_zero_active_disks_fails_fast_with_actionable_hint(self):
        client = _FakeDisksClient([])
        with pytest.raises(RuntimeError, match=r"--steps hydrate"):
            hyperdisk.resolve_active_hyperdisk(
                "test-project", "us-central1-a", allow_missing=False, disks_client=client
            )

    def test_auto_discovery_allow_missing_returns_none_for_diskless_core_mode(self):
        client = _FakeDisksClient([])
        assert (
            hyperdisk.resolve_active_hyperdisk(
                "test-project", "us-central1-a", allow_missing=True, disks_client=client
            )
            is None
        )

    def test_list_hyperdisk_ref_disks_sorts_newest_first(self):
        d1 = _make_disk(
            "psp-ref-db-1",
            labels={"psp-role": "ref-db", "psp-state": "retired"},
            creation_timestamp="2026-12-01T00:00:00.000-08:00",
        )
        d2 = _make_disk(
            "psp-ref-db-2",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-14T18:00:00.000-08:00",
        )
        client = _FakeDisksClient([d1, d2])
        listed = hyperdisk.list_hyperdisk_ref_disks(
            "test-project", "us-central1-a", disks_client=client
        )
        assert [d["name"] for d in listed] == ["psp-ref-db-2", "psp-ref-db-1"]
        assert listed[0]["state"] == "active"
        assert listed[1]["state"] == "retired"


class TestBuildHydrationScript:
    """Security and ext4 sealing hygiene of build_hydration_script()."""

    def test_script_enforces_clean_ext4_permissions_manifest_e2fsck_and_trap(self):
        script = hyperdisk.build_hydration_script(
            "test-project-foldrun-gdbs",
            ["uniref90", "mgnify", "pdb_mmcif/mmcif_files"],
        )
        assert "set -euo pipefail" in script
        assert "python3-crcmod" in script
        assert "/dev/disk/by-id/google-" in script
        assert "ref-db-hydrate" in script
        assert "mkfs.ext4 -m 0 -F -E lazy_itable_init=0,lazy_journal_init=0" in script
        assert "mount -o rw,noatime" in script
        assert "trap " in script
        assert "mountpoint -q" in script
        assert "gcloud storage rsync --recursive" in script
        assert "gs://test-project-foldrun-gdbs/uniref90/" in script
        assert "gs://test-project-foldrun-gdbs/mgnify/" in script
        assert "gs://test-project-foldrun-gdbs/pdb_mmcif/mmcif_files/" in script
        assert "boltz2/cache" not in script
        assert "chmod a+rX" in script
        assert "lost+found" in script
        assert ".psp-hyperdisk-manifest.json" in script
        assert "sync" in script
        assert "umount" in script
        assert "e2fsck -fy" in script
        # Exit code 1 (errors corrected cleanly) must trigger verification recheck `e2fsck -fn`.
        assert "e2fsck -fn" in script

    @pytest.mark.parametrize(
        "bad_bucket",
        [
            "",
            "UPPER_BUCKET",
            "bucket;rm -rf /",
            "bucket/sub",
            "a",
            "bad bucket",
        ],
    )
    def test_rejects_invalid_gcs_bucket(self, bad_bucket: str):
        with pytest.raises(ValueError):
            hyperdisk.build_hydration_script(bad_bucket, ["uniref90"])

    @pytest.mark.parametrize(
        "bad_paths",
        [
            [],
            ["../etc"],
            ["/abs/path"],
            ["uniref90;id"],
            ["$(whoami)"],
            ["good", "bad/../../escape"],
        ],
    )
    def test_rejects_invalid_or_empty_rel_paths(self, bad_paths: list[str]):
        with pytest.raises(ValueError):
            hyperdisk.build_hydration_script("test-project-gdbs", bad_paths)

    def test_rejects_invalid_device_name_and_mount_point(self):
        with pytest.raises(ValueError):
            hyperdisk.build_hydration_script(
                "test-project-gdbs", ["uniref90"], device_name="BAD;DEV"
            )
        with pytest.raises(ValueError):
            hyperdisk.build_hydration_script(
                "test-project-gdbs", ["uniref90"], mount_point="/mnt/../etc"
            )


class TestBlueGreenHydrationAndPruning:
    """Full blue/green hydrate_hyperdisk(), wait_for_disk_detach(), and prune_retired_hyperdisks()."""

    _MANIFEST: ClassVar[dict[str, Any]] = {
        "databases": {
            "boltz2_cache": {"db_path": "boltz2/cache", "hydrate_to_hyperdisk": False},
            "uniref90": {"db_path": "uniref90", "hydrate_to_hyperdisk": True},
            "mgnify": {"db_path": "mgnify", "hydrate_to_hyperdisk": True},
        }
    }

    def test_wait_for_disk_detach_polls_until_empty_and_times_out(self, monkeypatch):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        disk = _make_disk("d1", users=["projects/p/zones/z/instances/vm-1"])
        client = _FakeDisksClient([disk])
        client.users_sequence["d1"] = [
            ["projects/p/zones/z/instances/vm-1"],
            [],
        ]
        res = hyperdisk.wait_for_disk_detach(
            client, "test-project", "us-central1-a", "d1", timeout_seconds=10.0, poll_interval=0.0
        )
        assert list(res.users) == []

        stuck = _make_disk("d2", users=["projects/p/zones/z/instances/vm-stuck"])
        client_stuck = _FakeDisksClient([stuck])
        t = [0.0]

        def _fake_monotonic():
            t[0] += 5.0
            return t[0]

        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.monotonic", _fake_monotonic)
        with pytest.raises(TimeoutError):
            hyperdisk.wait_for_disk_detach(
                client_stuck,
                "test-project",
                "us-central1-a",
                "d2",
                timeout_seconds=10.0,
                poll_interval=0.0,
            )

    def test_hydrate_fails_fast_when_zero_prefixes_exist_in_gcs(self):
        storage = _make_fake_storage_client({})
        disks = _FakeDisksClient([])
        with pytest.raises(RuntimeError):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                disks_client=disks,
                storage_client=storage,
            )
        assert disks.calls == []

    def test_hydrate_dry_run_makes_no_mutations(self):
        gib = 1024**3
        storage = _make_fake_storage_client({"uniref90/": [100 * gib], "mgnify/": [200 * gib]})
        disks = _FakeDisksClient([])
        with patch("foldrun_app.core.batch.submit_batch_job") as mock_submit:
            res = hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                size_gb="auto",
                throughput_mbps=1200,
                dry_run=True,
                disks_client=disks,
                storage_client=storage,
            )
        assert res["status"] == "dry_run"
        assert res["size_gb"] == 500  # 300 * 1.2 = 360 -> floored to 500 GiB
        assert res["throughput_mbps"] == 1200
        assert set(res["prefixes"]) == {"uniref90", "mgnify"}
        assert disks.calls == []
        mock_submit.assert_not_called()

    def test_hydrate_full_blue_green_promotion_demotion_and_auto_prune(self, monkeypatch):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        gib = 1024**3
        storage = _make_fake_storage_client({"uniref90/": [50 * gib], "mgnify/": [50 * gib]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            creation_timestamp="2026-12-01T00:00:00.000-08:00",
            users=[],
        )
        disks = _FakeDisksClient([prior_active])
        fake_batch_client = MagicMock()

        with (
            patch("foldrun_app.core.batch.submit_batch_job") as mock_submit,
            patch("foldrun_app.core.batch.poll_batch_job") as mock_poll,
        ):
            mock_submit.return_value = {
                "job_id": "psp-hydrate-test",
                "job_name": "projects/test-project/locations/us-central1/jobs/psp-hydrate-test",
                "job_uid": "uid-1",
                "console_url": "https://console.cloud.google.com/batch",
                "logs_url": "https://console.cloud.google.com/logs",
                "machine_type": "c4-standard-16",
            }
            mock_poll.return_value = {"state": "SUCCEEDED"}

            result = hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                size_gb=2000,
                throughput_mbps=1200,
                disks_client=disks,
                storage_client=storage,
                batch_client=fake_batch_client,
            )

        new_disk_name = result["disk_name"]
        assert new_disk_name.startswith("psp-ref-db-")
        assert new_disk_name != prior_active.name
        assert new_disk_name in disks.disks
        assert disks.disks[new_disk_name].access_mode == "READ_ONLY_MANY"
        assert disks.disks[new_disk_name].labels["psp-state"] == "active"

        # Verify Batch hydration job received READ_WRITE attached disk + zero scratch disk + injected batch_client.
        submit_kwargs = mock_submit.call_args.kwargs
        assert submit_kwargs["attached_disk_source"] == new_disk_name
        assert submit_kwargs["attached_disk_device_name"] == hyperdisk.HYPERDISK_HYDRATE_DEVICE_NAME
        assert submit_kwargs["attached_disk_mode"] == "READ_WRITE"
        assert submit_kwargs["scratch_disk_size_gb"] == 0
        assert submit_kwargs["client"] is fake_batch_client
        assert mock_poll.call_args.kwargs["client"] is fake_batch_client

        # Verify UpdateDiskRequest used str paths="accessMode" and READ_ONLY_MANY.
        assert len(disks.update_requests) == 1
        upd = disks.update_requests[0]
        assert upd.disk == new_disk_name
        assert upd.paths == "accessMode"
        assert upd.disk_resource.access_mode == "READ_ONLY_MANY"

        # Verify strict blue/green ordering: promote NEW to active BEFORE demoting PRIOR to retired!
        label_events = [(c["resource"], c["labels"]["psp-state"]) for c in disks.set_labels_calls]
        assert label_events[0] == (new_disk_name, "active")
        assert label_events[1] == (prior_active.name, "retired")

        # Prior unattached retired disk was auto-pruned.
        assert prior_active.name in disks.deleted_names
        assert prior_active.name not in disks.disks

    def test_hydrate_keep_old_disks_preserves_retired_disk(self, monkeypatch):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_active])

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/1"}),
            patch("foldrun_app.core.batch.poll_batch_job", return_value={"state": "SUCCEEDED"}),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                keep_old_disks=True,
                disks_client=disks,
                storage_client=storage,
            )

        assert prior_active.name in disks.disks
        assert disks.disks[prior_active.name].labels["psp-state"] == "retired"
        assert disks.deleted_names == []

    def test_hydrate_skips_in_use_retired_disk_with_warning(self, monkeypatch, caplog):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_in_use = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
            users=["projects/test-project/zones/us-central1-a/instances/active-msa-vm"],
        )
        disks = _FakeDisksClient([prior_in_use])

        with (
            caplog.at_level(logging.WARNING),
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/1"}),
            patch("foldrun_app.core.batch.poll_batch_job", return_value={"state": "SUCCEEDED"}),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                disks_client=disks,
                storage_client=storage,
            )

        assert prior_in_use.name in disks.disks
        assert disks.disks[prior_in_use.name].labels["psp-state"] == "retired"
        assert prior_in_use.name not in disks.deleted_names
        assert "--prune-old-disks" in caplog.text

    def test_hydrate_failure_auto_deletes_hydrating_disk_leaving_active_untouched(
        self, monkeypatch
    ):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_active])

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/fail"}),
            patch(
                "foldrun_app.core.batch.poll_batch_job",
                side_effect=RuntimeError("Hydration job FAILED"),
            ),
            pytest.raises(RuntimeError, match="Hydration job FAILED"),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                disks_client=disks,
                storage_client=storage,
            )

        # Staging disk was deleted; prior active disk remains active and untouched.
        assert list(disks.disks.keys()) == [prior_active.name]
        assert disks.disks[prior_active.name].labels["psp-state"] == "active"
        assert len(disks.deleted_names) == 1

    def test_hydrate_failure_keep_failed_disk_labels_failed(self, monkeypatch):
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_active])

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/fail"}),
            patch(
                "foldrun_app.core.batch.poll_batch_job",
                side_effect=RuntimeError("Hydration job FAILED"),
            ),
            pytest.raises(RuntimeError, match="Hydration job FAILED"),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                keep_failed_disk=True,
                disks_client=disks,
                storage_client=storage,
            )

        assert disks.deleted_names == []
        new_disks = [d for name, d in disks.disks.items() if name != prior_active.name]
        assert len(new_disks) == 1
        assert new_disks[0].labels["psp-state"] == "failed"
        assert disks.disks[prior_active.name].labels["psp-state"] == "active"

    @pytest.mark.parametrize("bad_machine", ["n2d-standard-16", "c2-standard-16", "e2-standard-8"])
    def test_hydrate_rejects_unsupported_machine_type_before_creating_disk(self, bad_machine: str):
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        disks = _FakeDisksClient([])
        with pytest.raises(ValueError, match="Hyperdisk ML"):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                machine_type=bad_machine,
                disks_client=disks,
                storage_client=storage,
            )
        assert disks.disks == {}
        assert disks.calls == []

    @pytest.mark.parametrize("keep_failed", [False, True])
    def test_hydrate_set_labels_active_failure_after_seal_cleans_up_or_marks_failed(
        self, monkeypatch, keep_failed: bool
    ):
        """If set_labels(active) fails post-seal and disk is NOT active server-side, clean up or mark failed."""
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_active])
        disks.set_labels_errors[("*", "active")] = RuntimeError("set_labels promotion failed")

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/1"}),
            patch("foldrun_app.core.batch.poll_batch_job", return_value={"state": "SUCCEEDED"}),
            pytest.raises(RuntimeError, match="set_labels promotion failed"),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                keep_failed_disk=keep_failed,
                disks_client=disks,
                storage_client=storage,
            )

        assert disks.disks[prior_active.name].labels["psp-state"] == "active"
        if keep_failed:
            assert disks.deleted_names == []
            new_disks = [d for name, d in disks.disks.items() if name != prior_active.name]
            assert len(new_disks) == 1
            assert new_disks[0].access_mode == "READ_ONLY_MANY"
            assert new_disks[0].labels["psp-state"] == "failed"
        else:
            assert list(disks.disks.keys()) == [prior_active.name]
            assert len(disks.deleted_names) == 1

    def test_hydrate_set_labels_active_lro_error_preserves_disk_if_already_active_server_side(
        self, monkeypatch
    ):
        """If set_labels(active) raises after GCE already committed active state, never delete the active disk."""
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_active = _make_disk(
            "psp-ref-db-20261201-000000",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_active])
        disks.set_labels_errors[("*", "active")] = RuntimeError("LRO wait timed out")
        disks.set_labels_commit_before_error.add(("*", "active"))

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/1"}),
            patch("foldrun_app.core.batch.poll_batch_job", return_value={"state": "SUCCEEDED"}),
            pytest.raises(RuntimeError, match="LRO wait timed out"),
        ):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                keep_failed_disk=False,
                disks_client=disks,
                storage_client=storage,
            )

        assert disks.deleted_names == []
        new_disks = [d for name, d in disks.disks.items() if name != prior_active.name]
        assert len(new_disks) == 1
        assert new_disks[0].labels["psp-state"] == "active"

    @pytest.mark.parametrize(
        "demote_error",
        [
            api_exceptions.NotFound("prior disk concurrently deleted"),
            api_exceptions.PreconditionFailed("stale label_fingerprint on prior disk"),
        ],
    )
    def test_hydrate_demote_error_continues_remaining_priors_and_still_prunes(
        self, monkeypatch, demote_error: Exception
    ):
        """NotFound / PreconditionFailed while demoting one prior disk must not abort remaining demotions or pruning."""
        monkeypatch.setattr("foldrun_app.core.hyperdisk.time.sleep", lambda *_: None)
        storage = _make_fake_storage_client({"uniref90/": [1024]})
        prior_err = _make_disk(
            "psp-ref-db-20261201-000001",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        prior_ok = _make_disk(
            "psp-ref-db-20261201-000002",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior_err, prior_ok])
        disks.set_labels_errors[(prior_err.name, "retired")] = demote_error

        with (
            patch("foldrun_app.core.batch.submit_batch_job", return_value={"job_name": "j/1"}),
            patch("foldrun_app.core.batch.poll_batch_job", return_value={"state": "SUCCEEDED"}),
        ):
            res = hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-project-gdbs",
                manifest=self._MANIFEST,
                keep_old_disks=False,
                disks_client=disks,
                storage_client=storage,
            )

        assert res["status"] == "active"
        assert disks.disks[res["disk_name"]].labels["psp-state"] == "active"
        assert prior_ok.name in res["retired_disks"]
        assert prior_ok.name in res["pruned"]["deleted"]
        assert prior_ok.name in disks.deleted_names

    def test_prune_retired_hyperdisks_handles_in_use_toctou_race_and_dry_run(self):
        active = _make_disk(
            "psp-ref-db-active",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        retired_free = _make_disk(
            "psp-ref-db-retired-free",
            labels={"psp-role": "ref-db", "psp-state": "retired"},
        )
        retired_busy = _make_disk(
            "psp-ref-db-retired-busy",
            labels={"psp-role": "ref-db", "psp-state": "retired"},
            users=["projects/p/zones/z/instances/vm-1"],
        )
        retired_race = _make_disk(
            "psp-ref-db-retired-race",
            labels={"psp-role": "ref-db", "psp-state": "retired"},
            users=[],  # Empty at list time, becomes attached at delete time (TOCTOU)
        )
        failed_disk = _make_disk(
            "psp-ref-db-failed",
            labels={"psp-role": "ref-db", "psp-state": "failed"},
        )

        # Dry run first
        dry_client = _FakeDisksClient([active, retired_free, retired_busy, failed_disk])
        dry_res = hyperdisk.prune_retired_hyperdisks(
            "test-project",
            "us-central1-a",
            include_failed=True,
            dry_run=True,
            disks_client=dry_client,
        )
        assert set(dry_res["would_delete"]) == {retired_free.name, failed_disk.name}
        assert dry_res["skipped_in_use"] == [retired_busy.name]
        assert dry_res["deleted"] == []
        assert dry_client.deleted_names == []

        # Live prune with TOCTOU ResourceInUseByAnotherResource error on delete
        live_client = _FakeDisksClient(
            [active, retired_free, retired_busy, retired_race, failed_disk]
        )
        live_client.delete_errors[retired_race.name] = api_exceptions.BadRequest(
            "The disk resource is already being used by 'vm-race' (resourceInUseByAnotherResource)"
        )
        live_res = hyperdisk.prune_retired_hyperdisks(
            "test-project",
            "us-central1-a",
            include_failed=True,
            dry_run=False,
            disks_client=live_client,
        )
        assert set(live_res["deleted"]) == {retired_free.name, failed_disk.name}
        assert set(live_res["skipped_in_use"]) == {retired_busy.name, retired_race.name}
        assert active.name in live_client.disks
        assert retired_busy.name in live_client.disks
        assert retired_race.name in live_client.disks

        # include_failed=False leaves failed disks intact
        keep_failed_client = _FakeDisksClient(
            [
                _make_disk(
                    "psp-ref-db-failed",
                    labels={"psp-role": "ref-db", "psp-state": "failed"},
                )
            ]
        )
        res_no_failed = hyperdisk.prune_retired_hyperdisks(
            "test-project",
            "us-central1-a",
            include_failed=False,
            dry_run=False,
            disks_client=keep_failed_client,
        )
        assert res_no_failed["deleted"] == []
        assert "psp-ref-db-failed" in keep_failed_client.disks

    def test_hydrate_and_prune_delete_obsolete_instance_templates(self, monkeypatch):
        """One-shot hydration templates and obsolete templates for pruned disks are cleaned up."""

        class _FakeTemplatesClient:
            def __init__(self, templates=None):
                self.templates = {t.name: t for t in (templates or [])}
                self.deleted_names: list[str] = []

            def list(self, *, project: str):
                _ = project
                return list(self.templates.values())

            def delete(self, *, project: str, instance_template: str):
                _ = project
                if instance_template not in self.templates:
                    raise api_exceptions.NotFound(instance_template)
                del self.templates[instance_template]
                self.deleted_names.append(instance_template)
                return _FakeOperation()

        def _make_tmpl(name: str, attached_disk: str | None = None):
            disks = [SimpleNamespace(boot=True, source="")]
            if attached_disk:
                disks.append(
                    SimpleNamespace(
                        boot=False,
                        source=f"zones/us-central1-a/disks/{attached_disk}",
                    )
                )
            return SimpleNamespace(name=name, properties=SimpleNamespace(disks=disks))

        # 1. Success path deletes one-shot hydration template + retired disk's RO template
        prior = _make_disk(
            "psp-ref-db-20261201-000001",
            labels={"psp-role": "ref-db", "psp-state": "active"},
        )
        disks = _FakeDisksClient([prior])
        storage = _make_fake_storage_client({"uniref90/": [100]})
        templates = _FakeTemplatesClient(
            [
                _make_tmpl("foldrun-batch-c4-standard-16-hyd11111"),
                _make_tmpl("foldrun-batch-n4-standard-8-olddisk1", prior.name),
                _make_tmpl("foldrun-batch-n4-standard-8-other999", "psp-ref-db-other-active"),
            ]
        )

        monkeypatch.setattr(
            "foldrun_app.core.batch.submit_batch_job",
            lambda **kwargs: {
                "job_name": f"projects/test-project/locations/us-central1/jobs/{kwargs['job_id']}",
                "console_url": "https://console.cloud.google.com/batch",
                "logs_url": "https://console.cloud.google.com/logs",
                "instance_template_url": (
                    "projects/test-project/global/instanceTemplates/"
                    "foldrun-batch-c4-standard-16-hyd11111"
                ),
            },
        )
        monkeypatch.setattr("foldrun_app.core.batch.poll_batch_job", lambda *a, **kw: None)

        res = hyperdisk.hydrate_hyperdisk(
            project_id="test-project",
            region="us-central1",
            zone="us-central1-a",
            vpc_network="projects/test-project/global/networks/foldrun-network",
            source_bucket="test-db-bucket",
            manifest={"databases": {"uniref90": {"db_path": "uniref90"}}},
            disks_client=disks,
            storage_client=storage,
            templates_client=templates,
        )
        assert res["status"] == "active"
        assert "foldrun-batch-c4-standard-16-hyd11111" in templates.deleted_names
        assert "foldrun-batch-n4-standard-8-olddisk1" in templates.deleted_names
        assert "foldrun-batch-n4-standard-8-olddisk1" in res["pruned"]["deleted_templates"]
        assert "foldrun-batch-n4-standard-8-other999" in templates.templates

        # 2. Failure path also cleans up the one-shot hydration template
        fail_disks = _FakeDisksClient([])
        fail_templates = _FakeTemplatesClient([_make_tmpl("foldrun-batch-c4-standard-16-hyd22222")])
        monkeypatch.setattr(
            "foldrun_app.core.batch.submit_batch_job",
            lambda **kwargs: {
                "job_name": f"projects/test-project/locations/us-central1/jobs/{kwargs['job_id']}",
                "instance_template_url": (
                    "projects/test-project/global/instanceTemplates/"
                    "foldrun-batch-c4-standard-16-hyd22222"
                ),
            },
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("hydration batch job failed")

        monkeypatch.setattr("foldrun_app.core.batch.poll_batch_job", _boom)
        with pytest.raises(RuntimeError, match="hydration batch job failed"):
            hyperdisk.hydrate_hyperdisk(
                project_id="test-project",
                region="us-central1",
                zone="us-central1-a",
                vpc_network="projects/test-project/global/networks/foldrun-network",
                source_bucket="test-db-bucket",
                manifest={"databases": {"uniref90": {"db_path": "uniref90"}}},
                disks_client=fail_disks,
                storage_client=storage,
                templates_client=fail_templates,
            )
        assert "foldrun-batch-c4-standard-16-hyd22222" in fail_templates.deleted_names

    def test_setup_data_hydrate_with_db_warns_subset_replacement(self, monkeypatch, capsys):
        """Passing --hydrate with --db warns that a subset-only disk replaces the full volume."""
        import importlib.util
        from pathlib import Path

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "setup_data.py"
        spec = importlib.util.spec_from_file_location("setup_data_mod", script_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        fake_cfg = SimpleNamespace(
            project_id="test-project",
            region="us-central1",
            zone="us-central1-a",
            vpc_network="projects/test-project/global/networks/foldrun-network",
            databases_bucket_name="test-db-bucket",
            subnet_id="",
            hyperdisk_ml_size_gb=2000,
            hyperdisk_ml_throughput_mbps=1200,
        )
        monkeypatch.setattr(mod, "_load_config", lambda: fake_cfg)
        monkeypatch.setattr(
            mod,
            "hydrate_hyperdisk",
            lambda **kwargs: {
                "status": "dry_run",
                "disk_name": "psp-ref-db-20261216-000000",
                "zone": "us-central1-a",
                "size_gb": 2000,
                "throughput_mbps": 1200,
                "prefixes": ["uniref90"],
                "source_bucket": "test-db-bucket",
                "machine_type": "c4-standard-16",
            },
        )
        monkeypatch.setattr(
            "sys.argv",
            ["setup_data.py", "--hydrate", "--db", "uniref90", "--dry-run"],
        )
        mod.main()
        captured = capsys.readouterr()
        assert "WARNING: --hydrate combined with --db (uniref90)" in captured.err
        assert "subset-only" in captured.err

    def test_parse_hyperdisk_size_gb_validate_sizing_and_chmod_snippet(self):
        """Canonical sizing helpers and permission snippet preserve strict validation."""
        assert hyperdisk.parse_hyperdisk_size_gb(None) == hyperdisk.DEFAULT_HYPERDISK_SIZE_GB
        assert hyperdisk.parse_hyperdisk_size_gb("  ") == hyperdisk.DEFAULT_HYPERDISK_SIZE_GB
        assert hyperdisk.parse_hyperdisk_size_gb("AUTO") == "auto"
        assert hyperdisk.parse_hyperdisk_size_gb("1500") == 1500
        assert hyperdisk.parse_hyperdisk_size_gb(2000) == 2000
        for bad in (True, "0", "3", "65537", "abc", 1.5):
            with pytest.raises(ValueError, match="Invalid size_gb"):
                hyperdisk.parse_hyperdisk_size_gb(bad)  # type: ignore[arg-type]

        assert hyperdisk.validate_hyperdisk_sizing("auto", 1200) == ("auto", 1200)
        assert hyperdisk.validate_hyperdisk_sizing(2000, 1200) == (2000, 1200)
        with pytest.raises(ValueError, match="throughput_mbps"):
            hyperdisk.validate_hyperdisk_sizing("auto", 200)
        with pytest.raises(ValueError, match="out of valid range"):
            hyperdisk.validate_hyperdisk_sizing(5000, 400)

        snippet = hyperdisk.build_world_readable_chmod_snippet('"$MOUNT_POINT"')
        assert 'chmod a+rX "$MOUNT_POINT"' in snippet
        assert "-name 'lost+found' -prune" in snippet
