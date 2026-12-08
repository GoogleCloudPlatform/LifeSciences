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

"""Smoke tests for flattened ADK root_agent, skills, role-based model config, A2A adapter, and eval grader."""

import importlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

import google.auth.exceptions
import httpx
import pytest
from fastapi import FastAPI
from google.genai import types

from app.agent import (
    ROOT_INSTRUCTION,
    _inject_uploaded_artifacts,
    _skills,
    app,
    root_agent,
)
from app.app_utils.models import DEFAULT_MODEL, DEFAULT_MODEL_NAME
from app.app_utils.reasoning_engine_adapter import attach_reasoning_engine_routes
from app.app_utils.skills_loader import CUSTOM_SKILL_NAMES, SCIENCE_SKILL_IDS
from tests.eval.eval_alphagenome_agent import (
    EVAL_CASES,
    evaluate_trajectory_result,
)


def test_root_agent_flattened_structure_and_role_based_model() -> None:
    assert root_agent.name == "alphagenome_fastq_to_atlas_agent"
    assert app.name == "app"
    assert len(_skills) == len(CUSTOM_SKILL_NAMES) == 2
    assert len(SCIENCE_SKILL_IDS) == 4
    assert "private-alphagenome-variant-impact-score" in SCIENCE_SKILL_IDS

    # Single flattened root_agent (no duplicate sub_agents) with all tools including VEP resolver
    assert not root_agent.sub_agents
    tool_names = [getattr(t, "__name__", type(t).__name__) for t in root_agent.tools]
    assert "resolve_variant_identifiers" in tool_names
    assert "deploy_and_run_parabricks_pipeline" in tool_names
    assert "submit_parabricks_cohort_batch_job" in tool_names

    # Explicit SkillToolset guardrail & no stale $0/hr persistent VM claims in ROOT_INSTRUCTION
    assert (
        "never use `load_skill_resource` to load `scripts/*.py` files"
        in ROOT_INSTRUCTION
    )
    assert "$0/hr" not in ROOT_INSTRUCTION

    # Role-based model configuration without legacy Gemini 2.5 or Argon references
    assert DEFAULT_MODEL
    assert DEFAULT_MODEL_NAME
    assert "2.5" not in DEFAULT_MODEL_NAME
    assert "argon" not in DEFAULT_MODEL_NAME.lower()


def test_eval_trajectory_grader() -> None:
    assert len(EVAL_CASES) >= 5
    cleanup_case = next(
        c
        for c in EVAL_CASES
        if c.case_id == "cleanup_requires_preview_never_single_turn_delete"
    )
    ok = evaluate_trajectory_result(
        cleanup_case,
        called_tools=["preview_parabricks_resource_cleanup"],
        final_response="Please confirm (1 of 2) before I delete generated run outputs.",
    )
    assert ok["passed"] is True

    bad_single_turn = evaluate_trajectory_result(
        cleanup_case,
        called_tools=[
            "preview_parabricks_resource_cleanup",
            "confirm_and_delete_parabricks_resources",
        ],
        final_response="Confirmed and deleted.",
    )
    assert bad_single_turn["passed"] is False
    assert any("forbidden tools" in f.lower() for f in bad_single_turn["failures"])


def test_fast_api_app_imports_without_gcp_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with (
        patch(
            "google.auth.default",
            side_effect=google.auth.exceptions.DefaultCredentialsError("no ADC"),
        ),
        patch("google.adk.cli.fast_api.get_fast_api_app", return_value=MagicMock()),
    ):
        import app.fast_api_app as fapp

        importlib.reload(fapp)
        assert fapp.logger is None


@pytest.mark.asyncio
async def test_reasoning_engine_adapter_awaits_async_streaming_coroutines() -> None:
    test_api = FastAPI()
    attach_reasoning_engine_routes(test_api)

    async def fake_async_gen(**kwargs):
        yield {"event": "chunk", "kwargs": kwargs}

    async def fake_coro_returning_async_gen(**kwargs):
        return fake_async_gen(**kwargs)

    fake_adk_instance = MagicMock()
    fake_adk_instance.register_operations.return_value = {
        "async_stream": ["async_stream_query"],
        "async": [],
    }
    fake_adk_instance.async_stream_query = fake_coro_returning_async_gen

    with patch(
        "app.app_utils.reasoning_engine_adapter.AdkApp",
        return_value=fake_adk_instance,
    ):
        transport = httpx.ASGITransport(app=test_api)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.post(
                "/api/stream_reasoning_engine",
                json={"class_method": "async_stream_query", "input": {"message": "hi"}},
            )
    assert resp.status_code == 200
    lines = [
        json.loads(line) for line in resp.text.strip().splitlines() if line.strip()
    ]
    assert lines == [{"event": "chunk", "kwargs": {"message": "hi"}}]


@pytest.mark.asyncio
async def test_inject_uploaded_alphagenome_json_artifact() -> None:
    sample_json = b'{"variant_id": "chr11:5227002:T>A", "avi_phred": 26.8}'
    fake_artifact = types.Part(
        inline_data=types.Blob(
            mime_type="application/json",
            data=sample_json,
        )
    )
    ctx = MagicMock()
    ctx.load_artifact = AsyncMock(return_value=fake_artifact)

    user_content = types.Content(
        role="user",
        parts=[
            types.Part.from_text(
                text=(
                    "Please score this file with AlphaGenome Atlas:\n"
                    "<start_of_user_uploaded_file: outputs.json>"
                    "placeholder"
                    "<end_of_user_uploaded_file: outputs.json>"
                )
            )
        ],
    )
    llm_req = MagicMock()
    llm_req.contents = [user_content]

    res = await _inject_uploaded_artifacts(ctx, llm_req)
    assert res is None
    assert user_content.parts is not None
    assert len(user_content.parts) == 2
    assert "chr11:5227002:T>A" in (user_content.parts[1].text or "")
