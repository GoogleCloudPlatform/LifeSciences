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
"""KFP component that runs OF3 structure prediction for a single seed.

Each seed runs as a separate GPU task via ParallelFor.
The component patches the query JSON's seeds field to the specific seed value,
so OF3 names output directories correctly (e.g., seed_1181241943/ not seed_42/).

CLI reference (from openfold3.run_openfold):
    run_openfold predict
        --query_json PATH           (required)
        --inference_ckpt_path PATH  (optional, defaults to ~/.openfold3/)
        --output_dir PATH           (optional)
        --use_msa_server BOOL       (default: True)
        --use_templates BOOL        (default: True)
        --runner_yaml PATH          (optional, overrides dataset/model config)
        --num_diffusion_samples INT (optional)
        --num_model_seeds INT       (optional)

Template handling:
    When use_templates=True, matched template mmCIF structures are staged from
    ``template_bundle_gcs_uri`` into local ephemeral storage (or an empty local
    directory when zero templates matched) and configured in the runner YAML with
    ``fetch_missing_structures=False`` to remain air-gapped with zero RCSB egress.
    Template alignment files (.sto from jackhmmer against pdb_seqres) are embedded
    as authorized ``gs://`` URIs per chain by the Cloud Batch MSA step.
"""

import config as config
from kfp import dsl
from kfp.dsl import Artifact, Input, Output


