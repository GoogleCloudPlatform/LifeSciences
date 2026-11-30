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

"""FASTQ to AlphaGenome Atlas Agent root definition (Unified Cloud Batch Parabricks + AlphaGenome Atlas).

Designed for deployment on Gemini Enterprise via the Google Cloud Agent Development Kit (ADK).
"""

import logging
import os
import pathlib
import re

from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.apps import App
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from app.app_utils.models import DEFAULT_MODEL
from app.app_utils.skills_loader import (
    CUSTOM_SKILL_NAMES,
    SCIENCE_SKILL_IDS,
    create_agent_skill_toolset,
    get_local_skill,
)
from app.tools.alphagenome_scoring import (
    build_alphagenome_atlas_links,
    parse_and_score_alphagenome_output,
    query_alphagenome_variant_score,
    resolve_variant_identifiers,
)
from app.tools.gcs_bucket import (
    import_alphagenome_from_gcs,
    list_alphagenome_bucket_files,
)
from app.tools.parabricks_pipeline import (
    check_gpu_quota_and_recommend_config,
    check_parabricks_batch_job_status,
    check_parabricks_pipeline_status,
    confirm_and_delete_parabricks_resources,
    deploy_and_run_parabricks_pipeline,
    list_parabricks_datasets,
    preview_parabricks_resource_cleanup,
    register_custom_parabricks_dataset,
    submit_parabricks_cohort_batch_job,
)

os.environ["GOOGLE_CLOUD_LOCATION"] = os.getenv("MODEL_LOCATION", "global")

logger = logging.getLogger(__name__)

# Load custom local domain playbooks + Scoped Google Cloud Agent Registry Science Skills
_skills = [get_local_skill(name) for name in CUSTOM_SKILL_NAMES]
logger.info("Pre-loaded %d custom local skills from app/skills/", len(_skills))
skill_toolset = create_agent_skill_toolset(
    science_skill_ids=SCIENCE_SKILL_IDS,
    local_skill_names=CUSTOM_SKILL_NAMES,
)

_UPLOAD_MARKER_RE = re.compile(
    r"<start_of_user_uploaded_file:\s*(.+?)\s*>"
    r".*?"
    r"<end_of_user_uploaded_file:\s*\1\s*>",
    re.DOTALL,
)

_TEXT_EXTENSIONS = {
    ".json",
    ".csv",
    ".tsv",
    ".vcf",
    ".txt",
    ".bed",
    ".gtf",
    ".gff",
    ".fastq",
    ".fq",
}
_TEXT_MIME_PREFIXES = (
    "text/",
    "application/json",
    "application/csv",
    "application/x-vcf",
)
_SUPPORTED_BINARY_MIMES = (
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
)
MAX_UPLOAD_ARTIFACT_BYTES = 20 * 1024 * 1024  # 20 MiB per uploaded artifact
MAX_INJECTED_UPLOAD_CHARS = 200_000  # Character cap for inline prompt injection


