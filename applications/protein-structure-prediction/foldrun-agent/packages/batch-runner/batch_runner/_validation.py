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

"""Shared path containment, GCS bucket allowlist, and JSON upload helpers for Batch runners.

Maintains Python 3.11-3.14 runtime compatibility with zero third-party dependencies
outside ``google-cloud-storage``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from typing import Any

from batch_runner.gcs_cache import parse_gcs_uri, upload_file_atomic

__all__ = [
    "AF2_ALLOWED_FEATURES_META_KEYS",
    "AF2_ALLOWED_MSAS_META_KEYS",
    "BOLTZ2_ALLOWED_PROTEIN_KEYS",
    "BOLTZ2_ALLOWED_SEQ_TYPES",
    "BOLTZ2_ALLOWED_TOP_LEVEL_KEYS",
    "ESMFOLD2_ALLOWED_PROTEIN_KEYS",
    "ESMFOLD2_ALLOWED_SEQ_TYPES",
    "ESMFOLD2_ALLOWED_TOP_LEVEL_KEYS",
    "MSA_ALLOWED_QUERY_META_KEYS",
    "OF3_ALLOWED_CHAIN_KEYS",
    "OF3_ALLOWED_QUERY_KEYS",
    "OF3_ALLOWED_TOP_LEVEL_KEYS",
    "OF3_QUERY_NAME_RE",
    "resolve_allowed_buckets",
    "resolve_db_path",
    "sanitize_worker_metadata",
    "upload_json",
    "validate_allowed_gcs_uri",
    "validate_boltz2_query_schema",
    "validate_db_mount_path",
    "validate_esmfold2_query_schema",
    "validate_of3_query_name",
    "validate_of3_query_schema",
    "validate_work_dir",
]

BOLTZ2_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"version", "sequences", "constraints", "properties"}
)
BOLTZ2_ALLOWED_SEQ_TYPES: frozenset[str] = frozenset(
    {"protein", "rna", "dna", "smiles", "ccd", "ligand"}
)
BOLTZ2_ALLOWED_PROTEIN_KEYS: frozenset[str] = frozenset(
    {"id", "sequence", "msa", "modifications", "cyclic"}
)
ESMFOLD2_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"name", "sequences"})
ESMFOLD2_ALLOWED_SEQ_TYPES: frozenset[str] = frozenset({"protein", "rna", "dna", "ligand"})
ESMFOLD2_ALLOWED_PROTEIN_KEYS: frozenset[str] = frozenset(
    {"id", "sequence", "msa", "modifications"}
)

MSA_ALLOWED_QUERY_META_KEYS: frozenset[str] = frozenset(
    {
        "category",
        "model_format",
        "msa_chains",
        "template_chains",
        "use_templates",
        "matched_template_count",
        "cache_hits",
        "cache_misses",
        "msa_sequences",
        "lazy_a3m_derivations",
    }
)
AF2_ALLOWED_FEATURES_META_KEYS: frozenset[str] = frozenset(
    {
        "category",
        "single_sequence_fallback",
        "msa_method",
        "final_dedup_msa_size",
        "total_number_templates",
    }
)
AF2_ALLOWED_MSAS_META_KEYS: frozenset[str] = frozenset(
    {
        "category",
        "uniref90",
        "mgnify",
        "bfd",
        "small_bfd",
        "uniref30",
        "uniprot",
        "pdb70",
        "pdb_seqres",
        "pdb_hits",
        "total_templates",
        "msa_size",
        "final_dedup_msa_size",
        "uniref90_hits",
        "mgnify_hits",
        "bfd_hits",
        "small_bfd_hits",
        "uniprot_hits",
        "template_hits",
    }
)

AF2_MSAS_META_KEY_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]{1,64}/)?"
    r"(?:uniref90_hits\.sto|mgnify_hits\.sto|bfd_uniref_hits\.a3m|"
    r"small_bfd_hits\.sto|pdb_hits\.(?:hhr|sto)|uniprot_hits\.sto)$"
)

OF3_QUERY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
OF3_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"queries", "seeds"})
OF3_ALLOWED_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "chains",
        "query_name",
        "use_msas",
        "use_paired_msas",
        "use_main_msas",
        "use_templates",
        "covalent_bonds",
    }
)
OF3_ALLOWED_CHAIN_KEYS: frozenset[str] = frozenset(
    {
        "molecule_type",
        "chain_ids",
        "sequence",
        "description",
        "smiles",
        "ccd_codes",
        "non_canonical_residues",
        "main_msa_file_paths",
        "template_alignment_file_path",
    }
)


def validate_boltz2_query_schema(query_data: Any) -> None:
    """Enforce a strict Boltz-2 YAML key allowlist (rejects ``templates`` and unknown fields)."""
    if not isinstance(query_data, dict):
        raise ValueError(
            f"Boltz-2 query YAML must be a top-level mapping, got {type(query_data).__name__}"
        )
    unknown_top = sorted(set(query_data.keys()) - BOLTZ2_ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unsupported top-level Boltz-2 YAML key(s): {unknown_top}. "
            f"Allowed keys: {sorted(BOLTZ2_ALLOWED_TOP_LEVEL_KEYS)}."
        )
    sequences = query_data.get("sequences")
    if sequences is not None:
        if not isinstance(sequences, list):
            raise ValueError(f"Boltz-2 'sequences' must be a list, got {type(sequences).__name__}")
        for idx, entry in enumerate(sequences):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"Boltz-2 sequences[{idx}] must be a mapping, got {type(entry).__name__}"
                )
            unknown_seq_types = sorted(set(entry.keys()) - BOLTZ2_ALLOWED_SEQ_TYPES)
            if unknown_seq_types:
                raise ValueError(
                    f"Unsupported Boltz-2 sequence entry key(s) in sequences[{idx}]: "
                    f"{unknown_seq_types}. Allowed keys: {sorted(BOLTZ2_ALLOWED_SEQ_TYPES)}."
                )
            prot = entry.get("protein")
            if prot is not None:
                if not isinstance(prot, dict):
                    raise ValueError(
                        f"Boltz-2 sequences[{idx}].protein must be a mapping, got {type(prot).__name__}"
                    )
                unknown_prot_keys = sorted(set(prot.keys()) - BOLTZ2_ALLOWED_PROTEIN_KEYS)
                if unknown_prot_keys:
                    raise ValueError(
                        f"Unsupported key(s) in Boltz-2 sequences[{idx}].protein: "
                        f"{unknown_prot_keys}. Allowed keys: {sorted(BOLTZ2_ALLOWED_PROTEIN_KEYS)}."
                    )


def validate_esmfold2_query_schema(query_data: Any) -> None:
    """Enforce a strict ESMFold 2 JSON key allowlist (rejects unknown top-level/protein fields)."""
    if not isinstance(query_data, dict):
        raise ValueError(f"ESMFold 2 query JSON must be an object, got {type(query_data).__name__}")
    unknown_top = sorted(set(query_data.keys()) - ESMFOLD2_ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unsupported top-level ESMFold 2 JSON key(s): {unknown_top}. "
            f"Allowed keys: {sorted(ESMFOLD2_ALLOWED_TOP_LEVEL_KEYS)}."
        )
    if (
        "name" in query_data
        and query_data["name"] is not None
        and not isinstance(query_data["name"], str)
    ):
        raise ValueError(
            f"ESMFold 2 'name' must be a string, got {type(query_data['name']).__name__}"
        )
    sequences = query_data.get("sequences")
    if sequences is not None:
        if not isinstance(sequences, list):
            raise ValueError(
                f"ESMFold 2 'sequences' must be a list, got {type(sequences).__name__}"
            )
        for idx, entry in enumerate(sequences):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"ESMFold 2 sequences[{idx}] must be an object, got {type(entry).__name__}"
                )
            unknown_seq_types = sorted(set(entry.keys()) - ESMFOLD2_ALLOWED_SEQ_TYPES)
            if unknown_seq_types:
                raise ValueError(
                    f"Unsupported ESMFold 2 sequence entry key(s) in sequences[{idx}]: "
                    f"{unknown_seq_types}. Allowed keys: {sorted(ESMFOLD2_ALLOWED_SEQ_TYPES)}."
                )
            prot = entry.get("protein")
            if prot is not None:
                if not isinstance(prot, dict):
                    raise ValueError(
                        f"ESMFold 2 sequences[{idx}].protein must be an object, got {type(prot).__name__}"
                    )
                unknown_prot_keys = sorted(set(prot.keys()) - ESMFOLD2_ALLOWED_PROTEIN_KEYS)
                if unknown_prot_keys:
                    raise ValueError(
                        f"Unsupported key(s) in ESMFold 2 sequences[{idx}].protein: "
                        f"{unknown_prot_keys}. Allowed keys: {sorted(ESMFOLD2_ALLOWED_PROTEIN_KEYS)}."
                    )


def sanitize_worker_metadata(
    raw: Any,
    allowed_keys: frozenset[str],
    *,
    key_pattern: re.Pattern[str] | None = None,
    max_str_len: int = 512,
    max_items: int = 128,
) -> dict[str, Any]:
    """Filter worker-supplied metadata to an explicit key and scalar-type allowlist.

    Prevents a compromised Cloud Batch worker from injecting spoofed Console/Logs
    URLs, job identifiers, or arbitrary nested objects into KFP artifact metadata.
    """
    if not isinstance(raw, dict):
        return {}
    sanitized: dict[str, Any] = {}
    for key, val in raw.items():
        if len(sanitized) >= max_items:
            break
        if not isinstance(key, str):
            continue
        if key not in allowed_keys and not (
            key_pattern is not None and key_pattern.fullmatch(key) and ".." not in key
        ):
            continue
        if isinstance(val, (bool, int, float)):
            sanitized[key] = val
        elif isinstance(val, str):
            cleaned = val.strip()
            if len(cleaned) <= max_str_len and "\x00" not in cleaned:
                sanitized[key] = cleaned
    return sanitized


def validate_of3_query_name(query_name: Any) -> str:
    """Validate an OpenFold 3 ``query_name`` key as a single safe path segment."""
    if (
        not isinstance(query_name, str)
        or not OF3_QUERY_NAME_RE.fullmatch(query_name)
        or ".." in query_name
    ):
        raise ValueError(
            f"Invalid OpenFold 3 query_name {query_name!r}: must match "
            "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ with no path separators or '..'."
        )
    return query_name


def validate_of3_query_schema(query_data: Any) -> None:
    """Enforce strict OpenFold 3 query_name and key allowlists (rejects unsupported path fields)."""
    if not isinstance(query_data, dict):
        raise ValueError(
            f"OpenFold 3 query JSON must be an object, got {type(query_data).__name__}"
        )
    unknown_top = sorted(set(query_data.keys()) - OF3_ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unsupported top-level OpenFold 3 JSON key(s): {unknown_top}. "
            f"Allowed keys: {sorted(OF3_ALLOWED_TOP_LEVEL_KEYS)}."
        )
    queries = query_data.get("queries")
    if queries is None:
        return
    if not isinstance(queries, dict):
        raise ValueError(f"OpenFold 3 'queries' must be an object, got {type(queries).__name__}")
    for query_name, query_entry in queries.items():
        validate_of3_query_name(query_name)
        if not isinstance(query_entry, dict):
            raise ValueError(
                f"OpenFold 3 queries[{query_name!r}] must be an object, got {type(query_entry).__name__}"
            )
        unknown_q_keys = sorted(set(query_entry.keys()) - OF3_ALLOWED_QUERY_KEYS)
        if unknown_q_keys:
            raise ValueError(
                f"Unsupported key(s) in OpenFold 3 queries[{query_name!r}]: {unknown_q_keys}. "
                f"Allowed keys: {sorted(OF3_ALLOWED_QUERY_KEYS)}."
            )
        if "query_name" in query_entry and query_entry["query_name"] is not None:
            inner_name = validate_of3_query_name(query_entry["query_name"])
            if inner_name != query_name:
                raise ValueError(
                    f"OpenFold 3 queries[{query_name!r}].query_name ({inner_name!r}) "
                    "must match the outer query key."
                )
        chains = query_entry.get("chains")
        if chains is None:
            continue
        if not isinstance(chains, list):
            raise ValueError(
                f"OpenFold 3 queries[{query_name!r}].chains must be a list, got {type(chains).__name__}"
            )
        for idx, chain in enumerate(chains):
            if not isinstance(chain, dict):
                raise ValueError(
                    f"OpenFold 3 queries[{query_name!r}].chains[{idx}] must be an object, "
                    f"got {type(chain).__name__}"
                )
            unknown_c_keys = sorted(set(chain.keys()) - OF3_ALLOWED_CHAIN_KEYS)
            if unknown_c_keys:
                raise ValueError(
                    f"Unsupported key(s) in OpenFold 3 queries[{query_name!r}].chains[{idx}]: "
                    f"{unknown_c_keys}. Allowed keys: {sorted(OF3_ALLOWED_CHAIN_KEYS)}."
                )


def resolve_allowed_buckets(
    cache_bucket: str,
    allowed_buckets: set[str] | None = None,
) -> tuple[str, set[str]]:
    """Validate ``cache_bucket`` and derive the effective allowed GCS bucket set."""
    cleaned_cache = str(cache_bucket or "").strip()
    if not cleaned_cache:
        raise ValueError("cache_bucket must be a non-empty bucket name")
    if allowed_buckets is not None:
        effective = {bkt.strip() for bkt in allowed_buckets if isinstance(bkt, str) and bkt.strip()}
        if not effective or cleaned_cache not in effective:
            raise ValueError(
                f"Unauthorized cache_bucket {cleaned_cache!r}; allowed buckets: {sorted(effective)}"
            )
        return cleaned_cache, effective
    return cleaned_cache, {cleaned_cache}


def validate_allowed_gcs_uri(uri: str, allowed_buckets: set[str]) -> tuple[str, str]:
    """Validate GCS URI syntax and enforce membership in ``allowed_buckets``."""
    bucket_name, blob_path = parse_gcs_uri(uri)
    if bucket_name not in allowed_buckets:
        raise ValueError(
            f"Unauthorized GCS bucket {bucket_name!r} in URI {uri!r}; "
            f"allowed buckets: {sorted(allowed_buckets)}"
        )
    return bucket_name, blob_path


def validate_db_mount_path(raw_path: Any) -> str:
    """Validate and canonicalize ``db_mount_path`` (absolute, non-root, no traversal/null bytes)."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError(f"Invalid db_mount_path: {raw_path!r}")
    cleaned = raw_path.strip()
    if not os.path.isabs(cleaned):
        raise ValueError(f"db_mount_path must be an absolute path: {raw_path!r}")
    if any(seg in (".", "..") for seg in cleaned.replace("\\", "/").split("/") if seg):
        raise ValueError(f"Path traversal not allowed in db_mount_path: {raw_path!r}")
    if os.path.normpath(cleaned) == "/":
        raise ValueError("db_mount_path cannot be filesystem root '/'")
    real_root = os.path.realpath(cleaned)
    if real_root == "/":
        raise ValueError(f"db_mount_path resolves to filesystem root '/': {raw_path!r}")
    return real_root


