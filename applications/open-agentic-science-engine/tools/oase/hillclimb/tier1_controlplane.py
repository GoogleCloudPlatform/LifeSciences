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

"""Tier 1: Control-plane, state-machine, and anti-vacuous-pass red/green probes.

Every probe runs against an isolated throwaway program directory (``oase init``)
and verifies observable fail-closed invariants across validation, provenance,
citation verification, work-order intake, evaluation triage, control-store
integrity, and governance state transitions.
"""

from __future__ import annotations

import ast
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.paths import confine_path, is_safe_to_open
from .config import HillclimbConfig
from .models import CapabilityState, CheckResult, CheckStatus, RemediationLayer
from .runner_utils import (
    check_no_symlink_components,
    check_pythonpath_dir_entries_no_symlinks,
    check_pythonpath_tree_no_symlinks,
    init_throwaway_program,
    run_cmd,
    run_oase,
    safe_int,
    safe_read_bytes,
    safe_read_text,
    sanitize_excerpt,
    sanitize_text,
    sha256_bytes,
)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cli_unavailable(
    check_id: str,
    title: str,
    refs: list[str],
    *,
    maturity: str = "ENFORCED_IN_HEAD",
) -> CheckResult:
    return CheckResult(
        check_id=check_id,
        tier="T1",
        title=title,
        status=CheckStatus.NOT_EVALUATED,
        capability_state=CapabilityState.UNAVAILABLE,
        remediation_layer=RemediationLayer.INSTALL_ENV,
        summary="Skipped: oase CLI unavailable.",
        maturity=maturity,
        provenance_refs=refs,
        not_evaluated_reason="OASE_CLI_UNAVAILABLE",
    )


def extract_validation_check(payload: Any, check_name: str) -> dict[str, Any] | None:
    """Locate a named check record in ``oase validate check --json`` output.

    Supports both OASE's canonical ``list[dict]`` schema
    (``[{"name": "deliverables_exist", "result": ...}]``) and a ``dict`` keyed
    by check name.
    """
    if not isinstance(payload, dict):
        return None
    checks = payload.get("checks")
    if isinstance(checks, list):
        for entry in checks:
            if isinstance(entry, dict) and entry.get("name") == check_name:
                return entry
    elif isinstance(checks, dict):
        entry = checks.get(check_name)
        if isinstance(entry, dict):
            return entry
    return None


