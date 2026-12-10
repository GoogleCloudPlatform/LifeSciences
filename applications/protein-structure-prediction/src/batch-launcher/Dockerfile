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

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Upgrade pip to >=26.2.2 with hash verification (vendors patched certifi >=2026.10.19)
COPY src/batch-launcher/requirements-pip.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements-pip.txt

# Install hash-locked KFP and Google Cloud SDK dependencies for air-gapped execution
COPY src/batch-launcher/requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# Bake shared Cloud Batch launcher, GCS cache, and AF2 pickle-audit helpers
COPY foldrun-agent/packages/batch-runner/batch_runner /opt/batch_runner/batch_runner
ENV PYTHONPATH=/opt/batch_runner

RUN useradd -m -u 1000 appuser
USER appuser

# Build-time contract check: verify KFP executor, Cloud Batch/Storage/Logging/Compute
# imports, shared batch launcher/pickle-audit modules, PyYAML, and patched CA bundle.
RUN python3 -m kfp.dsl.executor_main --help >/dev/null \
    && python3 -c "import certifi, batch_runner.af2_runner, batch_runner.batch_launcher, batch_runner.gcs_cache, batch_runner.pickle_audit, google.cloud.batch_v1alpha, google.cloud.compute_v1, google.cloud.logging, google.cloud.storage, kfp, yaml; assert tuple(int(x) for x in certifi.__version__.split('.')) >= (2026, 10, 19)"
