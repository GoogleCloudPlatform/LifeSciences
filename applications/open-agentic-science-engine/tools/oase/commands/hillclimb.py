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

"""``oase hillclimb`` — installation verification and iterative hill-climbing.

Vendor process / control-plane tool (not a science tool): thin Click wrappers
delegating directly to the pure-stdlib subcommand handlers in
``oase.hillclimb.cli`` so ``oase hillclimb`` and ``oase-hillclimb`` stay in
strict behavioral and exit-code parity.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from ..common import OASEGroup
from ..hillclimb.cli import (
    execute_climb,
    execute_compare,
    execute_history,
    execute_run,
    execute_scenarios,
    execute_score_behavioral,
    execute_validate_seed,
)


def _common_probe_options(func: Callable[..., Any]) -> Callable[..., Any]:
    """Attach common target/runtime options to ``run`` and ``climb``."""
    options = [
        click.option(
            "--config",
            "config_file",
            type=click.Path(path_type=Path),
            default=None,
            help="Optional TOML config path.",
        ),
        click.option(
            "--oase-repo",
            default=None,
            help="Path to applications/open-agentic-science-engine (auto-detected by default).",
        ),
        click.option(
            "--oase-bin",
            default=None,
            help="Path to oase CLI executable.",
        ),
        click.option(
            "--oase-python",
            default=None,
            help="Path to Python interpreter with oase dependencies.",
        ),
        click.option(
            "--hub-url",
            default=None,
            help="Optional Scion Hub URL (never hardcoded).",
        ),
        click.option(
            "--state-dir",
            default=None,
            help="Directory for hill-climbing ledger and run reports.",
        ),
        click.option(
            "--live",
            is_flag=True,
            default=False,
            help=(
                "Enable live network probes (T1-03, T2-03, T3-02: bio-DB "
                "provenance and PyPI/GitHub bootstrap preflight)."
            ),
        ),
        click.option(
            "--strict-upstream",
            is_flag=True,
            default=False,
            help="Treat staged/unmerged upstream oase defects as FAIL instead of KNOWN_UPSTREAM_GAP.",
        ),
        click.option(
            "--timeout",
            type=int,
            default=60,
            show_default=True,
            help="Per-command timeout in seconds.",
        ),
        click.option(
            "--tiers",
            "tiers",
            multiple=True,
            help="Tier(s) to run (repeatable or comma-separated: T0,T1,T2,T3).",
        ),
        click.option(
            "--run-id",
            default=None,
            help="Optional custom run ID.",
        ),
    ]
    for opt in reversed(options):
        func = opt(func)
    return func


@click.group("hillclimb", cls=OASEGroup)
def hillclimb() -> None:
    """Installation verification and iterative hill-climbing certification."""


@hillclimb.command("run")
@_common_probe_options
@click.option(
    "--compare-previous",
    is_flag=True,
    default=False,
    help="Compare against previous ledger entry.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def run_cmd(
    config_file: Path | None,
    oase_repo: str | None,
    oase_bin: str | None,
    oase_python: str | None,
    hub_url: str | None,
    state_dir: str | None,
    live: bool,
    strict_upstream: bool,
    timeout: int,
    tiers: tuple[str, ...],
    run_id: str | None,
    compare_previous: bool,
    as_json: bool,
) -> None:
    """Run installation certification probes and append to the ledger."""
    rc = execute_run(
        config_file=config_file,
        oase_repo=oase_repo,
        oase_bin=oase_bin,
        oase_python=oase_python,
        hub_url=hub_url,
        state_dir=state_dir,
        live=live,
        strict_upstream=strict_upstream,
        timeout=timeout,
        tiers=tiers,
        run_id=run_id,
        compare_previous=compare_previous,
        as_json=as_json,
    )
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("climb")
@_common_probe_options
@click.option("--max-rounds", type=int, default=6, show_default=True)
@click.option("--patience", type=int, default=2, show_default=True)
@click.option("--top-k", type=int, default=3, show_default=True)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def climb_cmd(
    config_file: Path | None,
    oase_repo: str | None,
    oase_bin: str | None,
    oase_python: str | None,
    hub_url: str | None,
    state_dir: str | None,
    live: bool,
    strict_upstream: bool,
    timeout: int,
    tiers: tuple[str, ...],
    run_id: str | None,
    max_rounds: int,
    patience: int,
    top_k: int,
    as_json: bool,
) -> None:
    """Run one stateful hill-climbing round: track best-so-far, detect regressions, emit Fix Plan & certificate."""
    rc = execute_climb(
        config_file=config_file,
        oase_repo=oase_repo,
        oase_bin=oase_bin,
        oase_python=oase_python,
        hub_url=hub_url,
        state_dir=state_dir,
        live=live,
        strict_upstream=strict_upstream,
        timeout=timeout,
        tiers=tiers,
        run_id=run_id,
        max_rounds=max_rounds,
        patience=patience,
        top_k=top_k,
        as_json=as_json,
    )
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("history")
@click.option(
    "--config",
    "config_file",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional TOML config path.",
)
@click.option(
    "--state-dir",
    default=None,
    help="Directory for hill-climbing ledger and run reports.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def history_cmd(config_file: Path | None, state_dir: str | None, as_json: bool) -> None:
    """List hill-climbing certification runs from the ledger."""
    rc = execute_history(config_file=config_file, state_dir=state_dir, as_json=as_json)
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("compare")
@click.argument("baseline")
@click.argument("candidate")
@click.option(
    "--config",
    "config_file",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional TOML config path.",
)
@click.option(
    "--state-dir",
    default=None,
    help="Directory for hill-climbing ledger and run reports.",
)
def compare_cmd(
    baseline: str,
    candidate: str,
    config_file: Path | None,
    state_dir: str | None,
) -> None:
    """Compare two runs in the hill-climbing ledger."""
    rc = execute_compare(
        baseline=baseline,
        candidate=candidate,
        config_file=config_file,
        state_dir=state_dir,
    )
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("scenarios")
@click.option(
    "--export",
    "export_path",
    default=None,
    help="Export scenarios JSON to path.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def scenarios_cmd(export_path: str | None, as_json: bool) -> None:
    """List or export Tier 4 live-agent behavioral hill-climbing scenarios."""
    rc = execute_scenarios(export_path=export_path, as_json=as_json)
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("score-behavioral")
@click.argument("scenario")
@click.argument("artifact", type=click.Path(path_type=Path))
def score_behavioral_cmd(scenario: str, artifact: Path) -> None:
    """Deterministically score an agent artifact against a Tier 4 scenario."""
    rc = execute_score_behavioral(scenario=scenario, artifact=artifact)
    if rc != 0:
        sys.exit(rc)


@hillclimb.command("validate-seed")
@click.argument("seed_dir", type=click.Path(path_type=Path))
def validate_seed_cmd(seed_dir: Path) -> None:
    """Validate an oase.campaign-seed.v2 bundle and CHECKSUMS.json."""
    rc = execute_validate_seed(seed_dir=seed_dir)
    if rc != 0:
        sys.exit(rc)