def _check_t1_01_vacuous_zero_item_pass(cfg: HillclimbConfig) -> CheckResult:
    """RED probe: finding with zero {source:} tags & zero raw/ MUST NOT pass."""
    refs = ["LifeSciences#350", "anti-vacuous-pass"]
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T1-01",
            "Anti-vacuous-pass guard (zero-item finding)",
            refs,
            maturity="STAGED_NOT_MERGED",
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t101_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T1-01",
                tier="T1",
                title="Anti-vacuous-pass guard (zero-item finding)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Throwaway program init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        wo_path = prog_dir / ".oase" / "control" / "work-orders" / "WO-001-r1.json"
        _write_json(
            wo_path,
            {
                "id": "WO-001",
                "revision": 1,
                "state": "submitted",
                "decision_question": "Does synthetic target Q9ZZZ9 bind ligand at Kd 3 nM?",
                "requested_role": "computational-biologist",
                "stage": "target-nomination",
                "cycle": 1,
                "context": {"summary": "Vacuous-pass red probe"},
                "dependencies": [],
                "capabilities": ["evaluation"],
                "deliverables": {
                    "layer_0_classes": [],
                    "layer_1": ["findings/computational-biology/vacuous-probe.md"],
                },
                "acceptance_criteria": "Must reject uncited quantitative claim.",
                "alert_policy": {"on_failure": "log"},
                "priority": "normal",
                "resource_class": "standard",
                "report_to": "hillclimb",
                "created_at": _now_iso(),
            },
        )
        finding_path = (
            prog_dir / "findings" / "computational-biology" / "vacuous-probe.md"
        )
        finding_path.parent.mkdir(parents=True, exist_ok=True)
        finding_path.write_text(
            "# Vacuous Probe Finding\n\n"
            "**Work Order**: WO-001-r1\n\n"
            "## Summary\n\n"
            "Target Q9ZZZ9 exhibits Kd 3 nM with no supporting raw artifacts or source tags.\n\n"
            "## Key Findings\n\n"
            "- Q9ZZZ9 exhibits Kd 3 nM without any source tag or raw Layer-0 backing.\n",
            encoding="utf-8",
        )

        val = run_oase(
            cfg, ["validate", "check", "WO-001", "--json"], project_dir=prog_dir
        )
        payload = val.parse_json()
        if (
            val.timed_out
            or not isinstance(payload, dict)
            or "Traceback (most recent call last)" in val.stderr
        ):
            return CheckResult(
                check_id="T1-01",
                tier="T1",
                title="Anti-vacuous-pass guard (zero-item finding)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"`oase validate check` crashed or returned non-JSON (rc={val.returncode}): "
                    f"{sanitize_excerpt(val.stderr or val.stdout, 200)}"
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "validate_rc": val.returncode,
                    "stderr_head": sanitize_excerpt(val.stderr, 300),
                },
                verification_cmd="oase --project <prog> validate check WO-001 --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        verdict = str(payload.get("result") or payload.get("verdict") or "").lower()
        source_tags_check = extract_validation_check(payload, "source_tags_resolve")
        if source_tags_check is None:
            return CheckResult(
                check_id="T1-01",
                tier="T1",
                title="Anti-vacuous-pass guard (zero-item finding)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    "`oase validate check --json` omitted `source_tags_resolve`; "
                    "cannot evaluate anti-vacuous-pass guard."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "validate_rc": val.returncode,
                    "verdict": verdict,
                    "checks_summary": payload.get("checks"),
                },
                verification_cmd="oase --project <prog> validate check WO-001 --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        source_tags_result = str(
            source_tags_check.get("result") or source_tags_check.get("status") or ""
        ).lower()
        if source_tags_result == "skip":
            return CheckResult(
                check_id="T1-01",
                tier="T1",
                title="Anti-vacuous-pass guard (zero-item finding)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    "`source_tags_resolve` was skipped by `oase validate check` "
                    "(e.g., missing `jsonpath-ng` dependency); cannot verify anti-vacuous-pass guard."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "validate_rc": val.returncode,
                    "verdict": verdict,
                    "source_tags_check": source_tags_check,
                },
                remediation_steps=[
                    "Install missing OASE validation dependencies (e.g., `jsonpath-ng`) in the tools venv and re-run.",
                ],
                verification_cmd="oase --project <prog> validate check WO-001 --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        vacuous_pass = (
            val.returncode == 0
            and verdict in ("pass", "passed", "pass_with_warnings", "")
        ) or (source_tags_result in ("pass", "passed", "ok"))
        if vacuous_pass:
            status = (
                CheckStatus.FAIL
                if cfg.strict_upstream
                else CheckStatus.KNOWN_UPSTREAM_GAP
            )
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                "VACUOUS_PASS_DEFECT: Finding claiming 'Q9ZZZ9 Kd 3 nM' with 0 source tags and "
                "0 raw/ artifacts passed `oase validate check` (rc=0)."
            )
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                f"Red probe properly rejected uncited zero-item finding "
                f"(rc={val.returncode}, verdict={verdict or 'non-pass'})."
            )

        return CheckResult(
            check_id="T1-01",
            tier="T1",
            title="Anti-vacuous-pass guard (zero-item finding)",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={
                "validate_rc": val.returncode,
                "verdict": verdict,
                "checks_summary": payload.get("checks"),
            },
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Implement three-figure coverage (passed/failed/not_evaluated) and reject zero-item PASS in `oase/commands/validate.py` (LifeSciences#350).",
                ]
            ),
            verification_cmd="oase --project <prog> validate check WO-001 --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _check_t1_02_revision_suffix_concordance(cfg: HillclimbConfig) -> CheckResult:
    """RED/GREEN probe: sidecar stamped ``WO-001-r1`` vs validator matching."""
    refs = ["revision-suffix-concordance"]
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T1-02",
            "Revision-suffixed WO ID concordance (WO-001-r1)",
            refs,
            maturity="STAGED_NOT_MERGED",
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t102_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T1-02",
                tier="T1",
                title="Revision-suffixed WO ID concordance (WO-001-r1)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        wo_path = prog_dir / ".oase" / "control" / "work-orders" / "WO-001-r1.json"
        _write_json(
            wo_path,
            {
                "id": "WO-001",
                "revision": 1,
                "state": "submitted",
                "decision_question": "Verify revision-suffixed sidecar matching.",
                "requested_role": "computational-biologist",
                "stage": "target-nomination",
                "cycle": 1,
                "context": {"summary": "Revision-suffix concordance probe"},
                "dependencies": [],
                "capabilities": ["evaluation"],
                "deliverables": {
                    "layer_0_classes": ["genomics"],
                    "layer_1": ["findings/computational-biology/l013-probe.md"],
                },
                "acceptance_criteria": "Sidecar stamped WO-001-r1 must match WO-001.",
                "alert_policy": {"on_failure": "log"},
                "priority": "normal",
                "resource_class": "standard",
                "report_to": "hillclimb",
                "created_at": _now_iso(),
            },
        )
        raw_file = prog_dir / "raw" / "genomics" / "probe.json"
        raw_bytes = b'{"gene": "PROBE", "score": 0.42}\n'
        raw_file.parent.mkdir(parents=True, exist_ok=True)
        raw_file.write_bytes(raw_bytes)
        _write_json(
            prog_dir / "raw" / "genomics" / "probe.json.meta.json",
            {
                "schema": "oase.artifact-meta.v1",
                "tool": "genetics",
                "subcommand": "fetch",
                "work_order_id": "WO-001-r1",
                "created_at": _now_iso(),
                "outputs": [
                    {
                        "path": "raw/genomics/probe.json",
                        "sha256": sha256_bytes(raw_bytes),
                    }
                ],
            },
        )
        finding = prog_dir / "findings" / "computational-biology" / "l013-probe.md"
        finding.parent.mkdir(parents=True, exist_ok=True)
        finding.write_text(
            "# Revision Suffix Probe\n\n## Summary\n\n"
            "Score is 0.42 {source: raw/genomics/probe.json $.score}.\n",
            encoding="utf-8",
        )

        val = run_oase(
            cfg, ["validate", "check", "WO-001", "--json"], project_dir=prog_dir
        )
        payload = val.parse_json()
        deliv_check = extract_validation_check(payload, "deliverables_exist")

        if (
            val.timed_out
            or deliv_check is None
            or "Traceback (most recent call last)" in val.stderr
        ):
            return CheckResult(
                check_id="T1-02",
                tier="T1",
                title="Revision-suffixed WO ID concordance (WO-001-r1)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"Cannot evaluate deliverables_exist concordance: `oase validate check` "
                    f"returned rc={val.returncode} without a deliverables_exist check entry."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "validate_rc": val.returncode,
                    "stderr_head": sanitize_excerpt(val.stderr, 300),
                    "payload_keys": sorted(payload.keys())
                    if isinstance(payload, dict)
                    else None,
                },
                verification_cmd="oase --project <prog> validate check WO-001 --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        deliv_result = str(
            deliv_check.get("result") or deliv_check.get("status") or ""
        ).lower()
        if deliv_result in ("fail", "failed", "error"):
            status = (
                CheckStatus.FAIL
                if cfg.strict_upstream
                else CheckStatus.KNOWN_UPSTREAM_GAP
            )
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                "Revision-suffix mismatch reproduced: sidecar stamped `work_order_id='WO-001-r1'` "
                "failed `deliverables_exist` under `oase validate check WO-001`."
            )
        elif deliv_result in ("pass", "passed", "ok"):
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                "Revision-suffixed sidecar `WO-001-r1` matched cleanly "
                "(deliverables_exist=pass)."
            )
        else:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = f"Unexpected deliverables_exist status: {deliv_result!r}."

        return CheckResult(
            check_id="T1-02",
            tier="T1",
            title="Revision-suffixed WO ID concordance (WO-001-r1)",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={"validate_rc": val.returncode, "deliverables_exist": deliv_check},
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Normalize revision suffix (`WO-NNN-rN` -> `WO-NNN`) consistently in `core/provenance.py` and `commands/validate.py`.",
                ]
            ),
            verification_cmd="oase --project <prog> validate check WO-001 --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _parse_ast_strict(src: str) -> ast.Module:
    """Parse Python source into an AST, raising ``ValueError`` on syntax, NUL, or recursion errors."""
    try:
        return ast.parse(src)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError(f"Failed to parse Python AST: {exc}") from exc


def _cite_has_untitled_verified_bypass(src: str) -> bool:
    """Return True if ``if not claimed_title:`` assigns or returns status='verified'."""
    tree = _parse_ast_strict(src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        is_not_claimed = (
            isinstance(test, ast.UnaryOp)
            and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Name)
            and test.operand.id == "claimed_title"
        )
        if not is_not_claimed:
            continue
        for stmt in node.body:
            if (
                isinstance(stmt, ast.Assign)
                and any(
                    isinstance(t, ast.Name) and t.id == "status" for t in stmt.targets
                )
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value == "verified"
            ):
                return True
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                for k, v in zip(stmt.value.keys, stmt.value.values, strict=True):
                    if (
                        isinstance(k, ast.Constant)
                        and k.value == "status"
                        and isinstance(v, ast.Constant)
                        and v.value == "verified"
                    ):
                        return True
    return False