def validate_work_dir(raw_path: Any, default_dir: str) -> str:
    """Validate and canonicalize ``work_dir`` under an allowed temporary scratch root."""
    if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
        cleaned = default_dir
    elif not isinstance(raw_path, str) or "\x00" in raw_path:
        raise ValueError(f"Invalid work_dir: {raw_path!r}")
    else:
        cleaned = raw_path.strip()
    if not os.path.isabs(cleaned):
        raise ValueError(f"work_dir must be an absolute path: {raw_path!r}")
    if any(seg in (".", "..") for seg in cleaned.replace("\\", "/").split("/") if seg):
        raise ValueError(f"Path traversal not allowed in work_dir: {raw_path!r}")
    if os.path.normpath(cleaned) == "/":
        raise ValueError("work_dir cannot be filesystem root '/'")
    real_work = os.path.realpath(cleaned)
    allowed_roots = [
        os.path.realpath(tempfile.gettempdir()),
        os.path.realpath("/tmp"),
        os.path.realpath("/var/tmp"),
    ]
    extra_root = (os.getenv("BATCH_RUNNER_WORK_ROOT") or "").strip()
    if extra_root and os.path.isabs(extra_root) and os.path.realpath(extra_root) != "/":
        allowed_roots.append(os.path.realpath(extra_root))
    for root in allowed_roots:
        try:
            if os.path.commonpath([root, real_work]) == root:
                return real_work
        except ValueError:
            continue
    raise ValueError(
        f"work_dir {raw_path!r} must resolve under an allowed temporary scratch root "
        f"({sorted(set(allowed_roots))})"
    )


