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

"""Tests for AlphaFold2 ADK Agent creation and configuration."""

from unittest.mock import MagicMock, patch

import pytest


def _mock_startup():
    """Context manager that mocks startup dependencies (GPU detection, Agent Platform)."""
    return patch.multiple(
        "foldrun_app.models.af2.startup",
        _auto_detect_gpus=MagicMock(),
    )


class TestCreateAgent:
    """Tests for create_alphafold_agent function."""

    def test_create_agent_returns_agent(self, mock_env_vars):
        """Agent creation returns an Agent instance."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            assert agent is not None

    def test_create_agent_default_model(self, mock_env_vars):
        """Default model is gemini-3.8-flash."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            assert agent.model == "gemini-3.8-flash"

    def test_create_agent_custom_model(self, mock_env_vars):
        """Accepts gemini-4-argon as a model."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent(model="gemini-4-argon")
            assert agent.model == "gemini-4-argon"

    def test_create_agent_invalid_model(self, mock_env_vars):
        """Invalid model raises ValueError."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            with pytest.raises(ValueError, match="not supported"):
                create_alphafold_agent(model="invalid-model")

    def test_agent_has_all_tools(self, mock_env_vars):
        """Agent has all FunctionTools (AF2 + OF3 + Boltz-2 + ESMFold2 with unified post-submission tools)."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            assert len(agent.tools) == 26

    def test_agent_tool_names_complete(self, mock_env_vars):
        """Every expected tool function is present by name."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            tool_func_names = {t.func.__name__ for t in agent.tools}
            expected = {
                # AF2
                "submit_af2_monomer_prediction",
                "submit_af2_multimer_prediction",
                "submit_af2_batch_predictions",
                # OF3
                "submit_of3_prediction",
                # Boltz-2
                "submit_boltz2_prediction",
                # ESMFold2
                "submit_esmfold2_prediction",
                # Job management
                "check_job_status",
                "list_jobs",
                "get_job_details",
                "delete_job",
                "check_gpu_quota",
                # Cost estimation
                "estimate_job_cost",
                "estimate_monthly_cost",
                "get_actual_job_costs",
                # Results & Analysis (unified across AF2, OF3, Boltz-2, AF3)
                "get_prediction_results",
                "download_job_artifacts",
                "analyze_prediction_quality",
                "analyze_job_parallel",
                "get_analysis_results",
                "analyze_job",
                # Database queries
                "query_alphafold_db_prediction",
                "query_alphafold_db_summary",
                "query_alphafold_db_annotations",
                # Storage management
                "cleanup_gcs_files",
                "find_orphaned_gcs_files",
                # Visualization (unified across AF2, OF3, Boltz-2, AF3)
                "open_structure_viewer",
            }
            assert tool_func_names == expected

    def test_agent_instruction_contains_key_sections(self, mock_env_vars):
        """Instruction contains all expected sections."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            assert "Job Submission" in instruction
            assert "Job Management" in instruction
            assert "Results & Analysis" in instruction
            assert "Database Queries" in instruction
            assert "MSA Method" in instruction
            assert "mmseqs2" in instruction
            assert "FASTA Sequence Format" in instruction
            assert "AF2 Reference" in instruction

    def test_agent_instruction_model_selection(self, mock_env_vars):
        """Instruction includes model selection table with all tools."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            # Model selection table present
            assert "Model Selection" in instruction
            # All submission tools referenced
            assert "submit_af2_monomer_prediction" in instruction
            assert "submit_af2_multimer_prediction" in instruction
            assert "submit_af2_batch_predictions" in instruction
            assert "submit_of3_prediction" in instruction
            # Decision rule present
            assert "RNA" in instruction
            assert "DNA" in instruction
            assert "ligand" in instruction

    def test_agent_name(self, mock_env_vars):
        """Agent name is foldrun_app."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            assert agent.name == "foldrun_app"

    def test_agent_greeting_has_model_overview(self, mock_env_vars):
        """Initial greeting explains both models and when to use each."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            # Both models introduced
            assert "AlphaFold2" in instruction
            assert "OpenFold3" in instruction
            # Decision guidance
            assert "protein-only" in instruction or "protein-protein" in instruction
            assert "ligand" in instruction

    def test_agent_greeting_has_example_prompts(self, mock_env_vars):
        """Initial greeting includes example prompts for new users."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            assert "Getting started" in instruction
            assert (
                "ubiquitin" in instruction.lower() or "predict the structure" in instruction.lower()
            )

    def test_agent_has_af2_reference_knowledge(self, mock_env_vars):
        """Agent has AF2 structural biology reference (pLDDT, PAE, model variants)."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            # AF2 model variants
            assert "model_1" in instruction
            assert "multimer_v3" in instruction or "multimer" in instruction
            # Quality metrics with thresholds
            assert "pLDDT" in instruction
            assert ">90" in instruction
            assert "PAE" in instruction
            # Biological context
            assert "disordered" in instruction.lower()

    def test_agent_has_of3_reference_knowledge(self, mock_env_vars):
        """Agent has OF3 reference (JSON format, CCD codes, confidence metrics)."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            # JSON format knowledge
            assert "molecule_type" in instruction
            assert "chain_ids" in instruction
            assert "ccd_codes" in instruction
            assert "smiles" in instruction
            # Common CCD codes
            assert "ATP" in instruction
            assert "NAD" in instruction
            assert "HEM" in instruction
            # OF3 confidence metrics
            assert "sample_ranking_score" in instruction
            assert "iptm" in instruction
            assert "chain_pair_iptm" in instruction

    def test_agent_knowledge_is_not_dumped_unprompted(self, mock_env_vars):
        """Reference sections are marked as internal knowledge, not for dumping."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            assert "don't dump unprompted" in instruction
            # Both reference sections marked as internal
            assert instruction.count("internal knowledge") >= 2

    def test_agent_seeds_vs_samples_guidance(self, mock_env_vars):
        """Agent explains seeds vs samples and recommends AF3 paper protocol."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            assert "Seeds" in instruction or "seeds" in instruction
            assert "diffusion" in instruction
            assert "AF3 paper" in instruction
            assert "5 seeds" in instruction or "5 × 5" in instruction

    def test_agent_config_context_in_instruction(self, mock_env_vars):
        """Instruction includes dynamic config context with project details."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent

            agent = create_alphafold_agent()
            instruction = agent.instruction
            assert isinstance(instruction, str)
            assert "Your Current Configuration" in instruction
            assert mock_env_vars["GCP_PROJECT_ID"] in instruction

    def test_preview_gemini_model_rejected(self, mock_env_vars):
        """Preview Gemini model IDs (e.g. gemini-3.1-pro-preview) are rejected."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_alphafold_agent, create_foldrun_agent

            with pytest.raises(ValueError, match="not supported"):
                create_alphafold_agent(model="gemini-3.1-pro-preview")
            with pytest.raises(ValueError, match="not supported"):
                create_foldrun_agent(model="gemini-3.1-pro-preview")

    def test_lazy_agent_instruction_and_dynamic_skill_registration(self, mock_env_vars):
        """AGENT_INSTRUCTION is resolved lazily via __getattr__ and create_alphafold_agent reflects registered skills."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            import foldrun_app.agent as agent_mod
            from foldrun_app.skills import Skill, skill_registry

            assert "Job Submission" in agent_mod.AGENT_INSTRUCTION

            custom_skill = Skill(
                name="dynamic_test_skill",
                description="Dynamic test skill. Use when testing dynamic registration.",
                instruction="## Dynamic Test Skill Section",
                tool_functions=[],
            )
            skill_registry.register(custom_skill)
            try:
                agent = agent_mod.create_alphafold_agent()
                assert isinstance(agent.instruction, str)
                assert "## Dynamic Test Skill Section" in agent.instruction
            finally:
                skill_registry._skills.pop("dynamic_test_skill", None)

    def test_af2_submission_tools_exclude_deprecated_vertex_repo_path(self):
        """AF2 submission skill wrappers do not expose deprecated vertex_repo_path."""
        import inspect

        from foldrun_app.skills.job_submission.tools import (
            submit_af2_monomer_prediction,
            submit_af2_multimer_prediction,
        )

        monomer_params = inspect.signature(submit_af2_monomer_prediction).parameters
        multimer_params = inspect.signature(submit_af2_multimer_prediction).parameters
        assert "vertex_repo_path" not in monomer_params
        assert "vertex_repo_path" not in multimer_params

    def test_af3_kfp_pipeline_uses_python_313_slim_and_function_scoped_utc(self, tmp_path):
        """AF3 KFP pipeline compiles cleanly onto python:3.13-slim with function-scoped UTC."""
        import yaml
        from kfp import compiler

        from foldrun_app.models.af3.pipeline import create_af3_inference_pipeline

        pipeline_fn = create_af3_inference_pipeline()
        out_yaml = tmp_path / "af3_pipeline.yaml"
        compiler.Compiler().compile(pipeline_func=pipeline_fn, package_path=str(out_yaml))

        spec = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
        executors = spec["deploymentSpec"]["executors"]
        assert len(executors) == 4
        for exec_name, exec_cfg in executors.items():
            container = exec_cfg["container"]
            assert container["image"] == "python:3.13-slim", (
                f"Executor {exec_name} expected python:3.13-slim, got {container['image']}"
            )
            joined_args = "\n".join(container.get("args", []))
            if "datetime.now(UTC)" in joined_args:
                assert "from datetime import UTC" in joined_args, (
                    f"Executor {exec_name} uses UTC without function-local import"
                )