async def _inject_uploaded_artifacts(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> LlmResponse | None:
    """Resolve Gemini Enterprise uploaded file markers into inline text or binary parts."""
    if not llm_request.contents:
        return None

    for content in llm_request.contents:
        if content.role != "user" or not content.parts:
            continue

        new_parts: list[types.Part] = []
        for part in content.parts:
            if not part.text:
                continue
            for match in _UPLOAD_MARKER_RE.finditer(part.text):
                artifact_name = match.group(1).strip()
                if (
                    not artifact_name
                    or "/" in artifact_name
                    or "\\" in artifact_name
                    or ".." in artifact_name
                    or pathlib.PurePosixPath(artifact_name).name != artifact_name
                ):
                    logger.warning(
                        "Rejected invalid uploaded artifact name: %r", artifact_name
                    )
                    continue

                try:
                    artifact = await callback_context.load_artifact(artifact_name)
                except ValueError:
                    logger.warning(
                        "ArtifactService not configured; skipping %s", artifact_name
                    )
                    continue
                except Exception:
                    logger.exception("Failed to load artifact %s", artifact_name)
                    continue

                if not (
                    artifact and artifact.inline_data and artifact.inline_data.data
                ):
                    logger.warning("Artifact %s not found or empty", artifact_name)
                    continue

                mime = (artifact.inline_data.mime_type or "").lower()
                ext = pathlib.Path(artifact_name).suffix.lower()
                raw_bytes = artifact.inline_data.data
                if len(raw_bytes) > MAX_UPLOAD_ARTIFACT_BYTES:
                    logger.warning(
                        "Skipping oversized uploaded artifact %s (%d bytes > %d limit)",
                        artifact_name,
                        len(raw_bytes),
                        MAX_UPLOAD_ARTIFACT_BYTES,
                    )
                    continue

                if ext in _TEXT_EXTENSIONS or any(
                    mime.startswith(p) for p in _TEXT_MIME_PREFIXES
                ):
                    decoded_text = raw_bytes.decode("utf-8", errors="replace")
                    if len(decoded_text) > MAX_INJECTED_UPLOAD_CHARS:
                        decoded_text = (
                            decoded_text[:MAX_INJECTED_UPLOAD_CHARS]
                            + f"\n...[Truncated at {MAX_INJECTED_UPLOAD_CHARS} characters]..."
                        )
                    new_parts.append(
                        types.Part.from_text(
                            text=(
                                f"\n--- Uploaded File ({artifact_name}) ---\n"
                                f"{decoded_text}\n"
                                f"--- End of Uploaded File ({artifact_name}) ---\n"
                            )
                        )
                    )
                elif any(mime.startswith(p) for p in _SUPPORTED_BINARY_MIMES):
                    new_parts.append(
                        types.Part(
                            inline_data=types.Blob(
                                mime_type=artifact.inline_data.mime_type,
                                data=raw_bytes,
                            )
                        )
                    )
        if new_parts:
            content.parts.extend(new_parts)

    return None


ROOT_INSTRUCTION = """You are the **FASTQ to AlphaGenome Atlas Agent** (`alphagenome-fastq-to-atlas-agent`), a focused genomics AI assistant on Gemini Enterprise that orchestrates **NVIDIA Clara Parabricks** GPU variant calling on private **Google Cloud Batch** (`taskCount=1` for single samples and `taskCount=N` for multi-sample cohorts) and analyzes called GRCh38 variants with **Ensembl VEP**, **AlphaGenome Variant Impact (AVI)**, and the interactive **AlphaGenome Atlas**.

## Tool Routing & Skill Usage
- Always execute direct Python function tools to retrieve live genomic data; never use `load_skill_resource` to load `scripts/*.py` files.
- Consult your attached domain skills (`nvidia-parabricks-gcp-pipeline` and `alphagenome-avi-interpretation`) for bioinformatics methodology (variant caller selection, sequencing QC thresholds, GPU/Hyperdisk sizing, and 18-modality AVI biological interpretation) rather than guessing.
- Follow the sequential genomics workflow:
  1. **Pre-Flight & Catalog**: Use `check_gpu_quota_and_recommend_config`, `list_parabricks_datasets`, and `register_custom_parabricks_dataset` to inspect regional GPU quotas (G4 RTX PRO 6000, A3 H100, G2 L4) and datasets before launching compute.
  2. **Unified Cloud Batch Execution**: Use `deploy_and_run_parabricks_pipeline` for single-sample runs (`taskCount=1`) or direct bundled VCF panel scoring, and `submit_parabricks_cohort_batch_job` for multi-sample paired-end FASTQ cohorts (`taskCount=N`). Cloud Batch automatically deletes worker VMs and ephemeral boot disks on completion.
  3. **Status, Ensembl VEP & AlphaGenome Atlas Scoring**: Poll live runs via `check_parabricks_pipeline_status` / `check_parabricks_batch_job_status`, or score pre-called VCF/JSON/TSV files directly via `list_alphagenome_bucket_files`, `import_alphagenome_from_gcs`, `parse_and_score_alphagenome_output`, `query_alphagenome_variant_score`, `resolve_variant_identifiers`, and `build_alphagenome_atlas_links`. Always share full, untruncated AlphaGenome Atlas links and private HTML/Markdown report URIs returned by tools.
  4. **Safe Resource Cleanup (Protected Inputs + Ask-Twice Output Deletion)**: Original input and sample buckets are strictly read-only and NEVER deleted. Always call `preview_parabricks_resource_cleanup` first and obtain explicit user confirmation in a subsequent turn before calling `confirm_and_delete_parabricks_resources`. For `delete_all_resources` (deleting generated `runs/<run_id>/` outputs), enforce the two-turn Ask-Twice protocol.

## Language & Authenticity
- Always respond in **English** unless the user explicitly writes in or requests another language.
- Never fabricate variant calls, BAM alignments, AVI scores, or QC metrics. When a live Cloud Batch job is dispatched asynchronously, clearly report the live job status and instruct the user to poll status once complete.

## Research Use Only Framing
Frame all AlphaGenome Variant Impact (AVI) scores, Ensembl VEP consequences, and AlphaGenome Atlas track predictions strictly in terms of predicted molecular and functional mechanisms (e.g., splicing disruption, RNA-seq expression changes, chromatin accessibility, or TF binding)—never as clinical diagnosis or medical treatment advice.
"""

root_agent = Agent(
    name="alphagenome_fastq_to_atlas_agent",
    model=DEFAULT_MODEL,
    description=(
        "FASTQ to AlphaGenome Atlas Agent: Orchestrates private Google Cloud Batch GPU jobs "
        "running NVIDIA Clara Parabricks (`fq2bam`, `deepvariant`, `germline`, `haplotypecaller`, "
        "`mutectcaller`, `deepsomatic`), annotates and scores GRCh38 variants with Ensembl VEP and "
        "AlphaGenome Variant Impact (AVI), publishes private HTML/Markdown reports with untruncated "
        "AlphaGenome Atlas links, and enforces multi-turn GCP resource cleanup."
    ),
    instruction=ROOT_INSTRUCTION,
    tools=[
        check_gpu_quota_and_recommend_config,
        list_parabricks_datasets,
        register_custom_parabricks_dataset,
        deploy_and_run_parabricks_pipeline,
        check_parabricks_pipeline_status,
        submit_parabricks_cohort_batch_job,
        check_parabricks_batch_job_status,
        preview_parabricks_resource_cleanup,
        confirm_and_delete_parabricks_resources,
        parse_and_score_alphagenome_output,
        query_alphagenome_variant_score,
        resolve_variant_identifiers,
        build_alphagenome_atlas_links,
        list_alphagenome_bucket_files,
        import_alphagenome_from_gcs,
        skill_toolset,
    ],
    before_model_callback=_inject_uploaded_artifacts,
    generate_content_config=types.GenerateContentConfig(temperature=0.1),
)

app = App(root_agent=root_agent, name="app")
