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

terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 7.0.0"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = ">= 7.0.0"
    }
    time = {
      source  = "hashicorp/time"
      version = ">= 0.11.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = local.zone
}

provider "google-beta" {
  project = var.project_id
  region  = var.region
  zone    = local.zone
}

data "google_project" "project" {}

# ==============================================================================
# APIs
# ==============================================================================
resource "google_project_service" "apis" {
  for_each = toset([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "batch.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudtrace.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "iap.googleapis.com",
    "logging.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
    "telemetry.googleapis.com"
  ])
  project            = var.project_id
  service            = each.key
  disable_on_destroy = false
}

resource "google_project_service_identity" "aiplatform_sa" {
  provider = google-beta

  project = var.project_id
  service = "aiplatform.googleapis.com"

  depends_on = [google_project_service.apis]
}

resource "google_project_service_identity" "batch_sa" {
  provider = google-beta

  project = var.project_id
  service = "batch.googleapis.com"

  depends_on = [google_project_service.apis]
}

resource "google_project_service_identity" "iap_sa" {
  provider = google-beta

  project = var.project_id
  service = "iap.googleapis.com"

  depends_on = [google_project_service.apis]
}

resource "time_sleep" "service_agent_creation_sleep" {
  create_duration = "60s"

  depends_on = [
    google_project_service_identity.aiplatform_sa,
    google_project_service_identity.iap_sa,
  ]
}

# ==============================================================================
# VPC Network & Subnet
# ==============================================================================
locals {
  zone           = var.zone != "" ? var.zone : "${var.region}-a"
  create_network = var.network_name == ""

  network_project_id     = var.network_project_id != "" ? var.network_project_id : var.project_id
  network_project_number = var.network_project_number != "" ? var.network_project_number : data.google_project.network_project.number

  network_name = local.create_network ? google_compute_network.foldrun_vpc[0].name : var.network_name
  network_id   = local.create_network ? google_compute_network.foldrun_vpc[0].id : data.google_compute_network.existing_vpc[0].id

  subnet_name = local.create_network ? google_compute_subnetwork.foldrun_subnet[0].name : var.subnet_name
  subnet_id   = local.create_network ? google_compute_subnetwork.foldrun_subnet[0].id : data.google_compute_subnetwork.existing_subnet[0].id
}

data "google_project" "network_project" {
  project_id = local.network_project_id
}

data "google_compute_network" "existing_vpc" {
  count   = local.create_network ? 0 : 1
  name    = var.network_name
  project = local.network_project_id
}

data "google_compute_subnetwork" "existing_subnet" {
  count   = local.create_network ? 0 : 1
  name    = var.subnet_name
  region  = var.region
  project = local.network_project_id

  lifecycle {
    precondition {
      condition     = var.subnet_name != ""
      error_message = "subnet_name must be provided whenever network_name is set."
    }
  }
}

