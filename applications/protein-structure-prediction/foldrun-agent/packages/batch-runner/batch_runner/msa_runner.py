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

"""Cloud Batch MSA runner for OpenFold 3, Boltz-2, and ESMFold 2.

Implements tuned HMMER execution, GCS shared protein/RNA MSA caching, core-mode
single-sequence isolation, GCS-only custom MSA preservation, and matched OpenFold 3
mmCIF template bundling.

Maintains Python 3.11-3.14 runtime compatibility.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from batch_runner._validation import (
    resolve_allowed_buckets,
    resolve_db_path,
    upload_json,
    validate_allowed_gcs_uri,
    validate_boltz2_query_schema,
    validate_db_mount_path,
    validate_esmfold2_query_schema,
    validate_of3_query_schema,
    validate_work_dir,
)
from batch_runner.gcs_cache import (
    chain_sequence_hash,
    download_file,
    gcs_blob_exists,
    protein_msa_cache_uri,
    rna_msa_cache_uri,
    upload_file_atomic,
)
from batch_runner.hmmer import (
    MAX_COMBINED_A3M_SEQS,
    build_combined_a3m,
    build_jackhmmer_cmd,
    build_nhmmer_cmd,
    build_templates_tar,
    extract_matched_pdb_ids,
    resolve_hmmer_cpus,
    run_hmmer_parallel,
    sto_to_a3m_rows,
)
from batch_runner.progress import ProgressReporter

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_COMBINED_A3M_SEQS",
    "build_combined_a3m",
    "build_templates_tar",
    "extract_matched_pdb_ids",
    "resolve_hmmer_cpus",
    "run_msa_request",
    "sto_to_a3m_rows",
]


@dataclass
class _MSARunContext:
    """Resolved execution paths, GCS allowlists, and counters for one MSA request."""

    model_format: str
    cache_bucket: str
    allowed_buckets: set[str]
    db_mount_path: str
    run_work_dir: str
    task_dir_uri: str
    use_templates: bool
    storage_client: Any | None
    uniref90_path: str
    mgnify_path: str
    pdb_seqres_path: str
    pdb_mmcif_dir: str
    rfam_path: str
    rnacentral_path: str
    has_full_protein_dbs: bool
    has_pdb_seqres: bool
    progress: ProgressReporter = field(default_factory=ProgressReporter)
    cache_hits: int = 0
    cache_misses: int = 0
    lazy_a3m_derivations: int = 0
    local_pdb_seqres_files: list[str] = field(default_factory=list)


def _upload_if_nonempty(local_path: str, gcs_uri: str, *, client: Any | None) -> bool:
    """Promote a non-empty local alignment file to GCS atomically (``if_not_exists=True``)."""
    if os.path.isfile(local_path) and os.path.getsize(local_path) > 0:
        upload_file_atomic(local_path, gcs_uri, client=client, if_not_exists=True)
        return True
    return False


def _collect_custom_template_file(ctx: _MSARunContext, custom_tpl_uri: Any) -> None:
    """Download a pre-populated GCS OF3 template alignment for ``templates.tar`` bundling."""
    if not ctx.use_templates or not isinstance(custom_tpl_uri, str):
        return
    cleaned = custom_tpl_uri.strip()
    if not cleaned:
        return
    if not cleaned.startswith("gs://"):
        raise ValueError(
            f"Local template alignment path {cleaned!r} is not permitted; "
            "supply an authorized gs:// URI."
        )
    validate_allowed_gcs_uri(cleaned, ctx.allowed_buckets)
    dst = os.path.join(ctx.run_work_dir, f"custom_tpl_{len(ctx.local_pdb_seqres_files)}.sto")
    download_file(cleaned, dst, client=ctx.storage_client)
    ctx.local_pdb_seqres_files.append(dst)


def _validate_of3_custom_paths(
    ctx: _MSARunContext,
    chain: dict[str, Any],
    seq_key: str,
    raw_msa_field: Any,
    raw_tpl_field: Any,
) -> tuple[list[str] | None, str | None]:
    """Validate and normalize optional pre-populated GCS MSA/template URIs on an OF3 chain."""
    custom_msa_paths: list[str] | None = None
    if raw_msa_field:
        validated: list[str] = []
        for raw_p in raw_msa_field:
            cleaned_p = raw_p.strip()
            if not cleaned_p:
                logger.warning(
                    "Ignoring empty pre-populated MSA path for chain %s: %r", seq_key, raw_p
                )
                continue
            if not cleaned_p.startswith("gs://"):
                raise ValueError(
                    f"Local MSA path {cleaned_p!r} is not permitted for chain "
                    f"{seq_key!r}; supply an authorized gs:// URI."
                )
            validate_allowed_gcs_uri(cleaned_p, ctx.allowed_buckets)
            validated.append(cleaned_p)
        if validated:
            custom_msa_paths = validated
            chain["main_msa_file_paths"] = custom_msa_paths
        else:
            chain.pop("main_msa_file_paths", None)

    custom_template_path: str | None = None
    if raw_tpl_field:
        cleaned_tpl = raw_tpl_field.strip()
        if cleaned_tpl:
            if not cleaned_tpl.startswith("gs://"):
                raise ValueError(
                    f"Local template alignment path {cleaned_tpl!r} is not "
                    f"permitted for chain {seq_key!r}; supply an authorized gs:// URI."
                )
            validate_allowed_gcs_uri(cleaned_tpl, ctx.allowed_buckets)
            custom_template_path = cleaned_tpl
            chain["template_alignment_file_path"] = custom_template_path
        else:
            chain.pop("template_alignment_file_path", None)

    return custom_msa_paths, custom_template_path


def _process_of3_protein_chain(
    ctx: _MSARunContext,
    chain: dict[str, Any],
    seq_key: str,
    sequence: str,
    seq_hash: str,
    chain_work_dir: str,
    custom_msa_paths: list[str] | None,
    custom_template_path: str | None,
) -> tuple[int, int]:
    """Run or fetch cached MSA and template alignments for a single OF3 protein chain."""
    uniref90_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "uniref90_hits.sto")
    mgnify_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "mgnify_hits.sto")
    pdb_seqres_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "pdb_seqres.sto")

    has_cached_uniref90 = (custom_msa_paths is None) and gcs_blob_exists(
        uniref90_uri, client=ctx.storage_client
    )
    has_cached_mgnify = (custom_msa_paths is None) and gcs_blob_exists(
        mgnify_uri, client=ctx.storage_client
    )
    shared_has_full_msa = has_cached_uniref90 and has_cached_mgnify

    # Core mode isolation: never promote single-sequence fallback to shared cache.
    if custom_msa_paths is None and not ctx.has_full_protein_dbs and not shared_has_full_msa:
        logger.warning(
            "Reference sequence databases not found on %s (%s, %s); "
            "falling back to single-sequence Stockholm MSA for protein_%s (core mode).",
            ctx.db_mount_path,
            ctx.uniref90_path,
            ctx.mgnify_path,
            seq_hash,
        )
        core_sto_local = os.path.join(chain_work_dir, "uniref90_hits.sto")
        with open(core_sto_local, "w", encoding="utf-8") as fout:
            fout.write(f"# STOCKHOLM 1.0\nprotein_{seq_hash} {sequence}\n//\n")
        core_sto_uri = f"{ctx.task_dir_uri}/core_msas/protein_{seq_hash}/uniref90_hits.sto"
        upload_file_atomic(
            core_sto_local, core_sto_uri, client=ctx.storage_client, if_not_exists=False
        )
        chain["main_msa_file_paths"] = [core_sto_uri]

        tpl_added = 0
        if custom_template_path is not None:
            chain["template_alignment_file_path"] = custom_template_path
            _collect_custom_template_file(ctx, custom_template_path)
            tpl_added = 1
        elif ctx.use_templates and ctx.has_pdb_seqres:
            tmp_fasta = os.path.join(chain_work_dir, "query.fasta")
            with open(tmp_fasta, "w", encoding="utf-8") as fq:
                fq.write(f">protein_{seq_hash}\n{sequence}\n")
            core_tpl_local = os.path.join(chain_work_dir, "pdb_seqres.sto")
            run_hmmer_parallel(
                [
                    (
                        "jackhmmer pdb_seqres",
                        build_jackhmmer_cmd(tmp_fasta, ctx.pdb_seqres_path, core_tpl_local),
                        1.0,
                    )
                ],
                progress_callback=ctx.progress.emit,
            )
            ctx.cache_misses += 1
            if os.path.isfile(core_tpl_local) and os.path.getsize(core_tpl_local) > 0:
                core_tpl_uri = f"{ctx.task_dir_uri}/core_msas/protein_{seq_hash}/pdb_seqres.sto"
                upload_file_atomic(
                    core_tpl_local, core_tpl_uri, client=ctx.storage_client, if_not_exists=False
                )
                chain["template_alignment_file_path"] = core_tpl_uri
                ctx.local_pdb_seqres_files.append(core_tpl_local)
                tpl_added = 1
        elif ctx.use_templates:
            logger.warning(
                "pdb_seqres not found at %s; skipping template search for %s.",
                ctx.pdb_seqres_path,
                seq_key,
            )
        return 1, tpl_added

    if custom_msa_paths is None:
        ctx.cache_hits += int(has_cached_uniref90) + int(has_cached_mgnify)

    need_uniref90 = (custom_msa_paths is None) and not has_cached_uniref90
    need_mgnify = (custom_msa_paths is None) and not has_cached_mgnify

    has_cached_tpl = False
    need_tpl = False
    if ctx.use_templates and custom_template_path is None:
        has_cached_tpl = gcs_blob_exists(pdb_seqres_uri, client=ctx.storage_client)
        if has_cached_tpl:
            ctx.cache_hits += 1
        elif ctx.has_pdb_seqres:
            need_tpl = True
        else:
            logger.warning(
                "pdb_seqres not found at %s; skipping template search for %s.",
                ctx.pdb_seqres_path,
                seq_key,
            )

    tmp_fasta = os.path.join(chain_work_dir, "query.fasta")
    local_uniref90 = os.path.join(chain_work_dir, "uniref90_hits.sto")
    local_mgnify = os.path.join(chain_work_dir, "mgnify_hits.sto")
    local_pdb_seqres = os.path.join(chain_work_dir, "pdb_seqres.sto")

    jobs: list[tuple[str, list[str], float]] = []
    if need_mgnify:
        jobs.append(
            (
                "jackhmmer mgnify",
                build_jackhmmer_cmd(tmp_fasta, ctx.mgnify_path, local_mgnify, e_value="0.0001"),
                2.0,
            )
        )
    if need_uniref90:
        jobs.append(
            (
                "jackhmmer uniref90",
                build_jackhmmer_cmd(tmp_fasta, ctx.uniref90_path, local_uniref90, e_value="0.0001"),
                1.0,
            )
        )
    if need_tpl:
        jobs.append(
            (
                "jackhmmer pdb_seqres",
                build_jackhmmer_cmd(tmp_fasta, ctx.pdb_seqres_path, local_pdb_seqres),
                1.0,
            )
        )

    if jobs:
        ctx.progress.emit(
            "cache_miss",
            f"GCS MSA cache miss for {seq_key} (protein_{seq_hash[:12]}): "
            f"running {', '.join(j[0] for j in jobs)}",
        )
        with open(tmp_fasta, "w", encoding="utf-8") as fq:
            fq.write(f">protein_{seq_hash}\n{sequence}\n")
        run_hmmer_parallel(jobs, progress_callback=ctx.progress.emit)
        ctx.cache_misses += len(jobs)

        promoted: list[str] = []
        if need_uniref90 and _upload_if_nonempty(
            local_uniref90, uniref90_uri, client=ctx.storage_client
        ):
            has_cached_uniref90 = True
            promoted.append("uniref90")
        if need_mgnify and _upload_if_nonempty(local_mgnify, mgnify_uri, client=ctx.storage_client):
            has_cached_mgnify = True
            promoted.append("mgnify")
        if need_tpl and _upload_if_nonempty(
            local_pdb_seqres, pdb_seqres_uri, client=ctx.storage_client
        ):
            has_cached_tpl = True
            promoted.append("pdb_seqres")
        if promoted:
            ctx.progress.emit(
                "cache_promote",
                f"Promoted {', '.join(promoted)} alignment(s) to GCS cache for {seq_key}",
            )
    else:
        ctx.progress.emit(
            "cache_hit",
            f"GCS MSA cache hit for {seq_key} (protein_{seq_hash[:12]})",
        )

    if custom_msa_paths is not None:
        chain["main_msa_file_paths"] = custom_msa_paths
    else:
        chain["main_msa_file_paths"] = [
            uri
            for uri, ok in ((uniref90_uri, has_cached_uniref90), (mgnify_uri, has_cached_mgnify))
            if ok
        ]

    tpl_added = 0
    if custom_template_path is not None:
        chain["template_alignment_file_path"] = custom_template_path
        _collect_custom_template_file(ctx, custom_template_path)
        tpl_added = 1
    elif ctx.use_templates and has_cached_tpl:
        chain["template_alignment_file_path"] = pdb_seqres_uri
        if not (os.path.isfile(local_pdb_seqres) and os.path.getsize(local_pdb_seqres) > 0):
            download_file(pdb_seqres_uri, local_pdb_seqres, client=ctx.storage_client)
        ctx.local_pdb_seqres_files.append(local_pdb_seqres)
        tpl_added = 1

    return 1, tpl_added


def _process_of3_rna_chain(
    ctx: _MSARunContext,
    chain: dict[str, Any],
    seq_key: str,
    sequence: str,
    seq_hash: str,
    chain_work_dir: str,
) -> int:
    """Run or fetch cached RNA ``nhmmer`` MSAs for a single OF3 RNA chain."""
    rfam_uri = rna_msa_cache_uri(ctx.cache_bucket, seq_hash, "rfam_hits.sto")
    rnacentral_uri = rna_msa_cache_uri(ctx.cache_bucket, seq_hash, "rnacentral_hits.sto")
    rfam_avail = bool(ctx.rfam_path and os.path.isfile(ctx.rfam_path))
    rnacentral_avail = bool(ctx.rnacentral_path and os.path.isfile(ctx.rnacentral_path))

    has_cached_rfam = gcs_blob_exists(rfam_uri, client=ctx.storage_client)
    has_cached_rnacentral = gcs_blob_exists(rnacentral_uri, client=ctx.storage_client)
    ctx.cache_hits += int(has_cached_rfam) + int(has_cached_rnacentral)

    need_rnacentral = rnacentral_avail and not has_cached_rnacentral
    need_rfam = rfam_avail and not has_cached_rfam
    if (
        not has_cached_rfam
        and not has_cached_rnacentral
        and not rfam_avail
        and not rnacentral_avail
    ):
        logger.info("No RNA reference databases or cached MSAs found for %s; skipping.", seq_key)
        return 0

    if need_rnacentral or need_rfam:
        tmp_fasta = os.path.join(chain_work_dir, "query.fasta")
        with open(tmp_fasta, "w", encoding="utf-8") as fq:
            fq.write(f">rna_{seq_hash}\n{sequence}\n")
        local_rnacentral = os.path.join(chain_work_dir, "rnacentral_hits.sto")
        local_rfam = os.path.join(chain_work_dir, "rfam_hits.sto")

        rna_jobs: list[tuple[str, list[str], float]] = []
        if need_rnacentral:
            rna_jobs.append(
                (
                    "nhmmer rnacentral",
                    build_nhmmer_cmd(tmp_fasta, ctx.rnacentral_path, local_rnacentral),
                    7.0,
                )
            )
        if need_rfam:
            rna_jobs.append(
                ("nhmmer rfam", build_nhmmer_cmd(tmp_fasta, ctx.rfam_path, local_rfam), 1.0)
            )

        ctx.progress.emit(
            "cache_miss",
            f"GCS RNA MSA cache miss for {seq_key} (rna_{seq_hash[:12]}): "
            f"running {', '.join(j[0] for j in rna_jobs)}",
        )
        run_hmmer_parallel(rna_jobs, progress_callback=ctx.progress.emit)
        ctx.cache_misses += len(rna_jobs)

        promoted_rna: list[str] = []
        if need_rnacentral and _upload_if_nonempty(
            local_rnacentral, rnacentral_uri, client=ctx.storage_client
        ):
            has_cached_rnacentral = True
            promoted_rna.append("rnacentral")
        if need_rfam and _upload_if_nonempty(local_rfam, rfam_uri, client=ctx.storage_client):
            has_cached_rfam = True
            promoted_rna.append("rfam")
        if promoted_rna:
            ctx.progress.emit(
                "cache_promote",
                f"Promoted {', '.join(promoted_rna)} RNA alignment(s) to GCS cache for {seq_key}",
            )
    else:
        ctx.progress.emit(
            "cache_hit",
            f"GCS RNA MSA cache hit for {seq_key} (rna_{seq_hash[:12]})",
        )

    rna_uris = [
        uri
        for uri, ok in ((rfam_uri, has_cached_rfam), (rnacentral_uri, has_cached_rnacentral))
        if ok
    ]
    if rna_uris:
        chain["main_msa_file_paths"] = rna_uris
        return 1
    return 0


def _run_of3_msa(
    ctx: _MSARunContext,
    local_input_query: str,
    output_query_gcs_uri: str,
    template_bundle_gcs_uri: str,
    response_gcs_uri: str,
    t0: float,
) -> dict[str, Any]:
    """Process an OpenFold 3 JSON query, bundle matched mmCIF templates, and upload outputs."""
    with open(local_input_query, encoding="utf-8") as f:
        query_data = json.load(f)
    validate_of3_query_schema(query_data)

    num_msa_chains = 0
    num_template_chains = 0

    for query_name, query_entry in query_data.get("queries", {}).items():
        for chain_idx, chain in enumerate(query_entry.get("chains", [])):
            seq_type = chain.get("molecule_type", "protein")
            chain_ids = chain.get("chain_ids", [])
            if isinstance(chain_ids, str):
                chain_ids = [chain_ids]
            chain_id = chain_ids[0] if chain_ids else f"chain_{chain_idx}"
            seq_key = f"{query_name}_{chain_id}"

            # Enforce strict alignment field types across ALL chain types before skipping.
            raw_msa_field = chain.get("main_msa_file_paths")
            if raw_msa_field is not None and (
                not isinstance(raw_msa_field, list)
                or any(not isinstance(p, str) for p in raw_msa_field)
            ):
                raise ValueError(
                    f"main_msa_file_paths for chain {seq_key!r} must be a list of strings"
                )
            raw_tpl_field = chain.get("template_alignment_file_path")
            if raw_tpl_field is not None and not isinstance(raw_tpl_field, str):
                raise ValueError(
                    f"template_alignment_file_path for chain {seq_key!r} must be a string"
                )

            if seq_type not in ("protein", "rna"):
                chain.pop("main_msa_file_paths", None)
                chain.pop("template_alignment_file_path", None)
                logger.info("Skipping MSA for %s chain %s", seq_type, seq_key)
                continue

            raw_seq = chain.get("sequence")
            sequence = str(raw_seq).strip().upper() if raw_seq is not None else ""
            if not sequence:
                chain.pop("main_msa_file_paths", None)
                chain.pop("template_alignment_file_path", None)
                logger.warning("Empty sequence for chain %s, skipping MSA", seq_key)
                continue
            chain["sequence"] = sequence

            custom_msa_paths, custom_template_path = _validate_of3_custom_paths(
                ctx, chain, seq_key, raw_msa_field, raw_tpl_field
            )
            if custom_msa_paths and (
                custom_template_path is not None or not ctx.use_templates or seq_type != "protein"
            ):
                logger.info(
                    "Preserving pre-populated MSA/template paths for chain %s (skipping HMMER)",
                    seq_key,
                )
                num_msa_chains += 1
                if custom_template_path is not None:
                    num_template_chains += 1
                    if seq_type == "protein":
                        _collect_custom_template_file(ctx, custom_template_path)
                continue

            seq_hash = chain_sequence_hash(sequence)
            chain_work_dir = os.path.join(ctx.run_work_dir, f"{seq_type}_{seq_hash}_{chain_idx}")
            os.makedirs(chain_work_dir, exist_ok=True)

            if seq_type == "protein":
                msa_inc, tpl_inc = _process_of3_protein_chain(
                    ctx,
                    chain,
                    seq_key,
                    sequence,
                    seq_hash,
                    chain_work_dir,
                    custom_msa_paths,
                    custom_template_path,
                )
                num_msa_chains += msa_inc
                num_template_chains += tpl_inc
            elif seq_type == "rna":
                num_msa_chains += _process_of3_rna_chain(
                    ctx, chain, seq_key, sequence, seq_hash, chain_work_dir
                )

    # Bundle matched mmCIF templates into templates.tar for GCS-backed OF3 Predict.
    matched_pdb_ids: list[str] = []
    seen_pids: set[str] = set()
    bundled_count = 0
    bundled_pdb_ids: list[str] = []
    effective_template_bundle_uri = ""

    if ctx.use_templates and template_bundle_gcs_uri and ctx.local_pdb_seqres_files:
        for sto_file in ctx.local_pdb_seqres_files:
            for pid in extract_matched_pdb_ids(sto_file, max_templates=500):
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    matched_pdb_ids.append(pid)
        if matched_pdb_ids and ctx.pdb_mmcif_dir and os.path.isdir(ctx.pdb_mmcif_dir):
            local_tar = os.path.join(ctx.run_work_dir, "template_bundle.tar")
            bundled_count, bundled_pdb_ids = build_templates_tar(
                matched_pdb_ids,
                ctx.pdb_mmcif_dir,
                local_tar,
                allowed_root=ctx.db_mount_path,
            )
            if bundled_count > 0:
                upload_file_atomic(
                    local_tar,
                    template_bundle_gcs_uri,
                    client=ctx.storage_client,
                    content_type="application/x-tar",
                    if_not_exists=False,
                )
                effective_template_bundle_uri = template_bundle_gcs_uri
        ctx.progress.emit(
            "template_bundle",
            f"Bundled {bundled_count} matched mmCIF template(s) (of {len(matched_pdb_ids)} matched PDB IDs)",
        )
    elif ctx.use_templates and template_bundle_gcs_uri:
        ctx.progress.emit("template_bundle", "Matched 0 mmCIF templates; skipping template bundle")

    upload_json(
        query_data,
        output_query_gcs_uri,
        os.path.join(ctx.run_work_dir, "updated_query.json"),
        storage_client=ctx.storage_client,
    )

    elapsed = round(time.time() - t0, 2)
    ctx.progress.emit(
        "completed",
        f"Completed of3 MSA in {elapsed:.1f}s "
        f"(cache_hits={ctx.cache_hits}, cache_misses={ctx.cache_misses}, templates={bundled_count})",
    )
    response: dict[str, Any] = {
        "schema_version": "1",
        "mode": "msa",
        "model_format": "of3",
        "output_query_gcs_uri": output_query_gcs_uri,
        "template_bundle_gcs_uri": effective_template_bundle_uri,
        "matched_template_count": bundled_count,
        "matched_pdb_ids": bundled_pdb_ids,
        "cache_hits": ctx.cache_hits,
        "cache_misses": ctx.cache_misses,
        "lazy_a3m_derivations": ctx.lazy_a3m_derivations,
        "elapsed_seconds": elapsed,
        "query_metadata": {
            "category": "updated_query_json",
            "model_format": "of3",
            "msa_chains": num_msa_chains,
            "template_chains": num_template_chains,
            "use_templates": ctx.use_templates,
            "matched_template_count": bundled_count,
            "cache_hits": ctx.cache_hits,
            "cache_misses": ctx.cache_misses,
        },
    }
    upload_json(
        response,
        response_gcs_uri,
        os.path.join(ctx.run_work_dir, "batch_response.json"),
        storage_client=ctx.storage_client,
    )
    return response


def _run_a3m_msa(
    ctx: _MSARunContext,
    local_input_query: str,
    output_query_gcs_uri: str,
    response_gcs_uri: str,
    t0: float,
) -> dict[str, Any]:
    """Process a Boltz-2 (YAML) or ESMFold 2 (JSON) protein A3M MSA request."""
    if ctx.model_format == "boltz2":
        import yaml

        with open(local_input_query, encoding="utf-8") as f:
            query_data = yaml.safe_load(f)
        validate_boltz2_query_schema(query_data)
    else:
        with open(local_input_query, encoding="utf-8") as f:
            query_data = json.load(f)
        validate_esmfold2_query_schema(query_data)

    num_msa_sequences = 0

    for idx, seq_entry in enumerate(query_data.get("sequences", [])):
        if "protein" not in seq_entry:
            continue

        prot_data = seq_entry["protein"]
        seq_id = prot_data.get("id", f"seq_{idx}")
        if isinstance(seq_id, list):
            seq_id = seq_id[0]

        raw_seq = prot_data.get("sequence")
        sequence = str(raw_seq).strip().upper() if raw_seq is not None else ""
        if sequence:
            prot_data["sequence"] = sequence

        existing_msa = prot_data.get("msa")
        if existing_msa is not None:
            if not isinstance(existing_msa, str):
                raise ValueError(
                    f"protein.msa for chain {seq_id!r} must be a string, "
                    f"got {type(existing_msa).__name__}"
                )
            normalized_msa = existing_msa.strip()
            if normalized_msa:
                if normalized_msa.lower() == "empty":
                    prot_data["msa"] = "empty"
                    logger.info("Preserving single-sequence MSA (empty) for chain %s", seq_id)
                    num_msa_sequences += 1
                    continue
                if not normalized_msa.startswith("gs://"):
                    raise ValueError(
                        f"Local MSA path {normalized_msa!r} is not permitted for chain "
                        f"{seq_id!r}; supply 'empty' or an authorized gs:// URI."
                    )
                validate_allowed_gcs_uri(normalized_msa, ctx.allowed_buckets)
                prot_data["msa"] = normalized_msa
                logger.info(
                    "Preserving pre-populated GCS MSA for chain %s: %s (skipping jackhmmer)",
                    seq_id,
                    normalized_msa,
                )
                num_msa_sequences += 1
                continue

        if not sequence:
            logger.warning("Empty sequence for chain %s, skipping MSA", seq_id)
            continue

        seq_hash = chain_sequence_hash(sequence)
        a3m_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "combined.a3m")
        uniref90_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "uniref90_hits.sto")
        mgnify_uri = protein_msa_cache_uri(ctx.cache_bucket, seq_hash, "mgnify_hits.sto")

        if gcs_blob_exists(a3m_uri, client=ctx.storage_client):
            logger.info("GCS cache hit (combined.a3m) for chain %s (protein_%s).", seq_id, seq_hash)
            ctx.progress.emit(
                "cache_hit",
                f"GCS cache hit (combined.a3m) for chain {seq_id} (protein_{seq_hash[:12]})",
            )
            ctx.cache_hits += 1
            prot_data["msa"] = a3m_uri
            num_msa_sequences += 1
            continue

        has_cached_uniref90 = gcs_blob_exists(uniref90_uri, client=ctx.storage_client)
        has_cached_mgnify = gcs_blob_exists(mgnify_uri, client=ctx.storage_client)

        chain_work_dir = os.path.join(ctx.run_work_dir, f"protein_{seq_hash}_{idx}")
        os.makedirs(chain_work_dir, exist_ok=True)
        local_uniref90 = os.path.join(chain_work_dir, "uniref90_hits.sto")
        local_mgnify = os.path.join(chain_work_dir, "mgnify_hits.sto")
        local_a3m = os.path.join(chain_work_dir, "combined.a3m")

        if has_cached_uniref90 and has_cached_mgnify:
            logger.info(
                "GCS cache hit (.sto) for chain %s (protein_%s). "
                "Deriving combined.a3m lazily without running jackhmmer.",
                seq_id,
                seq_hash,
            )
            ctx.cache_hits += 2
            ctx.lazy_a3m_derivations += 1
            download_file(uniref90_uri, local_uniref90, client=ctx.storage_client)
            download_file(mgnify_uri, local_mgnify, client=ctx.storage_client)
            n_unique, n_uniref, n_mgnify = build_combined_a3m(
                local_uniref90, local_mgnify, local_a3m, seq_hash, sequence
            )
            logger.info(
                "Derived combined.a3m for chain %s with %d unique sequences (uniref90=%d, mgnify=%d)",
                seq_id,
                n_unique,
                n_uniref,
                n_mgnify,
            )
            upload_file_atomic(local_a3m, a3m_uri, client=ctx.storage_client, if_not_exists=True)
            ctx.progress.emit(
                "cache_hit",
                f"GCS cache hit (.sto) for chain {seq_id}; derived and promoted combined.a3m ({n_unique} seqs)",
            )
            prot_data["msa"] = a3m_uri
            num_msa_sequences += 1
            continue

        # Core mode isolation: never promote single-sequence fallback to shared cache.
        if not ctx.has_full_protein_dbs:
            logger.warning(
                "Reference sequence databases not found on %s (%s, %s); "
                "falling back to single-sequence mode (msa: empty) for chain %s (core mode).",
                ctx.db_mount_path,
                ctx.uniref90_path,
                ctx.mgnify_path,
                seq_id,
            )
            prot_data["msa"] = "empty"
            continue

        tmp_fasta = os.path.join(chain_work_dir, "query.fasta")
        with open(tmp_fasta, "w", encoding="utf-8") as fq:
            fq.write(f">protein_{seq_hash}\n{sequence}\n")

        jobs: list[tuple[str, list[str], float]] = []
        if has_cached_mgnify:
            ctx.cache_hits += 1
            download_file(mgnify_uri, local_mgnify, client=ctx.storage_client)
        else:
            jobs.append(
                (
                    "jackhmmer mgnify",
                    build_jackhmmer_cmd(tmp_fasta, ctx.mgnify_path, local_mgnify, e_value="0.0001"),
                    2.0,
                )
            )
        if has_cached_uniref90:
            ctx.cache_hits += 1
            download_file(uniref90_uri, local_uniref90, client=ctx.storage_client)
        else:
            jobs.append(
                (
                    "jackhmmer uniref90",
                    build_jackhmmer_cmd(
                        tmp_fasta, ctx.uniref90_path, local_uniref90, e_value="0.0001"
                    ),
                    1.0,
                )
            )

        ctx.progress.emit(
            "cache_miss",
            f"GCS MSA cache miss for chain {seq_id} (protein_{seq_hash[:12]}): "
            f"running {', '.join(j[0] for j in jobs)}",
        )
        run_hmmer_parallel(jobs, progress_callback=ctx.progress.emit)
        ctx.cache_misses += len(jobs)

        if not has_cached_uniref90:
            _upload_if_nonempty(local_uniref90, uniref90_uri, client=ctx.storage_client)
        if not has_cached_mgnify:
            _upload_if_nonempty(local_mgnify, mgnify_uri, client=ctx.storage_client)

        n_unique, n_uniref, n_mgnify = build_combined_a3m(
            local_uniref90, local_mgnify, local_a3m, seq_hash, sequence
        )
        logger.info(
            "Built combined.a3m for chain %s with %d unique sequences (uniref90=%d, mgnify=%d)",
            seq_id,
            n_unique,
            n_uniref,
            n_mgnify,
        )
        upload_file_atomic(local_a3m, a3m_uri, client=ctx.storage_client, if_not_exists=True)
        ctx.progress.emit(
            "cache_promote",
            f"Promoted combined.a3m ({n_unique} seqs) and alignments to GCS cache for chain {seq_id}",
        )
        prot_data["msa"] = a3m_uri
        num_msa_sequences += 1

    ext = ".yaml" if ctx.model_format == "boltz2" else ".json"
    local_output_query = os.path.join(ctx.run_work_dir, f"updated_query{ext}")
    if ctx.model_format == "boltz2":
        import yaml

        with open(local_output_query, "w", encoding="utf-8") as f:
            yaml.safe_dump(query_data, f, sort_keys=False)
        upload_file_atomic(
            local_output_query,
            output_query_gcs_uri,
            client=ctx.storage_client,
            content_type="application/x-yaml",
            if_not_exists=False,
        )
    else:
        upload_json(
            query_data,
            output_query_gcs_uri,
            local_output_query,
            storage_client=ctx.storage_client,
        )

    elapsed = round(time.time() - t0, 2)
    ctx.progress.emit(
        "completed",
        f"Completed {ctx.model_format} MSA in {elapsed:.1f}s "
        f"(cache_hits={ctx.cache_hits}, cache_misses={ctx.cache_misses})",
    )
    response: dict[str, Any] = {
        "schema_version": "1",
        "mode": "msa",
        "model_format": ctx.model_format,
        "output_query_gcs_uri": output_query_gcs_uri,
        "template_bundle_gcs_uri": "",
        "matched_template_count": 0,
        "matched_pdb_ids": [],
        "cache_hits": ctx.cache_hits,
        "cache_misses": ctx.cache_misses,
        "lazy_a3m_derivations": ctx.lazy_a3m_derivations,
        "elapsed_seconds": elapsed,
        "query_metadata": {
            "category": "updated_query_json",
            "model_format": ctx.model_format,
            "msa_sequences": num_msa_sequences,
            "cache_hits": ctx.cache_hits,
            "cache_misses": ctx.cache_misses,
            "lazy_a3m_derivations": ctx.lazy_a3m_derivations,
        },
    }
    upload_json(
        response,
        response_gcs_uri,
        os.path.join(ctx.run_work_dir, "batch_response.json"),
        storage_client=ctx.storage_client,
    )
    return response


def run_msa_request(
    request: dict[str, Any],
    *,
    storage_client: Any | None = None,
    allowed_buckets: set[str] | None = None,
    progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    """Execute an OF3, Boltz-2, or ESMFold 2 MSA request inside a Cloud Batch container."""
    t0 = time.time()

    model_format = str(request.get("model_format") or "").strip().lower()
    if model_format not in ("of3", "boltz2", "esmfold2"):
        raise ValueError(
            f"Unsupported model_format {model_format!r}; expected 'of3', 'boltz2', or 'esmfold2'."
        )

    query_gcs_uri = str(request["query_gcs_uri"])
    output_query_gcs_uri = str(request["output_query_gcs_uri"])
    template_bundle_gcs_uri = str(request.get("template_bundle_gcs_uri") or "")
    response_gcs_uri = str(request["response_gcs_uri"])
    progress_gcs_uri = str(request.get("progress_gcs_uri") or "").strip()

    cache_bucket, effective_allowed_buckets = resolve_allowed_buckets(
        str(request["cache_bucket"]), allowed_buckets
    )
    validate_allowed_gcs_uri(query_gcs_uri, effective_allowed_buckets)
    validate_allowed_gcs_uri(output_query_gcs_uri, effective_allowed_buckets)
    validate_allowed_gcs_uri(response_gcs_uri, effective_allowed_buckets)
    if template_bundle_gcs_uri:
        validate_allowed_gcs_uri(template_bundle_gcs_uri, effective_allowed_buckets)
    if progress_gcs_uri:
        validate_allowed_gcs_uri(progress_gcs_uri, effective_allowed_buckets)

    reporter = (
        progress
        if progress is not None
        else ProgressReporter(progress_gcs_uri or None, client=storage_client)
    )

    db_mount_path = validate_db_mount_path(request.get("db_mount_path") or "/mnt/ref-db")
    db_paths: dict[str, Any] = dict(request.get("db_paths") or {})
    work_dir = validate_work_dir(request.get("work_dir"), "/tmp/foldrun_msa_work")
    run_work_dir = os.path.join(work_dir, f"run_{uuid.uuid4().hex[:12]}")
    os.makedirs(run_work_dir, exist_ok=True)

    try:
        uniref90_path = resolve_db_path(db_mount_path, db_paths.get("uniref90"))
        mgnify_path = resolve_db_path(db_mount_path, db_paths.get("mgnify"))
        pdb_seqres_path = resolve_db_path(db_mount_path, db_paths.get("pdb_seqres"))
        pdb_mmcif_dir = resolve_db_path(db_mount_path, db_paths.get("pdb_mmcif"))
        rfam_path = resolve_db_path(db_mount_path, db_paths.get("rfam"))
        rnacentral_path = resolve_db_path(db_mount_path, db_paths.get("rnacentral"))

        # Fail fast (<5ms) if hydrated Hyperdisk ML database files carry restrictive 0600
        # permissions unreadable by unprivileged UID 10001 (mirrors af2_runner.py pre-flight check).
        _db_check_candidates = [
            p
            for p in (uniref90_path, mgnify_path, pdb_seqres_path, rfam_path, rnacentral_path)
            if p
        ]
        unreadable = [
            p for p in _db_check_candidates if os.path.lexists(p) and not os.access(p, os.R_OK)
        ]
        if unreadable:
            raise PermissionError(
                "Reference database file(s) are not readable by the unprivileged Cloud Batch "
                f"worker (UID {os.getuid()}): {', '.join(unreadable)}. Upstream archives may have "
                "restrictive permissions on the Hyperdisk ML volume. "
                "Run 'python scripts/setup_data.py --hydrate' (or './deploy-all.sh <PROJECT_ID> "
                "<REGION> --steps hydrate') to hydrate a world-readable Hyperdisk ML volume."
            )

        ctx = _MSARunContext(
            model_format=model_format,
            cache_bucket=cache_bucket,
            allowed_buckets=effective_allowed_buckets,
            db_mount_path=db_mount_path,
            run_work_dir=run_work_dir,
            task_dir_uri=output_query_gcs_uri.rsplit("/", 1)[0],
            use_templates=bool(request.get("use_templates", True)),
            storage_client=storage_client,
            uniref90_path=uniref90_path,
            mgnify_path=mgnify_path,
            pdb_seqres_path=pdb_seqres_path,
            pdb_mmcif_dir=pdb_mmcif_dir,
            rfam_path=rfam_path,
            rnacentral_path=rnacentral_path,
            has_full_protein_dbs=(
                bool(uniref90_path)
                and os.path.isfile(uniref90_path)
                and bool(mgnify_path)
                and os.path.isfile(mgnify_path)
            ),
            has_pdb_seqres=bool(pdb_seqres_path) and os.path.isfile(pdb_seqres_path),
            progress=reporter,
        )

        ctx.progress.emit(
            "db_check",
            f"Reference DB mount {db_mount_path} ready "
            f"(format={model_format}, full_protein_dbs={ctx.has_full_protein_dbs}, pdb_seqres={ctx.has_pdb_seqres})",
        )

        ext = ".yaml" if model_format == "boltz2" else ".json"
        local_input_query = os.path.join(run_work_dir, f"input_query{ext}")
        download_file(query_gcs_uri, local_input_query, client=storage_client)

        if model_format == "of3":
            return _run_of3_msa(
                ctx,
                local_input_query,
                output_query_gcs_uri,
                template_bundle_gcs_uri,
                response_gcs_uri,
                t0,
            )
        return _run_a3m_msa(ctx, local_input_query, output_query_gcs_uri, response_gcs_uri, t0)
    finally:
        shutil.rmtree(run_work_dir, ignore_errors=True)
