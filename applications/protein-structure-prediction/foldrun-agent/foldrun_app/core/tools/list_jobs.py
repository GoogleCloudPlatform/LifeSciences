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

"""Tool for listing FoldRun prediction jobs."""

import concurrent.futures
import logging
from datetime import UTC, datetime
from typing import Any

from foldrun_app.core.base_tool import BaseTool
from foldrun_app.core.vertex_utils import get_job_status, list_pipeline_jobs
from foldrun_common import ensure_storage_http_ready

logger = logging.getLogger(__name__)


class ListJobsTool(BaseTool):
    """Tool for listing FoldRun prediction jobs."""

    def _format_duration(self, seconds: float | None) -> str:
        """Format duration in human-readable format."""
        if seconds is None:
            return "N/A"

        if seconds < 60:
            return f"{int(seconds)} sec"
        elif seconds < 3600:
            minutes = int(seconds // 60)
            secs = int(seconds % 60)
            return f"{minutes} min {secs} sec"
        else:
            hours = int(seconds // 3600)
            minutes = int((seconds % 3600) // 60)
            return f"{hours} hr {minutes} min"

    def _format_state(self, state: str) -> str:
        """Format pipeline state for readability."""
        state_map = {
            "PIPELINE_STATE_SUCCEEDED": "Succeeded",
            "PIPELINE_STATE_FAILED": "Failed",
            "PIPELINE_STATE_RUNNING": "Running",
            "PIPELINE_STATE_PENDING": "Pending",
            "PIPELINE_STATE_CANCELLED": "Cancelled",
            "PIPELINE_STATE_CANCELLING": "Cancelling",
            "PIPELINE_STATE_PAUSED": "Paused",
        }
        return state_map.get(state, state.replace("PIPELINE_STATE_", "").title())

    def _get_analysis_path(self, job: Any) -> str:
        """Get GCS analysis path for a job.

        Stores analysis results at the pipeline root level (gcs_output_directory).

        Args:
            job: Agent Platform PipelineJob object

        Returns:
            GCS path for analysis files (e.g., gs://bucket/pipeline_runs/YYYYMMDD_HHMMSS/analysis/)
        """
        # Get the pipeline root from the job's runtime_config
        pipeline_root = None
        if hasattr(job, "runtime_config") and job.runtime_config:
            if (
                hasattr(job.runtime_config, "gcs_output_directory")
                and job.runtime_config.gcs_output_directory
            ):
                pipeline_root = job.runtime_config.gcs_output_directory

        if not pipeline_root:
            raise ValueError("Job does not have gcs_output_directory in runtime_config")

        # Ensure trailing slash
        if not pipeline_root.endswith("/"):
            pipeline_root += "/"

        return f"{pipeline_root}analysis/"

    def _check_analysis_exists_for_job(self, job) -> bool:
        """Check if analysis summary.json exists for a specific job.

        Uses a direct blob existence check (single API call per job)
        instead of scanning all blobs in the bucket.

        Args:
            job: Agent Platform PipelineJob object

        Returns:
            True if analysis summary.json exists for this job
        """
        try:
            analysis_path = self._get_analysis_path(job)

            if not analysis_path.startswith("gs://"):
                logger.warning(f"Invalid analysis_path format: {analysis_path}")
                return False

            parts = analysis_path[5:].split("/", 1)
            bucket_name = parts[0]
            blob_path = f"{parts[1]}summary.json" if len(parts) > 1 else "summary.json"

            bucket = self.storage_client.bucket(bucket_name)
            blob = bucket.blob(blob_path)
            found = blob.exists()

            return found

        except Exception as e:
            job_id = job.name.split("/")[-1] if hasattr(job, "name") else "unknown"
            logger.debug(f"Error checking analysis for {job_id}: {e}")
            return False

    def run(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """
        List jobs with optional filters.

        Args:
            arguments: {
                'filter': Optional filter string (e.g., 'state="PIPELINE_STATE_RUNNING"'),
                'label_filter': Optional dict of label filters (e.g., {'job_type': 'monomer'}),
                'limit': Maximum number of jobs to return (default: 20),
                'state': Optional state filter ('running', 'failed', 'succeeded'),
                'job_type': Optional job type filter ('monomer', 'multimer'),
                'gpu_type': Optional GPU type filter ('l4', 'a100', 'a100-80gb'),
                'seq_name': Optional sequence name filter (partial match),
                'min_seq_length': Optional minimum sequence length,
                'max_seq_length': Optional maximum sequence length,
                'check_analysis': Optional boolean to check for analysis files (default: True)
            }

        Returns:
            List of jobs with detailed metadata
        """
        filter_str = arguments.get("filter")
        label_filter = arguments.get("label_filter") or {}
        limit = arguments.get("limit", 20)
        check_analysis = arguments.get(
            "check_analysis", True
        )  # Default True - batch check is efficient

        # Client-side filters (applied after fetching)
        # NOTE: Agent Platform Pipelines API doesn't support filtering by state, so we apply it client-side
        seq_name_filter = arguments.get("seq_name")
        min_seq_length = arguments.get("min_seq_length")
        max_seq_length = arguments.get("max_seq_length")
        state_filter = arguments.get("state")

        # Map state filter to full state name for client-side filtering
        state_value = None
        if state_filter:
            state_map = {
                "running": "PIPELINE_STATE_RUNNING",
                "failed": "PIPELINE_STATE_FAILED",
                "succeeded": "PIPELINE_STATE_SUCCEEDED",
                "pending": "PIPELINE_STATE_PENDING",
                "cancelled": "PIPELINE_STATE_CANCELLED",
            }
            state_value = state_map.get(state_filter.lower(), state_filter.upper())

        # Add label-based convenience filters
        if arguments.get("job_type"):
            label_filter["job_type"] = arguments["job_type"]
        if arguments.get("gpu_type"):
            label_filter["gpu_type"] = arguments["gpu_type"].lower().replace("_", "-")

        # Build filter string from labels
        if label_filter:
            label_filters = [f'labels.{k}="{v}"' for k, v in label_filter.items()]
            if filter_str:
                filter_str = f"({filter_str}) AND ({' AND '.join(label_filters)})"
            else:
                filter_str = " AND ".join(label_filters)

        # List jobs - fetch more if using client-side filters
        needs_client_filter = bool(
            seq_name_filter
            or min_seq_length is not None
            or max_seq_length is not None
            or state_value
        )
        page_size = min(limit * 3 if needs_client_filter else limit * 2, 100)

        jobs = list_pipeline_jobs(
            project_id=self.config.project_id,
            region=self.config.region,
            filter_str=filter_str,
            page_size=page_size,
        )

        # Analysis checking is done per-job using direct blob existence checks

        # Extract job information with console-like formatting
        job_list = []
        analysis_check_targets: list[tuple[int, Any]] = []
        for job in jobs:
            status = get_job_status(job)

            # Apply client-side filters
            labels = status["labels"]
            if not arguments.get("job_type") and (
                labels.get("job_type") == "af3_idle_drain"
                or labels.get("model_type") == "af3_system"
            ):
                continue

            # Filter by state
            if state_value and status["state"] != state_value:
                continue

            # Filter by sequence/query name (partial match, case-insensitive)
            # AF2 uses 'seq_name'; OF3, Boltz-2, and AF3 use 'query_name'
            if seq_name_filter:
                seq_name_label = labels.get("seq_name") or labels.get("query_name", "")
                if seq_name_filter.lower() not in seq_name_label.lower():
                    continue

            # Filter by sequence length / token count range
            # AF2 uses 'seq_len'; OF3, Boltz-2, and AF3 use 'num_tokens'
            if min_seq_length is not None or max_seq_length is not None:
                raw_seq_len = labels.get("seq_len") or labels.get("num_tokens")
                if raw_seq_len is None:
                    continue
                try:
                    seq_len = int(raw_seq_len)
                    if min_seq_length is not None and seq_len < min_seq_length:
                        continue
                    if max_seq_length is not None and seq_len > max_seq_length:
                        continue
                except (ValueError, TypeError):
                    continue

            # Stop if we've collected enough jobs
            if len(job_list) >= limit:
                break

            # Calculate duration for running jobs
            duration_seconds = status.get("duration_seconds")
            if not duration_seconds and status.get("start_time"):
                start_time = datetime.fromisoformat(status["start_time"].replace("Z", "+00:00"))
                duration_seconds = (datetime.now(UTC) - start_time.astimezone(UTC)).total_seconds()

            # Extract labels
            labels = status["labels"]

            # Build console URL
            job_id = job.name.split("/")[-1]
            console_url = f"https://console.cloud.google.com/vertex-ai/locations/{self.config.region}/pipelines/runs/{job_id}?project={self.config.project_id}"

            # Check if analysis exists in parallel after filtering (only for succeeded jobs)
            has_analysis = False
            if check_analysis and status["state"] == "PIPELINE_STATE_SUCCEEDED":
                analysis_check_targets.append((len(job_list), job))

            job_info = {
                "job_id": job_id,
                "full_job_id": job.name,
                "display_name": job.display_name,
                "status": self._format_state(status["state"]),
                "state_raw": status["state"],
                "pipeline": status["pipeline_spec"],
                "duration": self._format_duration(duration_seconds),
                "duration_seconds": duration_seconds,
                "created": status["create_time"],
                "started": status.get("start_time"),
                "ended": status.get("end_time"),
                "labels": labels,
                "console_url": console_url,
                "has_analysis": has_analysis,
            }

            if "error_message" in status:
                job_info["error_message"] = status["error_message"]

            # Add experiment-like grouping info
            model_type = labels.get("model_type", "alphafold2").lower()
            model_display_map = {
                "alphafold2": "AlphaFold",
                "af2": "AlphaFold",
                "alphafold3": "AlphaFold 3",
                "af3": "AlphaFold 3",
                "openfold3": "OpenFold3",
                "of3": "OpenFold3",
                "boltz2": "Boltz-2",
                "boltz": "Boltz-2",
                "esmfold2": (
                    "ESMFold2-Fast" if labels.get("model_variant") == "fast" else "ESMFold2"
                ),
                "esmfold2_fast": "ESMFold2-Fast",
            }
            model_prefix = model_display_map.get(model_type, labels.get("model_type", "AlphaFold"))
            if "job_type" in labels:
                job_info["experiment"] = f"{model_prefix} {labels['job_type'].title()}"
            seq_or_query_name = labels.get("seq_name") or labels.get("query_name")
            if seq_or_query_name:
                job_info["sequence_name"] = seq_or_query_name
            if "gpu_type" in labels:
                job_info["gpu_type"] = labels["gpu_type"]

            job_list.append(job_info)

        if analysis_check_targets and not ensure_storage_http_ready(self.storage_client):
            pass
        elif len(analysis_check_targets) == 1:
            idx, target_job = analysis_check_targets[0]
            try:
                job_list[idx]["has_analysis"] = bool(
                    self._check_analysis_exists_for_job(target_job)
                )
            except Exception as e:
                logger.debug(f"Error checking analysis for {job_list[idx]['job_id']}: {e}")
                job_list[idx]["has_analysis"] = False
        elif len(analysis_check_targets) > 1:
            workers = min(8, len(analysis_check_targets))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(self._check_analysis_exists_for_job, target_job): idx
                    for idx, target_job in analysis_check_targets
                }
                for fut in concurrent.futures.as_completed(future_map):
                    idx = future_map[fut]
                    try:
                        job_list[idx]["has_analysis"] = bool(fut.result())
                    except Exception as e:
                        logger.debug(f"Error checking analysis for {job_list[idx]['job_id']}: {e}")
                        job_list[idx]["has_analysis"] = False

        logger.info(f"Listed {len(job_list)} jobs (filter: {filter_str})")

        # Summary statistics
        summary = {
            "total_jobs": len(job_list),
            "running": sum(1 for j in job_list if "Running" in str(j.get("status", ""))),
            "failed": sum(1 for j in job_list if "Failed" in str(j.get("status", ""))),
            "succeeded": sum(1 for j in job_list if "Succeeded" in str(j.get("status", ""))),
            "pending": sum(1 for j in job_list if "Pending" in str(j.get("status", ""))),
        }

        return {
            "summary": summary,
            "jobs": job_list,
            "filter_applied": filter_str or "None",
            "showing": len(job_list),
            "limit": limit,
        }
