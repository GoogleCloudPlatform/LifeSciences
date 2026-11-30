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

variable "project_id" {
  type        = string
  description = "The GCP Project ID"
}

variable "region" {
  type        = string
  description = "The region to deploy the Agent Runtime"
  default     = "us-central1"
}

variable "logs_bucket_name" {
  type        = string
  description = "Existing GCS bucket to use for logs. If not provided, a new one will be created."
  default     = null
}

variable "alphagenome_bucket_name" {
  type        = string
  description = "Existing GCS bucket containing customer AlphaGenome outputs. If not provided, '<project_id>-alphagenome-fastq-outputs' will be created."
  default     = null
}

variable "adopt_existing_outputs_bucket" {
  type        = bool
  description = "Set to true only when '<project_id>-alphagenome-fastq-outputs' already exists outside Terraform state and should be imported on apply. Defaults to false so fresh GCP projects do not query storage.googleapis.com at plan time before APIs are enabled."
  default     = false
}

variable "parabricks_orchestrator_sa_email" {
  type        = string
  description = "Optional pre-created service account email for Parabricks Cloud Batch orchestration and quota inspection. If null, 'parabricks-orchestrator-sa' is created."
  default     = null
}

variable "parabricks_worker_sa_email" {
  type        = string
  description = "Optional pre-created least-privilege service account email attached to Cloud Batch worker VMs. If null, 'parabricks-worker-sa' is created."
  default     = null
}
