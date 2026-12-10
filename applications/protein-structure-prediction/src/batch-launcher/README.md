# Protein Structure Prediction Batch Launcher Container (`batch-launcher`)

Lightweight, air-gapped Python 3.13 slim container used by lightweight Gemini Platform Pipelines (KFP v2) components (`BatchMSALauncherOp`, `BatchDataPipelineOp`, `configure_seeds`, and `configure_run`) with `install_kfp_package=False`.

## Dependency Management

1. Direct dependencies are declared in [`requirements.in`](./requirements.in) (`kfp`, `google-cloud-batch`, `google-cloud-compute`, `google-cloud-storage`, `google-cloud-logging`, `pyyaml`, `pip`).
2. [`requirements.lock`](./requirements.lock) pins all direct and transitive dependencies with SHA-256 hashes targeting Python 3.13 on Debian (`x86_64-manylinux_2_36`).
3. [`Dockerfile`](./Dockerfile) installs packages via `pip install --no-cache-dir --require-hashes` and runs as non-root `appuser`.

## Regenerating `requirements.lock`

Delete the existing lockfile and recompile from the `applications/protein-structure-prediction/` directory:

```bash
rm -f src/batch-launcher/requirements.lock
uv pip compile src/batch-launcher/requirements.in \
  --python-version 3.13 \
  --python-platform x86_64-manylinux_2_36 \
  --generate-hashes \
  --output-file src/batch-launcher/requirements.lock
```

## Building Locally

Run from `applications/protein-structure-prediction/`:

```bash
docker build -t batch-launcher:local -f src/batch-launcher/Dockerfile .
```
