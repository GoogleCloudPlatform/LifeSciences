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

# Upstream only publishes floating minor tags (e.g. 0.5-pixi); pin by digest.
# openfoldconsortium/openfold3:0.5-pixi corresponds to v0.5.0 ("OpenBind v0").
ARG OF3_VERSION="0.5-pixi@sha256:8764f7320ff12c52e9b9ec6bb0047f71df0ab197d401d04a78a51f48e9913335"

FROM openfoldconsortium/openfold3:${OF3_VERSION}

# HMMER (jackhmmer/nhmmer) is required by the FoldRun MSA component.
# The pixi openfold3-cuda12 environment does not include hmmer (unlike the legacy conda image).
# Also configure /etc/ld.so.conf.d/nvidia.conf to match nvidia/cuda base images, because
# upstream built 0.5-pixi FROM ubuntu:22.04 instead of FROM nvidia/cuda.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        hmmer \
    && rm -rf /var/lib/apt/lists/* \
    && printf "/usr/local/nvidia/lib\n/usr/local/nvidia/lib64\n" > /etc/ld.so.conf.d/nvidia.conf

# Vertex AI custom training jobs:
# 1. Override ENTRYPOINT when KFP sets `command:`, so the upstream `/opt/activate.sh`
#    wrapper does not run -> bake the pixi openfold3-cuda12 environment into ENV.
# 2. Rely on NVIDIA_VISIBLE_DEVICES and NVIDIA_DRIVER_CAPABILITIES in the image ENV
#    for nvidia-container-runtime to mount /dev/nvidia* and /usr/local/nvidia/lib64
#    (omitted upstream because 0.5-pixi is built FROM ubuntu:22.04).
ENV OF3_ENV_PREFIX=/opt/pixi-project/.pixi/envs/openfold3-cuda12
ENV NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    PATH=${OF3_ENV_PREFIX}/bin:/usr/local/nvidia/bin:/usr/local/cuda/bin:${PATH} \
    LD_LIBRARY_PATH=${OF3_ENV_PREFIX}/lib:/usr/local/nvidia/lib:/usr/local/nvidia/lib64 \
    CONDA_PREFIX=${OF3_ENV_PREFIX} \
    CONDA_DEFAULT_ENV=openfold3:openfold3-cuda12 \
    CC=${OF3_ENV_PREFIX}/bin/x86_64-conda-linux-gnu-cc \
    CXX=${OF3_ENV_PREFIX}/bin/x86_64-conda-linux-gnu-c++ \
    NVCC_PREPEND_FLAGS=-ccbin=${OF3_ENV_PREFIX}/bin/x86_64-conda-linux-gnu-cc \
    MKL_INTERFACE_LAYER=LP64,GNU \
    TRITON_PTXAS_PATH=${OF3_ENV_PREFIX}/bin/ptxas \
    TRITON_PTXAS_BLACKWELL_PATH=${OF3_ENV_PREFIX}/bin/ptxas \
    CUTLASS_PATH=DS_IGNORE_CUTLASS_DETECTION \
    PYTHONPATH=/opt/batch_runner

# Sync the Pixi openfold3-cuda12 environment deterministically from the committed
# pixi.toml + pixi.lock (no live solver drift), clean the Pixi package cache,
# verify installed Python packages match the OSV-scanned requirements.lock, and
# ensure any restrictive entries under /opt/pixi-project are world-readable
# without copying up already-readable layers.
COPY src/openfold3-components/pixi.toml src/openfold3-components/pixi.lock /opt/pixi-project/
COPY src/openfold3-components/requirements.lock /tmp/requirements.lock
COPY src/openfold3-components/verify_lockfile_sync.py /tmp/verify_lockfile_sync.py
RUN CONDA_OVERRIDE_CUDA=12.0 /root/.pixi/bin/pixi install \
        --locked \
        --manifest-path /opt/pixi-project/pixi.toml \
        -e openfold3-cuda12 \
    && /root/.pixi/bin/pixi clean cache --yes \
    && python3 /tmp/verify_lockfile_sync.py /tmp/requirements.lock \
    && rm -f /tmp/requirements.lock /tmp/verify_lockfile_sync.py \
    && find /opt/pixi-project -type d ! -perm -o=rx -exec chmod a+rx {} + \
    && find /opt/pixi-project -type f ! -perm -o=r -exec chmod a+r {} + \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

COPY foldrun-agent/packages/batch-runner/batch_runner /opt/batch_runner/batch_runner

# Set non-root HOME and writable runtime cache paths AFTER the root pixi install +
# useradd layer so build-time caches never leave root-owned directories under /tmp/cache
# or /home/appuser.
ENV HOME=/home/appuser \
    TRITON_CACHE_DIR=/tmp/triton_cache \
    TORCH_EXTENSIONS_DIR=/tmp/torch_extensions \
    XDG_CACHE_HOME=/tmp/cache \
    CUDA_CACHE_PATH=/tmp/cuda_cache

WORKDIR /home/appuser
USER appuser

# Build-time contract check (executed as non-root appuser, without ENTRYPOINT, matching KFP runtime):
# Verify pip, KFP executor, GCS client, Cloud Batch runner, openfold3, torch, certifi,
# CLI binaries, writable runtime directories, and libtorch_cuda.so linkage via LD_LIBRARY_PATH.
RUN python3 -m pip --version \
    && python3 -m kfp.dsl.executor_main --help >/dev/null \
    && python3 -c "import importlib.metadata, os, batch_runner.cli, google.cloud.storage, kfp, openfold3, torch, biotite.structure as struc; from lightning_fabric.utilities.apply_func import move_data_to_device; assert os.geteuid() == 10001; assert os.access(os.getcwd(), os.W_OK); assert os.access(os.environ['HOME'], os.W_OK); assert os.access('/tmp', os.W_OK); xdg = os.environ['XDG_CACHE_HOME']; assert not os.path.exists(xdg) or os.access(xdg, os.W_OK); print('openfold3', importlib.metadata.version('openfold3'), 'torch', torch.__version__, 'kfp', kfp.__version__); lib = os.path.join(os.path.dirname(torch.__file__), 'lib', 'libtorch_cuda.so'); assert os.path.isfile(lib), lib; arr = struc.AtomArray(819); assert len(move_data_to_device({'atom_array': [arr]}, torch.device('cpu'))['atom_array'][0]) == 819" \
    && python3 -c "import certifi; print('certifi', certifi.__version__); assert tuple(int(x) for x in certifi.__version__.split('.')) >= (2026, 10, 19), certifi.__version__" \
    && python3 -c "import pip; print('pip', pip.__version__); assert tuple(int(x) for x in pip.__version__.split('.')) >= (26, 2, 2), pip.__version__" \
    && ! ldd "${OF3_ENV_PREFIX}"/lib/python*/site-packages/torch/lib/libtorch_cuda.so | grep -q "not found" \
    && command -v run_openfold jackhmmer nhmmer \
    && run_openfold --help >/dev/null

# Do NOT bake in weights — they are staged from GCS at runtime
# Do NOT bake in databases — they are mounted read-only via Zonal Hyperdisk ML at runtime