class TestAgentToolErrorCallback:
    """Verify ADK on_tool_error_callback surfaces actionable tool errors to the LLM."""

    def test_both_agents_register_on_tool_error_callback(self, mock_env_vars):
        """Both v1 and v2 LlmAgent factories attach _handle_tool_error."""
        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import (
                _handle_tool_error,
                create_alphafold_agent,
                create_foldrun_agent,
            )

            v1_agent = create_alphafold_agent()
            v2_agent = create_foldrun_agent()
            assert v1_agent.on_tool_error_callback is _handle_tool_error
            assert v2_agent.on_tool_error_callback is _handle_tool_error

    def test_handle_tool_error_returns_actionable_hyperdisk_message(self):
        """Missing Hyperdisk ML RuntimeError is converted to a structured error dict."""
        from foldrun_app.agent import _handle_tool_error

        tool = MagicMock()
        tool.name = "submit_af2_monomer_prediction"
        err = RuntimeError(
            "No active READ_ONLY_MANY Hyperdisk ML reference database disk found in "
            "demo-proj/us-central1-a. Run './deploy-all.sh demo-proj us-central1 --steps hydrate'."
        )

        result = _handle_tool_error(tool, {"sequence": "ACDEF"}, MagicMock(), err)

        assert result["status"] == "error"
        assert result["tool"] == "submit_af2_monomer_prediction"
        assert result["error_type"] == "RuntimeError"
        assert "--steps hydrate" in result["message"]

    def test_handle_tool_error_redacts_bearer_and_truncates(self):
        """Bearer tokens, control chars, and overly long messages are sanitized."""
        from foldrun_app.agent import _MAX_TOOL_ERROR_MESSAGE_CHARS, _handle_tool_error

        tool = MagicMock()
        tool.name = "test_tool"
        secret_tok = "synthetic" + "_token_xyz"
        err = ValueError(f"Auth failed: Bearer {secret_tok}\x00 " + ("x" * 2000))

        result = _handle_tool_error(tool, {}, MagicMock(), err)

        assert result["status"] == "error"
        assert secret_tok not in result["message"]
        assert "Bearer [REDACTED]" in result["message"]
        assert "\x00" not in result["message"]
        assert result["message"].endswith("...")
        assert len(result["message"]) <= _MAX_TOOL_ERROR_MESSAGE_CHARS + 3

    def test_adk_tool_error_callback_invoked_by_runner(self, mock_env_vars):
        """ADK's run_on_tool_error_callbacks dispatches _handle_tool_error with real kwargs."""
        import asyncio

        from google.adk.flows.llm_flows.tools import _caller

        with (
            _mock_startup(),
            patch("google.cloud.aiplatform.init"),
            patch("google.cloud.storage.Client"),
        ):
            from foldrun_app.agent import create_foldrun_agent

            agent = create_foldrun_agent()
            tool = MagicMock()
            tool.name = "submit_af2_monomer_prediction"
            inv_ctx = MagicMock()

            async def _no_plugin_override(**_kwargs):
                return None

            inv_ctx.plugin_manager.run_on_tool_error_callback = _no_plugin_override
            err = RuntimeError("No active READ_ONLY_MANY Hyperdisk ML disk found.")

            response = asyncio.run(
                _caller._tool_error_handler.run_on_tool_error_callbacks(
                    invocation_context=inv_ctx,
                    agent=agent,
                    tool=tool,
                    tool_args={"sequence": "MKTVRQERLK"},
                    tool_context=MagicMock(),
                    error=err,
                )
            )
            assert response == {
                "status": "error",
                "tool": "submit_af2_monomer_prediction",
                "error_type": "RuntimeError",
                "message": "No active READ_ONLY_MANY Hyperdisk ML disk found.",
            }
