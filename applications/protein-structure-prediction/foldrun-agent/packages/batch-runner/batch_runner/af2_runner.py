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

"""Cloud Batch AlphaFold 2 data pipeline runner (CPU Jackhmmer and GPU MMseqs2).

Reads reference databases strictly read-only from ``db_mount_path``, pre-hydrates
and promotes cross-model protein MSAs (``uniref90_hits.sto``, ``mgnify_hits.sto``)
and AF2 feature pickles via Google Cloud Storage, and populates standard AF2
feature and MSA metadata.

Maintains Python 3.11-3.14 runtime compatibility with zero ``pyyaml`` dependency.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from typing import Any

from batch_runner._validation import (
    resolve_allowed_buckets,
    resolve_db_path,
    upload_json,
    validate_allowed_gcs_uri,
    validate_db_mount_path,
    validate_work_dir,
)
from batch_runner.gcs_cache import (
    af2_features_cache_prefix,
    chain_sequence_hash,
    copy_blob,
    download_file,
    gcs_blob_exists,
    protein_msa_cache_uri,
    upload_file_atomic,
)
from batch_runner.progress import ProgressReporter

logger = logging.getLogger(__name__)

__all__ = [
    "compute_af2_feature_cache_key",
    "parse_fasta_sequences",
    "run_af2_request",
]


def parse_fasta_sequences(fasta_text: str) -> list[str]:
    """Parse and normalize uppercase amino-acid sequences from FASTA text."""
    seqs: list[str] = []
    cur: list[str] = []
    in_record = False
    for raw_line in fasta_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if in_record:
                seq_str = "".join(cur).upper()
                if not seq_str:
                    raise ValueError("Empty FASTA record found in input.")
                seqs.append(seq_str)
            cur = []
            in_record = True
        else:
            if not in_record:
                raise ValueError("FASTA input must start with '>' header.")
            cur.append(line)
    if in_record:
        seq_str = "".join(cur).upper()
        if not seq_str:
            raise ValueError("Empty FASTA record found in input.")
        seqs.append(seq_str)
    return seqs


def compute_af2_feature_cache_key(
    sequences: list[str],
    *,
    max_template_date: str,
    preset: str,
    use_small_bfd: bool,
    msa_method: str,
) -> str:
    """Compute the deterministic AF2 feature cache key."""
    normalized = [s.strip().upper() for s in sequences]
    cache_key_data = json.dumps(
        {
            "sequences": normalized,
            "max_template_date": max_template_date,
            "preset": preset,
            "use_small_bfd": bool(use_small_bfd),
            "msa_method": msa_method,
        },
        sort_keys=True,
    )
    seq_hash = hashlib.sha256(cache_key_data.encode("utf-8")).hexdigest()
    return f"{preset}_{seq_hash}"


_AF2_MILESTONE_PREFIXES: tuple[str, ...] = (
    "Running ",
    "Completed ",
    "MMseqs2 ",
    "All MMseqs2 ",
)


class _AF2MilestoneHandler(logging.Handler):
    """Scoped logging handler that forwards AF2 search start/completion logs to ProgressReporter."""

    def __init__(self, reporter: ProgressReporter) -> None:
        super().__init__(level=logging.INFO)
        self._reporter = reporter

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().strip()
        except Exception:
            return
        if msg.startswith(_AF2_MILESTONE_PREFIXES):
            self._reporter.emit("af2_search", msg)


def run_af2_request(
    request: dict[str, Any],
    *,
    storage_client: Any | None = None,
    allowed_buckets: set[str] | None = None,
    progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    """Execute an AF2 data pipeline request (jackhmmer CPU or mmseqs2 GPU) in Cloud Batch."""
    t0 = time.time()

    sequence_gcs_uri = str(request["sequence_gcs_uri"])
    features_gcs_uri = str(request["features_gcs_uri"])
    msas_gcs_uri = str(request["msas_gcs_uri"])
    response_gcs_uri = str(request["response_gcs_uri"])
    progress_gcs_uri = str(request.get("progress_gcs_uri") or "").strip()
    cache_bucket, effective_allowed_buckets = resolve_allowed_buckets(
        str(request["cache_bucket"]), allowed_buckets
    )

    validate_allowed_gcs_uri(sequence_gcs_uri, effective_allowed_buckets)
    validate_allowed_gcs_uri(features_gcs_uri, effective_allowed_buckets)
    validate_allowed_gcs_uri(msas_gcs_uri, effective_allowed_buckets)
    validate_allowed_gcs_uri(response_gcs_uri, effective_allowed_buckets)
    if progress_gcs_uri:
        validate_allowed_gcs_uri(progress_gcs_uri, effective_allowed_buckets)

    reporter = (
        progress
        if progress is not None
        else ProgressReporter(progress_gcs_uri or None, client=storage_client)
    )

    db_mount_path = validate_db_mount_path(request.get("db_mount_path") or "/mnt/ref-db")
    db_paths: dict[str, Any] = dict(request.get("db_paths") or {})
    model_preset = str(request.get("model_preset") or "")
    run_multimer_system = bool(request.get("run_multimer_system", False))
    use_small_bfd = bool(request.get("use_small_bfd", True))
    max_template_date = str(request["max_template_date"])
    msa_method = str(request.get("msa_method") or "jackhmmer")

    if model_preset:
        if model_preset not in ("monomer", "monomer_casp14", "monomer_ptm", "multimer"):
            raise ValueError(f"Incorrect model preset: {model_preset}")
        is_multimer = model_preset == "multimer"
    else:
        is_multimer = run_multimer_system

    preset = "multimer" if is_multimer else "monomer"
    logger.info(
        "Starting %s AlphaFold 2 Cloud Batch data pipeline (msa_method=%s)", preset, msa_method
    )

    work_dir = validate_work_dir(request.get("work_dir"), "/tmp/foldrun_af2_work")
    run_work_dir = os.path.join(work_dir, f"run_{uuid.uuid4().hex[:12]}")
    os.makedirs(run_work_dir, exist_ok=True)

    def _db(key: str) -> str:
        return resolve_db_path(db_mount_path, db_paths.get(key), label=key)

    try:
        local_fasta = os.path.join(run_work_dir, "input.fasta")
        download_file(sequence_gcs_uri, local_fasta, client=storage_client)
        with open(local_fasta, encoding="utf-8") as f:
            fasta_content = f.read().strip()

        normalized_seqs = parse_fasta_sequences(fasta_content)
        if not normalized_seqs:
            raise ValueError(f"No valid sequences found in {sequence_gcs_uri}")
        if not is_multimer and len(normalized_seqs) != 1:
            raise ValueError(
                f"More than one sequence found in {sequence_gcs_uri}. "
                "Unsupported for monomer predictions."
            )

        cache_key = compute_af2_feature_cache_key(
            normalized_seqs,
            max_template_date=max_template_date,
            preset=preset,
            use_small_bfd=use_small_bfd,
            msa_method=msa_method,
        )
        cache_prefix = af2_features_cache_prefix(cache_bucket, cache_key)
        cached_features_uri = f"{cache_prefix}/features.pkl"
        cached_metadata_uri = f"{cache_prefix}/metadata.json"

        # Fast-path check against GCS AF2 feature cache
        if gcs_blob_exists(cached_features_uri, client=storage_client) and gcs_blob_exists(
            cached_metadata_uri, client=storage_client
        ):
            logger.info("AF2 GCS feature cache hit for %s. Copying features.pkl.", cache_key)
            reporter.emit("cache_hit", f"AF2 GCS feature cache hit ({cache_key[:24]})")
            copy_blob(cached_features_uri, features_gcs_uri, client=storage_client)
            local_cached_meta = os.path.join(run_work_dir, "cached_metadata.json")
            download_file(cached_metadata_uri, local_cached_meta, client=storage_client)
            with open(local_cached_meta, encoding="utf-8") as f:
                cached_meta = json.load(f)

            response: dict[str, Any] = {
                "schema_version": "1",
                "mode": "af2",
                "features_gcs_uri": features_gcs_uri,
                "msas_gcs_uri": msas_gcs_uri,
                "cache_hit": True,
                "cache_key": cache_key,
                "elapsed_seconds": round(time.time() - t0, 2),
                "features_metadata": dict(cached_meta.get("features_metadata") or {}),
                "msas_metadata": dict(cached_meta.get("msas_metadata") or {}),
            }
            upload_json(
                response,
                response_gcs_uri,
                os.path.join(run_work_dir, "batch_response.json"),
                storage_client=storage_client,
                if_not_exists=False,
            )
            return response

        logger.info("AF2 GCS feature cache miss for %s. Running full data pipeline.", cache_key)
        reporter.emit(
            "cache_miss",
            f"AF2 GCS feature cache miss ({cache_key[:24]}, preset={preset}, msa_method={msa_method})",
        )

        uniref90_database_path = _db("uniref90")
        mgnify_database_path = _db("mgnify")
        uniref30_database_path = _db("uniref30")
        bfd_database_path = _db("bfd")
        small_bfd_database_path = _db("small_bfd")
        uniprot_database_path = _db("uniprot")
        pdb70_database_path = _db("pdb70")
        obsolete_pdbs_path = _db("pdb_obsolete")
        seqres_database_path = _db("pdb_seqres")
        mmcif_path = _db("pdb_mmcif")

        # Fail fast (<5ms) if hydrated Hyperdisk ML database files (e.g. pdb70/uniref30/bfd)
        # carry restrictive 0600 permissions unreadable by unprivileged UID 10001.
        _check_candidates: list[str] = [
            uniref90_database_path,
            mgnify_database_path,
            obsolete_pdbs_path,
            seqres_database_path,
        ]
        if is_multimer:
            _check_candidates.append(uniprot_database_path)
        else:
            _check_candidates.extend(
                [
                    f"{pdb70_database_path}_cs219.ffdata",
                    f"{pdb70_database_path}_hhm.ffdata",
                    f"{pdb70_database_path}_a3m.ffdata",
                ]
            )
        if use_small_bfd:
            _check_candidates.append(small_bfd_database_path)
        else:
            _check_candidates.extend(
                [
                    f"{uniref30_database_path}_cs219.ffdata",
                    f"{bfd_database_path}_cs219.ffdata",
                ]
            )
        unreadable = [
            p for p in _check_candidates if p and os.path.lexists(p) and not os.access(p, os.R_OK)
        ]
        if unreadable:
            raise PermissionError(
                "Reference database file(s) are not readable by the unprivileged Cloud Batch "
                f"worker (UID {os.getuid()}): {', '.join(unreadable)}. Upstream archives such as "
                "pdb70/uniref30 may have restrictive permissions on the Hyperdisk ML volume. "
                "Run 'python scripts/setup_data.py --hydrate' (or './deploy-all.sh <PROJECT_ID> "
                "<REGION> --steps hydrate') to hydrate a world-readable Hyperdisk ML volume."
            )
        reporter.emit(
            "db_check",
            f"Reference DB mount {db_mount_path} verified readable (preset={preset}, small_bfd={use_small_bfd})",
        )

        local_msas_dir = os.path.join(run_work_dir, "msas")
        local_features_path = os.path.join(run_work_dir, "features.pkl")
        os.makedirs(local_msas_dir, exist_ok=True)

        # Lazy import so af2_runner can be imported outside alphafold-components
        import alphafold_utils as _af2_utils_mod
        from alphafold_utils import run_data_pipeline, run_mmseqs2_data_pipeline

        shared_msa_cache_dir = os.path.join(run_work_dir, "shared_msas_cache")
        shared_msa_tmp_dir = os.path.join(run_work_dir, "shared_msas_tmp")
        unique_hashes = list(dict.fromkeys(chain_sequence_hash(s) for s in normalized_seqs))
        prehydrated: dict[str, set[str]] = {sh: set() for sh in unique_hashes}

        af2_utils_logger = getattr(_af2_utils_mod, "logger", logging.getLogger("alphafold_utils"))
        milestone_handler = _AF2MilestoneHandler(reporter)
        af2_utils_logger.addHandler(milestone_handler)
        try:
            if msa_method == "mmseqs2":
                features_dict, raw_msas_metadata = run_mmseqs2_data_pipeline(
                    fasta_path=local_fasta,
                    run_multimer_system=is_multimer,
                    uniref90_mmseqs_path=_db("uniref90_mmseqs"),
                    mgnify_mmseqs_path=_db("mgnify_mmseqs"),
                    small_bfd_mmseqs_path=_db("small_bfd_mmseqs"),
                    uniref90_database_path=uniref90_database_path,
                    mgnify_database_path=mgnify_database_path,
                    uniprot_database_path=uniprot_database_path,
                    pdb70_database_path=pdb70_database_path,
                    obsolete_pdbs_path=obsolete_pdbs_path,
                    seqres_database_path=seqres_database_path,
                    mmcif_path=mmcif_path,
                    max_template_date=max_template_date,
                    msa_output_path=local_msas_dir,
                    features_output_path=local_features_path,
                    small_bfd_database_path=small_bfd_database_path,
                )
            else:
                os.makedirs(shared_msa_cache_dir, exist_ok=True)
                os.makedirs(shared_msa_tmp_dir, exist_ok=True)

                # Pre-hydrate local shared_msas_cache/protein_{seq_hash}/{uniref90_hits.sto,mgnify_hits.sto}
                prehydrated_count = 0
                for sh in unique_hashes:
                    for fname in ("uniref90_hits.sto", "mgnify_hits.sto"):
                        gcs_uri = protein_msa_cache_uri(cache_bucket, sh, fname)
                        if gcs_blob_exists(gcs_uri, client=storage_client):
                            local_dst = os.path.join(shared_msa_cache_dir, f"protein_{sh}", fname)
                            download_file(gcs_uri, local_dst, client=storage_client)
                            prehydrated[sh].add(fname)
                            prehydrated_count += 1
                            logger.info("Pre-hydrated shared GCS MSA %s for protein_%s", fname, sh)
                if prehydrated_count:
                    reporter.emit(
                        "cache_hit",
                        f"Pre-hydrated {prehydrated_count} shared GCS protein MSA file(s)",
                    )

                features_dict, raw_msas_metadata = run_data_pipeline(
                    fasta_path=local_fasta,
                    run_multimer_system=is_multimer,
                    use_small_bfd=use_small_bfd,
                    uniref90_database_path=uniref90_database_path,
                    mgnify_database_path=mgnify_database_path,
                    bfd_database_path=bfd_database_path,
                    small_bfd_database_path=small_bfd_database_path,
                    uniref30_database_path=uniref30_database_path,
                    uniprot_database_path=uniprot_database_path,
                    pdb70_database_path=pdb70_database_path,
                    obsolete_pdbs_path=obsolete_pdbs_path,
                    seqres_database_path=seqres_database_path,
                    mmcif_path=mmcif_path,
                    max_template_date=max_template_date,
                    msa_output_path=local_msas_dir,
                    features_output_path=local_features_path,
                    shared_msa_cache_dir=shared_msa_cache_dir,
                    shared_msa_tmp_dir=shared_msa_tmp_dir,
                )
        finally:
            af2_utils_logger.removeHandler(milestone_handler)

        msas_metadata = dict(raw_msas_metadata)
        is_fallback = bool(msas_metadata.pop("single_sequence_fallback", 0))

        num_alignments = features_dict["num_alignments"]
        if hasattr(num_alignments, "ndim") and num_alignments.ndim > 0:
            final_dedup_msa_size = int(num_alignments[0])
        elif isinstance(num_alignments, (list, tuple)):
            final_dedup_msa_size = int(num_alignments[0])
        else:
            final_dedup_msa_size = int(num_alignments)

        features_metadata: dict[str, Any] = {
            "single_sequence_fallback": is_fallback,
            "category": "features",
            "msa_method": msa_method,
            "final_dedup_msa_size": final_dedup_msa_size,
        }
        if not is_multimer:
            features_metadata["total_number_templates"] = int(
                features_dict["template_domain_names"].shape[0]
            )

        # Promote newly generated cross-model protein MSAs to shared GCS cache
        promoted_msas = 0
        if msa_method != "mmseqs2" and not is_fallback:
            for sh in unique_hashes:
                for fname in ("uniref90_hits.sto", "mgnify_hits.sto"):
                    if fname in prehydrated[sh]:
                        continue
                    local_src = os.path.join(shared_msa_cache_dir, f"protein_{sh}", fname)
                    if os.path.isfile(local_src) and os.path.getsize(local_src) > 0:
                        dst_uri = protein_msa_cache_uri(cache_bucket, sh, fname)
                        upload_file_atomic(
                            local_src, dst_uri, client=storage_client, if_not_exists=True
                        )
                        promoted_msas += 1
                        logger.info("Promoted %s for protein_%s to shared GCS cache", fname, sh)

        # Upload primary outputs for this pipeline run
        upload_file_atomic(
            local_features_path, features_gcs_uri, client=storage_client, if_not_exists=False
        )

        msas_base_uri = msas_gcs_uri.rstrip("/")
        for root_dir, _, filenames in os.walk(local_msas_dir):
            for fname in sorted(filenames):
                full_local = os.path.join(root_dir, fname)
                if not os.path.isfile(full_local) or os.path.getsize(full_local) <= 0:
                    continue
                rel_path = os.path.relpath(full_local, local_msas_dir).replace(os.sep, "/")
                upload_file_atomic(
                    full_local,
                    f"{msas_base_uri}/{rel_path}",
                    client=storage_client,
                    if_not_exists=False,
                )

        # Promote features.pkl + metadata.json to GCS AF2 feature cache only when explicitly
        # enabled (batch_data_pipeline sets promote_feature_cache=False so pipelines-sa audits
        # features.pkl and sanitizes metadata before promoting to caches/af2_features_cache/).
        promote_feature_cache = bool(request.get("promote_feature_cache", True))
        if not is_fallback and promote_feature_cache:
            upload_file_atomic(
                local_features_path, cached_features_uri, client=storage_client, if_not_exists=True
            )
            upload_json(
                {"features_metadata": features_metadata, "msas_metadata": msas_metadata},
                cached_metadata_uri,
                os.path.join(run_work_dir, "cache_metadata.json"),
                storage_client=storage_client,
                if_not_exists=True,
            )
            logger.info("Promoted AF2 features and metadata to GCS cache for %s", cache_key)
            reporter.emit(
                "cache_promote",
                f"Promoted AF2 features and {promoted_msas} shared MSA(s) to GCS cache",
            )
        elif not is_fallback:
            logger.info(
                "Deferring AF2 feature cache promotion for %s to pipelines-sa post-audit.",
                cache_key,
            )
            if promoted_msas:
                reporter.emit(
                    "cache_promote",
                    f"Promoted {promoted_msas} shared protein MSA(s) to GCS cache",
                )
        else:
            logger.info(
                "Skipping AF2 feature GCS cache promotion for %s (single-sequence fallback).",
                cache_key,
            )

        elapsed = round(time.time() - t0, 2)
        reporter.emit(
            "completed",
            f"Completed AF2 {preset} data pipeline in {elapsed:.1f}s (msa_size={final_dedup_msa_size})",
        )
        response = {
            "schema_version": "1",
            "mode": "af2",
            "features_gcs_uri": features_gcs_uri,
            "msas_gcs_uri": msas_gcs_uri,
            "cache_hit": False,
            "cache_key": cache_key,
            "elapsed_seconds": elapsed,
            "features_metadata": features_metadata,
            "msas_metadata": msas_metadata,
        }
        upload_json(
            response,
            response_gcs_uri,
            os.path.join(run_work_dir, "batch_response.json"),
            storage_client=storage_client,
            if_not_exists=False,
        )
        return response
    finally:
        shutil.rmtree(run_work_dir, ignore_errors=True)
