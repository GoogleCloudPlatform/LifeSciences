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

"""GCS cache helpers re-exported from ``batch_runner.gcs_cache``."""

from batch_runner.gcs_cache import (
    GCS_AF2_FEATURES_CACHE_PREFIX,
    GCS_OF3_RNA_CACHE_PREFIX,
    GCS_SHARED_MSA_CACHE_PREFIX,
    af2_features_cache_prefix,
    chain_sequence_hash,
    copy_blob,
    download_bounded_blob,
    download_bounded_uri,
    download_file,
    download_prefix,
    gcs_blob_exists,
    parse_gcs_uri,
    promote_staged_prefix_blobs,
    protein_msa_cache_uri,
    rna_msa_cache_uri,
    safe_delete_blob,
    safe_extract_tar,
    upload_file_atomic,
    upload_text_blob,
)

__all__ = [
    "GCS_AF2_FEATURES_CACHE_PREFIX",
    "GCS_OF3_RNA_CACHE_PREFIX",
    "GCS_SHARED_MSA_CACHE_PREFIX",
    "af2_features_cache_prefix",
    "chain_sequence_hash",
    "copy_blob",
    "download_bounded_blob",
    "download_bounded_uri",
    "download_file",
    "download_prefix",
    "gcs_blob_exists",
    "parse_gcs_uri",
    "promote_staged_prefix_blobs",
    "protein_msa_cache_uri",
    "rna_msa_cache_uri",
    "safe_delete_blob",
    "safe_extract_tar",
    "upload_file_atomic",
    "upload_text_blob",
]
