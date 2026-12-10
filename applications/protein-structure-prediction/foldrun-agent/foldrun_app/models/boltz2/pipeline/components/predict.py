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
"""KFP component that runs BOLTZ2 structure prediction for a single seed.

Each seed runs as a separate GPU task via ParallelFor.
Uses --seed CLI flag (not a YAML field) to control diffusion randomness.
Output lands under out_dir/boltz_results_<stem>/predictions/<stem>/.

CLI reference:
    boltz predict <input.yaml> --out_dir PATH --diffusion_samples N
                               --cache PATH --seed N --override
"""

import config as config
from kfp import dsl
from kfp.dsl import Artifact, Input, Output


@dsl.component(base_image=config.BOLTZ2_COMPONENTS_IMAGE, install_kfp_package=False)
def predict_boltz2(
    updated_query_json: Input[Artifact],
    seed_value: int,
    num_diffusion_samples: int,
    cache_gcs_path: str,
    predicted_structure: Output[Artifact],
    confidence_json: Output[Artifact],
    authorized_weights_bucket: str = "",
):
    """Runs BOLTZ2 structure prediction for a single seed.

    Passes --seed to the boltz CLI so each ParallelFor task uses a distinct seed.
    Stages model checkpoints, CCD molecules (``mols.tar`` or ``mols/``), and
    ``gs://`` protein MSA alignments from GCS into local ephemeral storage with
    zero VPC peering or NFS mounts. Boltz-2 wraps output under
    boltz_results_<stem>/; we search that subdirectory.
    """
    import json
    import logging
    import os
    import shutil
    import subprocess
    import tempfile
    import time
    from typing import Any

    import yaml

    from batch_runner._validation import validate_boltz2_query_schema
    from batch_runner.predict_staging import (
        derive_authorized_buckets,
        stage_gcs_alignment,
        stage_gcs_prefix,
        stage_gcs_tar,
        validate_allowed_gcs_uri,
    )

    logging.basicConfig(level=logging.INFO)
    logging.info(f"Starting BOLTZ2 prediction (seed={seed_value}, samples={num_diffusion_samples})")
    t0 = time.time()

    if not isinstance(cache_gcs_path, str) or not cache_gcs_path.startswith("gs://"):
        raise ValueError(f"cache_gcs_path must be an authorized gs:// URI, got {cache_gcs_path!r}")

    authorized_pipeline_buckets, authorized_weights_buckets = derive_authorized_buckets(
        (updated_query_json, predicted_structure),
        authorized_weights_bucket=authorized_weights_bucket,
    )

    storage_client_holder: list[Any] = []

    def _get_storage_client() -> Any:
        if not storage_client_holder:
            from google.cloud import storage

            storage_client_holder.append(storage.Client())
        return storage_client_holder[0]

    # Output paths
    output_dir = os.path.dirname(predicted_structure.path)
    os.makedirs(output_dir, exist_ok=True)

    predicted_structure.uri = f"{predicted_structure.uri}.cif"
    confidence_json.uri = f"{confidence_json.uri}.json"

    staging_tmp = tempfile.TemporaryDirectory(prefix="predict_staging_")
    staging_dir = staging_tmp.name
    try:
        # Stage Boltz-2 weights and CCD molecules locally from GCS
        stage_t0 = time.time()
        base_gcs = cache_gcs_path.rstrip("/")
        cache_bucket_name, base_prefix = validate_allowed_gcs_uri(
            base_gcs,
            authorized_weights_buckets,
            label="cache_gcs_path",
            bucket_kind="authorized weights",
        )
        local_cache_dir = os.path.join(staging_dir, "boltz2_cache")
        os.makedirs(local_cache_dir, exist_ok=True)

        client = _get_storage_client()
        bucket = client.bucket(cache_bucket_name)

        conf_blob = bucket.blob(f"{base_prefix}/boltz2_conf.ckpt")
        if not conf_blob.exists():
            raise FileNotFoundError(
                f"Required Boltz-2 weights not found at {base_gcs}/boltz2_conf.ckpt. "
                "Run database setup for 'boltz2_cache' (e.g., --steps data --db boltz2_cache) "
                "to populate model weights and CCD molecules in GCS."
            )
        conf_blob.download_to_filename(os.path.join(local_cache_dir, "boltz2_conf.ckpt"))
        logging.info("Downloaded boltz2_conf.ckpt from %s/boltz2_conf.ckpt", base_gcs)

        aff_blob = bucket.blob(f"{base_prefix}/boltz2_aff.ckpt")
        if aff_blob.exists():
            aff_blob.download_to_filename(os.path.join(local_cache_dir, "boltz2_aff.ckpt"))
            logging.info("Downloaded optional boltz2_aff.ckpt from %s/boltz2_aff.ckpt", base_gcs)

        mols_tar_blob = bucket.blob(f"{base_prefix}/mols.tar")
        if mols_tar_blob.exists():
            logging.info("Downloading and extracting %s/mols.tar", base_gcs)
            stage_gcs_tar(
                f"{base_gcs}/mols.tar",
                local_cache_dir,
                allowed_buckets=authorized_weights_buckets,
                label="mols.tar",
                bucket_kind="authorized weights",
                tar_filename="mols.tar",
                client=client,
            )
        else:
            logging.info(
                "mols.tar not found at %s/mols.tar; falling back to parallel download of "
                "%s/mols/. Run database setup with '--steps data --db boltz2_cache --force' "
                "to store mols.tar in GCS for faster startup.",
                base_gcs,
                base_gcs,
            )
            downloaded_mols = stage_gcs_prefix(
                f"{base_gcs}/mols",
                os.path.join(local_cache_dir, "mols"),
                allowed_buckets=authorized_weights_buckets,
                label="mols/",
                bucket_kind="authorized weights",
                max_workers=32,
                client=client,
            )
            if not downloaded_mols:
                raise FileNotFoundError(
                    f"Boltz-2 CCD directory not found at {base_gcs}/mols/ "
                    f"(and {base_gcs}/mols.tar is absent). "
                    "Run database setup with '--steps data --db boltz2_cache --force'."
                )

        effective_cache_path = local_cache_dir
        logging.info(
            "Staged Boltz-2 cache from %s to %s in %.1fs",
            base_gcs,
            effective_cache_path,
            time.time() - stage_t0,
        )

        # Copy query YAML to output_dir so boltz derives a deterministic stem.
        # Use copyfile (not copy2/copy) because GCSFuse /gcs mounts report uid=0
        # ownership and reject utime/chmod metadata syscalls under non-root UIDs.
        query_local = os.path.join(output_dir, "patched_query.yaml")
        shutil.copyfile(updated_query_json.path, query_local)

        # Validate YAML schema allowlist (rejects top-level templates / unknown fields)
        # and rewrite gs:// protein MSA URIs to locally downloaded .a3m files.
        with open(query_local, encoding="utf-8") as f:
            query_data = yaml.safe_load(f)

        validate_boltz2_query_schema(query_data)
        if isinstance(query_data, dict):
            downloaded_msas: dict[str, str] = {}
            rewrote_yaml = False
            for entry in query_data.get("sequences", []) or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("protein"), dict):
                    continue
                msa_val = entry["protein"].get("msa")
                if msa_val is None or not str(msa_val).strip():
                    continue
                msa_str = str(msa_val).strip()
                if msa_str.lower() == "empty":
                    continue
                if not msa_str.startswith("gs://"):
                    raise ValueError(
                        f"Local MSA path {msa_str!r} is not permitted; "
                        "supply 'empty' or an authorized gs:// URI."
                    )
                entry["protein"]["msa"] = stage_gcs_alignment(
                    msa_str,
                    staging_dir,
                    "boltz2_msas",
                    allowed_buckets=authorized_pipeline_buckets,
                    downloaded_cache=downloaded_msas,
                    default_basename="combined.a3m",
                    label="MSA URI",
                    client=_get_storage_client(),
                )
                rewrote_yaml = True

            if rewrote_yaml:
                with open(query_local, "w", encoding="utf-8") as f:
                    yaml.safe_dump(query_data, f, sort_keys=False)

        # Run Boltz-2 prediction via boltz CLI.
        cmd = [
            "boltz",
            "predict",
            query_local,
            f"--out_dir={output_dir}",
            f"--diffusion_samples={num_diffusion_samples}",
            f"--cache={effective_cache_path}",
            f"--seed={seed_value}",
            "--override",
            "--no_kernels",  # disable cuequivariance CUDA kernels — requires newer
            # driver than Gemini Platform A100 nodes currently support
            "--write_full_pde",  # write pde_{stem}_model_N.npz for PDE heatmap plots
        ]

        logging.info(f"Running: {' '.join(cmd)}")
        subprocess.run(cmd, check=True)
    finally:
        staging_tmp.cleanup()

    # Find output files in the nested directory structure.
    # boltz adds boltz_results_<stem>/ wrapper: out_dir/boltz_results_patched_query/predictions/patched_query/
    best_cif = None
    best_conf = None
    best_score = -1.0

    predictions_dir = os.path.join(
        output_dir, "boltz_results_patched_query", "predictions", "patched_query"
    )
    if os.path.exists(predictions_dir):
        for fname in os.listdir(predictions_dir):
            src = os.path.join(predictions_dir, fname)
            if fname.startswith("confidence_") and fname.endswith(".json"):
                with open(src) as f:
                    conf_data = json.load(f)
                score = conf_data.get("confidence_score", 0.0)
                if score > best_score:
                    best_score = score
                    best_conf = src
                    cif_name = fname.replace("confidence_", "").replace(".json", ".cif")
                    cif_path = os.path.join(predictions_dir, cif_name)
                    if os.path.exists(cif_path):
                        best_cif = cif_path

    # Copy best results to output artifacts (copyfile avoids utime/chmod EPERM on /gcs)
    if best_cif:
        shutil.copyfile(best_cif, predicted_structure.path)
    if best_conf:
        shutil.copyfile(best_conf, confidence_json.path)

    predicted_structure.metadata["category"] = "predicted_structure"
    predicted_structure.metadata["seed_value"] = seed_value
    predicted_structure.metadata["num_diffusion_samples"] = num_diffusion_samples

    if best_conf and os.path.exists(confidence_json.path):
        with open(confidence_json.path) as f:
            conf_data = json.load(f)
        confidence_json.metadata["category"] = "confidence"
        if "confidence_score" in conf_data:
            confidence_json.metadata["ranking_score"] = conf_data["confidence_score"]

    t1 = time.time()
    logging.info(
        f"BOLTZ2 prediction completed (seed={seed_value}). Best confidence_score={best_score:.3f}. Elapsed time: {t1 - t0:.1f}s"
    )
