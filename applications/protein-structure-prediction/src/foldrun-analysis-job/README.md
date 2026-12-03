# Protein Structure Unified Analysis Job — Cloud Run Job

Parallel prediction analysis service supporting AlphaFold2, Boltz-2, and OpenFold3 models.

## Overview

This service consolidates prediction post-processing, scoring metrics, quality breakdowns, static plots (pLDDT, PDE error, ipTM matrices), and Gemini expert evaluation into a single, unified post-prediction Post-Processing step.

Post-processing execution is performed asynchronously and concurrently (up to 25 parallel tasks per prediction run).

## Features

- **Unified Post-Processing Entrypoint**: Auto-detects or routes explicitly via the `MODEL_TYPE` environment variable.
- **Model-Specific Calculations**:
  - **AlphaFold2**: Aggregates pickle outputs, calculates standard pLDDT Stats/PAE stats.
  - **Boltz-2**: Parses atomic-level CIF details directly from B-factors, Remaps string index entities to letters, handles PDEs and affinity predictions.
  - **OpenFold3**: Post-processes JSON confidences and PDE heatmaps.
- **Gemini Expert Review**: Deep Gemini expert insight generation tailormade per architecture.
- **Consolidation**: Final task combines individual posts into a single structured post-run report (`summary.json`).

## Deployment

Deployed via the root [`../../cloudbuild.yaml`](../../cloudbuild.yaml) and [`../../scripts/ci/`](../../scripts/ci/). `deploy.sh` is a thin wrapper around [`../../deploy-all.sh`](../../deploy-all.sh) (`--steps build --build-target analysis`) that preserves the Terraform-provisioned Cloud Run Job settings and forwards flags such as `--worker-pool`, `--runner=local`, or `--image-tag`:

```bash
./deploy.sh
```

See [`../../docs/ci-cd.md`](../../docs/ci-cd.md) for adapting builds to GitHub Actions, GitLab CI, or other CI/CD runners.

## Environment Variables

| Variable | Description | Required | Default |
| --- | --- | --- | --- |
| `GCS_BUCKET` | Storage bucket name | Yes | — |
| `GOOGLE_CLOUD_PROJECT` | Google Cloud project ID | Yes | — |
| `GOOGLE_CLOUD_LOCATION` | Gemini model endpoint location | No | `global` |
| `GOOGLE_GENAI_USE_ENTERPRISE` | Enables enterprise Vertex AI Gemini authentication (`1`) | Yes | `1` |
| `PIPELINE_JOB_LOCATION` | GCP region of pipeline jobs | Yes | `us-central1` |
| `ANALYSIS_PATH` | GCS location of analysis files | Yes | — |
| `MODEL_TYPE` | Target model: `af2`, `af3`, `boltz2`, `esmfold2`, `of3` | No | (Auto-detected) |
| `GEMINI_MODEL` | Model tier used for expert insights | No | `gemini-4-argon` |