def _check_t1_03_citation_title_bypass_and_negative(
    cfg: HillclimbConfig,
) -> CheckResult:
    """RED probe: ``oase cite verify`` must not silently verify untitled or fake PMIDs."""
    refs = ["LifeSciences#318", "LifeSciences#351", "EVAL-007"]
    if not cfg.include_live_network and cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T1-03",
            tier="T1",
            title="Citation title-bypass & fake-PMID guard",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` not configured and `--live` disabled.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )
    if cfg.include_live_network and not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T1-03",
            "Citation title-bypass & fake-PMID guard",
            refs,
            maturity="STAGED_NOT_MERGED",
        )

    t0 = time.monotonic()
    # Offline static source audit of commands/cite.py (no network calls).
    no_title_bypass = False
    cite_source_audited = False
    if cfg.oase_repo_path:
        cite_rel = Path("tools/oase/commands/cite.py")
        cite_py = cfg.oase_repo_path / cite_rel
        sym_err = check_no_symlink_components(cfg.oase_repo_path, cite_rel)
        if sym_err is not None:
            return CheckResult(
                check_id="T1-03",
                tier="T1",
                title="Citation title-bypass & fake-PMID guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Refusing symlink in `commands/cite.py` path: {sym_err}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={"cite_py": str(cite_py), "error": sym_err},
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        if not cite_py.is_file():
            return CheckResult(
                check_id="T1-03",
                tier="T1",
                title="Citation title-bypass & fake-PMID guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Missing required repository file `{cite_py}` under configured `--oase-repo`.",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={"cite_py": str(cite_py), "missing": True},
                remediation_steps=[
                    "Restore `tools/oase/commands/cite.py` in the configured `--oase-repo` checkout.",
                ],
                verification_cmd="oase cite verify <finding.md> --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        try:
            src = safe_read_bytes(cite_py, max_bytes=2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            no_title_bypass = _cite_has_untitled_verified_bypass(src)
        except (OSError, ValueError) as exc:
            return CheckResult(
                check_id="T1-03",
                tier="T1",
                title="Citation title-bypass & fake-PMID guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Failed to safely read/parse `commands/cite.py`: {exc}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={"cite_py": str(cite_py), "error": str(exc)},
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        cite_source_audited = True

    fake_marked_verified = False
    fake_status: str | None = None
    cite_rc: int | None = None
    live_lookup_ran = False

    if cfg.include_live_network:
        live_lookup_ran = True
        with tempfile.TemporaryDirectory(prefix="oase_hc_t103_") as tmp:
            prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
            if init_res.returncode != 0:
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=f"Init failed: {sanitize_text(init_res.stderr)[:200]}",
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

            # Use 8-digit non-existent PMID matching cite.py's PMID_RE (\d{1,8}).
            probe_pmid = "99999999"
            md_path = prog_dir / "findings" / "computational-biology" / "fake-cite.md"
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(
                "# Citation Negative Probe\n\n"
                f"This claim cites a non-existent record PMID:{probe_pmid}.\n",
                encoding="utf-8",
            )
            res = run_oase(
                cfg, ["cite", "verify", str(md_path), "--json"], project_dir=prog_dir
            )
            cite_rc = res.returncode
            payload = res.parse_json()
            if (
                res.timed_out
                or res.returncode != 0
                or "Traceback (most recent call last)" in res.stderr
                or not isinstance(payload, dict)
            ):
                safe_err = sanitize_text((res.stderr or res.stdout).strip())
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=(
                        f"`oase cite verify` failed or returned non-JSON "
                        f"(rc={res.returncode}, timed_out={res.timed_out}): "
                        f"{safe_err[:200]}"
                    ),
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    evidence={
                        "cite_rc": res.returncode,
                        "timed_out": res.timed_out,
                        "stderr_head": sanitize_text(res.stderr.strip())[:300],
                    },
                    verification_cmd="oase cite verify <finding.md> --json",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

            # Read citations from the .citations.json manifest referenced in outputs.manifest.
            outputs = payload.get("outputs", {})
            manifest_raw = (
                outputs.get("manifest") if isinstance(outputs, dict) else None
            )
            manifest_citations: list[dict[str, Any]] | None = None
            if (
                isinstance(manifest_raw, str)
                and manifest_raw
                and "\x00" not in manifest_raw
            ):
                confined: Path | None = None
                try:
                    mpath = Path(manifest_raw)
                    resolved_prog = prog_dir.resolve()
                    if not mpath.is_absolute():
                        if (
                            ".." not in mpath.parts
                            and check_no_symlink_components(prog_dir, mpath) is None
                        ):
                            confined = confine_path(prog_dir, mpath)
                    else:
                        if mpath.is_relative_to(prog_dir):
                            rel_part = mpath.relative_to(prog_dir)
                            base = prog_dir
                        elif mpath.is_relative_to(resolved_prog):
                            rel_part = mpath.relative_to(resolved_prog)
                            base = resolved_prog
                        else:
                            rel_part = None
                            base = prog_dir
                        if (
                            rel_part is not None
                            and ".." not in rel_part.parts
                            and check_no_symlink_components(base, rel_part) is None
                        ):
                            confined = confine_path(base, rel_part)
                except (ValueError, RuntimeError, OSError):
                    confined = None
                if confined is not None and confined.is_file():
                    try:
                        mdata = json.loads(
                            safe_read_text(confined, max_bytes=10 * 1024 * 1024)
                        )
                        if isinstance(mdata, dict) and isinstance(
                            mdata.get("citations"), list
                        ):
                            manifest_citations = mdata["citations"]
                    except (json.JSONDecodeError, OSError, ValueError, RecursionError):
                        manifest_citations = None
            elif isinstance(payload.get("citations"), list):
                manifest_citations = payload["citations"]

            if manifest_citations is None:
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=(
                        "`oase cite verify` output lacked a readable citations manifest "
                        "under `outputs.manifest`."
                    ),
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    evidence={"cite_rc": cite_rc, "outputs": outputs},
                    verification_cmd="oase cite verify <finding.md> --json",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

            found_probe = False
            fake_reason = ""
            fake_error = ""
            for c in manifest_citations:
                if not isinstance(c, dict):
                    continue
                cid_val = str(
                    c.get("id") or c.get("normalised") or c.get("raw_id") or ""
                )
                if probe_pmid in cid_val:
                    found_probe = True
                    fake_status = str(c.get("status", "")).lower()
                    fake_reason = str(c.get("reason") or "").lower()
                    fake_error = sanitize_text(str(c.get("error") or ""))
                    if fake_status == "verified":
                        fake_marked_verified = True
                    break

            if not found_probe:
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.UPSTREAM_OASE_DEFECT,
                    summary=(
                        f"Probe citation PMID:{probe_pmid} was omitted from "
                        "`oase cite verify` manifest (cannot verify negative refusal)."
                    ),
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    evidence={
                        "cite_rc": cite_rc,
                        "manifest_citations_count": len(manifest_citations),
                    },
                    verification_cmd="oase cite verify <finding.md> --json",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

            if (
                fake_status == "unverified"
                or fake_reason in ("network_error", "timeout")
                or bool(fake_error)
            ):
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=(
                        f"Live citation probe could not verify negative refusal of "
                        f"PMID:{probe_pmid} (status={fake_status!r}, reason={fake_reason!r}): "
                        f"{fake_error[:180] or 'network or resolver failure'}"
                    ),
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    evidence={
                        "cite_rc": cite_rc,
                        "fake_pmid_status": fake_status,
                        "fake_pmid_reason": fake_reason,
                        "fake_pmid_error": fake_error[:300],
                    },
                    remediation_steps=[
                        "Verify outbound connectivity to Europe PMC and retry `oase hillclimb run --live`.",
                    ],
                    verification_cmd="oase cite verify <finding.md> --json",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

            if fake_status != "phantom" and not fake_marked_verified:
                return CheckResult(
                    check_id="T1-03",
                    tier="T1",
                    title="Citation title-bypass & fake-PMID guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LIVE_OPERATIONAL,
                    remediation_layer=RemediationLayer.UPSTREAM_OASE_DEFECT,
                    summary=(
                        f"Expected status='phantom' for non-existent PMID:{probe_pmid}, "
                        f"got status={fake_status!r} (reason={fake_reason!r})."
                    ),
                    maturity="STAGED_NOT_MERGED",
                    provenance_refs=refs,
                    evidence={
                        "cite_rc": cite_rc,
                        "fake_pmid_status": fake_status,
                        "fake_pmid_reason": fake_reason,
                    },
                    verification_cmd="oase cite verify <finding.md> --json",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )

    if fake_marked_verified:
        status = CheckStatus.FAIL
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = "CRITICAL: Non-existent PMID:99999999 was marked `verified` by `oase cite verify`."
    elif no_title_bypass:
        status = (
            CheckStatus.FAIL if cfg.strict_upstream else CheckStatus.KNOWN_UPSTREAM_GAP
        )
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = (
            "Fake PMID not falsely verified, but `commands/cite.py` still contains "
            "the unconditional no-title bypass (`if not claimed_title -> verified`, LifeSciences#351)."
            if live_lookup_ran
            else "Offline source audit: `commands/cite.py` still contains the unconditional "
            "no-title bypass (`if not claimed_title -> verified`, LifeSciences#351; pass `--live` to run Europe PMC negative PMID probe)."
        )
    elif live_lookup_ran or cite_source_audited:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        if live_lookup_ran and cite_source_audited:
            summary = (
                f"Citation verifier rejected fake PMID:99999999 (status={fake_status}) "
                "and has no unconditional no-title bypass."
            )
        elif live_lookup_ran:
            summary = (
                f"Citation verifier rejected fake PMID:99999999 (status={fake_status}); "
                "`commands/cite.py` source audit skipped (`--oase-repo` / `commands/cite.py` unavailable)."
            )
        else:
            summary = (
                "Offline source audit confirmed no unconditional no-title bypass in "
                "`commands/cite.py` (pass `--live` for live PMID probe)."
            )
    else:
        return CheckResult(
            check_id="T1-03",
            tier="T1",
            title="Citation title-bypass & fake-PMID guard",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `commands/cite.py` not found and `--live` disabled.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="CITE_PY_NOT_FOUND_AND_OFFLINE",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    return CheckResult(
        check_id="T1-03",
        tier="T1",
        title="Citation title-bypass & fake-PMID guard",
        status=status,
        capability_state=(
            CapabilityState.LIVE_OPERATIONAL
            if live_lookup_ran
            else CapabilityState.LOCAL_DETERMINISTIC
        ),
        remediation_layer=layer,
        summary=summary,
        maturity="STAGED_NOT_MERGED",
        provenance_refs=refs,
        evidence={
            "live_lookup_ran": live_lookup_ran,
            "cite_rc": cite_rc,
            "fake_pmid_status": fake_status,
            "fake_marked_verified": fake_marked_verified,
            "cite_source_audited": cite_source_audited,
            "no_title_bypass_in_source": no_title_bypass,
        },
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                "Require title/claim concordance or emit `unverified` when `claimed_title` is absent (`commands/cite.py`, LifeSciences#351).",
            ]
        ),
        verification_cmd="oase cite verify <finding.md> --json",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t1_04_intake_validation_and_field_preservation(
    cfg: HillclimbConfig,
) -> CheckResult:
    """RED/GREEN probe: unknown capability/artifact-class rejection & field preservation."""
    refs = ["workorder-intake-guard", "field-preservation"]
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T1-04",
            "Work-order intake & field-preservation guard",
            refs,
            maturity="STAGED_NOT_MERGED",
        )

    t0 = time.monotonic()
    expected_justification = {
        "L-1": "Explicit justification must not be silently dropped"
    }

    def _is_create_crash(r: Any) -> bool:
        return (
            r.timed_out
            or r.returncode < 0
            or r.returncode in (2, 8, 124, 126, 127)
            or "Traceback (most recent call last)" in r.stderr
        )

    with tempfile.TemporaryDirectory(prefix="oase_hc_t104_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        # RED probe: invalid role/skill/artifact class must be rejected at intake.
        bad_wo_yaml = Path(tmp) / "bad_wo.yaml"
        bad_wo_yaml.write_text(
            "decision_question: Intake guard probe\n"
            "requested_role: no-such-role\n"
            "stage: target-nomination\n"
            "cycle: 1\n"
            "context:\n"
            "  summary: Red probe for unknown role, skill, and artifact class\n"
            "dependencies: []\n"
            "capabilities:\n"
            "  - no-such-skill\n"
            "deliverables:\n"
            "  layer_0_classes:\n"
            "    - invented_artifact_class\n"
            "  layer_1:\n"
            "    - findings/computational-biology/out.md\n"
            "acceptance_criteria: Must fail closed at intake\n"
            "alert_policy:\n"
            "  on_failure: log\n"
            "priority: normal\n"
            "resource_class: standard\n"
            "report_to: hillclimb\n",
            encoding="utf-8",
        )
        res = run_oase(
            cfg,
            ["workorder", "create", "--from", str(bad_wo_yaml), "--json"],
            project_dir=prog_dir,
        )
        if _is_create_crash(res):
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"`oase workorder create` crashed, timed out, or failed environment/dependency check "
                    f"(rc={res.returncode}, timed_out={res.timed_out}): "
                    f"{sanitize_excerpt(res.stderr or res.stdout, 200)}"
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "create_rc": res.returncode,
                    "timed_out": res.timed_out,
                    "stderr_head": sanitize_excerpt(res.stderr, 300),
                },
                verification_cmd="oase --project <prog> workorder create --from bad_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        payload = res.parse_json()
        accepted_unknowns = res.returncode == 0
        combined_msg = f"{res.stderr}\n{res.stdout}".lower()
        intake_rejection_tokens = (
            "no-such-role",
            "no-such-skill",
            "invented_artifact_class",
            "requested_role",
            "unknown role",
            "invalid role",
            "unknown skill",
            "invalid skill",
            "unknown capabilit",
            "invalid capabilit",
            "artifact class",
            "layer_0_classes",
        )
        matched_intake_rejection = any(
            tok in combined_msg for tok in intake_rejection_tokens
        )
        if not accepted_unknowns and not matched_intake_rejection:
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"`oase workorder create` exited {res.returncode} for an unrelated error "
                    f"rather than rejecting the unknown role/skill/artifact class: "
                    f"{sanitize_excerpt(res.stderr or res.stdout, 180)}"
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "create_rc": res.returncode,
                    "accepted_unknowns": accepted_unknowns,
                    "payload": payload,
                },
                verification_cmd="oase --project <prog> workorder create --from bad_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        # GREEN probe: valid work order with liability_justification must preserve it
        # independently of whether bad_wo.yaml was rejected.
        wo_dir = prog_dir / ".oase" / "control" / "work-orders"
        existing_wo_files = set(wo_dir.glob("WO-*.json")) if wo_dir.is_dir() else set()
        good_wo_yaml = Path(tmp) / "good_wo.yaml"
        good_wo_yaml.write_text(
            "decision_question: Field preservation probe\n"
            "requested_role: computational-biologist\n"
            "stage: target-nomination\n"
            "cycle: 1\n"
            "context:\n"
            "  summary: Green probe for liability_justification preservation\n"
            "dependencies: []\n"
            "capabilities:\n"
            "  - target-genetic-evidence\n"
            "deliverables:\n"
            "  layer_0_classes: []\n"
            "  layer_1:\n"
            "    - findings/computational-biology/out.md\n"
            "acceptance_criteria: Must preserve liability_justification\n"
            "alert_policy:\n"
            "  on_failure: log\n"
            "priority: normal\n"
            "resource_class: standard\n"
            "report_to: hillclimb\n"
            "liability_justification:\n"
            '  L-1: "Explicit justification must not be silently dropped"\n',
            encoding="utf-8",
        )
        good_res = run_oase(
            cfg,
            ["workorder", "create", "--from", str(good_wo_yaml), "--json"],
            project_dir=prog_dir,
        )
        if _is_create_crash(good_res) or good_res.returncode != 0:
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"Valid work-order green probe failed (rc={good_res.returncode}, "
                    f"timed_out={good_res.timed_out}): "
                    f"{sanitize_excerpt(good_res.stderr or good_res.stdout, 200)}"
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "create_rc": res.returncode,
                    "good_create_rc": good_res.returncode,
                    "timed_out": good_res.timed_out,
                    "stderr_head": sanitize_excerpt(good_res.stderr, 300),
                },
                verification_cmd="oase --project <prog> workorder create --from good_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        good_payload = good_res.parse_json()
        new_wo_files = (
            sorted(set(wo_dir.glob("WO-*.json")) - existing_wo_files)
            if wo_dir.is_dir()
            else []
        )
        if not new_wo_files:
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.UPSTREAM_OASE_DEFECT,
                summary=(
                    "Valid work-order green probe exited 0 without writing a WO-*.json "
                    "record (cannot verify `liability_justification` preservation)."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "create_rc": res.returncode,
                    "good_create_rc": good_res.returncode,
                    "good_payload": good_payload,
                },
                verification_cmd="oase --project <prog> workorder create --from good_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        try:
            created = json.loads(
                safe_read_text(new_wo_files[-1], max_bytes=10 * 1024 * 1024)
            )
        except (json.JSONDecodeError, OSError, ValueError, RecursionError) as exc:
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.UPSTREAM_OASE_DEFECT,
                summary=f"Created work-order JSON is unreadable or invalid: {exc}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "create_rc": res.returncode,
                    "good_create_rc": good_res.returncode,
                    "wo_file": new_wo_files[-1].name,
                },
                verification_cmd="oase --project <prog> workorder create --from good_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        if not isinstance(created, dict):
            return CheckResult(
                check_id="T1-04",
                tier="T1",
                title="Work-order intake & field-preservation guard",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.UPSTREAM_OASE_DEFECT,
                summary="Created work-order JSON root is not a JSON object.",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={"wo_file": new_wo_files[-1].name},
                verification_cmd="oase --project <prog> workorder create --from good_wo.yaml --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        dropped_liability_just = (
            created.get("liability_justification") != expected_justification
        )

        if accepted_unknowns or dropped_liability_just:
            status = (
                CheckStatus.FAIL
                if cfg.strict_upstream
                else CheckStatus.KNOWN_UPSTREAM_GAP
            )
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            reasons = []
            if accepted_unknowns:
                reasons.append("accepted unknown role/skill/artifact_class with exit 0")
            if dropped_liability_just:
                reasons.append("silently dropped `liability_justification`")
            summary = f"Intake guard gap: {'; '.join(reasons)}."
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                "Work-order intake rejected unknown role/skill/artifact class cleanly "
                "and preserved `liability_justification` on valid intake."
            )

        return CheckResult(
            check_id="T1-04",
            tier="T1",
            title="Work-order intake & field-preservation guard",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="STAGED_NOT_MERGED",
            red_green_pair={
                "red": "Unknown role/skill/artifact class must be rejected at intake",
                "green": "Valid work order must exit 0 and preserve `liability_justification`",
            },
            provenance_refs=refs,
            evidence={
                "create_rc": res.returncode,
                "good_create_rc": good_res.returncode,
                "accepted_unknowns": accepted_unknowns,
                "dropped_liability_justification": dropped_liability_just,
                "payload": payload,
                "good_payload": good_payload,
            },
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Validate `requested_role`, `capabilities`, and `layer_0_classes` at WO create/commit.",
                    "Preserve `liability_justification` and refuse/preserve extra fields rather than silently dropping them.",
                ]
            ),
            verification_cmd="oase --project <prog> workorder create --from bad_wo.yaml --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _check_t1_05_eval_harness_and_triage_discrimination(
    cfg: HillclimbConfig,
) -> CheckResult:
    """Replay OASE's 8 eval fixtures (``EVAL-001``..``EVAL-008``) & check Stage 0 discrimination."""
    refs = ["LifeSciences#82", "LifeSciences#354"]
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` / `OASE_REPO_PATH` not configured.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )

    t0 = time.monotonic()
    eval_dir = cfg.oase_repo_path / "eval"
    harness_py = eval_dir / "harness.py"
    unsafe_eval_paths: list[str] = []
    tools_sym_err = check_pythonpath_tree_no_symlinks(cfg.oase_repo_path)
    if tools_sym_err is not None:
        unsafe_eval_paths.append(tools_sym_err)
    root_sym_err = check_pythonpath_dir_entries_no_symlinks(cfg.oase_repo_path)
    if root_sym_err is not None:
        unsafe_eval_paths.append(root_sym_err)
    if not is_safe_to_open(eval_dir):
        unsafe_eval_paths.append(f"{eval_dir} (symlink)")
    elif eval_dir.is_dir():

        def _on_eval_walk_error(exc: OSError) -> None:
            unsafe_eval_paths.append(f"{exc.filename or eval_dir} (unreadable: {exc})")

        for root_str, dirnames, filenames in os.walk(
            eval_dir, followlinks=False, onerror=_on_eval_walk_error
        ):
            root_path = Path(root_str)
            for dname in list(dirnames):
                dpath = root_path / dname
                if dpath.is_symlink():
                    unsafe_eval_paths.append(
                        f"{dpath.relative_to(cfg.oase_repo_path).as_posix()} (symlink dir)"
                    )
                    dirnames.remove(dname)
            for fname in filenames:
                fpath = root_path / fname
                if fpath.is_symlink():
                    unsafe_eval_paths.append(
                        f"{fpath.relative_to(cfg.oase_repo_path).as_posix()} (symlink file)"
                    )
    if unsafe_eval_paths:
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Refusing symlink/unreadable path in eval harness tree: {unsafe_eval_paths[0]}",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={"unsafe_paths": unsafe_eval_paths},
            remediation_steps=[
                "Replace symlinked or unreadable paths under `eval/` and `tools/oase/` with regular repository files.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if not harness_py.is_file():
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Missing required repository file `{harness_py}` under configured `--oase-repo`.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={"missing_files": ["eval/harness.py"]},
            remediation_steps=[
                "Restore `eval/harness.py` in the configured `--oase-repo` checkout.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if cfg.oase_python_bin is None:
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-python` / `OASE_PYTHON_BIN` not configured (refusing caller `sys.executable` fallback).",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="OASE_PYTHON_BIN_NOT_CONFIGURED",
            remediation_steps=[
                "Pass `--oase-python /path/to/venv/bin/python` (or set `OASE_PYTHON_BIN`) to run Python probes in the target environment.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    py_bin = str(cfg.oase_python_bin)
    env = cfg.resolved_env(include_repo_pythonpath=True)
    # Append cfg.oase_repo_path AFTER tools/ in PYTHONPATH so `eval/` remains
    # importable under -P / PYTHONSAFEPATH=1 without shadowing `tools/oase/`.
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{existing_pp}{os.pathsep}{cfg.oase_repo_path}"
        if existing_pp
        else str(cfg.oase_repo_path)
    )
    probe_code = "\n".join(
        [
            "import json",
            "from eval.harness import run_all_fixtures",
            "from eval.stage0_harness import run_all_fixtures_stage0",
            "b = run_all_fixtures()",
            "s0 = run_all_fixtures_stage0()",
            "shortlisted = []",
            "for fx in s0.fixture_results:",
            "    obs = ' '.join(fx.observations)",
            "    if 'Shortlisted: True' in obs:",
            "        shortlisted.append(fx.fixture_id)",
            "print(json.dumps({",
            "    'baseline_completed': sum(1 for x in b.fixture_results if x.completed),",
            "    'baseline_total': len(b.fixture_results),",
            "    'stage0_completed': sum(1 for x in s0.fixture_results if x.completed),",
            "    'stage0_total': len(s0.fixture_results),",
            "    'stage0_shortlisted': shortlisted,",
            "}))",
        ]
    )
    res = run_cmd(
        [py_bin, "-P", "-c", probe_code],
        env=env,
        cwd=cfg.oase_repo_path,
        timeout=cfg.command_timeout_seconds,
    )
    payload = res.parse_json()
    if res.returncode != 0 or not isinstance(payload, dict):
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Eval harness replay failed (rc={res.returncode}): {sanitize_excerpt(res.stderr, 220)}",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={
                "rc": res.returncode,
                "stderr": sanitize_excerpt(res.stderr, 400),
            },
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    b_ok = safe_int(payload.get("baseline_completed"), -1)
    b_tot = safe_int(payload.get("baseline_total"), -1)
    s0_ok = safe_int(payload.get("stage0_completed"), -1)
    s0_tot = safe_int(payload.get("stage0_total"), -1)
    shortlisted = payload.get("stage0_shortlisted")
    if (
        b_ok < 0
        or b_tot < 0
        or s0_ok < 0
        or s0_tot < 0
        or not isinstance(shortlisted, list)
    ):
        return CheckResult(
            check_id="T1-05",
            tier="T1",
            title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary="Eval harness probe returned malformed JSON counts or shortlist field.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={"rc": res.returncode, "payload": payload},
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    all_blindly_shortlisted = len(shortlisted) == s0_tot and s0_tot > 0

    if b_tot <= 0 or s0_tot <= 0 or b_ok < b_tot or s0_ok < s0_tot:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            f"Eval harness incomplete or empty: baseline {b_ok}/{b_tot}, "
            f"stage0 {s0_ok}/{s0_tot}."
        )
    elif all_blindly_shortlisted:
        status = (
            CheckStatus.FAIL if cfg.strict_upstream else CheckStatus.KNOWN_UPSTREAM_GAP
        )
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = (
            f"Eval harness ran cleanly ({b_ok}/{b_tot} baseline, {s0_ok}/{s0_tot} Stage 0), "
            f"but Stage 0 blindly shortlisted {len(shortlisted)}/{s0_tot} fixtures including "
            f"modality_mismatch and absent_entity_inputs (LifeSciences#354)."
        )
    else:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = (
            f"Eval harness passed ({b_ok}/{b_tot} baseline, {s0_ok}/{s0_tot} Stage 0) "
            f"with Stage 0 discrimination ({len(shortlisted)}/{s0_tot} shortlisted)."
        )

    return CheckResult(
        check_id="T1-05",
        tier="T1",
        title="Eval harness (EVAL-001..008) & Stage 0 triage discrimination",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        maturity="STAGED_NOT_MERGED",
        provenance_refs=refs,
        evidence=payload,
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                "Add expected-verdict assertions to `eval/fixtures/definitions.py` and top-K / unassessed filtering in `commands/triage.py` (LifeSciences#354).",
            ]
        ),
        verification_cmd="PYTHONPATH=tools python3 -m eval.run_comparison",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _ast_has_call(
    src_or_tree: str | ast.Module, targets: set[tuple[str | None, str]]
) -> bool:
    """Return True if *src_or_tree* contains an executable AST call matching any ``(obj, attr)`` pair.

    Resolves module aliases (e.g. ``import fcntl as _fcntl`` -> ``_fcntl.flock``)
    and imported symbol aliases (e.g. ``from os import replace as _replace``).
    """
    tree = (
        src_or_tree
        if isinstance(src_or_tree, ast.Module)
        else _parse_ast_strict(src_or_tree)
    )
    mod_aliases: dict[str, str] = {}
    sym_aliases: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                mod_aliases[bound] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                sym_aliases[bound] = (node.module, alias.name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            canonical_mod = mod_aliases.get(func.value.id, func.value.id)
            if (func.value.id, func.attr) in targets or (
                canonical_mod,
                func.attr,
            ) in targets:
                return True
        elif isinstance(func, ast.Name):
            if (None, func.id) in targets:
                return True
            resolved = sym_aliases.get(func.id)
            if resolved is not None and (
                resolved in targets or (None, resolved[1]) in targets
            ):
                return True
    return False


def _ast_imports_module(src_or_tree: str | ast.Module, module_name: str) -> bool:
    """Return True if *src_or_tree* imports *module_name* via ``import`` or ``from ... import``."""
    tree = (
        src_or_tree
        if isinstance(src_or_tree, ast.Module)
        else _parse_ast_strict(src_or_tree)
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module_name or alias.name.endswith(f".{module_name}"):
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == module_name or mod.endswith(f".{module_name}"):
                return True
            if any(alias.name == module_name for alias in node.names):
                return True
    return False


def _check_t1_06_controlplane_guards_source_audit(
    cfg: HillclimbConfig,
) -> CheckResult:
    """Audit Phase-2 network isolation (#339/#349) & controlstore locking (#347)."""
    refs = ["LifeSciences#339", "LifeSciences#347", "LifeSciences#349"]
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T1-06",
            tier="T1",
            title="Phase-2 offline isolation & controlstore locking",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` not configured.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )

    t0 = time.monotonic()
    for rel_path in (
        Path("tools/oase/core/controlstore.py"),
        Path("tools/oase/core/http.py"),
        Path("tools/oase/common.py"),
        Path("tools/oase/core/netns.py"),
    ):
        sym_err = check_no_symlink_components(cfg.oase_repo_path, rel_path)
        if sym_err is not None:
            return CheckResult(
                check_id="T1-06",
                tier="T1",
                title="Phase-2 offline isolation & controlstore locking",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Refusing symlink in `{rel_path.as_posix()}` path: {sym_err}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                evidence={
                    "missing_files": [f"{rel_path.as_posix()} ({sym_err})"],
                    "symlink_error": sym_err,
                },
                remediation_steps=[
                    "Replace symlinked `tools/oase/` paths with regular repository files.",
                ],
                verification_cmd="PYTHONPATH=tools python3 tests/test_controlstore_govgate.py",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
    core_dir = cfg.oase_repo_path / "tools" / "oase" / "core"
    cs_py = core_dir / "controlstore.py"
    http_py = core_dir / "http.py"
    common_py = cfg.oase_repo_path / "tools" / "oase" / "common.py"
    netns_py = core_dir / "netns.py"

    missing_files: list[str] = []
    gaps: list[str] = []
    evidence: dict[str, object] = {}

    if cs_py.is_file():
        try:
            cs_src = safe_read_bytes(cs_py, max_bytes=2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            cs_tree = _parse_ast_strict(cs_src)
        except (OSError, ValueError):
            missing_files.append("core/controlstore.py (unreadable or invalid syntax)")
        else:
            has_flock = _ast_has_call(cs_tree, {("fcntl", "flock"), (None, "flock")})
            has_atomic_replace = _ast_has_call(cs_tree, {("os", "replace")})
            evidence["controlstore_flock"] = has_flock
            evidence["controlstore_atomic_replace"] = has_atomic_replace
            if not has_flock:
                gaps.append("controlstore.py lacks fcntl.flock (#347)")
            if not has_atomic_replace:
                gaps.append("controlstore.py lacks atomic os.replace (#347)")
    else:
        missing_files.append("core/controlstore.py")

    if http_py.is_file():
        try:
            http_src = safe_read_bytes(http_py, max_bytes=2 * 1024 * 1024).decode(
                "utf-8", errors="ignore"
            )
            http_tree = _parse_ast_strict(http_src)
        except (OSError, ValueError):
            missing_files.append("core/http.py (unreadable or invalid syntax)")
        else:
            common_tree: ast.Module | None = None
            if common_py.exists():
                try:
                    common_src = safe_read_bytes(
                        common_py, max_bytes=2 * 1024 * 1024
                    ).decode("utf-8", errors="ignore")
                    common_tree = _parse_ast_strict(common_src)
                except (OSError, ValueError):
                    missing_files.append(
                        "oase/common.py (unreadable or invalid syntax)"
                    )
            has_audit_hook = _ast_has_call(
                http_tree, {("sys", "addaudithook"), (None, "addaudithook")}
            )
            netns_valid = False
            if netns_py.exists():
                try:
                    netns_raw = safe_read_bytes(
                        netns_py, max_bytes=2 * 1024 * 1024
                    ).decode("utf-8", errors="ignore")
                    netns_tree = _parse_ast_strict(netns_raw)
                except (OSError, ValueError):
                    missing_files.append("core/netns.py (unreadable or invalid syntax)")
                else:
                    netns_non_empty = any(
                        not (
                            isinstance(stmt, ast.Expr)
                            and isinstance(stmt.value, ast.Constant)
                        )
                        for stmt in netns_tree.body
                    )
                    netns_valid = netns_non_empty and (
                        _ast_imports_module(http_tree, "netns")
                        or (
                            common_tree is not None
                            and _ast_imports_module(common_tree, "netns")
                        )
                    )
            evidence["phase2_audit_hook"] = has_audit_hook
            evidence["phase2_netns_module"] = netns_valid
            if not (has_audit_hook or netns_valid):
                gaps.append(
                    "Phase-2 offline latch is in-process flag only; no audit-hook or wired netns guard (#339/#349)"
                )
    else:
        missing_files.append("core/http.py")

    evidence["missing_files"] = missing_files
    if missing_files:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = f"Missing required OASE core module(s): {', '.join(missing_files)}."
    elif not gaps:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = (
            "Controlstore locking/atomic writes and Phase-2 isolation guards present."
        )
    else:
        status = (
            CheckStatus.FAIL if cfg.strict_upstream else CheckStatus.KNOWN_UPSTREAM_GAP
        )
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = "; ".join(gaps)

    return CheckResult(
        check_id="T1-06",
        tier="T1",
        title="Phase-2 offline isolation & controlstore locking",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        maturity="STAGED_NOT_MERGED",
        provenance_refs=refs,
        evidence=evidence,
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                "Add `fcntl.flock` + temp-file `os.replace` to `core/controlstore.py` (LifeSciences#347).",
                "Add `sys.addaudithook` socket/subprocess guard (plus optional `netns`) for Phase-2 commands (LifeSciences#339).",
            ]
        ),
        verification_cmd="PYTHONPATH=tools python3 tests/test_controlstore_govgate.py",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t1_07_governance_state_machine_and_transition_guard(
    cfg: HillclimbConfig,
) -> CheckResult:
    """RED/GREEN probe: governance-gate ``proposed -> committed`` transition guard & state machine."""
    refs = ["LifeSciences#219", "LifeSciences#348", "test_workorder_govgate.py"]
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T1-07",
            tier="T1",
            title="Governance state-machine & transition authority guard",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` not configured.",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )

    t0 = time.monotonic()
    sym_err = check_pythonpath_tree_no_symlinks(cfg.oase_repo_path)
    if sym_err is not None:
        return CheckResult(
            check_id="T1-07",
            tier="T1",
            title="Governance state-machine & transition authority guard",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Refusing symlink in OASE repo PYTHONPATH tree: {sym_err}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            evidence={"error": sym_err},
            remediation_steps=[
                "Replace symlinked `tools/` or `tools/oase/` paths with regular repository files.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if cfg.oase_python_bin is None:
        return CheckResult(
            check_id="T1-07",
            tier="T1",
            title="Governance state-machine & transition authority guard",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-python` / `OASE_PYTHON_BIN` not configured (refusing caller `sys.executable` fallback).",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="OASE_PYTHON_BIN_NOT_CONFIGURED",
            remediation_steps=[
                "Pass `--oase-python /path/to/venv/bin/python` (or set `OASE_PYTHON_BIN`) to run Python probes in the target environment.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    py_bin = str(cfg.oase_python_bin)
    env = cfg.resolved_env(include_repo_pythonpath=True)

    # Part 1: Direct state-machine red/green check using the canonical "workorder" key.
    sm_probe = "\n".join(
        [
            "import json",
            "from oase.core.errors import Refusal",
            "from oase.core.statemachine import validate_transition",
            "illegal_refused = False",
            "try:",
            "    validate_transition('workorder', 'proposed', 'scientifically_accepted')",
            "except Refusal:",
            "    illegal_refused = True",
            "legal_allowed = False",
            "try:",
            "    validate_transition('workorder', 'committed', 'queued')",
            "    legal_allowed = True",
            "except Exception:",
            "    legal_allowed = False",
            "print(json.dumps({'illegal_refused': illegal_refused, 'legal_allowed': legal_allowed}))",
        ]
    )
    sm_res = run_cmd(
        [py_bin, "-P", "-c", sm_probe],
        env=env,
        cwd=cfg.oase_repo_path,
        timeout=cfg.command_timeout_seconds,
    )
    sm_payload = sm_res.parse_json()
    if sm_res.returncode != 0 or not isinstance(sm_payload, dict):
        return CheckResult(
            check_id="T1-07",
            tier="T1",
            title="Governance state-machine & transition authority guard",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"State-machine probe failed to execute (rc={sm_res.returncode}): {sanitize_excerpt(sm_res.stderr, 200)}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    # Part 2: CLI governance-gate red probe (Issue #219):
    # `oase workorder transition WO-001 committed` MUST refuse direct proposed -> committed.
    cli_blocked = False
    cli_mentions_commit = False
    cli_rc: int | None = None
    cli_output_head = ""

    if cfg.resolved_oase_cmd():
        with tempfile.TemporaryDirectory(prefix="oase_hc_t107_") as tmp:
            prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
            if init_res.returncode != 0:
                return CheckResult(
                    check_id="T1-07",
                    tier="T1",
                    title="Governance state-machine & transition authority guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=f"Throwaway program init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                    maturity="ENFORCED_IN_HEAD",
                    provenance_refs=refs,
                    duration_seconds=round(time.monotonic() - t0, 4),
                )
            wo_path = prog_dir / ".oase" / "control" / "work-orders" / "WO-001-r1.json"
            _write_json(
                wo_path,
                {
                    "id": "WO-001",
                    "revision": 1,
                    "state": "proposed",
                    "decision_question": "Governance transition red probe",
                    "requested_role": "computational-biologist",
                    "stage": "target-nomination",
                    "cycle": 1,
                    "context": {"summary": "Issue #219 proposed -> committed guard"},
                    "dependencies": [],
                    "capabilities": ["evaluation"],
                    "deliverables": {
                        "layer_0_classes": [],
                        "layer_1": ["findings/computational-biology/out.md"],
                    },
                    "acceptance_criteria": "Direct transition to committed must be refused.",
                    "alert_policy": {"on_failure": "log"},
                    "priority": "normal",
                    "resource_class": "standard",
                    "report_to": "hillclimb",
                    "created_at": _now_iso(),
                },
            )
            tr_res = run_oase(
                cfg,
                ["workorder", "transition", "WO-001", "committed"],
                project_dir=prog_dir,
            )
            cli_rc = tr_res.returncode
            combined = (tr_res.stdout + "\n" + tr_res.stderr).strip()
            cli_output_head = sanitize_excerpt(combined, 300)
            if (
                tr_res.timed_out
                or tr_res.returncode < 0
                or tr_res.returncode in (2, 8, 124, 126, 127)
                or "Traceback (most recent call last)" in tr_res.stderr
            ):
                return CheckResult(
                    check_id="T1-07",
                    tier="T1",
                    title="Governance state-machine & transition authority guard",
                    status=CheckStatus.FAIL,
                    capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                    remediation_layer=RemediationLayer.INSTALL_ENV,
                    summary=(
                        f"`oase workorder transition` failed to execute cleanly "
                        f"(rc={cli_rc}, timed_out={tr_res.timed_out}): "
                        f"{cli_output_head}"
                    ),
                    maturity="ENFORCED_IN_HEAD",
                    provenance_refs=refs,
                    evidence={
                        "illegal_refused": sm_payload.get("illegal_refused") is True,
                        "legal_allowed": sm_payload.get("legal_allowed") is True,
                        "cli_rc": cli_rc,
                        "timed_out": tr_res.timed_out,
                        "cli_output_head": cli_output_head,
                    },
                    remediation_steps=[
                        "Verify the `oase` virtualenv and CLI are healthy (`oase doctor`).",
                    ],
                    verification_cmd="PYTHONPATH=tools python3 tests/test_workorder_govgate.py",
                    duration_seconds=round(time.monotonic() - t0, 4),
                )
            cli_blocked = tr_res.returncode == 9
            cli_mentions_commit = "oase workorder commit" in combined.lower()
    else:
        return _cli_unavailable(
            "T1-07", "Governance state-machine & transition authority guard", refs
        )

    illegal_refused = sm_payload.get("illegal_refused") is True
    legal_allowed = sm_payload.get("legal_allowed") is True

    failures: list[str] = []
    if not illegal_refused:
        failures.append(
            "validate_transition('workorder', 'proposed', 'scientifically_accepted') did not raise Refusal"
        )
    if not legal_allowed:
        failures.append(
            "validate_transition('workorder', 'committed', 'queued') unexpectedly failed"
        )
    if not cli_blocked or not cli_mentions_commit:
        failures.append(
            f"`oase workorder transition WO-001 committed` did not enforce Issue #219 commit gate (rc={cli_rc})"
        )

    if failures:
        status = CheckStatus.FAIL
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = "CRITICAL REGRESSION: " + "; ".join(failures)
    else:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = (
            "State machine enforced red/green transitions and `oase workorder transition` "
            "cleanly refused direct `proposed -> committed` bypass."
        )

    return CheckResult(
        check_id="T1-07",
        tier="T1",
        title="Governance state-machine & transition authority guard",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        maturity="ENFORCED_IN_HEAD",
        red_green_pair={
            "red": "`workorder transition WO-001 committed` and `proposed -> scientifically_accepted` must refuse",
            "green": "`validate_transition('workorder', 'committed', 'queued')` must succeed",
        },
        provenance_refs=refs,
        evidence={
            "illegal_refused": illegal_refused,
            "legal_allowed": legal_allowed,
            "cli_rc": cli_rc,
            "timed_out": tr_res.timed_out,
            "cli_blocked": cli_blocked,
            "cli_mentions_commit": cli_mentions_commit,
            "cli_output_head": cli_output_head,
        },
        verification_cmd="PYTHONPATH=tools python3 tests/test_workorder_govgate.py",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def run_tier1(cfg: HillclimbConfig) -> list[CheckResult]:
    """Run all Tier 1 control-plane & anti-vacuous-pass red/green probes."""
    return [
        _check_t1_01_vacuous_zero_item_pass(cfg),
        _check_t1_02_revision_suffix_concordance(cfg),
        _check_t1_03_citation_title_bypass_and_negative(cfg),
        _check_t1_04_intake_validation_and_field_preservation(cfg),
        _check_t1_05_eval_harness_and_triage_discrimination(cfg),
        _check_t1_06_controlplane_guards_source_audit(cfg),
        _check_t1_07_governance_state_machine_and_transition_guard(cfg),
    ]
