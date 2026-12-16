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

"""Tool for submitting OpenFold3 structure predictions."""

import json
import logging
import os
import tempfile
from datetime import datetime
from typing import Any

from google.cloud import aiplatform as vertex_ai  # noqa: F401

from ..base import OF3Tool
from ..utils.input_converter import count_tokens, fasta_to_of3_json, is_of3_json, validate_of3_json

logger = logging.getLogger(__name__)


class OF3SubmitPredictionTool(OF3Tool):
    """Tool for submitting OpenFold3 structure predictions."""

    def run(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Submit OF3 prediction job.

        Args:
            arguments: {
                'input': FASTA content, OF3 JSON content, or file path,
                'job_name': Optional job name,
                'num_model_seeds': Number of seeds (default: 1),
                'gpu_type': 'auto', 'A100', 'A100_80GB', or 'RTX_PRO_6000',
                'enable_flex_start': Enable DWS FLEX_START (default: true),
                'use_templates': Use PDB template structures (default: true).
                    Requires pdb_seqres and pdb_mmcif hydrated onto Hyperdisk ML. Adds ~10-20 min
                    to the MSA step but improves prediction quality for proteins
                    with known structural homologs.,
                'use_cueq_triangle_kernels': Enable NVIDIA cuEquivariance
                    triangle kernels on A100 for accelerated inference (default: true).
                    Automatically falls back to PyTorch for sequences <= 100 tokens.
            }

        Returns:
            Job submission details.
        """
        # Refuse legacy pre-OpenBind checkpoints: openfold3>=0.5 loads them with
        # only a warning and then produces incorrect predictions.
        if self.config.uses_legacy_checkpoint:
            return {
                "status": "error",
                "message": (
                    f"OF3_PARAMS_PATH ({self.config.params_path}) points to a deprecated "
                    f"pre-OpenBind checkpoint, which produces incorrect predictions with "
                    f"openfold3>=0.5. Download the OpenBind v0 weights with "
                    f"`./deploy-all.sh {self.config.project_id} --steps data --db of3_params --force` "
                    f"and unset/update OF3_PARAMS_PATH."
                ),
            }

        # Pre-flight check for OF3 parameters in GCS
        bucket = self.storage_client.bucket(self.config.databases_bucket_name)
        if not bucket.blob(self.config.params_path).exists():
            return {
                "status": "error",
                "message": (
                    f"OpenFold3 parameters file ({self.config.params_path}) was not found in GCS bucket gs://{self.config.databases_bucket_name}. "
                    f"Please update your data using `./deploy-all.sh {self.config.project_id} --steps data --db of3_params --force`"
                ),
            }

        input_data = arguments.get("input")
        default_job_name = f"of3_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        job_name = self.sanitize_job_name(arguments.get("job_name"), default_job_name)
        num_model_seeds = arguments.get("num_model_seeds", 1)
        num_diffusion_samples = arguments.get("num_diffusion_samples", 5)
        gpu_type = arguments.get("gpu_type") or "auto"
        enable_flex_start = arguments.get("enable_flex_start", True)
        use_templates = arguments.get("use_templates", True)
        use_cueq_triangle_kernels = arguments.get(
            "use_cueq_triangle_kernels", self.config.use_cueq_triangle_kernels
        )
        enable_caching = arguments.get("enable_caching", True)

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
            real_path = self.resolve_local_input_path(input_data, allow_temp_dir=False)
            with open(real_path, encoding="utf-8") as f:
                content = f.read()
        else:
            content = input_data

        if is_of3_json(content):
            ok, errors, warnings = validate_of3_json(content)
            if not ok:
                return {
                    "status": "error",
                    "message": "Invalid OF3 query JSON:\n" + "\n".join(f"  - {e}" for e in errors),
                }
            for w in warnings:
                logger.warning(f"OF3 JSON warning: {w}")
            query_json = json.loads(content)
        else:
            # Treat as FASTA and convert (fasta_to_of3_json raises on invalid input)
            query_json = fasta_to_of3_json(content, job_name)

        # Validate OpenFold 3 query_name keys, Query/Chain key allowlists (rejects
        # paired_msa_file_paths, sdf_file_path, and path-traversal query names), and
        # all embedded MSA/template alignment fields across ALL chains.
        from batch_runner._validation import validate_of3_query_schema

        validate_of3_query_schema(query_json)
        for _q_entry in query_json.get("queries", {}).values():
            if not isinstance(_q_entry, dict):
                continue
            for _chain in _q_entry.get("chains", []) or []:
                if not isinstance(_chain, dict):
                    continue
                _raw_msa_paths = _chain.get("main_msa_file_paths")
                if _raw_msa_paths is not None:
                    if not isinstance(_raw_msa_paths, list):
                        raise ValueError(
                            "Invalid main_msa_file_paths: expected a list of strings, "
                            f"got {type(_raw_msa_paths).__name__}."
                        )
                    for _msa_p in _raw_msa_paths:
                        self._validate_embedded_alignment_path(
                            _msa_p,
                            field_name="main_msa_file_paths",
                        )
                _tpl_p = _chain.get("template_alignment_file_path")
                if _tpl_p is not None:
                    self._validate_embedded_alignment_path(
                        _tpl_p,
                        field_name="template_alignment_file_path",
                    )

        # Count tokens for GPU auto-selection
        num_tokens = count_tokens(query_json)

        # Write query JSON to temp file
        temp_json = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, prefix=f"of3_{job_name}_"
        )
        json.dump(query_json, temp_json, indent=2)
        temp_json.close()

        pipeline_path = os.path.join(tempfile.gettempdir(), f"of3_pipeline_{job_name}.json")
        try:
            # Upload to GCS
            gcs_query_path = f"gs://{self.config.bucket_name}/of3_queries/{job_name}.json"
            self._upload_to_gcs(temp_json.name, gcs_query_path)

            vpc_network, hyperdisk_disk_name = self._ensure_storage_config()

            # Setup hardware configuration
            hardware_config = self._get_hardware_config(
                gpu_type,
                num_tokens=num_tokens,
            )

            resolved_gpu = hardware_config["predict_accel"]

            # Prepare labels — extract first query name from the queries dict
            query_names = list(query_json.get("queries", {}).keys())
            query_name = query_names[0] if query_names else job_name
            _all_chains = [
                c for q in query_json.get("queries", {}).values() for c in q.get("chains", [])
            ]
            _num_chains = sum(
                len(c.get("chain_ids", ["?"])) if isinstance(c.get("chain_ids"), list) else 1
                for c in _all_chains
            )
            labels = {
                "model_type": "openfold3",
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
                "use_cueq": str(use_cueq_triangle_kernels).lower(),
            }

            # Submit pipeline job
            pipeline_root = f"gs://{self.config.bucket_name}/pipeline_runs/{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            params_uri = (
                f"gs://{self.config.databases_bucket_name}/{self.config.params_path.lstrip('/')}"
            )

            job_kwargs = {
                "display_name": job_name,
                "template_path": pipeline_path,
                "pipeline_root": pipeline_root,
                "parameter_values": {
                    "query_json_path": gcs_query_path,
                    "project": self.config.project_id,
                    "region": self.config.region,
                    "params_gcs_path": params_uri,
                    "num_model_seeds": num_model_seeds,
                    "num_diffusion_samples": num_diffusion_samples,
                    "use_templates": use_templates,
                    "base_seed": base_seed,
                    "use_cueq_triangle_kernels": use_cueq_triangle_kernels,
                },
                "enable_caching": enable_caching,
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
                extra_temp_paths=[temp_json.name],
            )
        except Exception:
            for path in (pipeline_path, temp_json.name):
                if path and os.path.exists(path):
                    os.remove(path)
            raise

        # Chain info from queries dict
        mol_types = {}
        num_chains = 0
        for _qname, qdata in query_json.get("queries", {}).items():
            for chain in qdata.get("chains", []):
                mt = chain.get("molecule_type", "protein")
                mol_types[mt] = mol_types.get(mt, 0) + len(chain.get("chain_ids", ["?"]))
                num_chains += len(chain.get("chain_ids", ["?"]))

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
                "use_templates": use_templates,
                "base_seed": base_seed,
            },
            "hardware": {
                "msa_pipeline": f"{hardware_config['msa_machine']} (CPU-only, Jackhmmer/nhmmer{', +pdb_seqres template search' if use_templates else ''})",
                "prediction": f"{hardware_config['predict_machine']} ({hardware_config['predict_accel']} x{hardware_config['predict_count']})",
                "scheduling": "FLEX_START (DWS)" if enable_flex_start else "ON_DEMAND",
            },
            "submitted_at": datetime.now().isoformat(),
            "pipeline_root": pipeline_root,
            "gcs_console_url": self.gcs_console_url(pipeline_root),
            "use_cueq_triangle_kernels": use_cueq_triangle_kernels,
            "enable_caching": enable_caching,
        }
