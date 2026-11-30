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

"""Hermetic unit-test environment configuration."""

from collections.abc import Iterator

import pytest

from app.tools.parabricks_pipeline import reset_local_parabricks_state_for_tests


@pytest.fixture(autouse=True)
def hermetic_gcp_test_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate unit tests from workstation ADC projects and reset local state."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-project")
    monkeypatch.setenv("ALPHAGENOME_GCS_BUCKET", "example-alphagenome-outputs")
    monkeypatch.setenv(
        "LOGS_BUCKET_NAME",
        "example-project-alphagenome-fastq-to-atlas-agent-logs",
    )
    monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", raising=False)
    monkeypatch.delenv("ALPHAGENOME_ATLAS_API_BASE", raising=False)
    reset_local_parabricks_state_for_tests()
    yield
    reset_local_parabricks_state_for_tests()
