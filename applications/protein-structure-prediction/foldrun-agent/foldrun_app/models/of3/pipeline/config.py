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
"""Config definitions for OF3 pipeline execution."""

import os

# Container image
OPENFOLD3_COMPONENTS_IMAGE = os.getenv("OPENFOLD3_COMPONENTS_IMAGE")

# NFS configuration (shared with AF2)
NFS_SERVER = os.getenv("NFS_SERVER")
NFS_PATH = os.getenv("NFS_PATH")
NFS_MOUNT_POINT = os.getenv("NFS_MOUNT_POINT", "/mnt/nfs/foldrun")

# OF3 model weights and CCD on NFS
OF3_PARAMS_PATH = os.getenv("OF3_PARAMS_PATH", "of3/params")
OF3_CCD_PATH = os.getenv("OF3_CCD_PATH", "of3/ccd")

# MSA machine type (CPU-only, same as AF2 data pipeline)
MSA_MACHINE_TYPE = os.getenv("MSA_MACHINE_TYPE", "n4-standard-8")

# Predict GPU hardware
PREDICT_MACHINE_TYPE = os.getenv("PREDICT_MACHINE_TYPE", "a2-highgpu-1g")
PREDICT_ACCELERATOR_TYPE = os.getenv("PREDICT_ACCELERATOR_TYPE", "NVIDIA_TESLA_A100")
PREDICT_ACCELERATOR_COUNT = int(os.getenv("PREDICT_ACCELERATOR_COUNT", "1"))

# DWS scheduling
DWS_MAX_WAIT_HOURS = int(os.getenv("DWS_MAX_WAIT_HOURS", "168"))  # 7 days default

# Shared database paths (relative to NFS mount point)
UNIREF90_PATH = os.getenv("UNIREF90_PATH", "uniref90/uniref90.fasta")
MGNIFY_PATH = os.getenv("MGNIFY_PATH", "mgnify/mgy_clusters_2022_05.fa")
PDB_SEQRES_PATH = os.getenv("PDB_SEQRES_PATH", "pdb_seqres/pdb_seqres.txt")
UNIPROT_PATH = os.getenv("UNIPROT_PATH", "uniprot/uniprot.fasta")

# Template structure database (shared with AF2, relative to NFS mount point)
# mmcif_files/ contains flat .cif files used for template featurization
PDB_MMCIF_PATH = os.getenv("PDB_MMCIF_PATH", "pdb_mmcif/mmcif_files")

# RNA database paths (OF3-specific, relative to NFS mount point; matches databases.yaml)
RFAM_PATH = os.getenv("OF3_RFAM_PATH") or os.getenv("RFAM_PATH") or "rfam/rfam.fasta"
RNACENTRAL_PATH = (
    os.getenv("OF3_RNACENTRAL_PATH")
    or os.getenv("RNACENTRAL_PATH")
    or "rnacentral/rnacentral.fasta"
)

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
