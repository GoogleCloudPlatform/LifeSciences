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

"""FastAPI serving layer for FASTQ to AlphaGenome Atlas Agent."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import AsyncGenerator

# Disable gcsfs ExtendedGcsFileSystem bucket-type probe (storagecontrol API)
# which logs a 401 fallback warning under Agent Runtime AGENT_IDENTITY credentials.
os.environ.setdefault("GCSFS_EXPERIMENTAL_ZB_HNS_SUPPORT", "false")
logging.getLogger("gcsfs").setLevel(logging.ERROR)

try:
    import fsspec
    import gcsfs

    fsspec.register_implementation("gs", gcsfs.GCSFileSystem, clobber=True)
    fsspec.register_implementation("gcs", gcsfs.GCSFileSystem, clobber=True)
except Exception:
    pass

import google.auth
from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from google.cloud import logging as google_cloud_logging

from app.app_utils import services
from app.app_utils.a2a import attach_a2a_routes
from app.app_utils.reasoning_engine_adapter import (
    attach_reasoning_engine_routes,
)
from app.app_utils.typing import Feedback

load_dotenv()
otel_to_cloud = os.environ.get(
    "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", ""
).lower() in ("true", "1")

try:
    _, project_id = google.auth.default()
    logging_client = google_cloud_logging.Client()
    logger = logging_client.logger("alphagenome_fastq_to_atlas_agent")
except Exception:
    logger = None

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    from app.agent import app as adk_app
    from app.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
        auto_create_session=True,
    )
    app.state.runner = runner
    app.state.agent_app_name = adk_app.name
    await attach_a2a_routes(
        app,
        agent=root_agent,
        runner=runner,
        task_store=InMemoryTaskStore(),
        rpc_path=f"/a2a/{adk_app.name}",
    )
    yield


enable_web_ui = os.getenv("ENABLE_ADK_WEB_UI", "false").strip().lower() in (
    "true",
    "1",
)

app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=enable_web_ui,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    lifespan=lifespan,
)
app.title = "alphagenome-fastq-to-atlas-agent"
app.description = (
    "FASTQ to AlphaGenome Atlas Agent: Orchestrates GPU-accelerated NVIDIA Clara "
    "Parabricks pipelines on private GCP infrastructure and scores called GRCh38 "
    "variants across 18 AlphaGenome modalities with interactive Atlas deep-links."
)

attach_reasoning_engine_routes(app)


@app.post("/feedback")
def collect_feedback(feedback: Feedback) -> dict[str, str]:
    """Collect and log user evaluation feedback."""
    if logger:
        try:
            logger.log_struct(feedback.model_dump(), severity="INFO")
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Failed logging feedback to Cloud Logging: %s", exc
            )
    return {"status": "success"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