def resolve_db_path(db_mount_path: str, rel_path: Any, *, label: str = "") -> str:
    """Join ``db_mount_path`` and relative DB path while enforcing strict containment."""
    if not rel_path or not isinstance(rel_path, str):
        return ""
    suffix = f" for {label!r}" if label else ""
    if "\x00" in rel_path:
        raise ValueError(f"Null byte not allowed in database path{suffix}: {rel_path!r}")
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned:
        return ""
    if any(seg in (".", "..") for seg in cleaned.replace("\\", "/").split("/") if seg):
        raise ValueError(f"Path traversal not allowed in database path{suffix}: {rel_path!r}")
    real_root = os.path.realpath(db_mount_path)
    if real_root == "/":
        raise ValueError(f"db_mount_path cannot be '/': {db_mount_path!r}")
    real_target = os.path.realpath(os.path.join(real_root, cleaned))
    try:
        contained = (
            os.path.commonpath([real_root, real_target]) == real_root and real_target != real_root
        )
    except ValueError:
        contained = False
    if not contained:
        raise ValueError(
            f"Database path {rel_path!r}{suffix} escapes db_mount_path ({real_root!r}): {real_target!r}"
        )
    return real_target


def upload_json(
    payload: dict[str, Any],
    gcs_uri: str,
    local_path: str,
    *,
    storage_client: Any | None = None,
    if_not_exists: bool = False,
) -> bool:
    """Serialize ``payload`` to ``local_path`` and upload to ``gcs_uri``."""
    parent = os.path.dirname(os.path.abspath(local_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(local_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return upload_file_atomic(
        local_path,
        gcs_uri,
        client=storage_client,
        content_type="application/json",
        if_not_exists=if_not_exists,
    )
