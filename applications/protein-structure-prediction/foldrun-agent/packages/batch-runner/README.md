# batch-runner

Shared Google Cloud Storage cache helpers and Cloud Batch worker runners for Protein Structure Prediction pipelines (AlphaFold 2, OpenFold 3, Boltz-2, and ESMFold 2).

Runtime modules under `batch_runner/` maintain Python 3.11–3.14 syntax compatibility so a single source tree runs cleanly across `foldrun-agent` and all four model component containers.
