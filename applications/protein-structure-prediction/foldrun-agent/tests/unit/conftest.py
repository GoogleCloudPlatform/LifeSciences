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

import os
from unittest.mock import patch

import pytest


def pytest_configure(config):
    """Set up environment variables for testing."""
    os.environ["GCP_PROJECT_ID"] = "test-project"
    os.environ["GCP_REGION"] = "us-central1"
    os.environ["GCS_BUCKET_NAME"] = "test-bucket"
    os.environ["VPC_NETWORK"] = "projects/test-project/global/networks/foldrun-network"

    # Shared Cloud Batch launcher image
    os.environ["BATCH_LAUNCHER_IMAGE"] = (
        "us-central1-docker.pkg.dev/test-project/foldrun-repo/batch-launcher:latest"
    )

    # AF2 required variables
    os.environ["ALPHAFOLD_COMPONENTS_IMAGE"] = "test-af2-image"

    # OpenFold3 required variables
    os.environ["OPENFOLD3_COMPONENTS_IMAGE"] = "test-of3-image"

    # Boltz-2 required variables
    os.environ["BOLTZ2_COMPONENTS_IMAGE"] = "test-boltz2-image"
    os.environ["BOLTZ2_CACHE_PATH"] = "boltz2/cache"

    # ESMFold2 required variables
    os.environ["ESMFOLD2_COMPONENTS_IMAGE"] = "test-esmfold2-image"
    os.environ["ESMFOLD2_FAST_CACHE_PATH"] = "esmfold2_fast/cache"
    os.environ["ESMFOLD2_CACHE_PATH"] = "esmfold2/cache"


@pytest.fixture(autouse=True)
def _isolate_gcp_clients():
    """Ensure unit tests never leak singleton clients or require ambient GCP credentials."""
    import foldrun_app.core.base_tool as base_tool

    base_tool._vertex_initialized = False
    base_tool._shared_storage_client = None
    with patch("google.cloud.aiplatform.init"), patch("google.cloud.storage.Client"):
        yield
    base_tool._vertex_initialized = False
    base_tool._shared_storage_client = None
