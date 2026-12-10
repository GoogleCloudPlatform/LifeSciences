# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Peering-free Cloud Batch launcher component for AlphaFold 2 data pipelines."""

from kfp import dsl
from kfp.dsl import Artifact, Input, Output

from batch_runner.batch_launcher import (
    promote_kfp_executor_to_pid1,
    resolve_launcher_image,
)

try:
    import config as config
except ImportError:
    from .. import config  # type: ignore[no-redef]


def create_af2_batch_data_pipeline_component(
    launcher_image: str = "",
    *,
    install_kfp_package: bool | None = None,
    allow_unpinned_fallback: bool = False,
):
    """Build a peering-free KFP launcher component for AF2 Cloud Batch MSA jobs.

    Runs on Gemini Platform Pipelines default compute (zero ``network``, zero ``nfs_mounts``,
    never wrapped in ``create_custom_training_job_from_component``). Checks the GCS AF2
    feature cache before booting a Cloud Batch VM; on cache miss, delegates submission,
    polling, and cancellation to ``batch_runner.batch_launcher``, verifies the
    produced ``features`` artifact via ``batch_runner.pickle_audit``, and
    populates ``features.metadata`` and ``msas.metadata``.

    Fails closed when ``launcher_image`` is empty unless ``allow_unpinned_fallback=True``
    is explicitly opted into (intended for offline unit tests only).
    """
    img, install_kfp, fallback_packages = resolve_launcher_image(
        launcher_image,
        install_kfp_package=install_kfp_package,
        allow_unpinned_fallback=allow_unpinned_fallback,
        context_label="Cloud Batch AF2",
    )

    @dsl.component(
        base_image=img,
        install_kfp_package=install_kfp,
        packages_to_install=fallback_packages,
    )
    def batch_data_pipeline(
        sequence: Input[Artifact],
        ref_databases: Input[Artifact],
        project: str,
        region: str,
        zone: str,
        cache_bucket: str,
        worker_image: str,
        machine_type: str,
        instance_template_url: str,
        filestore_ip: str,
        nfs_share: str,
        nfs_mount: str,
        nfs_mount_options: str,
        nfs_read_ahead_kb: int,
        use_small_bfd: bool,
        max_template_date: str,
        msa_method: str,
        msas: Output[Artifact],
        features: Output[Artifact],
        run_multimer_system: bool = False,
        model_preset: str = "",
        is_gpu: bool = False,
        enable_flex_start: bool = False,
        batch_msa_sa_email: str = "",
        dws_max_wait_hours: int = 168,
    ):
        """Launch and monitor a peering-free Cloud Batch AF2 data pipeline job."""
        import json
        import logging
        import os
        import time
        import uuid

        from google.cloud import storage

        from batch_runner._validation import (
            AF2_ALLOWED_FEATURES_META_KEYS,
            AF2_ALLOWED_MSAS_META_KEYS,
            AF2_MSAS_META_KEY_RE,
            sanitize_worker_metadata,
        )
        from batch_runner.af2_runner import (
            compute_af2_feature_cache_key,
            parse_fasta_sequences,
        )
        from batch_runner.batch_launcher import (
            build_batch_console_url,
            build_batch_logs_explorer_url,
            build_nfs_tune_script,
            ensure_readonly_nfs_mount_options,
            extract_pipeline_job_id,
            run_container_batch_job,
            validate_gcp_identifiers,
        )
        from batch_runner.gcs_cache import _validate_bucket_name, parse_gcs_uri
        from batch_runner.pickle_audit import (
            MAX_FEATURES_PICKLE_BYTES,
            validate_features_pickle_blob,
        )

        logging.basicConfig(level=logging.INFO)
        t0 = time.time()

        _MAX_METADATA_BYTES = 1 * 1024 * 1024  # 1 MiB
        _MAX_FASTA_BYTES = 16 * 1024 * 1024  # 16 MiB
        _MAX_MSA_BLOBS = 64
        _MAX_MSA_SINGLE_BLOB_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB
        _MAX_MSA_TOTAL_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

        if model_preset:
            if model_preset not in ("monomer", "monomer_casp14", "monomer_ptm", "multimer"):
                raise ValueError(f"Incorrect model preset: {model_preset}")
            is_multimer = model_preset == "multimer"
        else:
            is_multimer = bool(run_multimer_system)

        preset = "multimer" if is_multimer else "monomer"

        if msa_method not in ("jackhmmer", "mmseqs2"):
            raise ValueError(
                f"Unsupported msa_method {msa_method!r}; expected 'jackhmmer' or 'mmseqs2'."
            )

        required_strings = {
            "project": project,
            "region": region,
            "zone": zone,
            "cache_bucket": cache_bucket,
            "worker_image": worker_image,
            "machine_type": machine_type,
            "instance_template_url": instance_template_url,
            "filestore_ip": filestore_ip,
            "nfs_share": nfs_share,
            "nfs_mount": nfs_mount,
        }
        missing_params = [
            k for k, v in required_strings.items() if not isinstance(v, str) or not v.strip()
        ]
        if missing_params:
            raise ValueError(
                "Missing required Cloud Batch AF2 data pipeline parameters: "
                + ", ".join(sorted(missing_params))
            )

        # Fail fast on GCP IDs, NFS mount path, options, read-ahead, and bucket confinement
        # before GCS cache lookup/staging or FASTA download.
        validate_gcp_identifiers(project, region, zone)
        ensure_readonly_nfs_mount_options(nfs_mount_options)
        build_nfs_tune_script(nfs_mount, nfs_read_ahead_kb)
        dst_bucket_name, dst_blob_name = parse_gcs_uri(features.uri)
        msas_bucket_name, msas_blob_prefix = parse_gcs_uri(msas.uri)
        clean_cache_bucket = _validate_bucket_name(cache_bucket.strip())
        raw_seq_uri = getattr(sequence, "uri", "") or ""
        seq_bucket_name = ""
        if isinstance(raw_seq_uri, str) and raw_seq_uri.startswith("gs://"):
            seq_bucket_name, _ = parse_gcs_uri(raw_seq_uri)
        if (
            clean_cache_bucket != dst_bucket_name
            or msas_bucket_name != dst_bucket_name
            or (seq_bucket_name and seq_bucket_name != dst_bucket_name)
        ):
            raise ValueError(
                f"Unauthorized bucket mismatch (cache_bucket={clean_cache_bucket!r}, "
                f"msas_bucket={msas_bucket_name!r}, sequence_bucket={seq_bucket_name!r}); "
                f"all URIs must reside in pipeline artifact bucket {dst_bucket_name!r}."
            )

        storage_client = storage.Client(project=project)

        def _upload_text(gcs_uri: str, text: str, *, if_not_exists: bool = False) -> None:
            bkt_name, blob_name = parse_gcs_uri(gcs_uri)
            kwargs = {"if_generation_match": 0} if if_not_exists else {}
            storage_client.bucket(bkt_name).blob(blob_name).upload_from_string(
                text, content_type="application/json", **kwargs
            )

        def _download_bounded_blob(blob_meta, source_desc: str, *, max_bytes: int) -> bytes:
            size = getattr(blob_meta, "size", None)
            if isinstance(size, int) and size > max_bytes:
                raise ValueError(
                    f"{source_desc} ({size} bytes) exceeds safety limit ({max_bytes} bytes)."
                )
            gen = getattr(blob_meta, "generation", None)
            dl_kwargs: dict = {"start": 0, "end": max_bytes - 1}
            if isinstance(gen, int):
                dl_kwargs["if_generation_match"] = gen
            data = blob_meta.download_as_bytes(**dl_kwargs)
            if len(data) > max_bytes:
                raise ValueError(
                    f"{source_desc} ({len(data)} bytes) exceeds safety limit ({max_bytes} bytes)."
                )
            return data

        def _download_bounded_uri(gcs_uri: str, *, max_bytes: int, label: str) -> bytes:
            bkt_name, blob_name = parse_gcs_uri(gcs_uri)
            blob_meta = storage_client.bucket(bkt_name).get_blob(blob_name)
            if blob_meta is None:
                raise FileNotFoundError(f"{label} not found in GCS: {gcs_uri}")
            return _download_bounded_blob(blob_meta, f"{label} ({gcs_uri})", max_bytes=max_bytes)

        def _safe_delete_blob(blob_obj) -> None:
            delete_fn = getattr(blob_obj, "delete", None)
            if callable(delete_fn):
                try:
                    delete_fn()
                except Exception as exc:
                    logging.debug("Best-effort cleanup of staged blob failed: %s", exc)

        if sequence.path and os.path.isfile(sequence.path):
            with open(sequence.path, encoding="utf-8") as f:
                fasta_content = f.read(_MAX_FASTA_BYTES + 1).strip()
            if len(fasta_content.encode("utf-8")) > _MAX_FASTA_BYTES:
                raise ValueError(f"Input sequence FASTA exceeds {_MAX_FASTA_BYTES} bytes.")
        elif isinstance(raw_seq_uri, str) and raw_seq_uri.startswith("gs://"):
            fasta_content = (
                _download_bounded_uri(
                    raw_seq_uri, max_bytes=_MAX_FASTA_BYTES, label="sequence FASTA"
                )
                .decode("utf-8")
                .strip()
            )
        else:
            raise FileNotFoundError(
                f"Input sequence FASTA not accessible at path={sequence.path!r}, uri={sequence.uri!r}"
            )

        normalized_seqs = parse_fasta_sequences(fasta_content)
        if not normalized_seqs:
            raise ValueError(f"No valid sequences found in {sequence.path}")
        if not is_multimer and len(normalized_seqs) != 1:
            raise ValueError(
                f"More than one sequence found in {sequence.path}. "
                "Unsupported for monomer predictions."
            )

        cache_key = compute_af2_feature_cache_key(
            normalized_seqs,
            max_template_date=max_template_date,
            preset=preset,
            use_small_bfd=use_small_bfd,
            msa_method=msa_method,
        )

        # Fast-path: check GCS AF2 feature cache before launching a Cloud Batch VM.
        cache_bucket_obj = storage_client.bucket(clean_cache_bucket)
        cached_features_name = f"caches/af2_features_cache/{cache_key}/features.pkl"
        cached_metadata_name = f"caches/af2_features_cache/{cache_key}/metadata.json"
        cached_features_blob = cache_bucket_obj.get_blob(cached_features_name)
        cached_metadata_blob = cache_bucket_obj.get_blob(cached_metadata_name)

        cached_features_size = getattr(cached_features_blob, "size", None)
        cached_metadata_size = getattr(cached_metadata_blob, "size", None)
        if (
            cached_features_blob is not None
            and cached_metadata_blob is not None
            and isinstance(cached_features_size, int)
            and 0 < cached_features_size <= MAX_FEATURES_PICKLE_BYTES
            and isinstance(cached_metadata_size, int)
            and 0 < cached_metadata_size <= _MAX_METADATA_BYTES
        ):
            cached_gen = getattr(cached_features_blob, "generation", None)
            gen_pin = cached_gen if isinstance(cached_gen, int) else None
            validate_features_pickle_blob(
                cached_features_blob,
                f"gs://{clean_cache_bucket}/{cached_features_name}",
                if_generation_match=gen_pin,
                max_bytes=MAX_FEATURES_PICKLE_BYTES,
            )
            logging.info(
                "AF2 GCS feature cache hit for %s. Performing generation-pinned server-side copy to %s.",
                cache_key,
                features.uri,
            )
            dst_bucket_obj = storage_client.bucket(dst_bucket_name)
            copy_kwargs = {"if_source_generation_match": gen_pin} if gen_pin is not None else {}
            cache_bucket_obj.copy_blob(
                cached_features_blob,
                dst_bucket_obj,
                dst_blob_name,
                **copy_kwargs,
            )

            cached_meta = json.loads(
                _download_bounded_blob(
                    cached_metadata_blob,
                    f"gs://{clean_cache_bucket}/{cached_metadata_name}",
                    max_bytes=_MAX_METADATA_BYTES,
                ).decode("utf-8")
            )
            feat_meta = sanitize_worker_metadata(
                cached_meta.get("features_metadata") if isinstance(cached_meta, dict) else {},
                AF2_ALLOWED_FEATURES_META_KEYS,
            )
            feat_meta.setdefault("category", "features")
            for k, v in feat_meta.items():
                features.metadata[k] = v
            msa_meta = sanitize_worker_metadata(
                cached_meta.get("msas_metadata") if isinstance(cached_meta, dict) else {},
                AF2_ALLOWED_MSAS_META_KEYS,
                key_pattern=AF2_MSAS_META_KEY_RE,
            )
            for k, v in msa_meta.items():
                msas.metadata[k] = v

            logging.info(
                "AF2 batch data pipeline (GCS cache hit) completed in %.1fs",
                time.time() - t0,
            )
            return

        logging.info(
            "AF2 GCS feature cache miss for %s (preset=%s, msa_method=%s). Launching Cloud Batch.",
            cache_key,
            preset,
            msa_method,
        )

        # Keep features.uri untouched (no .pkl suffix) for AF2 PredictOp parity.
        # Stage all Cloud Batch worker exchange files under batch_msa_jobs/{batch_job_id}/
        # so batch-msa-sa holds zero write/delete permissions on pipeline_runs/ or
        # caches/af2_features_cache/ (pipelines-sa audits and promotes both).
        parse_gcs_uri(sequence.uri)
        batch_job_id = f"psp-af2-{msa_method}-{uuid.uuid4().hex[:10]}"
        batch_exchange_dir_uri = f"gs://{dst_bucket_name}/batch_msa_jobs/{batch_job_id}"
        request_uri = f"{batch_exchange_dir_uri}/batch_request.json"
        response_uri = f"{batch_exchange_dir_uri}/batch_response.json"
        progress_uri = f"{batch_exchange_dir_uri}/batch_progress.jsonl"
        staged_features_uri = f"{batch_exchange_dir_uri}/features.pkl"
        staged_msas_uri = f"{batch_exchange_dir_uri}/msas"

        request_payload = {
            "schema_version": "1",
            "mode": "af2",
            "sequence_gcs_uri": sequence.uri,
            "features_gcs_uri": staged_features_uri,
            "msas_gcs_uri": staged_msas_uri,
            "response_gcs_uri": response_uri,
            "progress_gcs_uri": progress_uri,
            "cache_bucket": clean_cache_bucket,
            "promote_feature_cache": False,
            "db_mount_path": "/mnt/ref-db",
            "db_paths": dict(ref_databases.metadata or {}),
            "model_preset": model_preset,
            "run_multimer_system": bool(is_multimer),
            "use_small_bfd": bool(use_small_bfd),
            "max_template_date": max_template_date,
            "msa_method": msa_method,
        }
        _upload_text(request_uri, json.dumps(request_payload, indent=2))
        logging.info("Staged Cloud Batch AF2 request at %s", request_uri)

        effective_is_gpu = bool(is_gpu or msa_method == "mmseqs2")
        effective_dws_hours = max(1, int(dws_max_wait_hours))
        queue_timeout_seconds = float(effective_dws_hours) * 3600.0 if enable_flex_start else 3600.0

        active_job_name, final_job = run_container_batch_job(
            project_id=project,
            region=region,
            zone=zone,
            job_id=batch_job_id,
            image_uri=worker_image,
            mode="af2",
            request_gcs_uri=request_uri,
            machine_type=machine_type,
            filestore_ip=filestore_ip,
            nfs_share=nfs_share,
            nfs_mount=nfs_mount,
            instance_template_url=instance_template_url,
            nfs_mount_options=nfs_mount_options,
            nfs_read_ahead_kb=nfs_read_ahead_kb,
            is_gpu=effective_is_gpu,
            enable_flex_start=enable_flex_start,
            queue_timeout_seconds=queue_timeout_seconds,
            labels={"model": "af2", "msa-method": msa_method},
            service_account_email=batch_msa_sa_email,
            parent_pipeline_job_id=extract_pipeline_job_id(features.uri),
            progress_gcs_uri=progress_uri,
            storage_client=storage_client,
        )

        # Verify staged features artifact exists within bounds, audit its exact GCS generation
        # statically, and promote that exact generation into pipeline_runs/ (where batch-msa-sa
        # has zero write/delete permissions), eliminating post-audit TOCTOU tampering.
        staged_feat_bkt, staged_feat_blob_name = parse_gcs_uri(staged_features_uri)
        staged_bucket_obj = storage_client.bucket(staged_feat_bkt)
        staged_feat_blob = staged_bucket_obj.get_blob(staged_feat_blob_name)
        feat_size = getattr(staged_feat_blob, "size", None)
        if staged_feat_blob is None or not isinstance(feat_size, int) or feat_size <= 0:
            raise RuntimeError(
                f"Cloud Batch AF2 job {active_job_name} succeeded, but staged features artifact at "
                f"{staged_features_uri} is missing or empty."
            )
        if feat_size > MAX_FEATURES_PICKLE_BYTES:
            raise ValueError(
                f"Staged AF2 features artifact {staged_features_uri} ({feat_size} bytes) exceeds "
                f"safety limit ({MAX_FEATURES_PICKLE_BYTES} bytes)."
            )
        staged_gen = getattr(staged_feat_blob, "generation", None)
        gen_pin = staged_gen if isinstance(staged_gen, int) else None
        validate_features_pickle_blob(
            staged_feat_blob,
            staged_features_uri,
            if_generation_match=gen_pin,
            max_bytes=MAX_FEATURES_PICKLE_BYTES,
        )
        dst_bucket_obj = storage_client.bucket(dst_bucket_name)
        copy_kwargs = {"if_source_generation_match": gen_pin} if gen_pin is not None else {}
        staged_bucket_obj.copy_blob(
            staged_feat_blob,
            dst_bucket_obj,
            dst_blob_name,
            **copy_kwargs,
        )

        # Promote staged MSA files into pipeline_runs/ with strict path/count/size checks,
        # then clean up redundant staged blobs under batch_msa_jobs/.
        _, staged_msas_prefix = parse_gcs_uri(staged_msas_uri)
        staged_msas_prefix_slash = f"{staged_msas_prefix.rstrip('/')}/"
        dst_msas_prefix_clean = msas_blob_prefix.rstrip("/")
        staged_msa_blobs = list(staged_bucket_obj.list_blobs(prefix=staged_msas_prefix_slash))
        if len(staged_msa_blobs) > _MAX_MSA_BLOBS:
            raise ValueError(
                f"Staged AF2 MSA blob count ({len(staged_msa_blobs)}) exceeds safety limit "
                f"({_MAX_MSA_BLOBS})."
            )
        msa_total_bytes = 0
        for msa_blob in staged_msa_blobs:
            rel = msa_blob.name[len(staged_msas_prefix_slash) :]
            if not rel or rel.endswith("/"):
                continue
            if (
                "\x00" in rel
                or "\\" in rel
                or rel.startswith("/")
                or any(seg in ("", ".", "..") for seg in rel.split("/"))
            ):
                raise ValueError(
                    f"Unsafe relative MSA blob path from Batch worker: {msa_blob.name!r}"
                )
            msa_size = getattr(msa_blob, "size", None)
            if not isinstance(msa_size, int) or msa_size <= 0:
                continue
            if msa_size > _MAX_MSA_SINGLE_BLOB_BYTES:
                raise ValueError(
                    f"Staged MSA blob {msa_blob.name!r} ({msa_size} bytes) exceeds per-blob "
                    f"safety limit ({_MAX_MSA_SINGLE_BLOB_BYTES} bytes)."
                )
            msa_total_bytes += msa_size
            if msa_total_bytes > _MAX_MSA_TOTAL_BYTES:
                raise ValueError(
                    f"Staged MSA total size ({msa_total_bytes} bytes) exceeds safety limit "
                    f"({_MAX_MSA_TOTAL_BYTES} bytes)."
                )
            msa_gen = getattr(msa_blob, "generation", None)
            msa_copy_kwargs = (
                {"if_source_generation_match": msa_gen} if isinstance(msa_gen, int) else {}
            )
            staged_bucket_obj.copy_blob(
                msa_blob,
                dst_bucket_obj,
                f"{dst_msas_prefix_clean}/{rel}",
                **msa_copy_kwargs,
            )
            _safe_delete_blob(msa_blob)

        response = json.loads(
            _download_bounded_uri(
                response_uri, max_bytes=_MAX_METADATA_BYTES, label="batch_response.json"
            ).decode("utf-8")
        )
        if not isinstance(response, dict):
            raise ValueError("batch_response.json must contain a JSON object.")

        feat_meta = sanitize_worker_metadata(
            response.get("features_metadata"), AF2_ALLOWED_FEATURES_META_KEYS
        )
        feat_meta.setdefault("category", "features")
        msa_meta = sanitize_worker_metadata(
            response.get("msas_metadata"),
            AF2_ALLOWED_MSAS_META_KEYS,
            key_pattern=AF2_MSAS_META_KEY_RE,
        )

        # Promote audited features.pkl + sanitized metadata.json to caches/af2_features_cache/
        # under pipelines-sa (write-once if_generation_match=0) when not single-sequence fallback.
        if not bool(feat_meta.get("single_sequence_fallback", False)):
            try:
                cache_copy_kwargs = dict(copy_kwargs)
                cache_copy_kwargs["if_generation_match"] = 0
                staged_bucket_obj.copy_blob(
                    staged_feat_blob,
                    cache_bucket_obj,
                    cached_features_name,
                    **cache_copy_kwargs,
                )
            except Exception as exc:
                if getattr(exc, "code", None) != 412:
                    logging.warning(
                        "Best-effort AF2 feature cache promotion failed (non-fatal): %s", exc
                    )
            try:
                _upload_text(
                    f"gs://{clean_cache_bucket}/{cached_metadata_name}",
                    json.dumps(
                        {"features_metadata": feat_meta, "msas_metadata": msa_meta}, indent=2
                    ),
                    if_not_exists=True,
                )
            except Exception as exc:
                if getattr(exc, "code", None) != 412:
                    logging.warning(
                        "Best-effort AF2 metadata cache promotion failed (non-fatal): %s", exc
                    )

        _safe_delete_blob(staged_feat_blob)

        batch_job_uid = str(getattr(final_job, "uid", "") or "").strip()
        batch_console_url = build_batch_console_url(project, region, batch_job_id)
        try:
            batch_logs_url = (
                build_batch_logs_explorer_url(project, batch_job_uid) if batch_job_uid else ""
            )
        except ValueError:
            batch_logs_url = ""
        feat_meta["batch_job_id"] = batch_job_id
        feat_meta["batch_job_uid"] = batch_job_uid
        feat_meta["batch_console_url"] = batch_console_url
        feat_meta["batch_logs_url"] = batch_logs_url
        for k, v in feat_meta.items():
            features.metadata[k] = v

        for k, v in msa_meta.items():
            msas.metadata[k] = v

        logging.info(
            "AF2 batch data pipeline completed in %.1fs (msa_method=%s, cache_hit=%s, cache_key=%s)",
            time.time() - t0,
            msa_method,
            response.get("cache_hit"),
            response.get("cache_key"),
        )

    return promote_kfp_executor_to_pid1(batch_data_pipeline)


batch_data_pipeline = (
    create_af2_batch_data_pipeline_component(config.BATCH_LAUNCHER_IMAGE)
    if config.BATCH_LAUNCHER_IMAGE
    else None
)
