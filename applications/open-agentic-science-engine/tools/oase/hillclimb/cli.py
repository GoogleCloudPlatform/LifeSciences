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

"""Pure-stdlib command-line interface for ``oase-hillclimb``.

Kept free of third-party imports (including Click) so operators and
``tools/post-install-hillclimb.sh`` can diagnose a broken OASE virtualenv via
``PYTHONPATH=tools python3 -m oase.hillclimb.cli climb``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

from ..core.paths import sanitize_slug
from . import __version__
from .climber import (
    preflight_climb_state,
    render_fix_plan_markdown,
    step_climb,
    validate_climb_params,
)
from .config import HillclimbConfig, resolve_config
from .ledger import (
    append_ledger_with_entry,
    build_report,
    compare_runs,
    format_history_row,
    load_ledger,
    render_markdown,
    validate_ledger_entry,
)
from .models import CertificationVerdict, CheckResult
from .runner_utils import (
    safe_read_text,
    state_dir_lock,
    validate_no_symlink_ancestors,
    validate_safe_state_dir,
    validate_safe_state_file,
)
from .tier0_preflight import run_tier0
from .tier1_controlplane import run_tier1
from .tier2_tools import run_tier2
from .tier3_hub import run_tier3, validate_seed_bundle
from .tier4_behavioral import (
    BEHAVIORAL_SCENARIOS,
    export_scenarios_json,
    score_behavioral_artifact,
)

DEFAULT_TIERS = ("T0", "T1", "T2", "T3")
_VALID_TIERS = frozenset(DEFAULT_TIERS)


def normalize_tiers(tiers: Iterable[str] | None) -> list[str]:
    """Parse and validate comma- or whitespace-separated tier tokens.

    Raises ``ValueError`` if any requested tier is unknown so invalid flags
    fail closed with exit code 2 instead of producing ``ZERO_ITEMS_EVALUATED``.
    """
    if not tiers:
        return list(DEFAULT_TIERS)
    parsed: list[str] = []
    for item in tiers:
        for tok in re.split(r"[,\s]+", item.strip()):
            if tok:
                upper = tok.upper()
                if upper not in _VALID_TIERS:
                    raise ValueError(
                        f"Unknown tier {tok!r}; valid tiers: {', '.join(DEFAULT_TIERS)}."
                    )
                if upper not in parsed:
                    parsed.append(upper)
    if not parsed:
        raise ValueError(
            f"--tiers must specify at least one valid tier ({', '.join(DEFAULT_TIERS)})."
        )
    return parsed


def run_selected_tiers(
    cfg: HillclimbConfig, tiers: Iterable[str] | None = None
) -> list[CheckResult]:
    """Execute the requested verification tiers in canonical order."""
    selected = set(normalize_tiers(tiers))
    checks: list[CheckResult] = []
    if "T0" in selected:
        checks.extend(run_tier0(cfg))
    if "T1" in selected:
        checks.extend(run_tier1(cfg))
    if "T2" in selected:
        checks.extend(run_tier2(cfg))
    if "T3" in selected:
        checks.extend(run_tier3(cfg))
    return checks


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--config", type=Path, default=None, help="Optional TOML config path."
    )
    p.add_argument(
        "--oase-repo",
        default=None,
        help="Path to applications/open-agentic-science-engine.",
    )
    p.add_argument("--oase-bin", default=None, help="Path to oase CLI executable.")
    p.add_argument(
        "--oase-python",
        default=None,
        help="Path to Python interpreter with oase dependencies.",
    )
    p.add_argument(
        "--hub-url", default=None, help="Optional Scion Hub URL (never hardcoded)."
    )
    p.add_argument(
        "--state-dir",
        default=None,
        help="Directory for hill-climbing ledger and run reports.",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help=(
            "Enable live network probes (T1-03, T2-03, T3-02: bio-DB provenance "
            "and PyPI/GitHub bootstrap preflight)."
        ),
    )
    p.add_argument(
        "--strict-upstream",
        action="store_true",
        help="Treat staged/unmerged upstream oase defects as FAIL instead of KNOWN_UPSTREAM_GAP.",
    )
    p.add_argument(
        "--timeout", type=int, default=60, help="Per-command timeout in seconds."
    )


def _preflight_run_state(state_dir: Path, *, run_id: str | None = None) -> None:
    """Fail fast before running probes on symlinked/non-regular state paths or duplicate ``--run-id``."""
    validate_no_symlink_ancestors(state_dir, label="state_dir")
    if state_dir.exists() and not state_dir.is_dir():
        raise OSError(f"Refusing non-directory state_dir: {state_dir}")
    runs_root = state_dir / "runs"
    validate_safe_state_dir(runs_root, label="runs dir")
    validate_safe_state_file(state_dir / ".hillclimb.lock", label="lock file")
    validate_safe_state_file(state_dir / "ledger.ndjson", label="ledger")
    if run_id is not None:
        safe_run_id = sanitize_slug(run_id)
        candidate_dir = runs_root / safe_run_id
        if candidate_dir.is_symlink():
            raise OSError(f"Refusing to write through symlink run_dir: {candidate_dir}")
        if candidate_dir.exists():
            raise ValueError(
                f"Duplicate run_id {safe_run_id!r}: {candidate_dir} already exists."
            )


def execute_run(
    *,
    config_file: Path | None = None,
    oase_repo: str | None = None,
    oase_bin: str | None = None,
    oase_python: str | None = None,
    hub_url: str | None = None,
    state_dir: str | None = None,
    live: bool = False,
    strict_upstream: bool = False,
    timeout: int = 60,
    tiers: Iterable[str] | None = None,
    run_id: str | None = None,
    compare_previous: bool = False,
    as_json: bool = False,
) -> int:
    """Shared pure-stdlib implementation for ``hillclimb run``."""
    try:
        parsed_tiers = normalize_tiers(tiers)
        if run_id is not None:
            sanitize_slug(run_id)
        cfg = resolve_config(
            config_file=config_file,
            oase_repo=oase_repo,
            oase_bin=oase_bin,
            oase_python=oase_python,
            hub_url=hub_url,
            state_dir=state_dir,
            live=live,
            strict_upstream=strict_upstream,
            timeout=timeout,
            auto_detect=True,
        )
        _preflight_run_state(cfg.state_dir, run_id=run_id)
        if compare_previous:
            # Fail fast before executing probes if ledger.ndjson is a symlink,
            # unreadable, or ends with a corrupted baseline row.
            pre_prior = load_ledger(cfg.state_dir, strict=True)
            if pre_prior:
                validate_ledger_entry(pre_prior[-1], label="previous ledger entry")
        checks = run_selected_tiers(cfg, parsed_tiers)
        report = build_report(cfg, checks, run_id=run_id)
        delta_dict = None
        if compare_previous:
            with state_dir_lock(cfg.state_dir):
                prior = load_ledger(cfg.state_dir, strict=True)
                if prior:
                    validate_ledger_entry(prior[-1], label="previous ledger entry")
                json_path, current_entry = append_ledger_with_entry(
                    cfg.state_dir, report, _locked=True
                )
                if prior:
                    delta_dict = compare_runs(prior[-1], current_entry).to_dict()
        else:
            json_path, current_entry = append_ledger_with_entry(cfg.state_dir, report)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if as_json:
        out = report.to_dict()
        out["report_json_path"] = str(json_path)
        if delta_dict is not None:
            out["delta_vs_previous"] = delta_dict
        print(json.dumps(out, indent=2))
    else:
        print(render_markdown(report))
        print(f"Saved report: {json_path}")
        if delta_dict is not None:
            print(
                f"Hill-climb delta vs {delta_dict['baseline_run_id']}: "
                f"{delta_dict['recommendation']}"
            )

    if report.verdict in (
        CertificationVerdict.FAILED,
        CertificationVerdict.INCOMPLETE,
    ) or (delta_dict is not None and bool(delta_dict["regressions"])):
        return 10
    return 0


def execute_climb(
    *,
    config_file: Path | None = None,
    oase_repo: str | None = None,
    oase_bin: str | None = None,
    oase_python: str | None = None,
    hub_url: str | None = None,
    state_dir: str | None = None,
    live: bool = False,
    strict_upstream: bool = False,
    timeout: int = 60,
    tiers: Iterable[str] | None = None,
    run_id: str | None = None,
    max_rounds: int = 6,
    patience: int = 2,
    top_k: int = 3,
    as_json: bool = False,
) -> int:
    """Shared pure-stdlib implementation for ``hillclimb climb``."""
    try:
        parsed_tiers = normalize_tiers(tiers)
        if run_id is not None:
            sanitize_slug(run_id)
        validate_climb_params(max_rounds=max_rounds, patience=patience, top_k=top_k)
        cfg = resolve_config(
            config_file=config_file,
            oase_repo=oase_repo,
            oase_bin=oase_bin,
            oase_python=oase_python,
            hub_url=hub_url,
            state_dir=state_dir,
            live=live,
            strict_upstream=strict_upstream,
            timeout=timeout,
            auto_detect=True,
        )
        # Fail fast before executing probes if climb-state.json / best_run_id
        # is corrupted or the requested --run-id already exists.
        preflight_climb_state(cfg.state_dir, run_id=run_id)
        checks = run_selected_tiers(cfg, parsed_tiers)
        report = build_report(cfg, checks, run_id=run_id)
        decision = step_climb(
            cfg.state_dir,
            report,
            max_rounds=max_rounds,
            patience=patience,
            top_k=top_k,
            strict_upstream=cfg.strict_upstream,
            allow_certify=set(parsed_tiers) >= set(DEFAULT_TIERS),
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if as_json:
        print(
            json.dumps(
                {"decision": decision.to_dict(), "report": report.to_dict()}, indent=2
            )
        )
    else:
        print(
            render_fix_plan_markdown(
                decision.round_number,
                decision.action,
                decision.guidance,
                decision.fix_plan,
                decision.regressions,
            )
        )
        if decision.certificate_path:
            print(f"Certificate: {decision.certificate_path}")

    return (
        0 if decision.action in ("CONVERGED_CERTIFIED", "CONVERGED_CONDITIONAL") else 10
    )


def execute_history(
    *,
    config_file: Path | None = None,
    state_dir: str | None = None,
    as_json: bool = False,
) -> int:
    """Shared pure-stdlib implementation for ``hillclimb history``."""
    try:
        cfg = resolve_config(config_file=config_file, state_dir=state_dir)
        rows = load_ledger(cfg.state_dir)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps({"count": len(rows), "runs": rows}, indent=2))
        return 0
    if not rows:
        print(f"No hill-climbing runs recorded in {cfg.state_dir / 'ledger.ndjson'}")
        return 0
    for r in rows:
        print(format_history_row(r))
    return 0


def execute_compare(
    *,
    baseline: str,
    candidate: str,
    config_file: Path | None = None,
    state_dir: str | None = None,
) -> int:
    """Shared pure-stdlib implementation for ``hillclimb compare``."""
    try:
        cfg = resolve_config(config_file=config_file, state_dir=state_dir)
        rows = load_ledger(cfg.state_dir)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    by_id = {
        r["run_id"]: r for r in rows if isinstance(r.get("run_id"), str) and r["run_id"]
    }
    if baseline not in by_id or candidate not in by_id:
        print(
            f"Run ID not found in ledger. Available: {list(by_id.keys())}",
            file=sys.stderr,
        )
        return 2
    try:
        delta = compare_runs(by_id[baseline], by_id[candidate])
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(delta.to_dict(), indent=2))
    return 10 if delta.regressions else 0


def execute_scenarios(
    *,
    export_path: str | Path | None = None,
    as_json: bool = False,
) -> int:
    """Shared pure-stdlib implementation for ``hillclimb scenarios``."""
    if export_path is not None:
        if isinstance(export_path, str):
            if not export_path.strip():
                print("error: --export path must not be empty.", file=sys.stderr)
                return 2
            target_path = Path(export_path)
        else:
            target_path = export_path
        try:
            export_scenarios_json(target_path)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(
            f"Exported {len(BEHAVIORAL_SCENARIOS)} Tier 4 behavioral scenarios to {target_path}"
        )
        return 0
    if as_json:
        print(json.dumps([s.to_dict() for s in BEHAVIORAL_SCENARIOS], indent=2))
        return 0
    for s in BEHAVIORAL_SCENARIOS:
        print(
            f"{s.scenario_id}: {s.title}\n"
            f"  Origin: {s.origin}\n"
            f"  Roles: {', '.join(s.target_roles)}\n"
        )
    return 0


def execute_score_behavioral(*, scenario: str, artifact: Path) -> int:
    """Shared pure-stdlib implementation for ``hillclimb score-behavioral``."""
    try:
        text = safe_read_text(artifact, max_bytes=10 * 1024 * 1024)
        result = score_behavioral_artifact(scenario, text)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.passed else 10


def execute_validate_seed(*, seed_dir: Path) -> int:
    """Shared pure-stdlib implementation for ``hillclimb validate-seed``."""
    try:
        ok, errors = validate_seed_bundle(seed_dir)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"valid": ok, "errors": errors}, indent=2))
    return 0 if ok else 10


def _cmd_run(args: argparse.Namespace) -> int:
    return execute_run(
        config_file=args.config,
        oase_repo=args.oase_repo,
        oase_bin=args.oase_bin,
        oase_python=args.oase_python,
        hub_url=args.hub_url,
        state_dir=args.state_dir,
        live=args.live,
        strict_upstream=args.strict_upstream,
        timeout=args.timeout,
        tiers=args.tiers,
        run_id=args.run_id,
        compare_previous=args.compare_previous,
        as_json=args.json,
    )


def _cmd_climb(args: argparse.Namespace) -> int:
    return execute_climb(
        config_file=args.config,
        oase_repo=args.oase_repo,
        oase_bin=args.oase_bin,
        oase_python=args.oase_python,
        hub_url=args.hub_url,
        state_dir=args.state_dir,
        live=args.live,
        strict_upstream=args.strict_upstream,
        timeout=args.timeout,
        tiers=args.tiers,
        run_id=args.run_id,
        max_rounds=args.max_rounds,
        patience=args.patience,
        top_k=args.top_k,
        as_json=args.json,
    )


def _cmd_history(args: argparse.Namespace) -> int:
    return execute_history(
        config_file=args.config,
        state_dir=args.state_dir,
        as_json=args.json,
    )


def _cmd_compare(args: argparse.Namespace) -> int:
    return execute_compare(
        baseline=args.baseline,
        candidate=args.candidate,
        config_file=args.config,
        state_dir=args.state_dir,
    )


def _cmd_scenarios(args: argparse.Namespace) -> int:
    return execute_scenarios(
        export_path=args.export,
        as_json=args.json,
    )


def _cmd_score_behavioral(args: argparse.Namespace) -> int:
    return execute_score_behavioral(
        scenario=args.scenario,
        artifact=Path(args.artifact),
    )


def _cmd_validate_seed(args: argparse.Namespace) -> int:
    return execute_validate_seed(seed_dir=Path(args.seed_dir))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oase-hillclimb",
        description="Fail-closed verification and iterative hill-climbing package for OASE installations.",
    )
    parser.add_argument(
        "--version", action="version", version=f"oase-hillclimb {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser(
        "run", help="Run installation certification probes and append to ledger."
    )
    _add_common_flags(p_run)
    p_run.add_argument(
        "--tiers",
        action="append",
        default=None,
        help="Tier(s) to run (repeatable or comma-separated: T0,T1,T2,T3).",
    )
    p_run.add_argument("--run-id", default=None, help="Optional custom run ID.")
    p_run.add_argument(
        "--compare-previous",
        action="store_true",
        help="Compare against previous ledger entry.",
    )
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_run.set_defaults(func=_cmd_run)

    p_climb = sub.add_parser(
        "climb",
        help="Run one stateful hill-climbing round: track best-so-far, detect regressions, emit Fix Plan & certificate.",
    )
    _add_common_flags(p_climb)
    p_climb.add_argument(
        "--tiers",
        action="append",
        default=None,
        help="Tier(s) to run (repeatable or comma-separated: T0,T1,T2,T3).",
    )
    p_climb.add_argument("--run-id", default=None)
    p_climb.add_argument("--max-rounds", type=int, default=6)
    p_climb.add_argument("--patience", type=int, default=2)
    p_climb.add_argument("--top-k", type=int, default=3)
    p_climb.add_argument("--json", action="store_true")
    p_climb.set_defaults(func=_cmd_climb)

    p_hist = sub.add_parser(
        "history", help="List hill-climbing certification runs from ledger."
    )
    p_hist.add_argument("--config", type=Path, default=None)
    p_hist.add_argument("--state-dir", default=None)
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=_cmd_history)

    p_cmp = sub.add_parser(
        "compare", help="Compare two runs in the hill-climbing ledger."
    )
    p_cmp.add_argument("baseline", help="Baseline run ID.")
    p_cmp.add_argument("candidate", help="Candidate run ID.")
    p_cmp.add_argument("--config", type=Path, default=None)
    p_cmp.add_argument("--state-dir", default=None)
    p_cmp.set_defaults(func=_cmd_compare)

    p_sc = sub.add_parser(
        "scenarios",
        help="List or export Tier 4 live-agent behavioral hill-climbing scenarios.",
    )
    p_sc.add_argument("--export", default=None, help="Export scenarios JSON to path.")
    p_sc.add_argument("--json", action="store_true")
    p_sc.set_defaults(func=_cmd_scenarios)

    p_sb = sub.add_parser(
        "score-behavioral",
        help="Deterministically score an agent artifact against a Tier 4 scenario.",
    )
    p_sb.add_argument("scenario", help="Scenario ID (e.g. T4-01, T4-02, T4-03, T4-04).")
    p_sb.add_argument(
        "artifact", help="Path to markdown/text finding or transcript to score."
    )
    p_sb.set_defaults(func=_cmd_score_behavioral)

    p_seed = sub.add_parser(
        "validate-seed",
        help="Validate an oase.campaign-seed.v2 bundle and CHECKSUMS.json.",
    )
    p_seed.add_argument("seed_dir", help="Path to staged seed directory.")
    p_seed.set_defaults(func=_cmd_validate_seed)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
