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

# Protein Structure Analysis Job - Cloud Run Job Dockerfile
# Build context: applications/protein-structure-prediction/ (docker build -f src/foldrun-analysis-job/Dockerfile .)

# Stage 1: Build environment
FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ENV UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /build/src/foldrun-analysis-job

# Install build dependencies (apt)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy shared foldrun-common package, config, and source
COPY foldrun-agent/packages/foldrun-common /build/foldrun-agent/packages/foldrun-common
COPY src/foldrun-analysis-job/pyproject.toml src/foldrun-analysis-job/uv.lock src/foldrun-analysis-job/README.md ./
COPY src/foldrun-analysis-job/foldrun_analysis/ ./foldrun_analysis/

# Install the package and its dependencies into /app/.venv
RUN uv sync --frozen --no-dev --no-editable

# Stage 2: Runtime image
FROM python:3.13-slim

RUN useradd -m -u 1000 appuser

WORKDIR /app

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

RUN mkdir -p /opt/matplotlib-cache \
    && chown appuser:appuser /app /opt/matplotlib-cache
USER appuser

# Pre-warm matplotlib's font cache at image build time as appuser to eliminate
# redundant font-manager scans across up to 25 parallel Cloud Run Job tasks.
ENV MPLCONFIGDIR=/opt/matplotlib-cache
RUN python3 -c "import matplotlib.font_manager" \
    && test -n "$(ls -A /opt/matplotlib-cache)"

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["foldrun-analysis"]
