# Copyright 2021 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the 'License');
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Config definitions for pipeline execution."""

import os

NFS_SERVER = os.getenv("NFS_SERVER")
NFS_PATH = os.getenv("NFS_PATH")
NFS_MOUNT_POINT = os.getenv("NFS_MOUNT_POINT", "/mnt/nfs/foldrun")

MODEL_PARAMS_GCS_LOCATION = os.getenv("MODEL_PARAMS_GCS_LOCATION")

UNIREF90_PATH = os.getenv("UNIREF90_PATH", "uniref90/uniref90.fasta")
MGNIFY_PATH = os.getenv("MGNIFY_PATH", "mgnify/mgy_clusters_2022_05.fa")
BFD_PATH = os.getenv("BFD_PATH", "bfd/bfd_metaclust_clu_complete_id30_c90_final_seq.sorted_opt")
SMALL_BFD_PATH = os.getenv("SMALL_BFD_PATH", "small_bfd/bfd-first_non_consensus_sequences.fasta")

UNIREF30_PATH = os.getenv("UNIREF30_PATH", "uniref30/UniRef30_2021_03")

UNIPROT_PATH = os.getenv("UNIPROT_PATH", "uniprot/uniprot.fasta")
PDB70_PATH = os.getenv("PDB70_PATH", "pdb70/pdb70")
PDB_MMCIF_PATH = os.getenv("PDB_MMCIF_PATH", "pdb_mmcif/mmcif_files")
PDB_OBSOLETE_PATH = os.getenv("PDB_OBSOLETE_PATH", "pdb_mmcif/obsolete.dat")
PDB_SEQRES_PATH = os.getenv("PDB_SEQRES_PATH", "pdb_seqres/pdb_seqres.txt")

UNIREF_MAX_HITS = int(os.getenv("UNIREF_MAX_HITS", "10000"))
MGNIFY_MAX_HITS = int(os.getenv("MGNIFY_MAX_HITS", "501"))

# MMseqs2 database paths (created by download_database tool alongside FASTA files)
UNIREF90_MMSEQS_PATH = os.getenv("UNIREF90_MMSEQS_PATH", "uniref90/uniref90_mmseqs")
MGNIFY_MMSEQS_PATH = os.getenv("MGNIFY_MMSEQS_PATH", "mgnify/mgnify_mmseqs")
SMALL_BFD_MMSEQS_PATH = os.getenv("SMALL_BFD_MMSEQS_PATH", "small_bfd/small_bfd_mmseqs")

# Machine type for MMseqs2 GPU data pipeline
MMSEQS2_DATA_PIPELINE_MACHINE_TYPE = os.getenv(
    "MMSEQS2_DATA_PIPELINE_MACHINE_TYPE", "g2-standard-12"
)
MMSEQS2_ACCELERATOR_TYPE = os.getenv("MMSEQS2_ACCELERATOR_TYPE", "NVIDIA_L4")
MMSEQS2_ACCELERATOR_COUNT = int(os.getenv("MMSEQS2_ACCELERATOR_COUNT", "1"))

DATA_PIPELINE_MACHINE_TYPE = os.getenv("DATA_PIPELINE_MACHINE_TYPE", "n4-standard-8")
JACKHMMER_MACHINE_TYPE = os.getenv("JACKHMMER_MACHINE_TYPE", "n4-highcpu-8")
HHSEARCH_MACHINE_TYPE = os.getenv("HHSEARCH_MACHINE_TYPE", "n4-standard-8")
HMMSEARCH_MACHINE_TYPE = os.getenv("HMMSEARCH_MACHINE_TYPE", "n4-standard-8")
HHBLITS_MACHINE_TYPE = os.getenv("HHBLITS_MACHINE_TYPE", "n4-standard-8")

ALPHAFOLD_COMPONENTS_IMAGE = os.getenv("ALPHAFOLD_COMPONENTS_IMAGE")

PARALLELISM = int(os.getenv("PARALLELISM", 5))

# DWS max wait per GPU task, in hours. Converted to seconds at pipeline compile time.
# FLEX_START uses this value; STANDARD uses 24h (hardcoded minimum).
DWS_MAX_WAIT_HOURS = int(os.getenv("DWS_MAX_WAIT_HOURS", "168"))  # 7 days default

XLA_PYTHON_CLIENT_MEM_FRACTION = os.getenv("XLA_PYTHON_CLIENT_MEM_FRACTION", "4.0")
TF_FORCE_UNIFIED_MEMORY = os.getenv("TF_FORCE_UNIFIED_MEMORY", "1")

# Peering-free Cloud Batch & GCS execution configuration
STORAGE_BACKEND = ((os.getenv("STORAGE_BACKEND") or "").strip() or "nfs").lower()
GCS_BUCKET_NAME = (os.getenv("GCS_BUCKET_NAME") or "").strip()
GCS_DATABASES_BUCKET = (os.getenv("GCS_DATABASES_BUCKET") or "").strip() or GCS_BUCKET_NAME
GCP_ZONE = (os.getenv("GCP_ZONE") or "").strip() or "us-central1-a"
NFS_MOUNT_OPTIONS = (
    os.getenv("NFS_MOUNT_OPTIONS") or ""
).strip() or "vers=3,nconnect=7,rsize=1048576,wsize=524288,hard,timeo=600,retrans=3"
NFS_READ_AHEAD_KB = int((os.getenv("NFS_READ_AHEAD_KB") or "").strip() or "15360")
BATCH_LAUNCHER_IMAGE = (os.getenv("BATCH_LAUNCHER_IMAGE") or "").strip()
BATCH_MSA_SA_EMAIL = (os.getenv("BATCH_MSA_SA_EMAIL") or "").strip()
BATCH_INSTANCE_TEMPLATE_URL = (os.getenv("BATCH_INSTANCE_TEMPLATE_URL") or "").strip()
