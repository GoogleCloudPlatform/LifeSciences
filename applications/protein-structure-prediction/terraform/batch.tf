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

resource "google_service_account" "batch_compute" {
  project      = var.project_id
  account_id   = "batch-compute-sa"
  display_name = "Batch Compute Service Account"
}

resource "google_service_account_iam_member" "agent_sa_actas_compute" {
  service_account_id = google_service_account.batch_compute.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.agent_sa.email}"
}

resource "google_project_iam_member" "batch_compute_roles" {
  for_each = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/storage.bucketViewer",
  ])

  project = var.project_id
  role    = each.key
  member  = "serviceAccount:${google_service_account.batch_compute.email}"
}

resource "google_storage_bucket_iam_member" "batch_compute_databases_bucket" {
  bucket = google_storage_bucket.databases_bucket.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.batch_compute.email}"
}

# ==============================================================================
# Dedicated Cloud Batch MSA Worker Service Account (Least-Privilege)
# ==============================================================================
# Isolated from batch-compute-sa so routine MSA / AF2 data-pipeline workers and
# pipelines-sa never gain write/delete access to databases_bucket, and external
# database download jobs never gain access to user prediction data in foldrun_bucket.
resource "google_service_account" "batch_msa" {
  project      = var.project_id
  account_id   = "batch-msa-sa"
  display_name = "Batch MSA Worker Service Account"
}

# Allow foldrun-agent-sa to create/reuse GCE InstanceTemplates referencing batch-msa-sa.
resource "google_service_account_iam_member" "agent_sa_actas_msa" {
  service_account_id = google_service_account.batch_msa.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.agent_sa.email}"
}

resource "google_project_iam_member" "batch_msa_roles" {
  for_each = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
  ])

  project = var.project_id
  role    = each.key
  member  = "serviceAccount:${google_service_account.batch_msa.email}"
}

# Allow Cloud Batch MSA workers to pull Protein Structure Prediction component containers from Artifact Registry.
resource "google_artifact_registry_repository_iam_member" "batch_msa_ar" {
  project    = google_artifact_registry_repository.foldrun_repo.project
  location   = google_artifact_registry_repository.foldrun_repo.location
  repository = google_artifact_registry_repository.foldrun_repo.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.batch_msa.email}"
}

# Allow Cloud Batch MSA workers to read pipeline inputs, FASTAs, and user custom MSAs in foldrun_bucket.
resource "google_storage_bucket_iam_member" "batch_msa_foldrun_bucket_read" {
  bucket = google_storage_bucket.foldrun_bucket.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.batch_msa.email}"
}

resource "google_storage_bucket_iam_member" "batch_msa_foldrun_bucket_metadata" {
  bucket = google_storage_bucket.foldrun_bucket.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${google_service_account.batch_msa.email}"
}

# Restrict Cloud Batch MSA worker full object writes/deletes strictly to batch_msa_jobs/.
# Final KFP pipeline artifacts under pipeline_runs/ are validated and promoted by pipelines-sa,
# preventing compromised MSA workers from tampering with other runs or bypassing AF2 pickle audits.
resource "google_storage_bucket_iam_member" "batch_msa_foldrun_bucket_write" {
  bucket = google_storage_bucket.foldrun_bucket.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.batch_msa.email}"

  condition {
    title       = "MSA batch job scratch outputs only"
    description = "Restrict Cloud Batch MSA worker object writes and deletes to batch_msa_jobs/."
    expression  = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.foldrun_bucket.name}/objects/batch_msa_jobs/\")"
  }
}

# Enforce write-once immutability on text MSA caches at the IAM layer: batch-msa-sa can
# create new text MSA cache objects (if_generation_match=0) without overwrite or delete
# permissions. Serialized AF2 feature pickles under caches/af2_features_cache/ are excluded
# here and promoted exclusively by pipelines-sa after bounded pickle opcode auditing.
resource "google_storage_bucket_iam_member" "batch_msa_foldrun_bucket_cache_create" {
  bucket = google_storage_bucket.foldrun_bucket.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.batch_msa.email}"

  condition {
    title       = "Shared text MSA cache creation only"
    description = "Allow Cloud Batch MSA workers to create new text MSA cache objects under caches/shared_msas_cache/ and caches/of3_msas_cache/ without overwrite, delete, or AF2 pickle cache access."
    expression  = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.foldrun_bucket.name}/objects/caches/shared_msas_cache/\") || resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.foldrun_bucket.name}/objects/caches/of3_msas_cache/\")"
  }
}
