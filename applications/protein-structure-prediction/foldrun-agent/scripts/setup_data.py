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

"""Stage reference databases to GCS and hydrate Zonal Hyperdisk ML via Cloud Batch.

Reads databases.yaml, submits Cloud Batch jobs to download or
copy databases into GCS (gs://{databases_bucket}/), and automatically hydrates
and activates a Zonal Hyperdisk ML (READ_ONLY_MANY) reference volume.

Usage:
    # Download AF2 databases (reduced mode) to GCS and auto-hydrate Hyperdisk ML
    python scripts/setup_data.py --models af2 --mode reduced

    # Download all OF3 databases to GCS and auto-hydrate Hyperdisk ML
    python scripts/setup_data.py --models of3

    # Download OF3 core only (GCS-only weights + CCD; skips Hyperdisk hydration)
    python scripts/setup_data.py --models of3 --mode core

    # Download everything for both models
    python scripts/setup_data.py --models af2,of3

    # Download a single database ad-hoc
    python scripts/setup_data.py --db of3_params

    # Standalone Hyperdisk ML hydration from GCS (blue/green rotation)
    python scripts/setup_data.py --hydrate
    python scripts/setup_data.py --hydrate --size-gb auto --throughput-mbps 1200

    # Prune unattached retired/failed Hyperdisk ML disks
    python scripts/setup_data.py --prune-old-disks

    # Check GCS databases and Hyperdisk ML volumes
    python scripts/setup_data.py --status

    # List available databases
    python scripts/setup_data.py --list
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from foldrun_app.core.config import CoreConfig
from foldrun_app.core.download import (
    MMSEQS2_INDEXABLE_DATABASES,
    _get_models,
    check_existing,
    check_gcs_exists,
    get_databases_for_models,
    load_manifest,
    requires_hyperdisk_hydration,
    submit_downloads,
    wait_for_batch_jobs,
)
from foldrun_app.core.hyperdisk import (
    DEFAULT_HYPERDISK_SIZE_GB,
    DEFAULT_HYPERDISK_THROUGHPUT_MBPS,
    hydrate_hyperdisk,
    list_hyperdisk_ref_disks,
    parse_hyperdisk_size_gb,
    prune_retired_hyperdisks,
    resolve_active_hyperdisk,
    validate_hyperdisk_sizing,
)

_DEFAULT_ENV_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))


def _load_config() -> CoreConfig:
    """Load CoreConfig from .env when present, otherwise from environment variables."""
    return (
        CoreConfig(env_path=_DEFAULT_ENV_PATH)
        if os.path.exists(_DEFAULT_ENV_PATH)
        else CoreConfig()
    )


def get_infra_params(config: CoreConfig) -> dict:
    """Resolve infrastructure parameters needed for Cloud Batch submission."""
    return {
        "project_id": config.project_id,
        "region": config.region,
        "zone": config.zone,
        "vpc_network": config.vpc_network,
        "subnet_name": config.subnet_id or None,
        "gcs_bucket": config.databases_bucket_name,
    }


def _parse_size_gb(raw: str | None, default: int | str) -> int | str:
    """Parse ``--size-gb`` CLI value into ``'auto'`` or a positive integer GiB."""
    return parse_hyperdisk_size_gb(raw, default=default, label="--size-gb")


def _resolve_hydration_sizing(
    args: argparse.Namespace, config: CoreConfig
) -> tuple[int | str, int]:
    """Resolve and validate Hyperdisk ML size_gb and throughput_mbps from CLI and config."""
    default_size = getattr(config, "hyperdisk_ml_size_gb", DEFAULT_HYPERDISK_SIZE_GB)
    default_tp = getattr(config, "hyperdisk_ml_throughput_mbps", DEFAULT_HYPERDISK_THROUGHPUT_MBPS)
    size_gb = _parse_size_gb(args.size_gb, default_size)
    throughput_mbps = args.throughput_mbps if args.throughput_mbps is not None else default_tp
    return validate_hyperdisk_sizing(
        size_gb,
        throughput_mbps,
        throughput_label="--throughput-mbps",
    )


def _run_hydration(
    infra: dict,
    manifest: dict,
    *,
    source_bucket: str,
    db_names: list[str] | None,
    size_gb: int | str,
    throughput_mbps: int,
    keep_old_disks: bool,
    keep_failed_disk: bool,
    dry_run: bool,
) -> dict:
    """Invoke ``hydrate_hyperdisk`` with resolved infra params and print the summary."""
    result = hydrate_hyperdisk(
        project_id=infra["project_id"],
        region=infra["region"],
        zone=infra["zone"],
        vpc_network=infra["vpc_network"],
        source_bucket=source_bucket,
        manifest=manifest,
        db_names=db_names,
        size_gb=size_gb,
        throughput_mbps=throughput_mbps,
        subnet_name=infra["subnet_name"],
        keep_old_disks=keep_old_disks,
        keep_failed_disk=keep_failed_disk,
        dry_run=dry_run,
    )
    _print_hydration_result(result)
    return result


def _print_hydration_result(result: dict) -> None:
    """Print a concise summary of a Hyperdisk ML hydration or dry-run result."""
    status = result.get("status", "unknown")
    disk_name = result.get("disk_name", "unknown")
    zone = result.get("zone", "")
    size_gb = result.get("size_gb", "")
    throughput = result.get("throughput_mbps", "")
    prefixes = result.get("prefixes") or []
    source_bucket = result.get("source_bucket", "")

    if status == "dry_run":
        print("\n[Hyperdisk ML Hydration — Dry Run]")
        print(f"  Planned disk:   {disk_name} ({zone})")
        print(f"  Sizing:         {size_gb} GiB, {throughput} MiB/s")
        print(f"  Source bucket:  gs://{source_bucket}/")
        print(f"  Prefixes ({len(prefixes)}): {', '.join(prefixes)}")
        return

    print("\n[Hyperdisk ML Hydration Complete]")
    print(f"  Active disk:    {disk_name} ({zone})")
    print(f"  Sizing:         {size_gb} GiB, {throughput} MiB/s (READ_ONLY_MANY)")
    print(f"  Source bucket:  gs://{source_bucket}/")
    print(f"  Prefixes ({len(prefixes)}): {', '.join(prefixes)}")
    pruned = result.get("pruned") or {}
    deleted = pruned.get("deleted") or []
    skipped_in_use = pruned.get("skipped_in_use") or []
    if deleted:
        print(f"  Pruned retired: {', '.join(deleted)}")
    if skipped_in_use:
        print(
            f"  Retired disks still attached ({len(skipped_in_use)}): {', '.join(skipped_in_use)} "
            "(run 'python scripts/setup_data.py --prune-old-disks' once in-flight jobs finish)"
        )


def show_status(manifest):
    """Check which databases exist in GCS and display Zonal Hyperdisk ML status."""
    config = _load_config()
    gcs_bucket = config.databases_bucket_name

    databases = manifest.get("databases", {})
    db_names = list(databases.keys())

    print(f"Checking GCS bucket: gs://{gcs_bucket}/")
    existing = check_existing(db_names, gcs_bucket, manifest)

    # Check MMseqs2 indexes (flat files under <db_path>/<mmseqs_name>.idx)
    mmseqs2_status = {}
    for db_name, info in MMSEQS2_INDEXABLE_DATABASES.items():
        db_path = databases.get(db_name, {}).get("db_path", db_name)
        mmseqs2_status[db_name] = check_gcs_exists(
            gcs_bucket,
            db_path,
            expected_file=f"{info['mmseqs_name']}.idx",
        )

    by_model = {}
    for name, db in databases.items():
        for model in _get_models(db):
            by_model.setdefault(model, []).append((name, db, existing.get(name, False)))

    for model, dbs in sorted(by_model.items()):
        print(f"\n{model}:")
        for name, db, exists in dbs:
            status = "present" if exists else "MISSING"
            scope = "" if db.get("hydrate_to_hyperdisk", True) else " [GCS-only]"
            line = f"  {name:25s} [{status:7s}]  {db.get('display_name', '')}{scope}"
            if name in mmseqs2_status:
                mmseqs = "ready" if mmseqs2_status[name] else "not built"
                line += f"  (mmseqs2: {mmseqs})"
            print(line)

    print(f"\n[Hyperdisk ML] Zone: {config.zone}")
    try:
        disks = list_hyperdisk_ref_disks(config.project_id, config.zone)
    except Exception as exc:
        print(f"  WARNING: Could not list Hyperdisk ML volumes in {config.zone}: {exc}")
        return

    if not disks:
        print("  No Hyperdisk ML reference volumes found (psp-role=ref-db).")
        print("  Run 'python scripts/setup_data.py --hydrate' to create and activate one.")
        return

    has_cleanup_candidates = False
    for disk in disks:
        state = disk.get("state") or "unknown"
        status = disk.get("status") or "UNKNOWN"
        mode = disk.get("access_mode") or "UNKNOWN"
        size_gb = disk.get("size_gb") or 0
        tp = disk.get("provisioned_throughput") or 0
        users = disk.get("users") or []
        if state in ("retired", "failed"):
            has_cleanup_candidates = True
        print(
            f"  {disk.get('name', 'unknown'):36s} state={state:9s} status={status:7s} "
            f"mode={mode:17s} {size_gb} GiB  {tp} MiB/s  attached={len(users)}"
        )

    if has_cleanup_candidates:
        print(
            "  Tip: Run 'python scripts/setup_data.py --prune-old-disks' to clean up retired/failed disks."
        )


def dry_run(db_names, config, manifest, force, *, no_hydrate=False, source_bucket=None):
    """Show what would be downloaded to GCS (and whether Hyperdisk ML would hydrate)."""
    gcs_bucket = (config.databases_bucket_name or "").strip()
    clean_source_bucket = (source_bucket or "").strip() or None
    databases_config = manifest.get("databases", {})

    existing = {}
    if not force and gcs_bucket:
        print(f"Checking GCS bucket: gs://{gcs_bucket}/\n")
        existing = check_existing(db_names, gcs_bucket, manifest)

    to_download = []
    to_skip = []
    for name in db_names:
        db = databases_config.get(name, {})
        display = db.get("display_name", name)
        db_path = db.get("db_path", name)
        if clean_source_bucket and gcs_bucket and clean_source_bucket == gcs_bucket:
            in_target = (
                existing.get(name, False)
                if name in existing
                else check_gcs_exists(
                    gcs_bucket,
                    db_path,
                    expected_file=db.get("expected_file"),
                )
            )
            if in_target:
                to_skip.append((name, display, db_path))
            else:
                to_download.append((name, display, db_path))
        elif existing.get(name) and not force:
            to_skip.append((name, display, db_path))
        else:
            to_download.append((name, display, db_path))

    if to_skip:
        print(f"Would skip ({len(to_skip)} already in GCS):")
        for name, display, _db_path in to_skip:
            print(f"  {name:25s} {display}")

    bucket_display = gcs_bucket or "<databases-bucket>"
    if to_download:
        print(f"\nWould stage to GCS ({len(to_download)}):")
        for name, _display, db_path in to_download:
            print(f"  {name:25s} -> gs://{bucket_display}/{db_path}/")

    needs_hydration = (not no_hydrate) and requires_hyperdisk_hydration(db_names, manifest)
    if needs_hydration:
        print(
            "\nPost-download action: Auto-hydrate Zonal Hyperdisk ML with all manifest ref-DBs in GCS."
        )
    elif no_hydrate:
        print("\nPost-download action: Hyperdisk ML hydration skipped (--no-hydrate).")
    else:
        print("\nPost-download action: GCS-only weights/caches; Hyperdisk ML hydration not needed.")

    if not to_download:
        print(
            "\nNothing to download. Use --force to re-download or --hydrate to rebuild Hyperdisk ML."
        )
    else:
        print(f"\nRun without --dry-run to submit {len(to_download)} Batch job(s).")


def list_databases(manifest):
    """Print all available databases grouped by model."""
    databases = manifest.get("databases", {})
    modes = manifest.get("modes", {})

    by_model = {}
    for name, db in databases.items():
        for model in _get_models(db) or ["unknown"]:
            by_model.setdefault(model, []).append((name, db))

    for model, dbs in sorted(by_model.items()):
        print(f"\n{model}:")
        for name, db in dbs:
            scope = "" if db.get("hydrate_to_hyperdisk", True) else " [GCS-only]"
            print(f"  {name:25s} {db.get('display_name', '')}{scope}")

        if model in modes:
            print(f"  Modes: {', '.join(modes[model].keys())}")


def _handle_prune(args: argparse.Namespace) -> None:
    """Handle ``--prune-old-disks`` subcommand."""
    config = _load_config()
    prune_result = prune_retired_hyperdisks(
        config.project_id,
        config.zone,
        include_failed=True,
        dry_run=args.dry_run,
    )
    deleted = prune_result.get("deleted") or []
    would_delete = prune_result.get("would_delete") or []
    skipped_in_use = prune_result.get("skipped_in_use") or []
    errors = prune_result.get("errors") or []
    if args.dry_run:
        print(
            f"Dry run — would delete {len(would_delete)} disk(s): {', '.join(would_delete) or 'none'}"
        )
    else:
        print(f"Deleted {len(deleted)} retired/failed disk(s): {', '.join(deleted) or 'none'}")
    if skipped_in_use:
        print(f"Skipped (still attached): {', '.join(skipped_in_use)}")
    if errors:
        print(f"Errors ({len(errors)}):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(1)


def _handle_standalone_hydrate(args: argparse.Namespace, manifest: dict) -> None:
    """Handle standalone ``--hydrate`` subcommand."""
    config = _load_config()
    try:
        size_gb, throughput_mbps = _resolve_hydration_sizing(args, config)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)

    infra = get_infra_params(config)
    source_bucket = (
        args.source_bucket or os.environ.get("GCS_SOURCE_BUCKET") or infra["gcs_bucket"] or ""
    ).strip()
    db_filter = [d.strip() for d in args.db.split(",") if d.strip()] if args.db else None
    if db_filter:
        print(
            f"WARNING: --hydrate combined with --db ({', '.join(db_filter)}) builds a "
            "subset-only Zonal Hyperdisk ML volume and promotes it to active. Because "
            "Hyperdisk ML cannot be updated incrementally after sealing, the previous full "
            "active disk will be demoted"
            + (
                " (retained due to --keep-old-disks)."
                if args.keep_old_disks
                else " and deleted. Omit --db to hydrate a complete volume or pass "
                "--keep-old-disks to retain the previous disk."
            ),
            file=sys.stderr,
        )
    _run_hydration(
        infra,
        manifest,
        source_bucket=source_bucket,
        db_names=db_filter,
        size_gb=size_gb,
        throughput_mbps=throughput_mbps,
        keep_old_disks=args.keep_old_disks,
        keep_failed_disk=args.keep_failed_disk,
        dry_run=args.dry_run,
    )


def _handle_download_and_hydrate(args: argparse.Namespace, manifest: dict) -> None:
    """Stage selected databases to GCS via Cloud Batch and auto-hydrate Hyperdisk ML."""
    if not args.models and not args.db:
        args.models = os.environ.get("DOWNLOAD_MODELS", "af2,of3,boltz,esmfold2_fast")
    if not args.mode:
        args.mode = os.environ.get("DOWNLOAD_MODE")

    if args.db:
        db_names = [d.strip() for d in args.db.split(",") if d.strip()]
    else:
        models = [m.strip() for m in args.models.split(",")]
        db_names = get_databases_for_models(manifest, models, args.mode)

    if not db_names:
        print("No databases to download.")
        return

    config = _load_config()
    source_bucket = (
        args.source_bucket or os.environ.get("GCS_SOURCE_BUCKET") or ""
    ).strip() or None

    if args.dry_run:
        dry_run(
            db_names,
            config,
            manifest,
            args.force,
            no_hydrate=args.no_hydrate,
            source_bucket=source_bucket,
        )
        return

    needs_hydration = (not args.no_hydrate) and requires_hyperdisk_hydration(db_names, manifest)
    size_gb: int | str = DEFAULT_HYPERDISK_SIZE_GB
    throughput_mbps: int = DEFAULT_HYPERDISK_THROUGHPUT_MBPS
    if needs_hydration or args.size_gb is not None or args.throughput_mbps is not None:
        try:
            size_gb, throughput_mbps = _resolve_hydration_sizing(args, config)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(2)

    print(f"Databases to stage to GCS: {', '.join(db_names)}")
    infra = get_infra_params(config)
    if source_bucket:
        print(f"Source bucket: gs://{source_bucket}/ (GCS restore)")

    result = submit_downloads(
        db_names=db_names,
        manifest=manifest,
        force=args.force,
        source_bucket=source_bucket,
        **infra,
    )

    submitted = result["submitted_count"]
    skipped = result.get("skipped_count", 0)
    errors = result["error_count"]
    total = result["total"]

    if skipped > 0:
        print(f"\nSkipped {skipped} (already in GCS):")
        for job in result["jobs"]:
            if job["status"] == "skipped":
                print(f"  {job['database_name']:25s} {job['message']}")

    if submitted == 0 and errors > 0:
        print(f"\nERROR: {errors} downloads failed.")
        for job in result["jobs"]:
            if job["status"] == "error":
                print(f"  - {job['database_name']}: {job['message']}")
        sys.exit(1)

    if submitted == 0 and skipped > 0:
        if needs_hydration:
            should_hydrate = (
                bool(source_bucket and source_bucket == infra["gcs_bucket"])
                or bool(args.force)
                or (
                    resolve_active_hyperdisk(
                        infra["project_id"],
                        infra["zone"],
                        allow_missing=True,
                    )
                    is None
                )
            )
            if should_hydrate:
                print(
                    f"\nAll {skipped} database(s) already present in GCS; hydrating Zonal Hyperdisk ML..."
                )
                _run_hydration(
                    infra,
                    manifest,
                    source_bucket=infra["gcs_bucket"],
                    db_names=None,
                    size_gb=size_gb,
                    throughput_mbps=throughput_mbps,
                    keep_old_disks=args.keep_old_disks,
                    keep_failed_disk=args.keep_failed_disk,
                    dry_run=False,
                )
                return
            print(
                f"\nAll {skipped} database(s) already present in GCS and an active Hyperdisk ML "
                "volume exists. Use --hydrate or --force to rebuild Hyperdisk ML."
            )
            return

        print(f"\nAll {skipped} database(s) already present in GCS. Use --force to re-download.")
        return

    print(f"\nSubmitted {submitted}/{total} download job(s).")
    submitted_job_names: list[str] = []
    for job in result["jobs"]:
        if job["status"] == "submitted":
            print(f"  {job['database_name']:25s} {job['job_id']}")
            print(f"    -> {job['gcs_destination']}")
            if job.get("job_name"):
                submitted_job_names.append(job["job_name"])

    if errors > 0:
        print(f"\nERROR: {errors} jobs failed to submit:")
        for job in result["jobs"]:
            if job["status"] == "error":
                print(f"  - {job['database_name']}: {job['message']}")
        sys.exit(1)

    print(f"\nWaiting for {len(submitted_job_names)} Cloud Batch download job(s) to finish...")
    print(
        f"Monitor: gcloud batch jobs list --project={config.project_id} --location={config.region}"
    )
    wait_for_batch_jobs(submitted_job_names, project_id=infra["project_id"])
    print(f"\nAll {len(submitted_job_names)} download job(s) succeeded.")

    if needs_hydration:
        print("\nHydrating Zonal Hyperdisk ML with all manifest reference databases in GCS...")
        _run_hydration(
            infra,
            manifest,
            source_bucket=infra["gcs_bucket"],
            db_names=None,
            size_gb=size_gb,
            throughput_mbps=throughput_mbps,
            keep_old_disks=args.keep_old_disks,
            keep_failed_disk=args.keep_failed_disk,
            dry_run=False,
        )
    elif args.no_hydrate and requires_hyperdisk_hydration(db_names, manifest):
        print(
            "\nSkipped automatic Hyperdisk ML hydration (--no-hydrate). "
            "Run 'python scripts/setup_data.py --hydrate' when ready."
        )
    else:
        print("\nOnly GCS-only weights/caches were staged; Hyperdisk ML hydration not required.")


def main():
    parser = argparse.ArgumentParser(
        description="Stage databases to GCS via Cloud Batch and hydrate Zonal Hyperdisk ML."
    )
    parser.add_argument(
        "--models",
        "--model",
        dest="models",
        help="Comma-separated list of models (e.g. af2,of3). Downloads all databases for those models.",
    )
    parser.add_argument(
        "--mode",
        help="Download mode (e.g. reduced, full, core). Model-specific — see databases.yaml.",
    )
    parser.add_argument(
        "--db",
        metavar="DATABASE",
        help=(
            "Comma-separated database name(s) (e.g. of3_params, uniref90). "
            "With --hydrate, builds and promotes a subset-only Hyperdisk ML volume "
            "(replacing and deleting the prior full active disk unless --keep-old-disks is set)."
        ),
    )
    parser.add_argument(
        "--source-bucket",
        metavar="BUCKET",
        help="Copy databases from this GCS bucket instead of downloading from "
        "internet (or hydrate from this bucket with --hydrate). Can be any bucket "
        "(cross-project). The Compute Engine SA needs roles/storage.objectViewer on "
        "this bucket. ~15 min vs 2-4 hours.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if data already exists in GCS (and force Hyperdisk ML rebuild).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned actions without creating disks or submitting Batch jobs.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all available databases and exit.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Check GCS database status and Zonal Hyperdisk ML volumes, then exit.",
    )
    parser.add_argument(
        "--hydrate",
        action="store_true",
        help="Hydrate a new Zonal Hyperdisk ML (READ_ONLY_MANY) volume from GCS and promote it to active.",
    )
    parser.add_argument(
        "--no-hydrate",
        action="store_true",
        help="Skip automatic Hyperdisk ML hydration after staging databases to GCS.",
    )
    parser.add_argument(
        "--keep-old-disks",
        action="store_true",
        help="Keep retired Hyperdisk ML disks after promoting a new active disk (disable auto-prune).",
    )
    parser.add_argument(
        "--keep-failed-disk",
        action="store_true",
        help="Retain a failed hydrating Hyperdisk ML disk (labeled psp-state=failed) for debugging.",
    )
    parser.add_argument(
        "--prune-old-disks",
        action="store_true",
        help="Delete unattached retired and failed Hyperdisk ML disks in GCP_ZONE and exit.",
    )
    parser.add_argument(
        "--size-gb",
        type=str,
        default=None,
        metavar="GB|auto",
        help="Hyperdisk ML volume size in GiB (4-65536) or 'auto' (overrides HYPERDISK_ML_SIZE_GB).",
    )
    parser.add_argument(
        "--throughput-mbps",
        type=int,
        default=None,
        metavar="MBPS",
        help="Hyperdisk ML provisioned throughput in MiB/s (overrides HYPERDISK_ML_THROUGHPUT_MBPS).",
    )
    args = parser.parse_args()

    manifest = load_manifest()

    if args.list:
        list_databases(manifest)
    elif args.status:
        show_status(manifest)
    elif args.prune_old_disks:
        _handle_prune(args)
    elif args.hydrate:
        _handle_standalone_hydrate(args, manifest)
    else:
        _handle_download_and_hydrate(args, manifest)


if __name__ == "__main__":
    main()
