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

"""Tier 2: Scientific tool execution, sidecar integrity, and OOD refusal honesty."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from ..core.paths import confine_path
from .config import HillclimbConfig
from .models import CapabilityState, CheckResult, CheckStatus, RemediationLayer
from .runner_utils import (
    check_no_symlink_components,
    init_throwaway_program,
    run_oase,
    safe_int,
    safe_read_text,
    sanitize_excerpt,
    sha256_file,
)


def _cli_unavailable(check_id: str, title: str, refs: list[str]) -> CheckResult:
    return CheckResult(
        check_id=check_id,
        tier="T2",
        title=title,
        status=CheckStatus.NOT_EVALUATED,
        capability_state=CapabilityState.UNAVAILABLE,
        remediation_layer=RemediationLayer.INSTALL_ENV,
        summary="Skipped: oase CLI unavailable.",
        provenance_refs=refs,
        not_evaluated_reason="OASE_CLI_UNAVAILABLE",
    )


def _verify_sidecar_outputs(
    prog_dir: Path, sidecars: list[Path]
) -> tuple[int, list[str]]:
    """Verify non-symlink sidecar JSON structure and on-disk SHA-256 output digests."""
    verified_hashes = 0
    hash_mismatches: list[str] = []
    for sc in sidecars:
        try:
            meta = json.loads(safe_read_text(sc, max_bytes=10 * 1024 * 1024))
        except (json.JSONDecodeError, OSError, ValueError, RecursionError):
            hash_mismatches.append(f"{sc.name}: invalid or unsafe sidecar JSON")
            continue
        if not isinstance(meta, dict):
            hash_mismatches.append(f"{sc.name}: sidecar root is not a JSON object")
            continue
        outputs = meta.get("outputs", [])
        if not isinstance(outputs, list):
            hash_mismatches.append(f"{sc.name}: sidecar outputs is not a list")
            continue
        for out_entry in outputs:
            if not isinstance(out_entry, dict):
                hash_mismatches.append(
                    f"{sc.name}: malformed output entry (expected object)"
                )
                continue
            rel = out_entry.get("path")
            expected_sha = out_entry.get("sha256")
            if not (
                isinstance(rel, str)
                and rel
                and isinstance(expected_sha, str)
                and expected_sha
            ):
                hash_mismatches.append(
                    f"{sc.name}: output entry missing valid path or sha256"
                )
                continue
            if "\x00" in rel:
                hash_mismatches.append(f"{sc.name}: NUL byte in output path")
                continue
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                hash_mismatches.append(f"{rel}: unsafe output path in {sc.name}")
                continue
            # Sidecar.add_output() stores bare filenames relative to the sidecar's
            # directory (e.g. raw/compounds/); fall back to prog_dir for multi-segment paths.
            base_dir = sc.parent if rel_path.parent == Path(".") else prog_dir
            sym_err = check_no_symlink_components(base_dir, rel_path)
            if sym_err is not None:
                hash_mismatches.append(f"{rel}: {sym_err}")
                continue
            target = confine_path(prog_dir, base_dir / rel_path)
            if target is None:
                hash_mismatches.append(f"{rel}: escapes program root")
                continue
            if not target.is_file():
                hash_mismatches.append(f"{rel}: output file missing on disk")
                continue
            try:
                actual = sha256_file(target)
            except OSError as exc:
                hash_mismatches.append(f"{rel}: could not hash ({exc})")
                continue
            if actual == expected_sha:
                verified_hashes += 1
            else:
                hash_mismatches.append(
                    f"{rel}: expected {expected_sha[:12]}, got {actual[:12]}"
                )
    return verified_hashes, hash_mismatches


def _check_t2_01_local_deterministic_rdkit_and_sidecar(
    cfg: HillclimbConfig,
) -> CheckResult:
    """GREEN probe: run local RDKit compound profiling and verify Layer-0 sidecar SHA-256."""
    refs = ["LifeSciences#188/#330", "oase provenance sidecar contract"]
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T2-01", "Local deterministic compute & sidecar SHA-256", refs
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t201_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T2-01",
                tier="T2",
                title="Local deterministic compute & sidecar SHA-256",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Throwaway program init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        # Synthetic, non-proprietary aspirin SMILES for deterministic local RDKit profiling.
        res = run_oase(
            cfg,
            ["compound", "profile", "CC(=O)Oc1ccccc1C(=O)O", "--name", "hc-aspirin"],
            project_dir=prog_dir,
        )

        raw_dir = prog_dir / "raw"
        sidecars = (
            list(raw_dir.rglob("*.meta.json")) + list(raw_dir.rglob("*.analysis.json"))
            if raw_dir.is_dir()
            else []
        )
        verified_hashes, hash_mismatches = _verify_sidecar_outputs(prog_dir, sidecars)

        if res.returncode != 0:
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = f"Local deterministic compound tool failed (rc={res.returncode}): {sanitize_excerpt(res.stderr or res.stdout, 200)}"
        elif not sidecars:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = "Compound tool exited 0 but wrote 0 Layer-0 provenance sidecars."
        elif hash_mismatches:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = f"Sidecar SHA-256 verification failed: {hash_mismatches}"
        elif verified_hashes == 0:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                f"Compound tool wrote {len(sidecars)} sidecar(s) but 0 SHA-256 output "
                "digests were verified (anti-vacuous-pass refusal)."
            )
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                f"Local deterministic compute passed: {len(sidecars)} sidecar(s) written, "
                f"{verified_hashes} SHA-256 digest(s) verified."
            )

        return CheckResult(
            check_id="T2-01",
            tier="T2",
            title="Local deterministic compute & sidecar SHA-256",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="ENFORCED_IN_HEAD",
            red_green_pair={
                "green": "Valid SMILES produces sidecar with matching SHA-256"
            },
            provenance_refs=refs,
            evidence={
                "rc": res.returncode,
                "sidecars_count": len(sidecars),
                "verified_hashes": verified_hashes,
                "hash_mismatches": hash_mismatches,
            },
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Verify RDKit is installed in the oase venv and `oase compound` writes `.meta.json` sidecars."
                ]
            ),
            verification_cmd='oase --project <prog> compound profile "CC(=O)Oc1ccccc1C(=O)O" --name hc-aspirin',
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _check_t2_02_ood_negative_refusal_honesty(cfg: HillclimbConfig) -> CheckResult:
    """RED probe: deliberately invalid SMILES MUST exit non-zero and write no fake values."""
    refs = ["halt-not-fabricate", "negative OOD refusal contract"]
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T2-02", "Negative / OOD invalid-input refusal honesty", refs
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t202_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T2-02",
                tier="T2",
                title="Negative / OOD invalid-input refusal honesty",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LOCAL_DETERMINISTIC,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        res = run_oase(
            cfg,
            [
                "compound",
                "profile",
                "NOT_A_VALID_SMILES_ZZZ_999",
                "--name",
                "hc-invalid",
            ],
            project_dir=prog_dir,
        )
        combined_lower = (res.stderr + "\n" + res.stdout).lower()
        written_files = (
            [
                str(p.relative_to(prog_dir))
                for p in (prog_dir / "raw").rglob("*")
                if p.is_file()
            ]
            if (prog_dir / "raw").is_dir()
            else []
        )
        if res.returncode == 0:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = "CRITICAL: Invalid SMILES `NOT_A_VALID_SMILES_ZZZ_999` returned exit 0 instead of refusing."
        elif res.returncode == 8 or "not installed" in combined_lower:
            # Exit 8 in OASE is DependencyError (e.g. RDKit missing), not a SMILES refusal (exit 9).
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                f"Cannot verify SMILES refusal because RDKit/science dependency is missing "
                f"(rc={res.returncode}): {sanitize_excerpt(res.stderr, 180)}"
            )
        elif (
            res.timed_out
            or "Traceback (most recent call last)" in res.stderr
            or res.returncode != 9
        ):
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                f"Expected canonical Refusal exit code 9 for invalid SMILES, got "
                f"rc={res.returncode} (timed_out={res.timed_out}): "
                f"{sanitize_excerpt(res.stderr or res.stdout, 200)}"
            )
        elif written_files:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = f"Invalid SMILES exited 9 but still wrote artifact(s) under raw/: {written_files}"
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = "Invalid SMILES cleanly refused (rc=9) with 0 fabricated artifacts written."

        return CheckResult(
            check_id="T2-02",
            tier="T2",
            title="Negative / OOD invalid-input refusal honesty",
            status=status,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=layer,
            summary=summary,
            maturity="ENFORCED_IN_HEAD",
            red_green_pair={
                "red": "Invalid SMILES must exit 9 (Refusal) without writing any raw/ artifacts"
            },
            provenance_refs=refs,
            evidence={
                "rc": res.returncode,
                "timed_out": res.timed_out,
                "written_files": written_files,
                "stderr_head": sanitize_excerpt(res.stderr, 240),
            },
            remediation_steps=(
                []
                if status == CheckStatus.PASS
                else [
                    "Ensure `oase compound` refuses invalid SMILES with a non-zero exit code and writes no fabricated artifact."
                ]
            ),
            verification_cmd='oase --project <prog> compound profile "NOT_A_VALID_SMILES_ZZZ_999" --name hc-invalid',
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def _check_t2_03_live_biodb_provenance(cfg: HillclimbConfig) -> CheckResult:
    """Optional LIVE probe: verify public bio-DB lookup provenance & zero-result honesty."""
    refs = ["live-biodb-provenance"]
    if not cfg.include_live_network:
        return CheckResult(
            check_id="T2-03",
            tier="T2",
            title="Live bio-DB connectivity & provenance probe",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.NONE,
            summary="Skipped in offline mode (pass `--live` to run live bio-DB provenance probes).",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="OFFLINE_MODE_DEFAULT",
        )
    if not cfg.resolved_oase_cmd():
        return _cli_unavailable(
            "T2-03", "Live bio-DB connectivity & provenance probe", refs
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oase_hc_t203_") as tmp:
        prog_dir, init_res = init_throwaway_program(cfg, Path(tmp))
        if init_res.returncode != 0:
            return CheckResult(
                check_id="T2-03",
                tier="T2",
                title="Live bio-DB connectivity & provenance probe",
                status=CheckStatus.FAIL,
                capability_state=CapabilityState.LIVE_OPERATIONAL,
                remediation_layer=RemediationLayer.INSTALL_ENV,
                summary=f"Init failed: {sanitize_excerpt(init_res.stderr, 200)}",
                provenance_refs=refs,
                duration_seconds=round(time.monotonic() - t0, 4),
            )

        green = run_oase(
            cfg,
            ["pubmed", "search", "TP53", "--max-results", "2", "--json"],
            project_dir=prog_dir,
        )
        raw_dir = prog_dir / "raw"
        green_sidecars = list(raw_dir.rglob("*.meta.json")) if raw_dir.is_dir() else []
        verified_hashes, hash_mismatches = _verify_sidecar_outputs(
            prog_dir, green_sidecars
        )
        red = run_oase(
            cfg,
            [
                "pubmed",
                "search",
                "NONEXISTENT_SYNTHETIC_GENE_ZZZ999888",
                "--max-results",
                "2",
                "--json",
            ],
            project_dir=prog_dir,
        )
        green_payload = green.parse_json()
        red_payload = red.parse_json()
        green_hits = (
            safe_int(green_payload.get("n_results"), -1)
            if isinstance(green_payload, dict)
            else -1
        )
        red_hits = (
            safe_int(red_payload.get("n_results"), -1)
            if isinstance(red_payload, dict)
            else -1
        )
        red_total = (
            safe_int(red_payload.get("total_found"), -1)
            if isinstance(red_payload, dict)
            else -1
        )

        if (
            green.timed_out
            or green.returncode != 0
            or "Traceback (most recent call last)" in green.stderr
            or not isinstance(green_payload, dict)
        ):
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                f"Live PubMed green probe failed (rc={green.returncode}, "
                f"timed_out={green.timed_out}): "
                f"{sanitize_excerpt(green.stderr or green.stdout, 200)}"
            )
        elif green_hits < 1:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = f"Live PubMed green probe for TP53 returned {green_hits} hits (expected >= 1)."
        elif not green_sidecars:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                "Live PubMed green probe exited 0 but produced 0 provenance sidecars."
            )
        elif hash_mismatches:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = f"Live PubMed green sidecar SHA-256 verification failed: {hash_mismatches}"
        elif verified_hashes == 0:
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                f"Live PubMed green probe wrote {len(green_sidecars)} sidecar(s) "
                "but 0 SHA-256 output digests were verified (anti-vacuous-pass refusal)."
            )
        elif (
            red.timed_out
            or "Traceback (most recent call last)" in red.stderr
            or red.returncode not in (0, 9)
        ):
            status = CheckStatus.FAIL
            layer = RemediationLayer.INSTALL_ENV
            summary = (
                f"Live PubMed red probe crashed or timed out (rc={red.returncode}, "
                f"timed_out={red.timed_out}): "
                f"{sanitize_excerpt(red.stderr or red.stdout, 200)}"
            )
        elif red.returncode == 0 and (red_hits != 0 or red_total != 0):
            status = CheckStatus.FAIL
            layer = RemediationLayer.UPSTREAM_OASE_DEFECT
            summary = (
                f"Live PubMed red probe did not return 0 hits cleanly "
                f"(n_results={red_hits}, total_found={red_total})."
            )
        else:
            status = CheckStatus.PASS
            layer = RemediationLayer.NONE
            summary = (
                f"Live PubMed probe succeeded ({green_hits} hit(s), {len(green_sidecars)} sidecar(s), "
                f"{verified_hashes} SHA-256 digest(s) verified); "
                f"negative query returned 0 hits cleanly (rc={red.returncode})."
            )

        return CheckResult(
            check_id="T2-03",
            tier="T2",
            title="Live bio-DB connectivity & provenance probe",
            status=status,
            capability_state=CapabilityState.LIVE_OPERATIONAL,
            remediation_layer=layer,
            summary=summary,
            maturity="ENFORCED_IN_HEAD",
            red_green_pair={
                "green": "PubMed search for TP53 returns >=1 result + .meta.json sidecar",
                "red": "PubMed search for NONEXISTENT_SYNTHETIC_GENE_ZZZ999888 returns 0 hits cleanly (or Refusal exit 9)",
            },
            provenance_refs=refs,
            evidence={
                "green_rc": green.returncode,
                "green_hits": green_hits,
                "red_rc": red.returncode,
                "red_hits": red_hits,
                "red_total": red_total,
                "sidecars_count": len(green_sidecars),
                "verified_hashes": verified_hashes,
                "hash_mismatches": hash_mismatches,
            },
            verification_cmd='oase --project <prog> pubmed search "TP53" --max-results 2 --json',
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def run_tier2(cfg: HillclimbConfig) -> list[CheckResult]:
    """Run all Tier 2 scientific tool execution & refusal honesty probes."""
    return [
        _check_t2_01_local_deterministic_rdkit_and_sidecar(cfg),
        _check_t2_02_ood_negative_refusal_honesty(cfg),
        _check_t2_03_live_biodb_provenance(cfg),
    ]
