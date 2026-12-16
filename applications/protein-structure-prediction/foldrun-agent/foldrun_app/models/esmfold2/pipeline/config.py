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
"""Config definitions for ESMFold2 / ESMFold2-Fast pipeline execution."""

import os

from foldrun_app.core.pipeline_utils import load_shared_pipeline_env

_SHARED = load_shared_pipeline_env()

# Container image
ESMFOLD2_COMPONENTS_IMAGE = os.getenv("ESMFOLD2_COMPONENTS_IMAGE")

# Zonal Hyperdisk ML configuration (shared across AF2/OF3/Boltz-2/ESMFold2)
HYPERDISK_ML_DISK_NAME = _SHARED.hyperdisk_ml_disk_name
HYPERDISK_DEVICE_NAME = _SHARED.hyperdisk_device_name
HYPERDISK_MOUNT_POINT = _SHARED.hyperdisk_mount_point
HYPERDISK_READ_AHEAD_KB = _SHARED.hyperdisk_read_ahead_kb

# ESMFold2 cache directories in GCS databases bucket
ESMFOLD2_FAST_CACHE_PATH = os.getenv("ESMFOLD2_FAST_CACHE_PATH", "esmfold2/fast")
ESMFOLD2_CACHE_PATH = os.getenv("ESMFOLD2_CACHE_PATH", "esmfold2/full")

# MSA machine type (CPU-only, used only when use_msa=True for full ESMFold2)
MSA_MACHINE_TYPE = _SHARED.msa_machine_type

# Predict GPU hardware
PREDICT_MACHINE_TYPE = _SHARED.predict_machine_type
PREDICT_ACCELERATOR_TYPE = _SHARED.predict_accelerator_type
PREDICT_ACCELERATOR_COUNT = _SHARED.predict_accelerator_count

# DWS scheduling
DWS_MAX_WAIT_HOURS = _SHARED.dws_max_wait_hours

# Peering-free Cloud Batch MSA & GCS execution configuration
GCS_BUCKET_NAME = _SHARED.gcs_bucket_name
GCS_DATABASES_BUCKET = _SHARED.gcs_databases_bucket
GCP_ZONE = _SHARED.gcp_zone
BATCH_LAUNCHER_IMAGE = _SHARED.batch_launcher_image
BATCH_MSA_SA_EMAIL = _SHARED.batch_msa_sa_email
BATCH_INSTANCE_TEMPLATE_URL = _SHARED.batch_instance_template_url

# Shared database paths (relative to Hyperdisk ML mount point, used when use_msa=True)
UNIREF90_PATH = _SHARED.uniref90_path
MGNIFY_PATH = _SHARED.mgnify_path
