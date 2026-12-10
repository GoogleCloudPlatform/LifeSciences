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

"""Shared peering-free KFP v2 Cloud Batch MSA launcher factory for OF3, Boltz-2, and ESMFold 2."""

from typing import NamedTuple

from batch_runner.batch_launcher import (
    PINNED_FALLBACK_PYTHON_IMAGE as _PINNED_FALLBACK_PYTHON_IMAGE,
)
from batch_runner.batch_launcher import (
    promote_kfp_executor_to_pid1,
    resolve_launcher_image,
)

__all__ = ["_PINNED_FALLBACK_PYTHON_IMAGE", "create_batch_msa_launcher_component"]


def create_batch_msa_launcher_component(
    launcher_image: str = "",
    *,
    install_kfp_package: bool | None = None,
    allow_unpinned_fallback: bool = False,
):
    """Build a peering-free KFP launcher component for Cloud Batch MSA jobs.

    Runs on Gemini Platform Pipelines default compute (NEVER wrapped in
    ``create_custom_training_job_from_component``; zero ``network`` and zero
    ``nfs_mounts``). Delegates Cloud Batch submission, tuned-NFS setup,
    deadlock-free ``SIGTERM`` + parent ``PipelineJob`` cancellation forwarding,
    and log tailing to ``batch_runner.batch_launcher``.

    Fails closed when ``launcher_image`` is empty unless ``allow_unpinned_fallback=True``
    is explicitly opted into (intended for offline unit tests only).
    """
    from kfp import dsl
    from kfp.dsl import Artifact, Input, Output

    img, install_kfp, fallback_packages = resolve_launcher_image(
        launcher_image,
        install_kfp_package=install_kfp_package,
        allow_unpinned_fallback=allow_unpinned_fallback,
        context_label="Cloud Batch",
    )

    @dsl.component(
        base_image=img,
        install_kfp_package=install_kfp,
        packages_to_install=fallback_packages,
    )
    def batch_msa_launcher(
        query_json: Input[Artifact],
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
        updated_query_json: Output[Artifact],
        template_bundle: Output[Artifact],
        model_format: str = "of3",
        use_templates: bool = True,
        batch_msa_sa_email: str = "",
    ) -> NamedTuple(  # ty: ignore[invalid-type-form]
        "BatchMSALauncherOutputs",
        [("template_bundle_uri", str)],
    ):
        """Launch and monitor a peering-free Cloud Batch MSA job for OF3, Boltz-2, or ESMFold 2."""
        import json
        import logging
        import os
        import time
        import uuid
        from collections import namedtuple

        from google.cloud import storage

        from batch_runner._validation import (
            MSA_ALLOWED_QUERY_META_KEYS,
            sanitize_worker_metadata,
            validate_allowed_gcs_uri,
            validate_boltz2_query_schema,
            validate_esmfold2_query_schema,
            validate_of3_query_schema,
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

        logging.basicConfig(level=logging.INFO)
        t0 = time.time()

        _MAX_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB
        _MAX_QUERY_BYTES = 16 * 1024 * 1024  # 16 MiB
        _MAX_TEMPLATE_TAR_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
        _MAX_CORE_MSA_BLOBS = 64
        _MAX_CORE_MSA_TOTAL_BYTES = 256 * 1024 * 1024  # 256 MiB

        if model_format not in ("of3", "boltz2", "esmfold2"):
            raise ValueError(
                f"Unsupported model_format {model_format!r}; expected 'of3', 'boltz2', or 'esmfold2'."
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
                "Missing required Cloud Batch MSA launcher parameters: "
                + ", ".join(sorted(missing_params))
            )

        # Fail fast on GCP IDs, NFS mount path, options, read-ahead, and GCS bucket confinement.
        validate_gcp_identifiers(project, region, zone)
        ensure_readonly_nfs_mount_options(nfs_mount_options)
        build_nfs_tune_script(nfs_mount, nfs_read_ahead_kb)
        query_bucket_name, _ = parse_gcs_uri(query_json.uri)
        dst_bucket_name, _ = parse_gcs_uri(updated_query_json.uri)
        tpl_bucket_name, _ = parse_gcs_uri(template_bundle.uri)
        clean_cache_bucket = _validate_bucket_name(cache_bucket.strip())
        if (
            clean_cache_bucket != dst_bucket_name
            or tpl_bucket_name != dst_bucket_name
            or query_bucket_name != dst_bucket_name
        ):
            raise ValueError(
                f"Unauthorized bucket mismatch (cache_bucket={clean_cache_bucket!r}, "
                f"query_bucket={query_bucket_name!r}, template_bucket={tpl_bucket_name!r}); "
                f"all URIs must reside in pipeline artifact bucket {dst_bucket_name!r}."
            )

        task_dir_uri = updated_query_json.uri.rsplit("/", 1)[0]
        ext = ".yaml" if model_format == "boltz2" else ".json"
        updated_query_json.uri = f"{updated_query_json.uri}{ext}"
        template_bundle.uri = f"{template_bundle.uri}.tar"

        # Stage all Cloud Batch worker exchange files under batch_msa_jobs/{batch_job_id}/
        # so batch-msa-sa holds zero write/delete permissions on pipeline_runs/.
        batch_job_id = f"psp-msa-{model_format}-{uuid.uuid4().hex[:10]}"
        batch_exchange_dir_uri = f"gs://{dst_bucket_name}/batch_msa_jobs/{batch_job_id}"
        request_uri = f"{batch_exchange_dir_uri}/batch_request.json"
        response_uri = f"{batch_exchange_dir_uri}/batch_response.json"
        progress_uri = f"{batch_exchange_dir_uri}/batch_progress.jsonl"
        batch_output_query_uri = f"{batch_exchange_dir_uri}/batch_updated_query{ext}"
        staged_template_uri = (
            f"{batch_exchange_dir_uri}/template_bundle.tar"
            if (model_format == "of3" and use_templates)
            else ""
        )

        storage_client = storage.Client(project=project)

        def _upload_text(gcs_uri: str, text: str) -> None:
            bkt_name, blob_name = parse_gcs_uri(gcs_uri)
            storage_client.bucket(bkt_name).blob(blob_name).upload_from_string(
                text, content_type="application/json"
            )

        def _download_bounded_bytes(gcs_uri: str, *, max_bytes: int, label: str) -> bytes:
            bkt_name, blob_name = parse_gcs_uri(gcs_uri)
            blob_meta = storage_client.bucket(bkt_name).get_blob(blob_name)
            if blob_meta is None:
                raise FileNotFoundError(f"{label} not found in GCS: {gcs_uri}")
            size = getattr(blob_meta, "size", None)
            if isinstance(size, int) and size > max_bytes:
                raise ValueError(
                    f"{label} at {gcs_uri} ({size} bytes) exceeds safety limit ({max_bytes} bytes)."
                )
            gen = getattr(blob_meta, "generation", None)
            dl_kwargs: dict = {"start": 0, "end": max_bytes - 1}
            if isinstance(gen, int):
                dl_kwargs["if_generation_match"] = gen
            data = blob_meta.download_as_bytes(**dl_kwargs)
            if len(data) > max_bytes:
                raise ValueError(
                    f"{label} at {gcs_uri} ({len(data)} bytes) exceeds safety limit ({max_bytes} bytes)."
                )
            return data

        def _safe_delete_blob(blob_obj) -> None:
            delete_fn = getattr(blob_obj, "delete", None)
            if callable(delete_fn):
                try:
                    delete_fn()
                except Exception as exc:
                    logging.debug("Best-effort cleanup of staged blob failed: %s", exc)

        request_payload = {
            "schema_version": "1",
            "mode": "msa",
            "model_format": model_format,
            "query_gcs_uri": query_json.uri,
            "output_query_gcs_uri": batch_output_query_uri,
            "template_bundle_gcs_uri": staged_template_uri,
            "response_gcs_uri": response_uri,
            "progress_gcs_uri": progress_uri,
            "cache_bucket": clean_cache_bucket,
            "db_mount_path": "/mnt/ref-db",
            "db_paths": dict(ref_databases.metadata or {}),
            "use_templates": bool(use_templates),
        }
        _upload_text(request_uri, json.dumps(request_payload, indent=2))
        logging.info("Staged Cloud Batch MSA request at %s", request_uri)

        _, final_job = run_container_batch_job(
            project_id=project,
            region=region,
            zone=zone,
            job_id=batch_job_id,
            image_uri=worker_image,
            mode="msa",
            request_gcs_uri=request_uri,
            machine_type=machine_type,
            filestore_ip=filestore_ip,
            nfs_share=nfs_share,
            nfs_mount=nfs_mount,
            instance_template_url=instance_template_url,
            nfs_mount_options=nfs_mount_options,
            nfs_read_ahead_kb=nfs_read_ahead_kb,
            labels={"model": model_format},
            service_account_email=batch_msa_sa_email,
            parent_pipeline_job_id=extract_pipeline_job_id(updated_query_json.uri),
            progress_gcs_uri=progress_uri,
            storage_client=storage_client,
        )

        response = json.loads(
            _download_bounded_bytes(
                response_uri, max_bytes=_MAX_RESPONSE_BYTES, label="batch_response.json"
            ).decode("utf-8")
        )
        if not isinstance(response, dict):
            raise ValueError("batch_response.json must contain a JSON object.")
        resp_output_uri = response.get("output_query_gcs_uri")
        if resp_output_uri and str(resp_output_uri) != batch_output_query_uri:
            raise ValueError(
                "Unexpected output_query_gcs_uri in batch_response.json: "
                f"{resp_output_uri!r} != {batch_output_query_uri!r}"
            )
        output_bytes = _download_bounded_bytes(
            batch_output_query_uri,
            max_bytes=_MAX_QUERY_BYTES,
            label="batch_updated_query",
        )

        # Validate worker-produced query schema and embedded alignment URIs at the promotion
        # boundary, and promote any OF3 core-mode MSAs out of mutable batch_msa_jobs/ into
        # immutable pipeline_runs/ before writing updated_query_json.path.
        allowed_buckets = {dst_bucket_name}
        core_msa_prefix_uri = f"{batch_exchange_dir_uri}/core_msas/"
        promoted_core_msa_map: dict[str, str] = {}

        def _reject_mutable_scratch_uri(uri: str, label: str) -> None:
            _, obj_path = parse_gcs_uri(uri)
            if obj_path.startswith("batch_msa_jobs/"):
                raise ValueError(
                    f"Unpromoted mutable scratch {label} URI {uri!r} under batch_msa_jobs/ "
                    "is not permitted in final pipeline artifacts."
                )

        if model_format == "of3":
            parsed_query = json.loads(output_bytes.decode("utf-8"))
            validate_of3_query_schema(parsed_query)

            # Promote any core_msas/ blobs referenced by this job out of batch_msa_jobs/
            # into pipeline_runs/ so KFP-cached runs never depend on mutable scratch space.
            staged_core_prefix = f"batch_msa_jobs/{batch_job_id}/core_msas/"
            dst_core_prefix = f"{parse_gcs_uri(task_dir_uri)[1].rstrip('/')}/core_msas"
            dst_bucket_obj = storage_client.bucket(dst_bucket_name)
            core_blobs = list(dst_bucket_obj.list_blobs(prefix=staged_core_prefix))
            if len(core_blobs) > _MAX_CORE_MSA_BLOBS:
                raise ValueError(
                    f"Core MSA blob count ({len(core_blobs)}) exceeds safety limit ({_MAX_CORE_MSA_BLOBS})."
                )
            core_total_bytes = 0
            for cblob in core_blobs:
                rel = cblob.name[len(staged_core_prefix) :]
                if not rel or rel.endswith("/"):
                    continue
                if (
                    "\x00" in rel
                    or "\\" in rel
                    or rel.startswith("/")
                    or any(seg in ("", ".", "..") for seg in rel.split("/"))
                ):
                    raise ValueError(f"Unsafe relative core MSA path from worker: {cblob.name!r}")
                csize = getattr(cblob, "size", None)
                if not isinstance(csize, int) or csize <= 0:
                    continue
                core_total_bytes += csize
                if core_total_bytes > _MAX_CORE_MSA_TOTAL_BYTES:
                    raise ValueError(
                        f"Core MSA total size ({core_total_bytes} bytes) exceeds safety limit "
                        f"({_MAX_CORE_MSA_TOTAL_BYTES} bytes)."
                    )
                cgen = getattr(cblob, "generation", None)
                c_copy_kwargs = (
                    {"if_source_generation_match": cgen} if isinstance(cgen, int) else {}
                )
                dst_core_name = f"{dst_core_prefix}/{rel}"
                dst_bucket_obj.copy_blob(cblob, dst_bucket_obj, dst_core_name, **c_copy_kwargs)
                promoted_core_msa_map[f"gs://{dst_bucket_name}/{cblob.name}"] = (
                    f"gs://{dst_bucket_name}/{dst_core_name}"
                )
                _safe_delete_blob(cblob)

            def _validate_and_rewrite_of3_uri(raw_uri: str) -> str:
                cleaned = raw_uri.strip()
                if not cleaned.startswith("gs://"):
                    raise ValueError(
                        f"Local alignment path {cleaned!r} from worker is not permitted."
                    )
                validate_allowed_gcs_uri(cleaned, allowed_buckets)
                if cleaned in promoted_core_msa_map:
                    return promoted_core_msa_map[cleaned]
                if cleaned.startswith(core_msa_prefix_uri):
                    raise ValueError(
                        f"Worker referenced missing core MSA object {cleaned!r} under batch_msa_jobs/."
                    )
                _reject_mutable_scratch_uri(cleaned, "OpenFold 3 alignment")
                return cleaned

            rewrote_core_uris = False
            for q_entry in (parsed_query.get("queries") or {}).values():
                for chain in q_entry.get("chains") or []:
                    msa_paths = chain.get("main_msa_file_paths")
                    if msa_paths is not None:
                        if not isinstance(msa_paths, list) or any(
                            not isinstance(p, str) for p in msa_paths
                        ):
                            raise ValueError("main_msa_file_paths must be a list of strings.")
                        new_paths = [
                            _validate_and_rewrite_of3_uri(p) for p in msa_paths if p.strip()
                        ]
                        if new_paths != msa_paths:
                            chain["main_msa_file_paths"] = new_paths
                            rewrote_core_uris = True
                    tpl_path = chain.get("template_alignment_file_path")
                    if tpl_path is not None:
                        if not isinstance(tpl_path, str):
                            raise ValueError("template_alignment_file_path must be a string.")
                        if tpl_path.strip():
                            new_tpl = _validate_and_rewrite_of3_uri(tpl_path)
                            if new_tpl != tpl_path:
                                chain["template_alignment_file_path"] = new_tpl
                                rewrote_core_uris = True
            if rewrote_core_uris:
                output_bytes = json.dumps(parsed_query, indent=2).encode("utf-8")
        elif model_format == "boltz2":
            import yaml

            parsed_yaml = yaml.safe_load(output_bytes.decode("utf-8"))
            validate_boltz2_query_schema(parsed_yaml)
            for entry in parsed_yaml.get("sequences") or []:
                prot = entry.get("protein") if isinstance(entry, dict) else None
                if isinstance(prot, dict) and prot.get("msa") is not None:
                    msa_s = str(prot["msa"]).strip()
                    if msa_s and msa_s.lower() != "empty":
                        validate_allowed_gcs_uri(msa_s, allowed_buckets)
                        _reject_mutable_scratch_uri(msa_s, "Boltz-2 MSA")
        else:
            parsed_esm = json.loads(output_bytes.decode("utf-8"))
            validate_esmfold2_query_schema(parsed_esm)
            for entry in parsed_esm.get("sequences") or []:
                prot = entry.get("protein") if isinstance(entry, dict) else None
                if isinstance(prot, dict) and prot.get("msa") is not None:
                    msa_s = str(prot["msa"]).strip()
                    if msa_s and msa_s.lower() != "empty":
                        validate_allowed_gcs_uri(msa_s, allowed_buckets)
                        _reject_mutable_scratch_uri(msa_s, "ESMFold 2 MSA")

        out_parent = os.path.dirname(os.path.abspath(updated_query_json.path))
        if out_parent:
            os.makedirs(out_parent, exist_ok=True)
        with open(updated_query_json.path, "wb") as f:
            f.write(output_bytes)

        query_meta = sanitize_worker_metadata(
            response.get("query_metadata"), MSA_ALLOWED_QUERY_META_KEYS
        )
        query_meta.setdefault("category", "updated_query_json")
        batch_job_uid = str(getattr(final_job, "uid", "") or "").strip()
        batch_console_url = build_batch_console_url(project, region, batch_job_id)
        try:
            batch_logs_url = (
                build_batch_logs_explorer_url(project, batch_job_uid) if batch_job_uid else ""
            )
        except ValueError:
            batch_logs_url = ""
        query_meta["batch_job_id"] = batch_job_id
        query_meta["batch_job_uid"] = batch_job_uid
        query_meta["batch_console_url"] = batch_console_url
        query_meta["batch_logs_url"] = batch_logs_url
        for k, v in query_meta.items():
            updated_query_json.metadata[k] = v

        matched_count = int(response.get("matched_template_count", 0))
        template_bundle.metadata["matched_template_count"] = matched_count

        effective_template_uri = ""
        if model_format == "of3" and use_templates and matched_count > 0:
            resp_tpl_uri = response.get("template_bundle_gcs_uri")
            if resp_tpl_uri and str(resp_tpl_uri) != staged_template_uri:
                raise ValueError(
                    "Unexpected template_bundle_gcs_uri in batch_response.json: "
                    f"{resp_tpl_uri!r} != {staged_template_uri!r}"
                )
            src_tpl_bkt, src_tpl_name = parse_gcs_uri(staged_template_uri)
            dst_tpl_bkt, dst_tpl_name = parse_gcs_uri(template_bundle.uri)
            src_tpl_bucket_obj = storage_client.bucket(src_tpl_bkt)
            staged_tpl_blob = src_tpl_bucket_obj.get_blob(src_tpl_name)
            tpl_size = getattr(staged_tpl_blob, "size", None)
            if staged_tpl_blob is None or not isinstance(tpl_size, int) or tpl_size <= 0:
                raise RuntimeError(
                    f"Cloud Batch MSA job {batch_job_id} reported {matched_count} matched "
                    f"templates, but {staged_template_uri} is missing or empty."
                )
            if tpl_size > _MAX_TEMPLATE_TAR_BYTES:
                raise ValueError(
                    f"Staged template bundle {staged_template_uri} ({tpl_size} bytes) exceeds "
                    f"safety limit ({_MAX_TEMPLATE_TAR_BYTES} bytes)."
                )
            src_tpl_gen = getattr(staged_tpl_blob, "generation", None)
            copy_kwargs = (
                {"if_source_generation_match": src_tpl_gen} if isinstance(src_tpl_gen, int) else {}
            )
            src_tpl_bucket_obj.copy_blob(
                staged_tpl_blob,
                storage_client.bucket(dst_tpl_bkt),
                dst_tpl_name,
                **copy_kwargs,
            )
            _safe_delete_blob(staged_tpl_blob)
            effective_template_uri = template_bundle.uri

        logging.info(
            "Batch MSA launcher (%s) completed in %.1fs (matched_templates=%d, cache_hits=%s, cache_misses=%s)",
            model_format,
            time.time() - t0,
            matched_count,
            response.get("cache_hits"),
            response.get("cache_misses"),
        )

        outputs = namedtuple("BatchMSALauncherOutputs", ["template_bundle_uri"])
        return outputs(template_bundle_uri=effective_template_uri)

    return promote_kfp_executor_to_pid1(batch_msa_launcher)
