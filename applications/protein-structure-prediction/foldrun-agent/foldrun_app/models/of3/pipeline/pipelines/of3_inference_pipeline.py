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

"""OpenFold3 Inference Pipeline with configurable FLEX_START scheduling.

3-step peering-free pipeline: ConfigureSeeds → MSA (Cloud Batch CPU) → ParallelFor[Predict(GPU, GCS)]

Each seed runs on its own GPU via ParallelFor. Within each seed,
OF3 generates num_diffusion_samples structures sequentially.
Default: 5 seeds x 5 samples = 25 structures (AF3 paper protocol).

Template support (use_templates=True, default):
    The Cloud Batch MSA step runs jackhmmer against pdb_seqres, writes per-chain
    template alignment files (.sto) to GCS, and bundles matched mmCIF structures
    into a GCS templates.tar archive. The GPU predict step stages the checkpoint,
    MSAs, and matched template CIFs from GCS into local ephemeral storage with zero
    VPC peering or NFS mounts.
    See: https://openfold-3.readthedocs.io/en/latest/template_how_to.html
"""

import os

from google_cloud_pipeline_components.v1.custom_job import create_custom_training_job_from_component
from kfp import dsl

from foldrun_app.core.msa_pipeline import create_batch_msa_launcher_component
from foldrun_app.core.pipeline_utils import get_configure_seeds_component, resolve_boot_disk_type

from .. import config
from ..components import predict_of3 as PredictOF3


def create_of3_inference_pipeline(strategy: str = "STANDARD"):
    """Factory function to create OF3 pipeline with specified strategy.

    Args:
        strategy: Scheduling strategy for GPU tasks ('STANDARD' or 'FLEX_START').
    """
    ConfigureSeedsOF3 = get_configure_seeds_component(config.BATCH_LAUNCHER_IMAGE)
    BatchMSALauncherOF3 = create_batch_msa_launcher_component(
        launcher_image=config.BATCH_LAUNCHER_IMAGE
    )

    @dsl.pipeline(
        name="openfold3-inference-pipeline",
        description="OpenFold3 structure prediction with configurable scheduling.",
    )
    def of3_inference_pipeline(
        query_json_path: str,
        project: str,
        region: str,
        params_gcs_path: str,
        num_model_seeds: int = 5,
        num_diffusion_samples: int = 5,
        use_templates: bool = True,
        base_seed: int = 42,
        use_cueq_triangle_kernels: bool = True,
    ):
        """OpenFold3 Inference Pipeline.

        ConfigureSeeds → MSA (Cloud Batch CPU) → ParallelFor[Predict(GPU, 1 seed each)]

        Template support:
            When use_templates=True (default), the Cloud Batch MSA step generates
            template alignment files (.sto) in GCS and bundles matched mmCIF structures
            into a GCS tarball. The predict step extracts those structures locally via
            a runner YAML, without requiring internet access or NFS mounts.
        """

        # Step 1: Generate seed configs for ParallelFor
        configure_seeds_task = ConfigureSeedsOF3(
            num_model_seeds=num_model_seeds,
            base_seed=base_seed,
        ).set_display_name("Configure OF3 Seeds")

        # Step 2: Peering-free Cloud Batch MSA pipeline
        db_metadata = {
            "uniref90": config.UNIREF90_PATH,
            "mgnify": config.MGNIFY_PATH,
            "pdb_seqres": config.PDB_SEQRES_PATH,
            "pdb_mmcif": config.PDB_MMCIF_PATH,
            "uniprot": config.UNIPROT_PATH,
            "rfam": os.environ.get("OF3_RFAM_PATH")
            or os.environ.get("RFAM_PATH")
            or config.RFAM_PATH,
            "rnacentral": os.environ.get("OF3_RNACENTRAL_PATH")
            or os.environ.get("RNACENTRAL_PATH")
            or config.RNACENTRAL_PATH,
        }

        # Import query JSON and reference database metadata
        query_json_import = dsl.importer(
            artifact_uri=query_json_path,
            artifact_class=dsl.Artifact,
            reimport=True,
        ).set_display_name("Query JSON")

        ref_databases_import = dsl.importer(
            artifact_uri=config.NFS_MOUNT_POINT,
            artifact_class=dsl.Dataset,
            reimport=False,
            metadata=db_metadata,
        ).set_display_name("Reference databases (OF3)")

        msa_task = BatchMSALauncherOF3(
            query_json=query_json_import.output,
            ref_databases=ref_databases_import.output,
            project=project,
            region=region,
            zone=config.GCP_ZONE,
            cache_bucket=config.GCS_BUCKET_NAME or "",
            worker_image=config.OPENFOLD3_COMPONENTS_IMAGE or "",
            machine_type=config.MSA_MACHINE_TYPE,
            instance_template_url=config.BATCH_INSTANCE_TEMPLATE_URL or "",
            filestore_ip=config.NFS_SERVER or "",
            nfs_share=config.NFS_PATH or "",
            nfs_mount=config.NFS_MOUNT_POINT,
            nfs_mount_options=config.NFS_MOUNT_OPTIONS,
            nfs_read_ahead_kb=config.NFS_READ_AHEAD_KB,
            model_format="of3",
            use_templates=use_templates,
            batch_msa_sa_email=config.BATCH_MSA_SA_EMAIL or "",
        ).set_display_name("OF3 MSA Pipeline")

        msa_task.set_retry(
            num_retries=2,
            backoff_duration="60s",
            backoff_factor=2.0,
        )

        # Step 3: Predict — ParallelFor over seeds, each on its own GPU (GCS-backed, peering-free)
        flex_wait_secs = config.DWS_MAX_WAIT_HOURS * 3600
        max_wait = f"{flex_wait_secs}s" if strategy == "FLEX_START" else "86400s"

        predict_machine_type = os.environ.get("PREDICT_MACHINE_TYPE", "a2-highgpu-1g")
        JobPredictOp = create_custom_training_job_from_component(
            PredictOF3,
            display_name="OF3 Predict",
            machine_type=predict_machine_type,
            boot_disk_type=resolve_boot_disk_type(predict_machine_type),
            accelerator_type=os.environ.get("PREDICT_ACCELERATOR_TYPE", "NVIDIA_TESLA_A100"),
            accelerator_count=int(os.environ.get("PREDICT_ACCELERATOR_COUNT", "1")),
            strategy=strategy,
            max_wait_duration=max_wait,
        )

        with dsl.ParallelFor(
            items=configure_seeds_task.outputs["seed_configs"], name="seed-predict"
        ) as seed_config:
            JobPredictOp(
                project=project,
                location=region,
                updated_query_json=msa_task.outputs["updated_query_json"],
                seed_value=seed_config.seed_value,  # type: ignore
                num_diffusion_samples=num_diffusion_samples,
                params_gcs_path=params_gcs_path,
                use_templates=use_templates,
                use_cueq_triangle_kernels=use_cueq_triangle_kernels,
                template_bundle_gcs_uri=msa_task.outputs["template_bundle_uri"],
                authorized_weights_bucket=config.GCS_DATABASES_BUCKET,
            ).set_retry(
                num_retries=2,
                backoff_duration="60s",
                backoff_factor=2.0,
            )

    return of3_inference_pipeline


# Default pipeline with STANDARD strategy (only pre-instantiated when launcher image is set)
of3_inference_pipeline = (
    create_of3_inference_pipeline("STANDARD") if config.BATCH_LAUNCHER_IMAGE else None
)
