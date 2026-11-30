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
  required_version = ">= 1.7"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 7.28.0"
    }
  }
  backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
}

# Enable Cloud Batch, Compute Engine (regional quota & networking), and IAM Credentials APIs
resource "google_project_service" "parabricks_services" {
  for_each = toset([
    "batch.googleapis.com",
    "compute.googleapis.com",
    "iamcredentials.googleapis.com",
  ])

  project            = var.project_id
  service            = each.key
  disable_on_destroy = false
}

locals {
  create_alphagenome_bucket = var.alphagenome_bucket_name == null ? 1 : 0
  alphagenome_bucket        = coalesce(var.alphagenome_bucket_name, "${var.project_id}-alphagenome-fastq-outputs")
  create_orchestrator_sa    = var.parabricks_orchestrator_sa_email == null ? 1 : 0
  create_worker_sa          = var.parabricks_worker_sa_email == null ? 1 : 0
}

module "agent_infra" {
  source = "git::https://github.com/GoogleCloudPlatform/LifeSciences.git//applications/pharma-on-gemini-enterprise/shared/terraform/agent-infrastructure?ref=main"

  project_id       = var.project_id
  region           = var.region
  agent_id         = "alphagenome-fastq-to-atlas-agent"
  display_name     = "FASTQ to AlphaGenome Atlas Agent"
  description      = "FASTQ to AlphaGenome Atlas Agent: Orchestrates private Google Cloud Batch GPU jobs running NVIDIA Clara Parabricks variant calling (fq2bam, deepvariant, germline, haplotypecaller, mutectcaller, deepsomatic) on GRCh38 FASTQ datasets, enriches and scores called variants with Ensembl VEP and AlphaGenome Variant Impact (AVI), generates private HTML/Markdown reports with untruncated AlphaGenome Atlas links, and enforces multi-turn GCP resource cleanup."
  logs_bucket_name = var.logs_bucket_name
}

# Opt-in import block for adopting a pre-existing '<project_id>-alphagenome-fastq-outputs'
# bucket without issuing a plan-time `data.google_storage_buckets` call on fresh GCP
# projects where `storage.googleapis.com` has not yet been enabled by `module.agent_infra`.
import {
  for_each = (var.adopt_existing_outputs_bucket && local.create_alphagenome_bucket == 1) ? toset(["adopt"]) : toset([])
  to       = google_storage_bucket.alphagenome_outputs_bucket[0]
  id       = local.alphagenome_bucket
}

# Dedicated 100% private GCS bucket for Parabricks FASTQ/BAM/VCF & AlphaGenome Atlas output files
resource "google_storage_bucket" "alphagenome_outputs_bucket" {
  count                       = local.create_alphagenome_bucket
  project                     = var.project_id
  name                        = local.alphagenome_bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  depends_on = [module.agent_infra]

  lifecycle {
    ignore_changes = [
      location,
      storage_class,
      versioning,
      labels,
      soft_delete_policy,
      force_destroy,
    ]
  }
}

# Grant the Agent Runtime Identity bucket-scoped access ONLY on `alphagenome_outputs_bucket`
resource "google_storage_bucket_iam_member" "alphagenome_bucket_agent_identity" {
  bucket = local.alphagenome_bucket
  role   = "roles/storage.objectAdmin"
  member = "principal://${module.agent_infra.agent_identity}"

  depends_on = [google_storage_bucket.alphagenome_outputs_bucket]
}

# Dedicated least-privilege Service Account for Cloud Batch job orchestration & regional quota reads
resource "google_service_account" "parabricks_orchestrator_sa" {
  count        = local.create_orchestrator_sa
  project      = var.project_id
  account_id   = "parabricks-orchestrator-sa"
  display_name = "AlphaGenome Parabricks Cloud Batch Orchestrator SA"
  description  = "Least-privilege service account impersonated by the Agent Identity for Cloud Batch job submission and regional GPU quota inspection."

  depends_on = [google_project_service.parabricks_services]
}

# Dedicated least-privilege Service Account attached to Cloud Batch worker VMs
resource "google_service_account" "parabricks_worker_sa" {
  count        = local.create_worker_sa
  project      = var.project_id
  account_id   = "parabricks-worker-sa"
  display_name = "AlphaGenome Parabricks Private Cloud Batch Worker SA"
  description  = "Least-privilege runtime service account attached to zero-external-IP Parabricks Cloud Batch worker VMs."

  depends_on = [google_project_service.parabricks_services]
}

locals {
  orchestrator_sa_email = (
    var.parabricks_orchestrator_sa_email != null
    ? var.parabricks_orchestrator_sa_email
    : google_service_account.parabricks_orchestrator_sa[0].email
  )
  orchestrator_sa_id = (
    var.parabricks_orchestrator_sa_email != null
    ? "projects/${var.project_id}/serviceAccounts/${var.parabricks_orchestrator_sa_email}"
    : google_service_account.parabricks_orchestrator_sa[0].name
  )
  worker_sa_email = (
    var.parabricks_worker_sa_email != null
    ? var.parabricks_worker_sa_email
    : google_service_account.parabricks_worker_sa[0].email
  )
  worker_sa_id = (
    var.parabricks_worker_sa_email != null
    ? "projects/${var.project_id}/serviceAccounts/${var.parabricks_worker_sa_email}"
    : google_service_account.parabricks_worker_sa[0].name
  )
}

# Allow Agent Identity to mint short-lived OAuth2 access tokens ONLY for `parabricks-orchestrator-sa`
resource "google_service_account_iam_member" "agent_identity_token_creator_on_orchestrator" {
  service_account_id = local.orchestrator_sa_id
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "principal://${module.agent_infra.agent_identity}"
}

# Grant `parabricks-orchestrator-sa` ONLY Cloud Batch job management and read-only Compute quota viewing
# (Cloud Batch manages worker VM lifecycles without granting raw GCE instance-admin roles)
resource "google_project_iam_member" "orchestrator_sa_compute_and_batch" {
  for_each = toset([
    "roles/batch.jobsEditor",
    "roles/compute.viewer",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${local.orchestrator_sa_email}"
}

# Scope `roles/iam.serviceAccountUser` (`iam.serviceAccounts.actAs`) EXCLUSIVELY to `parabricks-worker-sa`
resource "google_service_account_iam_member" "orchestrator_act_as_worker_sa" {
  service_account_id = local.worker_sa_id
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${local.orchestrator_sa_email}"
}

# Grant `parabricks-worker-sa` Cloud Batch agent reporting, minimal logging/monitoring permissions, and bucket-scoped output storage access
resource "google_project_iam_member" "worker_sa_telemetry" {
  for_each = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${local.worker_sa_email}"
}

resource "google_storage_bucket_iam_member" "alphagenome_bucket_worker_sa" {
  bucket = local.alphagenome_bucket
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${local.worker_sa_email}"

  depends_on = [google_storage_bucket.alphagenome_outputs_bucket]
}
