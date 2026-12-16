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

"""Model-agnostic KFP pipeline compilation utilities."""

import importlib
import logging
import os
import re
import sys
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, NamedTuple

from batch_runner.batch_launcher import (
    DEFAULT_HYPERDISK_DEVICE_NAME,
    DEFAULT_HYPERDISK_MOUNT_PATH,
    DEFAULT_HYPERDISK_READ_AHEAD_KB,
    PINNED_FALLBACK_PYTHON_IMAGE,
    resolve_launcher_image,
)
from foldrun_app.core.hardware import resolve_boot_disk_type

logger = logging.getLogger(__name__)

__all__ = [
    "PIPELINE_COMPILE_LOCK",
    "SharedPipelineEnv",
    "compile_pipeline",
    "get_configure_seeds_component",
    "load_kfp_inference_pipeline",
    "load_shared_pipeline_env",
    "model_pipeline_load_context",
    "resolve_boot_disk_type",
]


@dataclass(frozen=True)
class SharedPipelineEnv:
    """Typed snapshot of shared KFP pipeline compilation environment variables."""

    hyperdisk_ml_disk_name: str
    hyperdisk_device_name: str
    hyperdisk_mount_point: str
    hyperdisk_read_ahead_kb: int
    gcs_bucket_name: str
    gcs_databases_bucket: str
    gcp_zone: str
    batch_launcher_image: str
    batch_msa_sa_email: str
    batch_instance_template_url: str
    dws_max_wait_hours: int
    msa_machine_type: str
    predict_machine_type: str
    predict_accelerator_type: str
    predict_accelerator_count: int
    uniref90_path: str
    mgnify_path: str
    pdb_seqres_path: str
    uniprot_path: str


def load_shared_pipeline_env() -> SharedPipelineEnv:
    """Read shared Hyperdisk ML, Cloud Batch, GCS, DWS, and DB path env vars fresh on each call."""
    gcs_bucket = (os.getenv("GCS_BUCKET_NAME") or "").strip()
    return SharedPipelineEnv(
        hyperdisk_ml_disk_name=(os.getenv("HYPERDISK_ML_DISK_NAME") or "").strip(),
        hyperdisk_device_name=os.getenv(
            "HYPERDISK_DEVICE_NAME", DEFAULT_HYPERDISK_DEVICE_NAME
        ).strip(),
        hyperdisk_mount_point=(os.getenv("HYPERDISK_MOUNT_POINT") or "").strip()
        or DEFAULT_HYPERDISK_MOUNT_PATH,
        hyperdisk_read_ahead_kb=int(
            (os.getenv("HYPERDISK_READ_AHEAD_KB") or "").strip()
            or str(DEFAULT_HYPERDISK_READ_AHEAD_KB)
        ),
        gcs_bucket_name=gcs_bucket,
        gcs_databases_bucket=(os.getenv("GCS_DATABASES_BUCKET") or "").strip() or gcs_bucket,
        gcp_zone=(os.getenv("GCP_ZONE") or "").strip() or "us-central1-a",
        batch_launcher_image=(os.getenv("BATCH_LAUNCHER_IMAGE") or "").strip(),
        batch_msa_sa_email=(os.getenv("BATCH_MSA_SA_EMAIL") or "").strip(),
        batch_instance_template_url=(os.getenv("BATCH_INSTANCE_TEMPLATE_URL") or "").strip(),
        dws_max_wait_hours=int(os.getenv("DWS_MAX_WAIT_HOURS", "168")),
        msa_machine_type=os.getenv("MSA_MACHINE_TYPE", "n4-standard-8"),
        predict_machine_type=os.getenv("PREDICT_MACHINE_TYPE", "a2-highgpu-1g"),
        predict_accelerator_type=os.getenv("PREDICT_ACCELERATOR_TYPE", "NVIDIA_TESLA_A100"),
        predict_accelerator_count=int(os.getenv("PREDICT_ACCELERATOR_COUNT", "1")),
        uniref90_path=os.getenv("UNIREF90_PATH", "uniref90/uniref90.fasta"),
        mgnify_path=os.getenv("MGNIFY_PATH", "mgnify/mgy_clusters_2022_05.fa"),
        pdb_seqres_path=os.getenv("PDB_SEQRES_PATH", "pdb_seqres/pdb_seqres.txt"),
        uniprot_path=os.getenv("UNIPROT_PATH", "uniprot/uniprot.fasta"),
    )


# Process-wide lock for thread-safe pipeline compilation to prevent
# concurrent compilations from racing on os.environ or sys.modules["config"]
PIPELINE_COMPILE_LOCK = threading.RLock()


