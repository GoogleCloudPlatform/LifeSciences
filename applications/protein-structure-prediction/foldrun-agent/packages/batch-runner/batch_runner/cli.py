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

"""Command-line entrypoint executed by Cloud Batch worker containers.

Invocation:
    python3 -m batch_runner.cli --mode <msa|af2> --request-gcs-uri gs://...

Maintains Python 3.11-3.14 runtime compatibility.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from typing import Any

from batch_runner._validation import validate_allowed_gcs_uri
from batch_runner.af2_runner import run_af2_request
from batch_runner.gcs_cache import download_file, parse_gcs_uri
from batch_runner.msa_runner import run_msa_request
from batch_runner.progress import ProgressReporter

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch_runner.cli",
        description="Execute a Protein Structure Prediction Cloud Batch MSA or AlphaFold 2 data pipeline request.",
    )
    parser.add_argument(
        "--mode",
        choices=("msa", "af2"),
        required=True,
        help="Execution mode: 'msa' (OF3/Boltz-2/ESMFold 2) or 'af2' (AlphaFold 2 data pipeline).",
    )
    parser.add_argument(
        "--request-gcs-uri",
        required=True,
        help="GCS URI (gs://...) pointing to the batch_request.json payload.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Download ``batch_request.json`` from GCS, dispatch execution, and exit 0/1."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = _build_parser().parse_args(argv)
    t0 = time.time()

    request: Any = None
    reporter: ProgressReporter | None = None
    try:
        req_bucket, _ = parse_gcs_uri(args.request_gcs_uri)
        trusted_buckets = {req_bucket}

        with tempfile.TemporaryDirectory(prefix="batch_runner_cli_") as tmp_dir:
            local_request = os.path.join(tmp_dir, "batch_request.json")
            logger.info("Downloading batch request from %s", args.request_gcs_uri)
            download_file(args.request_gcs_uri, local_request)

            with open(local_request, encoding="utf-8") as f:
                request = json.load(f)

        if not isinstance(request, dict):
            raise ValueError(
                f"Expected JSON object in {args.request_gcs_uri}, got {type(request).__name__}."
            )

        raw_prog = str(request.get("progress_gcs_uri") or "").strip()
        if raw_prog:
            validate_allowed_gcs_uri(raw_prog, trusted_buckets)
            reporter = ProgressReporter(raw_prog)

        if args.mode == "msa":
            response = run_msa_request(request, allowed_buckets=trusted_buckets, progress=reporter)
        else:
            response = run_af2_request(request, allowed_buckets=trusted_buckets, progress=reporter)

        logger.info(
            "Completed mode=%s in %.2fs: %s",
            args.mode,
            time.time() - t0,
            json.dumps(
                {
                    "mode": response.get("mode"),
                    "model_format": response.get("model_format"),
                    "cache_hit": response.get("cache_hit"),
                    "cache_hits": response.get("cache_hits"),
                    "cache_misses": response.get("cache_misses"),
                    "matched_template_count": response.get("matched_template_count"),
                    "elapsed_seconds": response.get("elapsed_seconds"),
                }
            ),
        )
        return 0
    except Exception as exc:
        logger.exception(
            "batch_runner failed (mode=%s, request=%s) after %.2fs",
            args.mode,
            args.request_gcs_uri,
            time.time() - t0,
        )
        if reporter is not None:
            reporter.emit(
                "failed",
                f"Worker failed after {time.time() - t0:.1f}s: {type(exc).__name__}: {exc}",
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
