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

FROM nvidia/cuda:12.6.3-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive

# Install base dependencies and Python 3.12 virtual environment support
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    wget \
    git \
    python3 \
    python3-venv \
    hmmer \
    && python3 -m venv /opt/venv \
    && rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

# Upgrade pip to >=26.2.2 with hash verification (vendors patched certifi >=2026.10.19)
COPY src/boltz2-components/requirements-pip.txt .
RUN pip3 install --no-cache-dir --require-hashes -r requirements-pip.txt

# Install locked dependencies (including boltz and kfp) with strict hash verification.
# --no-deps is used because overrides.txt upgrades exact pins declared in upstream
# boltz==2.2.1 metadata to patched versions already resolved in requirements.lock.
COPY src/boltz2-components/requirements.lock .
RUN pip3 install --no-cache-dir --require-hashes --no-deps \
    --extra-index-url https://download.pytorch.org/whl/cu126 \
    -r requirements.lock

# Allowlist OmegaConf config nodes in boltz so PyTorch weights_only=True loads
# boltz2_conf.ckpt and boltz2_aff.ckpt safely without disabling WeightsUnpickler.
COPY src/boltz2-components/patches/register_checkpoint_safe_globals.py /tmp/register_checkpoint_safe_globals.py
RUN python3 /tmp/register_checkpoint_safe_globals.py && rm /tmp/register_checkpoint_safe_globals.py

COPY foldrun-agent/packages/batch-runner/batch_runner /opt/batch_runner/batch_runner
ENV PYTHONPATH=/opt/batch_runner \
    HOME=/home/appuser \
    XDG_CACHE_HOME=/tmp/cache \
    TRITON_CACHE_DIR=/tmp/triton_cache \
    TORCH_EXTENSIONS_DIR=/tmp/torch_extensions \
    NUMBA_CACHE_DIR=/tmp/numba_cache \
    MPLCONFIGDIR=/tmp/matplotlib-cache \
    CUDA_CACHE_PATH=/tmp/cuda_cache

# Use UID/GID 10001 (Ubuntu 24.04 reserves UID 1000 for the built-in ubuntu user).
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

WORKDIR /home/appuser
USER appuser

# Build-time contract check (executed as non-root appuser): verify Boltz-2 CLI,
# KFP executor, batch runner, GCS client, writable cwd, and patched CA bundle.
RUN boltz predict --help >/dev/null \
    && python3 -m kfp.dsl.executor_main --help >/dev/null \
    && python3 -c "import os, boltz, certifi, batch_runner.cli, google.cloud.storage, kfp, torch; assert os.geteuid() == 10001; assert os.access(os.getcwd(), os.W_OK); assert tuple(int(x) for x in certifi.__version__.split('.')) >= (2026, 10, 19)"

# Do NOT bake in weights — they are staged from GCS at runtime
# Do NOT bake in databases — they are mounted read-only via Zonal Hyperdisk ML at runtime