@contextmanager
def model_pipeline_load_context(
    pkg_prefix: str,
    vertex_pipeline_dir: str,
    pipeline_module_name: str,
) -> Generator[object]:
    """Thread-safely reload a model's pipeline config, components, and pipeline module in-place.

    Keeps ``sys.modules[f"{pkg_prefix}.config"]`` and package attributes consistent
    (so ``importlib.reload`` and attribute lookups never see stale module objects)
    while binding bare ``config`` for vendored component decorators during load.
    """
    abs_pipeline_dir = os.path.abspath(vertex_pipeline_dir)
    with PIPELINE_COMPILE_LOCK:
        had_pipeline_dir = abs_pipeline_dir in sys.path
        while abs_pipeline_dir in sys.path:
            sys.path.remove(abs_pipeline_dir)
        sys.path.insert(0, abs_pipeline_dir)

        try:
            parent_pkg = importlib.import_module(pkg_prefix)
            cfg_mod_name = f"{pkg_prefix}.config"
            if cfg_mod_name in sys.modules and sys.modules[cfg_mod_name] is not None:
                cfg_mod = importlib.reload(sys.modules[cfg_mod_name])
            else:
                cfg_mod = importlib.import_module(cfg_mod_name)
            parent_pkg.config = cfg_mod
            sys.modules["config"] = cfg_mod

            comp_prefix = f"{pkg_prefix}.components."
            for mod_name in sorted(sys.modules):
                if (
                    mod_name.startswith(comp_prefix)
                    and not mod_name.endswith(".alphafold_utils")
                    and sys.modules.get(mod_name) is not None
                ):
                    importlib.reload(sys.modules[mod_name])

            comp_init_name = f"{pkg_prefix}.components"
            if comp_init_name in sys.modules and sys.modules[comp_init_name] is not None:
                comp_pkg = importlib.reload(sys.modules[comp_init_name])
                parent_pkg.components = comp_pkg

            pipe_full_name = f"{pkg_prefix}.pipelines.{pipeline_module_name}"
            if pipe_full_name in sys.modules and sys.modules[pipe_full_name] is not None:
                pipe_mod = importlib.reload(sys.modules[pipe_full_name])
            else:
                pipe_mod = importlib.import_module(pipe_full_name)

            yield pipe_mod
        finally:
            if not had_pipeline_dir:
                while abs_pipeline_dir in sys.path:
                    sys.path.remove(abs_pipeline_dir)
            sys.modules.pop("config", None)


def compile_pipeline(
    pipeline_function, output_path: str | None = None, pipeline_name: str = "alphafold-pipeline"
) -> str:
    """
    Compile KFP pipeline.

    Args:
        pipeline_function: Pipeline function to compile
        output_path: Output path for compiled pipeline (optional)
        pipeline_name: Pipeline name

    Returns:
        Path to compiled pipeline JSON
    """
    from kfp import compiler

    if output_path is None:
        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", pipeline_name).strip("_") or "pipeline"
        with tempfile.NamedTemporaryFile(
            prefix=f"{safe_name}_", suffix=".json", delete=False
        ) as tmp_file:
            output_path = tmp_file.name

    with PIPELINE_COMPILE_LOCK:
        compiler.Compiler().compile(pipeline_func=pipeline_function, package_path=output_path)

    logger.info(f"Compiled pipeline to {output_path}")
    return output_path


def load_kfp_inference_pipeline(
    *,
    pkg_prefix: str,
    vertex_pipeline_dir: str,
    pipeline_module_name: str,
    factory_attr: str,
    enable_flex_start: bool = False,
    model_label: str = "KFP",
):
    """Reload a vendored KFP pipeline package under lock and invoke its pipeline factory."""
    with model_pipeline_load_context(
        pkg_prefix=pkg_prefix,
        vertex_pipeline_dir=vertex_pipeline_dir,
        pipeline_module_name=pipeline_module_name,
    ) as pipe_mod:
        strategy = "FLEX_START" if enable_flex_start else "STANDARD"
        logger.info(f"Loading {model_label} inference pipeline with {strategy} scheduling")
        factory = getattr(pipe_mod, factory_attr)
        return factory(strategy=strategy)


_PINNED_FALLBACK_PYTHON_IMAGE = PINNED_FALLBACK_PYTHON_IMAGE
_CONFIGURE_SEEDS_COMPONENTS: dict[tuple[str, bool], Any] = {}


def get_configure_seeds_component(
    base_image: str | None = None,
    install_kfp_package: bool | None = None,
    *,
    allow_unpinned_fallback: bool = False,
):
    """Return the shared KFP ``configure_seeds`` component used by OF3, Boltz-2, and ESMFold 2.

    Fails closed when ``BATCH_LAUNCHER_IMAGE`` / ``base_image`` is empty unless
    ``allow_unpinned_fallback=True`` is passed explicitly.
    """
    with PIPELINE_COMPILE_LOCK:
        raw_img = base_image if base_image is not None else os.getenv("BATCH_LAUNCHER_IMAGE", "")
        img, install_kfp, _ = resolve_launcher_image(
            raw_img,
            install_kfp_package=install_kfp_package,
            allow_unpinned_fallback=allow_unpinned_fallback,
            context_label="configure_seeds",
        )
        cache_key = (img, install_kfp)
        if cache_key in _CONFIGURE_SEEDS_COMPONENTS:
            return _CONFIGURE_SEEDS_COMPONENTS[cache_key]

        from kfp import dsl

        @dsl.component(base_image=img, install_kfp_package=install_kfp)
        def configure_seeds(
            num_model_seeds: int,
            base_seed: int,
        ) -> NamedTuple(  # ty: ignore[invalid-type-form]
            "ConfigureSeedsOutputs",
            [
                ("seed_configs", list),
            ],
        ):
            """Generate seed configs for ParallelFor from ``base_seed``."""
            import random
            from collections import namedtuple

            random.seed(base_seed)
            seeds = [random.randint(0, 2**32 - 1) for _ in range(num_model_seeds)]
            seed_configs = [{"seed_value": s} for s in seeds]

            output = namedtuple("ConfigureSeedsOutputs", ["seed_configs"])
            return output(seed_configs)

        _CONFIGURE_SEEDS_COMPONENTS[cache_key] = configure_seeds
        return configure_seeds
