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

"""Tier 0: Preflight, environment stamp, static cross-tier checkers, and threshold resolution."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from ..core.paths import is_safe_to_open
from .config import HillclimbConfig
from .models import CapabilityState, CheckResult, CheckStatus, RemediationLayer
from .runner_utils import (
    check_pythonpath_tree_no_symlinks,
    init_throwaway_program,
    run_cmd,
    run_oase,
    sanitize_excerpt,
    sanitize_text,
)

STATIC_CHECKERS = (
    "check_invocations.py",
    "check_artifact_paths.py",
    "check_relay_codes.py",
    "check_skill_uris.py",
    "check_threshold_names.py",
    "check_assessment_core.py",
)


def _check_t0_01_cli_and_doctor(cfg: HillclimbConfig) -> CheckResult:
    t0 = time.monotonic()
    ver = run_oase(cfg, ["--version"])
    if ver.returncode != 0:
        return CheckResult(
            check_id="T0-01",
            tier="T0",
            title="oase CLI & doctor readiness",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"oase CLI failed --version (rc={ver.returncode}): {sanitize_excerpt(ver.stderr, 240)}",
            provenance_refs=["oase-doctor-readiness"],
            evidence={
                "returncode": ver.returncode,
                "stderr": sanitize_excerpt(ver.stderr, 400),
            },
            remediation_steps=[
                "Run `tools/bootstrap-preflight.sh` then `tools/install.sh` inside the oase repository.",
                "Ensure `oase` is on PATH or pass `--oase-bin` / `--oase-python` + `--oase-repo`.",
            ],
            verification_cmd="oase --version && oase doctor --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    with tempfile.TemporaryDirectory(prefix="oase_hc_t001_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T0-01",
                tier="T0",
                title="oase CLI & doctor readiness",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"oase init failed (rc={init_res.returncode}): {sanitize_excerpt(init_res.stderr, 200)}",
                provenance_refs=["oase-doctor-readiness"],
                evidence={
                    "version": ver.stdout.strip(),
                    "init_rc": init_res.returncode,
                },
                verification_cmd="oase init <prog> && oase --project <prog> doctor --json",
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        doc = run_oase(cfg, ["doctor", "--json"], project_dir=prog_dir)
    payload = doc.parse_json()
    if payload is None:
        return CheckResult(
            check_id="T0-01",
            tier="T0",
            title="oase CLI & doctor readiness",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"oase doctor --json did not return valid JSON (rc={doc.returncode}).",
            provenance_refs=["oase-doctor-readiness"],
            evidence={
                "version": ver.stdout.strip(),
                "doctor_rc": doc.returncode,
                "stdout_head": sanitize_excerpt(doc.stdout, 300),
                "stderr_head": sanitize_excerpt(doc.stderr, 300),
            },
            remediation_steps=[
                "Run `oase doctor` directly to inspect broken checks or missing Python dependencies.",
            ],
            verification_cmd="oase doctor --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    checks = payload.get("checks") if isinstance(payload, dict) else None
    checks_list = checks if isinstance(checks, list) else []
    failed_checks = [
        str(c.get("name") or c.get("id") or "unknown")
        for c in checks_list
        if isinstance(c, dict)
        and str(c.get("status", "")).lower() in ("fail", "failed", "error")
    ]
    warn_checks = [
        str(c.get("name") or c.get("id") or "unknown")
        for c in checks_list
        if isinstance(c, dict)
        and str(c.get("status", "")).lower() in ("warn", "warning")
    ]
    payload_ok = payload.get("ok") is True if isinstance(payload, dict) else False
    is_healthy = (
        doc.returncode == 0
        and payload_ok
        and len(checks_list) > 0
        and not failed_checks
    )
    status = CheckStatus.PASS if is_healthy else CheckStatus.FAIL
    health_word = "healthy" if status == CheckStatus.PASS else "unhealthy"
    return CheckResult(
        check_id="T0-01",
        tier="T0",
        title="oase CLI & doctor readiness",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=(
            RemediationLayer.NONE
            if status == CheckStatus.PASS
            else RemediationLayer.INSTALL_ENV
        ),
        summary=(
            f"oase {ver.stdout.strip()} {health_word}: {len(checks_list)} doctor checks, "
            f"{len(failed_checks)} failed, {len(warn_checks)} warnings."
        ),
        provenance_refs=["oase-doctor-readiness"],
        evidence={
            "version": ver.stdout.strip(),
            "doctor_rc": doc.returncode,
            "ok": payload_ok,
            "total_doctor_checks": len(checks_list),
            "failed_checks": failed_checks,
            "warn_checks": warn_checks,
        },
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                f"Resolve failing doctor checks: {', '.join(failed_checks) or 'non-zero exit'}.",
                "Re-run `tools/bootstrap-preflight.sh` and `tools/install.sh`.",
            ]
        ),
        verification_cmd="oase doctor --json",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t0_02_env_stamp(cfg: HillclimbConfig) -> CheckResult:
    t0 = time.monotonic()
    used_plan_fallback = False
    res = run_oase(cfg, ["env", "show", "--json"])
    if res.returncode != 0 and "no such command" in (res.stderr + res.stdout).lower():
        used_plan_fallback = True
        res = run_oase(cfg, ["env", "plan", "--json"])

    if res.returncode != 0:
        return CheckResult(
            check_id="T0-02",
            tier="T0",
            title="ENV_VERSION deterministic manifest",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"`oase env show --json` failed (rc={res.returncode}): {sanitize_excerpt(res.stderr, 200)}",
            provenance_refs=["LifeSciences#339", "test_envstamp.py"],
            evidence={
                "returncode": res.returncode,
                "stderr": sanitize_excerpt(res.stderr, 300),
            },
            remediation_steps=[
                "Verify `oase env show --json` works and the environment manifest is provisioned."
            ],
            verification_cmd="oase env show --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    payload = res.parse_json()
    if isinstance(payload, dict):
        env_ver = payload.get("env_version")
        env_ver_str = env_ver if isinstance(env_ver, str) else ""
        is_plan_schema = used_plan_fallback or (
            "provisioned" not in payload and "would_change" in payload
        )
        if is_plan_schema:
            provisioned = bool(env_ver_str.strip())
            drift_raw = payload.get("would_change")
            drifted = drift_raw is not False
        else:
            provisioned = payload.get("provisioned") is True
            drift_raw = payload.get("drifted")
            drifted = drift_raw is not False
        is_unpinned = (
            not provisioned
            or not env_ver_str.startswith("sha256:")
            or "unpinned" in env_ver_str.lower()
            or "volatile" in env_ver_str.lower()
        )
        if not provisioned or not env_ver_str:
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                f"ENV_VERSION stamp absent at `{payload.get('tools_home', 'OASE_TOOLS_HOME')}` "
                "(provisioned=False; artifacts will record an unpinned developer stamp)."
            )
        elif drifted:
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                "ENV_VERSION has drifted from the installed environment manifest."
                if drift_raw is True
                else "ENV_VERSION drift status missing or non-boolean in JSON output (refusing fail-open pass)."
            )
        elif is_unpinned:
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = f"ENV_VERSION is unpinned/volatile ({env_ver_str!r}); artifacts not reproducible."
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                f"Deterministic ENV_VERSION manifest verified ({env_ver_str[:23]}...)."
            )
        evidence: dict[str, object] = {
            "tools_home": payload.get("tools_home"),
            "env_version": env_ver,
            "provisioned": provisioned,
            "drifted": drifted,
            "unpinned_detected": is_unpinned,
        }
    else:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            "`oase env show --json` did not return a valid JSON object "
            "(refusing plain-text fail-open pass)."
        )
        evidence = {"output_preview": sanitize_excerpt(res.stdout, 300)}

    return CheckResult(
        check_id="T0-02",
        tier="T0",
        title="ENV_VERSION deterministic manifest",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        provenance_refs=["test_envstamp.py", "test_volatile_stamp_warning.py"],
        evidence=evidence,
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                "Provision a pinned tools environment via `tools/install.sh` and `source <tools-home>/env.sh` so ENV_VERSION is sha256-pinned."
            ]
        ),
        verification_cmd="oase env show --json",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t0_03_static_checkers(cfg: HillclimbConfig) -> CheckResult:
    t0 = time.monotonic()
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T0-03",
            tier="T0",
            title="Cross-tier static checkers (6 OASE checkers)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` / `OASE_REPO_PATH` not configured.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["LifeSciences#346"],
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
            remediation_steps=[
                "Pass `--oase-repo /path/to/applications/open-agentic-science-engine`."
            ],
            verification_cmd="PYTHONPATH=tools python3 -P tools/check_invocations.py",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    tools_dir = cfg.oase_repo_path / "tools"
    if not is_safe_to_open(tools_dir):
        return CheckResult(
            check_id="T0-03",
            tier="T0",
            title="Cross-tier static checkers (6 OASE checkers)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Refusing symlinked tools directory: {tools_dir}",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["LifeSciences#346"],
            evidence={"symlink_path": str(tools_dir)},
            remediation_steps=[
                "Replace symlinked `tools/` directory with a regular repository directory."
            ],
            verification_cmd="PYTHONPATH=tools python3 -P tools/check_invocations.py",
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if not tools_dir.is_dir():
        return CheckResult(
            check_id="T0-03",
            tier="T0",
            title="Cross-tier static checkers (6 OASE checkers)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Missing `tools/` directory under configured `--oase-repo`: {tools_dir}",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["LifeSciences#346"],
            evidence={"missing_dir": str(tools_dir)},
            remediation_steps=[
                "Verify `--oase-repo` points to the OASE repository root containing `tools/`."
            ],
            verification_cmd="PYTHONPATH=tools python3 -P tools/check_invocations.py",
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    sym_err = check_pythonpath_tree_no_symlinks(cfg.oase_repo_path)
    if sym_err is not None:
        sym_checkers = [
            name for name in STATIC_CHECKERS if not is_safe_to_open(tools_dir / name)
        ]
        return CheckResult(
            check_id="T0-03",
            tier="T0",
            title="Cross-tier static checkers (6 OASE checkers)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Refusing symlink in `tools/` PYTHONPATH tree: {sym_err}",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["LifeSciences#346"],
            evidence={
                "symlink_error": sym_err,
                "symlink_checkers": sym_checkers,
            },
            remediation_steps=[
                "Replace symlinked scripts or package entries under `tools/` and `tools/oase/` with regular repository files."
            ],
            verification_cmd="PYTHONPATH=tools python3 -P tools/check_invocations.py",
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if cfg.oase_python_bin is None:
        return CheckResult(
            check_id="T0-03",
            tier="T0",
            title="Cross-tier static checkers (6 OASE checkers)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-python` / `OASE_PYTHON_BIN` not configured (refusing caller `sys.executable` fallback).",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["LifeSciences#346"],
            not_evaluated_reason="OASE_PYTHON_BIN_NOT_CONFIGURED",
            remediation_steps=[
                "Pass `--oase-python /path/to/venv/bin/python` (or set `OASE_PYTHON_BIN`) to run Python probes in the target environment."
            ],
            verification_cmd="PYTHONPATH=tools python3 -P tools/check_invocations.py",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    py_bin = str(cfg.oase_python_bin)
    env = cfg.resolved_env(include_repo_pythonpath=True)
    results: dict[str, dict[str, object]] = {}
    passed_n = 0
    failed_names: list[str] = []
    cannot_run_names: list[str] = []
    missing_names: list[str] = []
    symlink_names: list[str] = []

    for script_name in STATIC_CHECKERS:
        script_path = tools_dir / script_name
        if not is_safe_to_open(script_path):
            symlink_names.append(script_name)
            results[script_name] = {"status": "symlink_rejected"}
            continue
        if not script_path.is_file():
            missing_names.append(script_name)
            results[script_name] = {"status": "missing"}
            continue
        r = run_cmd(
            [py_bin, "-P", str(script_path)],
            env=env,
            cwd=cfg.oase_repo_path,
            timeout=cfg.command_timeout_seconds,
        )
        clean_stdout = sanitize_text(r.stdout).strip()
        clean_stderr = sanitize_text(r.stderr).strip()
        results[script_name] = {
            "returncode": r.returncode,
            "timed_out": r.timed_out,
            "stdout_tail": clean_stdout.splitlines()[-3:] if clean_stdout else [],
            "stderr_tail": clean_stderr.splitlines()[-3:] if clean_stderr else [],
        }
        if r.returncode == 0 and not r.timed_out:
            passed_n += 1
        elif (
            r.timed_out
            or r.returncode < 0
            or r.returncode in (2, 124, 126, 127)
            or "Traceback (most recent call last)" in r.stderr
        ):
            # Exit 2/124/126/127, signals (<0), timeouts, or unhandled tracebacks
            # mean CANNOT RUN (missing venv/click, non-executable interpreter, or
            # execution failure), distinct from exit 1 (a repository finding).
            cannot_run_names.append(script_name)
        else:
            failed_names.append(script_name)

    total_present = len(STATIC_CHECKERS) - len(missing_names) - len(symlink_names)
    if symlink_names:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = f"Refusing symlinked static checker script(s) under tools/: {symlink_names}."
    elif total_present == 0:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = "0/6 static checkers found in tools/ directory."
    elif missing_names:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            f"{len(missing_names)}/{len(STATIC_CHECKERS)} static checker script(s) "
            f"missing from tools/: {missing_names}."
        )
    elif cannot_run_names:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            f"{len(cannot_run_names)}/{len(STATIC_CHECKERS)} static checker(s) could not "
            f"run (exit 2/124/127, timeout, or traceback): {cannot_run_names}."
        )
    elif not failed_names:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = (
            f"{passed_n}/{len(STATIC_CHECKERS)} static cross-tier checkers passed."
        )
    else:
        status = (
            CheckStatus.FAIL if cfg.strict_upstream else CheckStatus.KNOWN_UPSTREAM_GAP
        )
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = (
            f"{passed_n}/{len(STATIC_CHECKERS)} static checkers passed; "
            f"failed={failed_names} (tracked in LifeSciences#346)."
        )

    remediation_steps: list[str] = []
    if symlink_names:
        remediation_steps.append(
            f"Replace symlinked static checker script(s) under tools/ with regular files: {', '.join(symlink_names)}."
        )
    if missing_names:
        remediation_steps.append(
            f"Restore missing static checker script(s) under tools/: {', '.join(missing_names)}."
        )
    if cannot_run_names:
        remediation_steps.append(
            "Activate the OASE tools venv (`source <tools-home>/env.sh`) or pass `--oase-python <venv>/bin/python`."
        )
    if failed_names:
        remediation_steps.extend(
            [
                f"Inspect failing static checkers: {', '.join(failed_names)}.",
                "Check repo sync against latest upstream LifeSciences branch (LifeSciences#346).",
            ]
        )

    return CheckResult(
        check_id="T0-03",
        tier="T0",
        title="Cross-tier static checkers (6 OASE checkers)",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        maturity="STAGED_NOT_MERGED",
        provenance_refs=["LifeSciences#346"],
        evidence={
            "passed": passed_n,
            "total": len(STATIC_CHECKERS),
            "cannot_run_checkers": cannot_run_names,
            "failed_checkers": failed_names,
            "missing_checkers": missing_names,
            "symlink_checkers": symlink_names,
            "details": results,
        },
        remediation_steps=remediation_steps,
        verification_cmd='for s in tools/check_*.py; do PYTHONPATH=tools python3 -P "$s"; done',
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t0_04_thresholds_override(cfg: HillclimbConfig) -> CheckResult:
    """Verify ``.oase/thresholds.yaml`` override resolution vs ``oase doctor``."""
    t0 = time.monotonic()
    if not cfg.resolved_oase_cmd():
        return CheckResult(
            check_id="T0-04",
            tier="T0",
            title="Threshold resolution & program override audit",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary="Skipped: oase CLI unavailable.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["thresholds-override-audit"],
            not_evaluated_reason="OASE_CLI_UNAVAILABLE",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    with tempfile.TemporaryDirectory(prefix="oase_hc_t004_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T0-04",
                tier="T0",
                title="Threshold resolution & program override audit",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Failed to initialize throwaway program: {sanitize_excerpt(init_res.stderr, 200)}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=["thresholds-override-audit"],
                evidence={
                    "init_rc": init_res.returncode,
                    "stderr": sanitize_excerpt(init_res.stderr, 300),
                },
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        thresh_file = prog_dir / ".oase" / "thresholds.yaml"
        thresh_file.parent.mkdir(parents=True, exist_ok=True)
        # oase/core/thresholds.py looks up overrides by unversioned threshold-set name.
        thresh_file.write_text(
            "dice-expression:\n"
            "  expressed_tpm: 1.0\n"
            "  high_expression_tpm: 50.0\n"
            "  low_expression_tpm: 5.0\n",
            encoding="utf-8",
        )
        doc = run_oase(cfg, ["doctor", "--json"], project_dir=prog_dir)
        payload = doc.parse_json()
        if (
            doc.timed_out
            or "Traceback (most recent call last)" in doc.stderr
            or not isinstance(payload, dict)
        ):
            return CheckResult(
                check_id="T0-04",
                tier="T0",
                title="Threshold resolution & program override audit",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    f"`oase doctor --json` failed, timed out, or returned non-JSON "
                    f"(rc={doc.returncode})."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=["thresholds-override-audit"],
                evidence={
                    "doctor_rc": doc.returncode,
                    "timed_out": doc.timed_out,
                    "stderr": sanitize_excerpt(doc.stderr, 300),
                },
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        checks_list = payload.get("checks", [])
        if not isinstance(checks_list, list):
            checks_list = []
        dice_checks = [
            c
            for c in checks_list
            if isinstance(c, dict)
            and str(c.get("name", "")).lower().startswith("thresholds dice-expression")
        ]
        if not dice_checks:
            return CheckResult(
                check_id="T0-04",
                tier="T0",
                title="Threshold resolution & program override audit",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=(
                    "`oase doctor --json` did not report a `thresholds dice-expression` "
                    "check entry; refusing vacuous pass."
                ),
                maturity="STAGED_NOT_MERGED",
                provenance_refs=["thresholds-override-audit"],
                evidence={
                    "doctor_rc": doc.returncode,
                    "checks_count": len(checks_list),
                },
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        dice_hard_fail = any(
            str(c.get("status", "")).lower() in ("fail", "failed", "error")
            and "unresolved" not in str(c.get("detail", "")).lower()
            for c in dice_checks
        )
        still_warns_dice = any(
            str(c.get("status", "")).lower()
            in ("warn", "warning", "fail", "failed", "error")
            and "unresolved" in str(c.get("detail", "")).lower()
            for c in dice_checks
        )
        all_dice_passing = all(
            str(c.get("status", "")).lower() in ("ok", "pass", "passed")
            for c in dice_checks
        )
        unresolved_checks = sum(
            1
            for c in checks_list
            if isinstance(c, dict)
            and str(c.get("name", "")).lower().startswith("thresholds ")
            and "unresolved" in str(c.get("detail", "")).lower()
        )

        if dice_hard_fail:
            status = CheckStatus.FAIL
            layer = RemediationLayer.CONFIG_POLICY
            summary = (
                "`oase doctor` reported an error/failure for `thresholds dice-expression` "
                "after writing `.oase/thresholds.yaml`."
            )
        elif still_warns_dice:
            status = (
                CheckStatus.FAIL
                if cfg.strict_upstream
                else CheckStatus.KNOWN_UPSTREAM_GAP
            )
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                "`oase doctor` still flagged `dice-expression` as unresolved despite "
                "`.oase/thresholds.yaml` override."
            )
        elif not all_dice_passing:
            status = CheckStatus.FAIL
            layer = RemediationLayer.CONFIG_POLICY
            non_pass_statuses = [str(c.get("status", "")) for c in dice_checks]
            summary = (
                "`oase doctor` reported a non-passing status for `thresholds dice-expression` "
                f"after writing `.oase/thresholds.yaml`: {non_pass_statuses}."
            )
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                f"Program threshold override accepted cleanly by doctor "
                f"(remaining unresolved threshold sets: {unresolved_checks})."
            )

        return CheckResult(
            check_id="T0-04",
            tier="T0",
            title="Threshold resolution & program override audit",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="STAGED_NOT_MERGED",
            provenance_refs=["thresholds-override-audit"],
            evidence={
                "override_written": str(thresh_file.name),
                "dice_checks": dice_checks,
                "still_warns_dice_unresolved": still_warns_dice,
                "unresolved_threshold_sets": unresolved_checks,
            },
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Update `oase/commands/doctor.py` (`_check_thresholds`) to merge `.oase/thresholds.yaml` overrides.",
                ]
            ),
            verification_cmd="oase --project <prog> doctor --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _check_t0_05_doctor_blocked_egress(cfg: HillclimbConfig) -> CheckResult:
    """RED probe: doctor with blocked egress MUST NOT pass cleanly."""
    refs = ["doctor-blocked-egress-probe"]
    if not cfg.resolved_oase_cmd():
        return CheckResult(
            check_id="T0-05",
            tier="T0",
            title="Blocked-egress doctor refusal (`HTTPS_PROXY=127.0.0.1:9`)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary="Skipped: oase CLI unavailable.",
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            not_evaluated_reason="OASE_CLI_UNAVAILABLE",
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t005_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T0-05",
                tier="T0",
                title="Blocked-egress doctor refusal (`HTTPS_PROXY=127.0.0.1:9`)",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.UNAVAILABLE,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Throwaway program init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                maturity="STAGED_NOT_MERGED",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )
        baseline = run_oase(
            cfg,
            ["doctor", "--json"],
            project_dir=prog_dir,
        )
        doc = run_oase(
            cfg,
            ["doctor", "--json"],
            project_dir=prog_dir,
            extra_env={
                "HTTPS_PROXY": "http://127.0.0.1:9",
                "https_proxy": "http://127.0.0.1:9",
                "HTTP_PROXY": "http://127.0.0.1:9",
                "http_proxy": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9",
                "all_proxy": "http://127.0.0.1:9",
                "NO_PROXY": "",
                "no_proxy": "",
            },
        )
    baseline_payload = baseline.parse_json()
    payload = doc.parse_json()
    if (
        baseline.timed_out
        or not isinstance(baseline_payload, dict)
        or "Traceback (most recent call last)" in baseline.stderr
    ):
        return CheckResult(
            check_id="T0-05",
            tier="T0",
            title="Blocked-egress doctor refusal (`HTTPS_PROXY=127.0.0.1:9`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=(
                f"Cannot evaluate blocked-egress refusal: baseline `oase doctor --json` "
                f"crashed, timed out, or returned non-JSON (rc={baseline.returncode}): "
                f"{sanitize_excerpt(baseline.stderr, 180)}"
            ),
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={
                "baseline_rc": baseline.returncode,
                "baseline_timed_out": baseline.timed_out,
                "baseline_stderr_head": sanitize_excerpt(baseline.stderr, 300),
            },
            verification_cmd="oase doctor --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if (
        doc.timed_out
        or not isinstance(payload, dict)
        or "Traceback (most recent call last)" in doc.stderr
    ):
        return CheckResult(
            check_id="T0-05",
            tier="T0",
            title="Blocked-egress doctor refusal (`HTTPS_PROXY=127.0.0.1:9`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=(
                f"Cannot evaluate blocked-egress refusal: `oase doctor --json` crashed or "
                f"returned non-JSON (rc={doc.returncode}): {sanitize_excerpt(doc.stderr, 180)}"
            ),
            maturity="STAGED_NOT_MERGED",
            provenance_refs=refs,
            evidence={
                "doctor_rc": doc.returncode,
                "timed_out": doc.timed_out,
                "stderr_head": sanitize_excerpt(doc.stderr, 300),
            },
            verification_cmd="HTTPS_PROXY=http://127.0.0.1:9 oase doctor --json",
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    def _failed_names(data: dict[str, object] | None) -> set[str]:
        if not isinstance(data, dict):
            return set()
        raw_checks = data.get("checks")
        if not isinstance(raw_checks, list):
            return set()
        return {
            str(c.get("name") or c.get("id") or "unknown")
            for c in raw_checks
            if isinstance(c, dict)
            and str(c.get("status", "")).lower() in ("fail", "failed", "error")
        }

    baseline_verdict = (
        str(
            baseline_payload.get("verdict") or baseline_payload.get("status") or ""
        ).upper()
        if isinstance(baseline_payload, dict)
        else ""
    )
    verdict_str = str(payload.get("verdict") or payload.get("status") or "").upper()
    baseline_failed = _failed_names(
        baseline_payload if isinstance(baseline_payload, dict) else None
    )
    blocked_failed = _failed_names(payload)
    newly_failed = sorted(blocked_failed - baseline_failed)
    egress_detected = (
        bool(newly_failed)
        or ("STOP" in verdict_str and "STOP" not in baseline_verdict)
        or (baseline.returncode == 0 and doc.returncode != 0)
    )

    if egress_detected:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = (
            f"Doctor detected blocked egress cleanly "
            f"(rc={doc.returncode}, verdict={verdict_str or 'non-proceed'}, "
            f"newly_failed={newly_failed})."
        )
    elif baseline.returncode != 0 or baseline_failed:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            f"Cannot confirm blocked-egress refusal: baseline `oase doctor` already failed "
            f"(rc={baseline.returncode}, failed={sorted(baseline_failed)}) and blocked proxy "
            "triggered no additional egress failure."
        )
    else:
        status = (
            CheckStatus.FAIL if cfg.strict_upstream else CheckStatus.KNOWN_UPSTREAM_GAP
        )
        layer = RemediationLayer.UPSTREAM_OASE_DEFECT
        summary = (
            "Doctor returned exit 0 with no failures even with egress blocked "
            "(`HTTPS_PROXY=http://127.0.0.1:9`)."
        )

    return CheckResult(
        check_id="T0-05",
        tier="T0",
        title="Blocked-egress doctor refusal (`HTTPS_PROXY=127.0.0.1:9`)",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=layer,
        summary=summary,
        maturity="STAGED_NOT_MERGED",
        red_green_pair={
            "red": "HTTPS_PROXY=http://127.0.0.1:9 must cause doctor to report a new egress failure/STOP",
            "green": "Unblocked environment passes T0-01",
        },
        provenance_refs=refs,
        evidence={
            "baseline_rc": baseline.returncode,
            "baseline_failed": sorted(baseline_failed),
            "doctor_rc": doc.returncode,
            "blocked_failed": sorted(blocked_failed),
            "newly_failed": newly_failed,
            "verdict": verdict_str,
        },
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else (
                [
                    "Resolve baseline `oase doctor` failures before re-evaluating blocked-egress detection.",
                ]
                if (baseline.returncode != 0 or baseline_failed)
                else ["Add bio-DB egress probes to `oase/commands/doctor.py`."]
            )
        ),
        verification_cmd="HTTPS_PROXY=http://127.0.0.1:9 oase doctor --json",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def run_tier0(cfg: HillclimbConfig) -> list[CheckResult]:
    """Run all Tier 0 preflight, environment, static checker, and threshold probes."""
    return [
        _check_t0_01_cli_and_doctor(cfg),
        _check_t0_02_env_stamp(cfg),
        _check_t0_03_static_checkers(cfg),
        _check_t0_04_thresholds_override(cfg),
        _check_t0_05_doctor_blocked_egress(cfg),
    ]
