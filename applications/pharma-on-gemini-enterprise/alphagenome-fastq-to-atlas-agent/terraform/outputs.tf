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

output "reasoning_engine_id" {
  value       = module.agent_infra.reasoning_engine_id
  description = "The full resource name of the deployed Agent Runtime engine"
}

output "reasoning_engine_name" {
  value       = module.agent_infra.reasoning_engine_name
  description = "The generated ID of the Agent Runtime engine"
}

output "agent_identity" {
  value       = module.agent_infra.agent_identity
  description = "The effective identity principal used at runtime"
}

output "agent_display_name" {
  value       = module.agent_infra.agent_display_name
  description = "The display name of the Agent Runtime"
}

output "agent_description" {
  value       = module.agent_infra.agent_description
  description = "The description of the Agent Runtime"
}

output "logs_data_bucket" {
  value       = module.agent_infra.logs_data_bucket
  description = "The bucket name used for storing logs data"
}

output "alphagenome_outputs_bucket" {
  value       = local.alphagenome_bucket
  description = "The Google Cloud Storage bucket used for Parabricks and AlphaGenome output files"
}

output "parabricks_orchestrator_sa_email" {
  value       = local.orchestrator_sa_email
  description = "Least-privilege orchestrator service account impersonated for Cloud Batch job orchestration and quota reads"
}

output "parabricks_worker_sa_email" {
  value       = local.worker_sa_email
  description = "Least-privilege worker service account attached to Parabricks Cloud Batch worker VMs"
}
