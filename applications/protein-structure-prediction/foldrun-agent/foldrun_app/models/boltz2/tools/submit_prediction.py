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

"""Tool for submitting Boltz2 structure predictions."""

import logging
import os
import tempfile
from datetime import datetime
from typing import Any

import yaml
from google.cloud import aiplatform as vertex_ai  # noqa: F401

from ..base import BOLTZ2Tool
from ..utils.input_converter import (
    count_tokens,
    fasta_to_boltz2_yaml,
    is_boltz2_yaml,
    validate_boltz2_yaml,
)

logger = logging.getLogger(__name__)


class BOLTZ2SubmitPredictionTool(BOLTZ2Tool):
    """Tool for submitting Boltz2 structure predictions."""

    def _validate_local_file_path(self, file_path: str) -> str:
        """Validate that a local file path resides within an explicitly authorized directory."""
        return self.resolve_local_input_path(file_path, allow_temp_dir=False)

    def run(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Submit BOLTZ2 prediction job.

        Args:
            arguments: {
                'input': FASTA content, BOLTZ2 JSON content, or file path,
                'job_name': Optional job name,
                'num_model_seeds': Number of seeds (default: 1),
                'gpu_type': 'auto', 'L4', 'A100', 'A100_80GB', or 'RTX_PRO_6000',
                'enable_flex_start': Enable DWS FLEX_START (default: true),
            }

        Returns:
            Job submission details.
        """
        input_data = arguments.get("input")
        default_job_name = f"boltz2_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        job_name = self.sanitize_job_name(arguments.get("job_name"), default_job_name)
        num_model_seeds = arguments.get("num_model_seeds", 1)
        num_diffusion_samples = arguments.get("num_diffusion_samples", 5)
        gpu_type = arguments.get("gpu_type") or "auto"
        enable_flex_start = arguments.get("enable_flex_start", True)

        import random

        base_seed = arguments.get("base_seed")
        if base_seed is None:
            base_seed = random.randint(0, 2**32 - 1)

        # Determine input type and load content
        is_gcs = isinstance(input_data, str) and input_data.startswith("gs://")
        is_file = (
            os.path.isfile(input_data) if isinstance(input_data, str) and not is_gcs else False
        )

        if is_gcs:
            bucket_name, blob_path = self._validate_gcs_uri(input_data)
            bucket = self.storage_client.bucket(bucket_name)
            content = bucket.blob(blob_path).download_as_text()
        elif is_file and isinstance(input_data, str):
            validated_path = self._validate_local_file_path(input_data)
            with open(validated_path, encoding="utf-8") as f:
                content = f.read()
        else:
            content = input_data

        if is_boltz2_yaml(content):
            query_yaml = content
            ok, errors, warnings = validate_boltz2_yaml(query_yaml)
            if not ok:
                return {
                    "status": "error",
                    "message": "Invalid Boltz-2 query YAML:\n"
                    + "\n".join(f"  - {e}" for e in errors),
                }
            for w in warnings:
                logger.warning(f"Boltz-2 YAML warning: {w}")
        else:
            # Treat as FASTA and convert (fasta_to_boltz2_yaml raises on invalid input)
            query_yaml = fasta_to_boltz2_yaml(content, job_name)

        # Validate Boltz-2 YAML schema allowlist (rejects top-level templates/unknown keys)
        # and validate embedded protein.msa fields against pipeline bucket allowlist (gs:// or "empty").
        from batch_runner._validation import validate_boltz2_query_schema

        _parsed_check = yaml.safe_load(query_yaml) if isinstance(query_yaml, str) else {}
        validate_boltz2_query_schema(_parsed_check)
        if isinstance(_parsed_check, dict):
            for _seq_entry in _parsed_check.get("sequences", []) or []:
                if isinstance(_seq_entry, dict) and isinstance(_seq_entry.get("protein"), dict):
                    _msa_val = _seq_entry["protein"].get("msa")
                    if _msa_val is not None:
                        self._validate_embedded_alignment_path(
                            _msa_val,
                            field_name="protein.msa",
                            allow_empty_literal=True,
                        )

        # Count tokens for GPU auto-selection
        num_tokens = count_tokens(query_yaml)

        # Write query YAML to temp file
        temp_yaml = tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, prefix=f"boltz2_{job_name}_"
        )
        temp_yaml.write(query_yaml if isinstance(query_yaml, str) else str(query_yaml))
        temp_yaml.close()

        pipeline_path = os.path.join(tempfile.gettempdir(), f"boltz2_pipeline_{job_name}.yaml")
        try:
            # Upload to GCS
            gcs_query_path = f"gs://{self.config.bucket_name}/boltz2_queries/{job_name}.yaml"
            self._upload_to_gcs(temp_yaml.name, gcs_query_path)

            vpc_network, hyperdisk_disk_name = self._ensure_storage_config()

            # Setup hardware configuration
            hardware_config = self._get_hardware_config(
                gpu_type,
                num_tokens=num_tokens,
            )

            resolved_gpu = hardware_config["predict_accel"]

            # Prepare labels — parse chain count from YAML for job_type
            _parsed = yaml.safe_load(query_yaml) if isinstance(query_yaml, str) else {}
            _seqs = _parsed.get("sequences", []) if _parsed else []
            _num_chains = (
                sum(
                    len(s[next(iter(s.keys()))].get("id", ["?"]))
                    if isinstance(s[next(iter(s.keys()))].get("id"), list)
                    else 1
                    for s in _seqs
                    if s
                )
                if _seqs
                else 1
            )
            query_name = job_name
            labels = {
                "model_type": "boltz2",
                "job_type": "monomer" if _num_chains <= 1 else "complex",
                "query_name": self._clean_label(query_name),
                "num_tokens": str(num_tokens),
                "num_chains": str(_num_chains),
                "num_seeds": str(num_model_seeds),
                "gpu_type": self.ACCEL_TO_LABEL.get(
                    resolved_gpu, gpu_type.lower().replace("_", "-")
                ),
                "msa_method": "jackhmmer",
                "submitted_by": "foldrun-agent",
            }

            # Submit pipeline job
            pipeline_root = f"gs://{self.config.bucket_name}/pipeline_runs/{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            db_bucket = self._cfg_str("databases_bucket_name", "") or self._cfg_str(
                "bucket_name", ""
            )
            cache_uri = f"gs://{db_bucket}/{self.config.cache_path.lstrip('/')}"

            job_kwargs = {
                "display_name": job_name,
                "template_path": pipeline_path,
                "pipeline_root": pipeline_root,
                "parameter_values": {
                    "query_json_path": gcs_query_path,
                    "project": self.config.project_id,
                    "region": self.config.region,
                    "cache_gcs_path": cache_uri,
                    "num_model_seeds": num_model_seeds,
                    "num_diffusion_samples": num_diffusion_samples,
                    "base_seed": base_seed,
                },
                "enable_caching": True,
                "labels": labels,
            }

            from ..utils.pipeline_utils import load_vertex_pipeline

            pipeline_job = self._compile_and_submit_kfp_pipeline(
                pipeline_loader=lambda: load_vertex_pipeline(enable_flex_start=enable_flex_start),
                package_path=pipeline_path,
                hardware_config=hardware_config,
                vpc_network=vpc_network,
                hyperdisk_disk_name=hyperdisk_disk_name,
                job_kwargs=job_kwargs,
                service_account=self.config.pipelines_sa_email,
                extra_temp_paths=[temp_yaml.name],
            )
        except Exception:
            for path in (pipeline_path, temp_yaml.name):
                if path and os.path.exists(path):
                    os.remove(path)
            raise

        # Chain info from yaml dict
        mol_types = {}
        num_chains = 0
        parsed_yaml = yaml.safe_load(query_yaml)
        for seq in parsed_yaml.get("sequences", []):
            if "protein" in seq:
                mt = "protein"
            elif "rna" in seq:
                mt = "rna"
            elif "dna" in seq:
                mt = "dna"
            elif "smiles" in seq:
                mt = "ligand"
            else:
                mt = "other"
            mol_types[mt] = mol_types.get(mt, 0) + 1
            num_chains += 1

        return {
            "job_id": pipeline_job.resource_name,
            "job_name": job_name,
            "status": "submitted",
            "console_url": f"https://console.cloud.google.com/vertex-ai/locations/{self.config.region}/pipelines/runs/{pipeline_job.resource_name.split('/')[-1]}?project={self.config.project_id}",
            "input_info": {
                "name": query_name,
                "num_tokens": num_tokens,
                "num_chains": num_chains,
                "molecule_types": mol_types,
                "num_model_seeds": num_model_seeds,
                "num_diffusion_samples": num_diffusion_samples,
                "base_seed": base_seed,
            },
            "hardware": {
                "msa_pipeline": f"{hardware_config['msa_machine']} (CPU-only, Jackhmmer protein MSA)",
                "prediction": f"{hardware_config['predict_machine']} ({hardware_config['predict_accel']} x{hardware_config['predict_count']})",
                "scheduling": "FLEX_START (DWS)" if enable_flex_start else "ON_DEMAND",
            },
            "submitted_at": datetime.now().isoformat(),
            "pipeline_root": pipeline_root,
            "gcs_console_url": self.gcs_console_url(pipeline_root),
        }
