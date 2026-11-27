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

"""WebDAV campaign seed and multi-file bundle staging with SHA-256 readback verification."""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from scicore.provenance import CapabilityUnavailable
from scicore.sciarchitect_bundle import _auto_shard_oversized_companion_files
from scicore.seed_validation import (
    WEBDAV_HARD_CEILING_BYTES,
    WEBDAV_MAX_PUT_BYTES,
    WEBDAV_MKCOL_OK,
    WEBDAV_PUT_OK,
    StatusRequest,
    _unavailable,
    _validate_safe_rel_path,
    _validate_safe_slug,
    build_seed_checksums_manifest,
    compute_campaign_seed_checksum,
)


def stage_seed_over_webdav(
    request: StatusRequest,
    *,
    hub_url: str,
    project_id: str,
    program_slug: str,
    validated_seed: dict[str, Any],
) -> dict[str, Any]:
    """Write a validated seed to ``<hub>/api/v1/projects/<id>/dav/.seed/<slug>/campaign-seed.json``.

    ``LIVE_OPERATIONAL``. Fails closed with
    :class:`CapabilityUnavailable` unless every step is confirmed: each MKCOL
    answers a status in :data:`WEBDAV_MKCOL_OK`, the PUT answers one in
    :data:`WEBDAV_PUT_OK`, and a GET of the written path returns JSON whose
    recomputed checksum and ``provenance.checksum`` both equal the seed's.
    A plain-text ``Conflict``/``Forbidden`` body, an HTML sign-in page, or a
    missing status is a failed write, whatever the transport's exit code.
    """
    pid = (project_id or "").strip()
    if not pid or not (program_slug or "").strip():
        raise ValueError(
            "stage_seed_over_webdav requires a project_id and a program_slug"
        )
    slug = _validate_safe_slug(program_slug, what="program_slug")
    enc_pid = urllib.parse.quote(pid, safe="")
    enc_slug = urllib.parse.quote(slug, safe="")
    expected = str((validated_seed.get("provenance") or {}).get("checksum") or "")
    if not expected:
        raise ValueError(
            "stage_seed_over_webdav takes a seed returned by validate_campaign_seed (no checksum)"
        )
    base = f"{hub_url.rstrip('/')}/api/v1/projects/{enc_pid}/dav"
    remedy = (
        f"Check that your Hub user can write to project {pid} over WebDAV "
        "(`oase-bridge status` and verify Hub WebDAV permissions); "
        "the controller must not be started until the seed is in place."
    )

    def refuse(
        step: str, url: str, status: int | None, body: str
    ) -> CapabilityUnavailable:
        shown = "no HTTP status" if status is None else f"HTTP {status}"
        return _unavailable(
            f"campaign seed not staged: {step} {url} returned {shown}: {body[:200]!r}",
            remedy,
            what="campaign seed staging",
        )

    serialized = (
        json.dumps(validated_seed, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    seed_raw_bytes = serialized.encode("utf-8")
    if len(seed_raw_bytes) > WEBDAV_HARD_CEILING_BYTES:
        raise _unavailable(
            f"campaign seed not staged: campaign-seed.json is {len(seed_raw_bytes)} bytes "
            f"(exceeds {WEBDAV_HARD_CEILING_BYTES}-byte WebDAV proxy ceiling)",
            "Build the seed with `build_seed_bundle_from_sciarchitect_run(...)` so bulky raw blobs "
            "live in sharded companion files under <= 2.0 MB per WebDAV PUT.",
            what="campaign seed staging",
        )

    for rel in (".seed/", f".seed/{enc_slug}/"):
        url = f"{base}/{rel}"
        status, body = request("MKCOL", url, {}, None)
        if status not in WEBDAV_MKCOL_OK:
            raise refuse("MKCOL", url, status, body)

    put_url = f"{base}/.seed/{enc_slug}/campaign-seed.json"
    put_status, body = request(
        "PUT", put_url, {"Content-Type": "application/json"}, serialized
    )
    if put_status not in WEBDAV_PUT_OK:
        raise refuse("PUT", put_url, put_status, body)

    get_status, body = request("GET", put_url, {}, None)
    if get_status is None or not 200 <= get_status < 300:
        raise refuse("read-back GET", put_url, get_status, body)
    try:
        readback = json.loads(body)
    except ValueError:
        raise refuse("read-back GET (not JSON)", put_url, get_status, body) from None
    got = (
        (readback.get("provenance") or {}).get("checksum")
        if isinstance(readback, dict)
        else None
    )
    recomputed = (
        compute_campaign_seed_checksum(readback) if isinstance(readback, dict) else None
    )
    if got != expected or recomputed != expected:
        raise _unavailable(
            f"campaign seed not staged: read-back of {put_url} has checksum {got!r} "
            f"(recomputed {recomputed!r}), expected {expected!r}",
            remedy,
            what="campaign seed staging",
        )
    return {
        "transport": "webdav",
        "container_path": f"/workspace/.seed/{slug}/campaign-seed.json",
        "dav_url": put_url,
        "checksum": expected,
        "seed_mode": validated_seed.get("seed_mode"),
        "stage_entry_point": validated_seed.get("stage_entry_point"),
        "put_http_status": put_status,
        "readback_checksum": recomputed,
    }


def stage_seed_bundle_over_webdav(
    request: StatusRequest,
    *,
    hub_url: str,
    project_id: str,
    program_slug: str,
    validated_seed: dict[str, Any],
    companion_files: Mapping[str, str | bytes | dict[str, Any] | list[Any]]
    | None = None,
    source_run_id: str | None = None,
) -> dict[str, Any]:
    """Stage ``campaign-seed.json``, all companion files, and ``CHECKSUMS.json`` (written LAST) over Hub WebDAV.

    Implements ``SEED-HANDOFF-CONTRACT.md`` §1 and ``SEED-SURFACE-DEFECTS.md`` §6:
    1. Creates ``/workspace/.seed/<slug>/`` and any required subdirectories via ``MKCOL``.
    2. Stages ``campaign-seed.json`` via ``PUT`` and verifies it by ``GET`` read-back and checksum recomputation.
    3. Stages every companion file in ``companion_files`` via ``PUT`` and verifies each by ``GET`` read-back
       (exact byte length + SHA-256 hex match).
    4. Computes ``CHECKSUMS.json`` over ``campaign-seed.json`` + all companion files and writes
       ``CHECKSUMS.json`` **last**, verifying ``CHECKSUMS.json`` by ``GET`` read-back.
       Any receiver seeing ``CHECKSUMS.json`` knows the bundle is complete and can verify every file before ingesting.
    """
    validated_raw_companions: dict[str, str | bytes | dict[str, Any] | list[Any]] = {}
    for rel_path, content in (companion_files or {}).items():
        raw_rel = str(rel_path).strip()
        if not raw_rel:
            continue
        clean_rel, _ = _validate_safe_rel_path(raw_rel)
        validated_raw_companions[clean_rel] = content

    primary = stage_seed_over_webdav(
        request,
        hub_url=hub_url,
        project_id=project_id,
        program_slug=program_slug,
        validated_seed=validated_seed,
    )
    slug = _validate_safe_slug(program_slug, what="program_slug")
    pid = (project_id or "").strip()
    enc_pid = urllib.parse.quote(pid, safe="")
    enc_slug = urllib.parse.quote(slug, safe="")
    base = f"{hub_url.rstrip('/')}/api/v1/projects/{enc_pid}/dav"
    remedy = (
        f"Check that your Hub user can write to project {pid} over WebDAV "
        "(`oase-bridge status` and verify Hub WebDAV permissions); "
        "CHECKSUMS.json is written only after every bundle file is verified."
    )

    def refuse(
        step: str, url: str, status: int | None, body: str
    ) -> CapabilityUnavailable:
        shown = "no HTTP status" if status is None else f"HTTP {status}"
        return _unavailable(
            f"seed bundle not staged: {step} {url} returned {shown}: {body[:200]!r}",
            remedy,
            what="seed bundle staging",
        )

    seed_serialized = (
        json.dumps(validated_seed, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    seed_raw_bytes = seed_serialized.encode("utf-8")
    staged_bytes_map: dict[str, bytes] = {
        "campaign-seed.json": seed_raw_bytes,
    }
    prepared_companions = _auto_shard_oversized_companion_files(
        validated_raw_companions,
        source_run_id=source_run_id
        or str(
            (validated_seed.get("provenance") or {}).get("source_run_id")
            or "unknown-run"
        ),
        max_bytes=WEBDAV_MAX_PUT_BYTES,
    )

    created_dirs = {".seed", f".seed/{enc_slug}"}
    companion_jobs: list[tuple[str, str, str, str, bytes, str]] = []
    for rel_path, content in sorted(prepared_companions.items()):
        clean_rel, encoded_rel = _validate_safe_rel_path(str(rel_path).strip())
        if clean_rel in ("campaign-seed.json", "CHECKSUMS.json"):
            continue
        encoded_parts = encoded_rel.split("/")
        if len(encoded_parts) > 1:
            accum = f".seed/{enc_slug}"
            for subdir in encoded_parts[:-1]:
                accum = f"{accum}/{subdir}"
                if accum not in created_dirs:
                    mk_url = f"{base}/{accum}/"
                    st, bd = request("MKCOL", mk_url, {}, None)
                    if st not in WEBDAV_MKCOL_OK:
                        raise refuse("MKCOL", mk_url, st, bd)
                    created_dirs.add(accum)

        if isinstance(content, (dict, list)):
            text_payload = (
                json.dumps(content, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            )
            ctype = "application/json"
        elif isinstance(content, bytes):
            text_payload = content.decode("utf-8")
            ctype = (
                "application/json"
                if clean_rel.endswith(".json")
                else "text/markdown; charset=utf-8"
            )
        else:
            text_payload = str(content)
            ctype = (
                "application/json"
                if clean_rel.endswith(".json")
                else "text/markdown; charset=utf-8"
            )

        expected_bytes = text_payload.encode("utf-8")
        if len(expected_bytes) > WEBDAV_HARD_CEILING_BYTES:
            raise _unavailable(
                f"seed bundle not staged: companion file {clean_rel!r} is {len(expected_bytes)} bytes "
                f"(exceeds {WEBDAV_HARD_CEILING_BYTES}-byte WebDAV proxy ceiling)",
                "Shard oversized companion artifacts below 2.0 MB before WebDAV staging.",
                what="seed bundle staging",
            )
        expected_sha = hashlib.sha256(expected_bytes).hexdigest()
        file_url = f"{base}/.seed/{enc_slug}/{encoded_rel}"
        companion_jobs.append(
            (clean_rel, file_url, ctype, text_payload, expected_bytes, expected_sha)
        )

    def _put_and_verify_companion(
        job: tuple[str, str, str, str, bytes, str],
    ) -> tuple[str, bytes]:
        clean_rel, file_url, ctype, text_payload, expected_bytes, expected_sha = job
        put_st, put_bd = request("PUT", file_url, {"Content-Type": ctype}, text_payload)
        if put_st not in WEBDAV_PUT_OK:
            raise refuse("PUT", file_url, put_st, put_bd)
        get_st, get_bd = request("GET", file_url, {}, None)
        if get_st is None or not 200 <= get_st < 300:
            raise refuse("read-back GET", file_url, get_st, get_bd)
        got_bytes = get_bd.encode("utf-8")
        got_sha = hashlib.sha256(got_bytes).hexdigest()
        if got_sha != expected_sha:
            raise _unavailable(
                f"seed bundle not staged: read-back of {file_url} has sha256 {got_sha!r}, expected {expected_sha!r}",
                remedy,
                what="seed bundle staging",
            )
        return clean_rel, expected_bytes

    if len(companion_jobs) <= 1:
        for job in companion_jobs:
            crel, cbytes = _put_and_verify_companion(job)
            staged_bytes_map[crel] = cbytes
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(companion_jobs))) as pool:
            futures = [
                pool.submit(_put_and_verify_companion, job) for job in companion_jobs
            ]
            first_err: BaseException | None = None
            for fut in futures:
                try:
                    crel, cbytes = fut.result()
                    staged_bytes_map[crel] = cbytes
                except BaseException as exc:
                    if first_err is None:
                        first_err = exc
            if first_err is not None:
                raise first_err

    run_id = (
        source_run_id
        or str(
            (validated_seed.get("provenance") or {}).get("source_run_id") or ""
        ).strip()
        or None
    )
    checksums_manifest = build_seed_checksums_manifest(
        staged_bytes_map, source_run_id=run_id
    )
    checksums_text = (
        json.dumps(checksums_manifest, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n"
    )
    checksums_expected_sha = hashlib.sha256(checksums_text.encode("utf-8")).hexdigest()
    checksums_url = f"{base}/.seed/{enc_slug}/CHECKSUMS.json"
    chk_put_st, chk_put_bd = request(
        "PUT", checksums_url, {"Content-Type": "application/json"}, checksums_text
    )
    if chk_put_st not in WEBDAV_PUT_OK:
        raise refuse("PUT CHECKSUMS.json", checksums_url, chk_put_st, chk_put_bd)
    chk_get_st, chk_get_bd = request("GET", checksums_url, {}, None)
    if chk_get_st is None or not 200 <= chk_get_st < 300:
        raise refuse(
            "read-back GET CHECKSUMS.json", checksums_url, chk_get_st, chk_get_bd
        )
    chk_got_sha = hashlib.sha256(chk_get_bd.encode("utf-8")).hexdigest()
    if chk_got_sha != checksums_expected_sha:
        raise _unavailable(
            f"seed bundle not staged: read-back of {checksums_url} has sha256 {chk_got_sha!r}, "
            f"expected {checksums_expected_sha!r}",
            remedy,
            what="seed bundle staging",
        )

    primary["bundle_dir"] = f"/workspace/.seed/{slug}/"
    primary["checksums_container_path"] = f"/workspace/.seed/{slug}/CHECKSUMS.json"
    primary["checksums_dav_url"] = checksums_url
    primary["checksums_sha256"] = checksums_expected_sha
    primary["manifest_digest"] = checksums_manifest["manifest_digest"]
    primary["file_count"] = checksums_manifest["file_count"]
    primary["files"] = checksums_manifest["files"]
    return primary
