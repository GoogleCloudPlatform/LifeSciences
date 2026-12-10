# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

FROM python:3.13-slim

# Install uv
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

WORKDIR /code

COPY ./pyproject.toml ./README.md ./uv.lock* ./
COPY ./packages/foldrun-common ./packages/foldrun-common
COPY ./packages/batch-runner ./packages/batch-runner

COPY ./databases.yaml /code/databases.yaml
COPY ./foldrun_app ./foldrun_app

RUN uv sync --frozen --no-dev && \
    useradd --create-home --shell /usr/sbin/nologin foldrun && \
    chown -R foldrun:foldrun /code

ARG COMMIT_SHA=unknown
ENV COMMIT_SHA=${COMMIT_SHA}
ARG AGENT_VERSION=0.0.0
ENV AGENT_VERSION=${AGENT_VERSION}
ENV PYTHONUNBUFFERED=1 \
    PATH="/code/.venv/bin:$PATH"

USER foldrun

EXPOSE 8080

CMD ["uvicorn", "foldrun_app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"]