@dsl.component(base_image=config.OPENFOLD3_COMPONENTS_IMAGE, install_kfp_package=False)
def predict_of3(
    updated_query_json: Input[Artifact],
    seed_value: int,
    num_diffusion_samples: int,
    params_gcs_path: str,
    predicted_structure: Output[Artifact],
    confidence_json: Output[Artifact],
    use_templates: bool = True,
    use_cueq_triangle_kernels: bool = True,
    template_bundle_gcs_uri: str = "",
    authorized_weights_bucket: str = "",
):
    """Runs OF3 structure prediction for a single seed.

    Generates a runner YAML with the specific seed value, then calls
    run_openfold predict with --runner_yaml and --num_model_seeds=1.
    Each seed runs as a separate GPU task via ParallelFor.

    Stages checkpoint weights, ``gs://`` MSA/template alignments, and matched-only
    ``template_bundle_gcs_uri`` archives from GCS into per-invocation ephemeral
    storage with zero VPC peering or NFS mounts. When ``use_templates=True``,
    configures OF3's template preprocessor with ``fetch_missing_structures=False``
    to stay air-gapped with zero RCSB egress.
    """
    import json
    import logging
    import os
    import shutil
    import subprocess
    import tempfile
    import time

    from batch_runner._validation import validate_of3_query_schema
    from batch_runner.predict_staging import (
        derive_authorized_buckets,
        stage_gcs_alignment,
        stage_gcs_file,
        stage_gcs_tar,
    )

    logging.info(f"Starting OF3 prediction (seed={seed_value}, samples={num_diffusion_samples})")
    t0 = time.time()

    if not isinstance(params_gcs_path, str) or not params_gcs_path.startswith("gs://"):
        raise ValueError(
            f"params_gcs_path must be an authorized gs:// URI, got {params_gcs_path!r}"
        )
    params_path = params_gcs_path
    ckpt_basename = os.path.basename(params_path.rstrip("/"))
    legacy_ckpts = ("of3-p2-155k.pt", "of3-p2-145k.pt", "of3_ft3_v1.pt")
    if ckpt_basename in legacy_ckpts:
        raise ValueError(
            f"Refusing to run openfold3>=0.5 with deprecated checkpoint "
            f"'{ckpt_basename}' ({params_path}): it loads with only a warning "
            f"and produces incorrect predictions. Use the OpenBind v0 checkpoint "
            f"(of3-ob-2025-06-30-174k.pt)."
        )

    authorized_pipeline_buckets, authorized_weights_buckets = derive_authorized_buckets(
        (updated_query_json, predicted_structure),
        authorized_weights_bucket=authorized_weights_bucket,
    )

    _storage_client_holder: list = []

    def _get_storage_client():
        if not _storage_client_holder:
            from google.cloud import storage

            _storage_client_holder.append(storage.Client())
        return _storage_client_holder[0]

    staging_tmp = tempfile.TemporaryDirectory(prefix="predict_staging_")
    staging_dir = staging_tmp.name
    try:
        # Stage checkpoint from GCS
        if not ckpt_basename or ckpt_basename in (".", "..") or "/" in ckpt_basename:
            raise ValueError(f"Invalid checkpoint basename in {params_path!r}")
        local_ckpt = os.path.join(staging_dir, "weights", ckpt_basename)
        logging.info(f"Staging OF3 checkpoint from {params_path} to {local_ckpt}")
        stage_gcs_file(
            params_path,
            local_ckpt,
            allowed_buckets=authorized_weights_buckets,
            label="params_gcs_path",
            bucket_kind="authorized weights",
            client=_get_storage_client(),
        )
        params_path = local_ckpt

        # Output paths
        output_dir = os.path.dirname(predicted_structure.path)
        os.makedirs(output_dir, exist_ok=True)

        predicted_structure.uri = f"{predicted_structure.uri}.cif"
        confidence_json.uri = f"{confidence_json.uri}.json"

        # Patch the query JSON's seeds field so OF3 names the output directory
        # with the actual seed value (e.g., seed_1181241943/ instead of seed_42/).
        # Also stage all gs:// MSA and template alignment files into per-invocation
        # private staging storage preserving canonical basenames required by OF3's MSASettings.
        patched_query_path = os.path.join(output_dir, "patched_query.json")
        with open(updated_query_json.path) as f:
            query_data = json.load(f)
        validate_of3_query_schema(query_data)
        query_data["seeds"] = [seed_value]

        downloaded_alignments: dict[str, str] = {}

        for _query_name, query_entry in query_data.get("queries", {}).items():
            for chain in query_entry.get("chains", []):
                msa_paths = chain.get("main_msa_file_paths")
                if msa_paths is not None:
                    if not isinstance(msa_paths, list) or any(
                        not isinstance(p, str) for p in msa_paths
                    ):
                        raise ValueError(
                            f"main_msa_file_paths must be a list of strings, got {type(msa_paths).__name__}"
                        )
                    chain["main_msa_file_paths"] = [
                        stage_gcs_alignment(
                            p.strip(),
                            staging_dir,
                            "msas",
                            allowed_buckets=authorized_pipeline_buckets,
                            downloaded_cache=downloaded_alignments,
                            label="alignment URI",
                            client=_get_storage_client(),
                        )
                        for p in msa_paths
                        if p.strip()
                    ]
                tpl_path = chain.get("template_alignment_file_path")
                if tpl_path is not None:
                    if not isinstance(tpl_path, str):
                        raise ValueError(
                            f"template_alignment_file_path must be a string, got {type(tpl_path).__name__}"
                        )
                    if tpl_path.strip():
                        chain["template_alignment_file_path"] = stage_gcs_alignment(
                            tpl_path.strip(),
                            staging_dir,
                            "msas",
                            allowed_buckets=authorized_pipeline_buckets,
                            downloaded_cache=downloaded_alignments,
                            label="alignment URI",
                            client=_get_storage_client(),
                        )

        if downloaded_alignments:
            logging.info(f"Staged {len(downloaded_alignments)} unique GCS alignment files locally")

        with open(patched_query_path, "w") as f:
            json.dump(query_data, f, indent=2)
        logging.info(f"Patched query JSON seeds to [{seed_value}]")

        # Stage template CIF structures from GCS for air-gapped execution
        effective_mmcif_dir = ""
        local_mmcif_dir = os.path.join(staging_dir, "mmcif_files")
        if use_templates and template_bundle_gcs_uri:
            extracted = stage_gcs_tar(
                template_bundle_gcs_uri,
                local_mmcif_dir,
                allowed_buckets=authorized_pipeline_buckets,
                label="template_bundle_gcs_uri",
                bucket_kind="authorized pipeline",
                tar_filename="of3_templates.tar",
                staging_dir=staging_dir,
                client=_get_storage_client(),
            )
            logging.info(
                f"Extracted {len(extracted)} template CIF files from "
                f"{template_bundle_gcs_uri} into {local_mmcif_dir}"
            )
            effective_mmcif_dir = local_mmcif_dir
        elif use_templates:
            # 0-matched-templates air-gap guard: create empty local directory and keep
            # fetch_missing_structures=False so OF3 never attempts RCSB egress.
            os.makedirs(local_mmcif_dir, exist_ok=True)
            effective_mmcif_dir = local_mmcif_dir
            logging.info(
                "use_templates=True with 0 matched templates; "
                f"using empty {local_mmcif_dir} with fetch_missing_structures=False"
            )

        # Write runner YAML.
        import yaml

        runner_config: dict = {
            "msa_computation_settings": {
                "save_openfold_outputs": False,
                "save_colabfold_outputs": False,
                "save_mappings": False,
            }
        }
        if use_templates and effective_mmcif_dir:
            runner_config["template_preprocessor_settings"] = {
                "structure_directory": effective_mmcif_dir,
                "fetch_missing_structures": False,
                "structure_file_format": "cif",
            }
        if use_cueq_triangle_kernels:
            runner_config["model_update"] = {
                "presets": ["predict"],
                "custom": {
                    "settings": {
                        "memory": {
                            "eval": {
                                "use_cueq_triangle_kernels": True,
                                "use_deepspeed_evo_attention": False,
                            }
                        }
                    }
                },
            }
            logging.info("cuEquivariance triangle kernels ENABLED in runner YAML")

        runner_yaml_path = os.path.join(output_dir, "runner.yaml")
        with open(runner_yaml_path, "w") as f:
            yaml.safe_dump(runner_config, f, default_flow_style=False)
        logging.info(
            f"Runner YAML written: {runner_yaml_path} "
            f"(structure_directory={effective_mmcif_dir or 'none'})"
        )

        # Run OpenFold3 prediction via run_openfold CLI entrypoint
        cmd = [
            "run_openfold",
            "predict",
            f"--query_json={patched_query_path}",
            f"--inference_ckpt_path={params_path}",
            f"--output_dir={output_dir}",
            "--num_model_seeds=1",
            f"--num_diffusion_samples={num_diffusion_samples}",
            "--use_msa_server=False",
            f"--use_templates={use_templates!s}",
            f"--runner_yaml={runner_yaml_path}",
        ]

        logging.info(f"Running: {' '.join(cmd)}")
        subprocess.run(cmd, check=True)
    finally:
        staging_tmp.cleanup()

    # Find output files in the nested directory structure.
    # For monomers we rank by ptm instead of sample_ranking_score (iptm ≈ 0).
    with open(updated_query_json.path) as f:
        _qdata = json.load(f)
    _chains = []
    for _q in _qdata.get("queries", {}).values():
        _chains.extend(_q.get("chains", []))
    _is_monomer = len(_chains) <= 1

    if _is_monomer:
        logging.info("Monomer detected — ranking samples by ptm (not sample_ranking_score)")
    else:
        logging.info(
            f"Complex detected ({len(_chains)} chains) — ranking samples by sample_ranking_score"
        )

    best_cif = None
    best_conf = None
    best_score = -1.0

    for root, _dirs, files in os.walk(output_dir):
        for fname in files:
            src = os.path.join(root, fname)
            if fname.endswith("_confidences_aggregated.json"):
                with open(src) as f:
                    conf_data = json.load(f)
                if _is_monomer:
                    score = conf_data.get("ptm", conf_data.get("sample_ranking_score", 0.0))
                else:
                    score = conf_data.get("sample_ranking_score", 0.0)
                if score > best_score:
                    best_score = score
                    best_conf = src
                    cif_name = fname.replace("_confidences_aggregated.json", "_model.cif")
                    cif_candidate = os.path.join(root, cif_name)
                    if os.path.exists(cif_candidate):
                        best_cif = cif_candidate

    # Copy best results to output artifacts (copyfile avoids utime/chmod EPERM on /gcs)
    if best_cif:
        shutil.copyfile(best_cif, predicted_structure.path)
    if best_conf:
        shutil.copyfile(best_conf, confidence_json.path)

    predicted_structure.metadata["category"] = "predicted_structure"
    predicted_structure.metadata["seed_value"] = seed_value
    predicted_structure.metadata["num_diffusion_samples"] = num_diffusion_samples
    predicted_structure.metadata["use_templates"] = use_templates
    predicted_structure.metadata["checkpoint"] = ckpt_basename
    predicted_structure.metadata["use_cueq_triangle_kernels"] = use_cueq_triangle_kernels

    if best_conf and os.path.exists(confidence_json.path):
        with open(confidence_json.path) as f:
            conf_data = json.load(f)
        confidence_json.metadata["category"] = "confidence"
        confidence_json.metadata["is_monomer"] = _is_monomer
        confidence_json.metadata["use_templates"] = use_templates
        confidence_json.metadata["checkpoint"] = ckpt_basename
        confidence_json.metadata["use_cueq_triangle_kernels"] = use_cueq_triangle_kernels
        if "sample_ranking_score" in conf_data:
            confidence_json.metadata["sample_ranking_score"] = conf_data["sample_ranking_score"]
        if "ptm" in conf_data:
            confidence_json.metadata["ptm"] = conf_data["ptm"]
        confidence_json.metadata["ranking_score"] = best_score

    t1 = time.time()
    logging.info(
        f"OF3 prediction completed (seed={seed_value}). Best ranking_score={best_score:.3f}. Elapsed time: {t1 - t0:.1f}s"
    )
