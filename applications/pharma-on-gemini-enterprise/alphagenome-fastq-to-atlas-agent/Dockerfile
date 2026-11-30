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

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

WORKDIR /code

COPY ./pyproject.toml ./README.md ./uv.lock ./
COPY ./app ./app
COPY ./samples ./samples

RUN uv sync --frozen --no-dev && \
    chown -R appuser:appuser /code

ARG AGENT_VERSION=0.1.0
ENV AGENT_VERSION=${AGENT_VERSION}
ENV GCSFS_EXPERIMENTAL_ZB_HNS_SUPPORT=false
ENV PATH="/code/.venv/bin:${PATH}"

USER appuser

EXPOSE 8080

CMD ["uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"]