resource "google_compute_network" "foldrun_vpc" {
  count                   = local.create_network ? 1 : 0
  name                    = var.vpc_name
  project                 = var.project_id
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "foldrun_subnet" {
  count                    = local.create_network ? 1 : 0
  name                     = "${var.vpc_name}-subnet"
  project                  = var.project_id
  ip_cidr_range            = var.subnet_cidr
  region                   = var.region
  network                  = google_compute_network.foldrun_vpc[0].id
  private_ip_google_access = true
}

resource "google_compute_firewall" "foldrun_allow_internal" {
  count   = local.create_network ? 1 : 0
  name    = "${var.vpc_name}-allow-internal"
  project = var.project_id
  network = google_compute_network.foldrun_vpc[0].id

  allow {
    protocol = "tcp"
  }
  allow {
    protocol = "udp"
  }
  allow {
    protocol = "icmp"
  }

  source_ranges = ["10.0.0.0/8"]
}

# ==============================================================================
# Cloud NAT (required — org policy blocks external IPs on VMs)
# ==============================================================================
resource "google_compute_router" "foldrun_router" {
  count   = local.create_network ? 1 : 0
  name    = "${var.vpc_name}-router"
  project = var.project_id
  region  = var.region
  network = google_compute_network.foldrun_vpc[0].id
}

resource "google_compute_router_nat" "foldrun_nat" {
  count                              = local.create_network ? 1 : 0
  name                               = "${var.vpc_name}-nat"
  project                            = var.project_id
  router                             = google_compute_router.foldrun_router[0].name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

# ==============================================================================
# GCS Bucket
# ==============================================================================
resource "google_storage_bucket" "foldrun_bucket" {
  name                        = var.bucket_name
  project                     = var.project_id
  location                    = var.region
  force_destroy               = true
  uniform_bucket_level_access = true
  depends_on                  = [google_project_service.apis]

  dynamic "lifecycle_rule" {
    for_each = var.gcs_lock_retention_days > 0 ? [1] : []
    content {
      action {
        type = "Delete"
      }
      condition {
        age            = var.gcs_lock_retention_days
        matches_prefix = ["af3_predictions/.locks/", "af3_predictions/.iam_probe"]
      }
    }
  }

  # Reap ephemeral Cloud Batch MSA/AF2 scratch payloads and failed-job debris under batch_msa_jobs/.
  lifecycle_rule {
    action {
      type = "Delete"
    }
    condition {
      age            = 7
      matches_prefix = ["batch_msa_jobs/"]
    }
  }

  dynamic "lifecycle_rule" {
    for_each = var.gcs_nearline_age_days > 0 ? [1] : []
    content {
      action {
        type          = "SetStorageClass"
        storage_class = "NEARLINE"
      }
      condition {
        age                   = var.gcs_nearline_age_days
        matches_prefix        = ["pipeline_runs/", "af3_predictions/"]
        matches_storage_class = ["STANDARD"]
      }
    }
  }

  dynamic "lifecycle_rule" {
    for_each = var.gcs_coldline_age_days > 0 ? [1] : []
    content {
      action {
        type          = "SetStorageClass"
        storage_class = "COLDLINE"
      }
      condition {
        age                   = var.gcs_coldline_age_days
        matches_prefix        = ["pipeline_runs/", "af3_predictions/"]
        matches_storage_class = ["STANDARD", "NEARLINE"]
      }
    }
  }

  lifecycle {
    precondition {
      condition = (
        var.gcs_nearline_age_days == 0
        || var.gcs_coldline_age_days == 0
        || var.gcs_coldline_age_days > var.gcs_nearline_age_days
      )
      error_message = "gcs_coldline_age_days must be greater than gcs_nearline_age_days when both are enabled."
    }
  }
}

# Retained in STANDARD without deletion rules as the canonical GCS database store and Hyperdisk ML hydration source.
resource "google_storage_bucket" "databases_bucket" {
  name                        = "${var.project_id}-foldrun-gdbs"
  project                     = var.project_id
  location                    = var.region
  force_destroy               = false
  uniform_bucket_level_access = true
  depends_on                  = [google_project_service.apis]

  lifecycle {
    prevent_destroy = true
  }
}

# ==============================================================================
# Artifact Registry
# ==============================================================================
resource "google_artifact_registry_repository" "foldrun_repo" {
  location               = var.region
  project                = var.project_id
  repository_id          = var.artifact_repo_name
  description            = "Protein Structure Prediction component images"
  format                 = "DOCKER"
  cleanup_policy_dry_run = (var.ar_keep_image_versions > 0 || var.ar_delete_untagged_age_days > 0) ? var.ar_cleanup_policy_dry_run : false
  depends_on             = [google_project_service.apis]

  dynamic "cleanup_policies" {
    for_each = var.ar_keep_image_versions > 0 ? [1] : []
    content {
      id     = "keep-recent-versions"
      action = "KEEP"
      most_recent_versions {
        keep_count = var.ar_keep_image_versions
      }
    }
  }

  dynamic "cleanup_policies" {
    for_each = var.ar_delete_untagged_age_days > 0 ? [1] : []
    content {
      id     = "delete-old-untagged"
      action = "DELETE"
      condition {
        tag_state  = "UNTAGGED"
        older_than = "${var.ar_delete_untagged_age_days * 86400}s"
      }
    }
  }
}

# Grant Agent Platform custom code SA read access to Artifact Registry (needed to pull pipeline images).
resource "google_artifact_registry_repository_iam_member" "aiplatform_cc_sa" {
  project    = google_artifact_registry_repository.foldrun_repo.project
  location   = google_artifact_registry_repository.foldrun_repo.location
  repository = google_artifact_registry_repository.foldrun_repo.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:service-${data.google_project.project.number}@gcp-sa-aiplatform-cc.iam.gserviceaccount.com"

  depends_on = [time_sleep.service_agent_creation_sleep]
}
