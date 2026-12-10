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

"""Shared GCS cache utilities and Cloud Batch worker runners for Protein Structure Prediction."""

from __future__ import annotations

from batch_runner.af2_runner import (
    compute_af2_feature_cache_key,
    parse_fasta_sequences,
    run_af2_request,
)
from batch_runner.gcs_cache import (
    GCS_AF2_FEATURES_CACHE_PREFIX,
    GCS_OF3_RNA_CACHE_PREFIX,
    GCS_SHARED_MSA_CACHE_PREFIX,
    af2_features_cache_prefix,
    chain_sequence_hash,
    copy_blob,
    download_file,
    download_prefix,
    gcs_blob_exists,
    parse_gcs_uri,
    protein_msa_cache_uri,
    rna_msa_cache_uri,
    safe_extract_tar,
    upload_file_atomic,
)
from batch_runner.msa_runner import (
    MAX_COMBINED_A3M_SEQS,
    build_combined_a3m,
    build_templates_tar,
    extract_matched_pdb_ids,
    resolve_hmmer_cpus,
    run_msa_request,
    sto_to_a3m_rows,
)
from batch_runner.progress import (
    ProgressReporter,
    ProgressStreamReader,
    format_progress_event,
)

__all__ = [
    "GCS_AF2_FEATURES_CACHE_PREFIX",
    "GCS_OF3_RNA_CACHE_PREFIX",
    "GCS_SHARED_MSA_CACHE_PREFIX",
    "MAX_COMBINED_A3M_SEQS",
    "ProgressReporter",
    "ProgressStreamReader",
    "af2_features_cache_prefix",
    "build_combined_a3m",
    "build_templates_tar",
    "chain_sequence_hash",
    "compute_af2_feature_cache_key",
    "copy_blob",
    "download_file",
    "download_prefix",
    "extract_matched_pdb_ids",
    "format_progress_event",
    "gcs_blob_exists",
    "parse_fasta_sequences",
    "parse_gcs_uri",
    "protein_msa_cache_uri",
    "resolve_hmmer_cpus",
    "rna_msa_cache_uri",
    "run_af2_request",
    "run_msa_request",
    "safe_extract_tar",
    "sto_to_a3m_rows",
    "upload_file_atomic",
]
