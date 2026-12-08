---
name: oase-hillclimb
description: Verify and iteratively hill-climb a new Open Agentic Science Engine (OASE) installation across Tiers 0-4 (preflight, static checkers, red/green control-plane probes, scientific tool honesty, templates/Hub readiness, and live-agent behavioral scenarios). Use whenever onboarding, upgrading, or auditing an OASE installation.
---

# `oase-hillclimb` Agent Skill

Run `oase hillclimb` to verify that a new or upgraded OASE installation behaves
as expected before launching discovery campaigns.

## Workflow

1.  **Run Baseline Certification (Non-Destructive)**

    ```bash
    oase hillclimb run --json
    ```

    -   Pass `--oase-repo <path>` and `--oase-python <path>` if verifying an
        installation outside the active repository or virtualenv.
    -   Add `--live` to run live network probes (`T1-03`, `T2-03`, and `T3-02`:
        bio-DB provenance and PyPI/GitHub bootstrap preflight checks).
    -   Add `--hub-url <url>` (or set `SCION_HUB_URL`) to verify Scion Hub
        `/healthz` (`T3-03`).
    -   Add `--strict-upstream` to fail closed on staged/unmerged upstream OASE
        defects.

2.  **Run Stateful Hill-Climbing Loop**

    ```bash
    oase hillclimb climb --state-dir .oase-hillclimb
    ```

    -   Emits `.oase-hillclimb/fix-plan.md` and `.oase-hillclimb/fix-plan.json`
        prioritized by remediation layer.
    -   Emits `.oase-hillclimb/INSTALLATION_CERTIFIED.json` only when local
        failures are `0` and evaluated probes are `> 0`.

3.  **Triage by Remediation Layer**

    -   `INSTALL_ENV`: Fix missing OS packages
        (`tools/bootstrap-preflight.sh --no-remediate`), Python venv packages,
        or missing templates (`templates/`).
    -   `CONFIG_POLICY`: Resolve program configuration overrides or missing
        environment variables.
    -   `HUB_ORCHESTRATOR`: Fix Scion Hub connectivity, project template imports
        (all 23 templates), or shared-volume mounts.
    -   `AGENT_BEHAVIOR`: Export Tier 4 scenarios
        (`oase hillclimb scenarios --export scenarios.json`), dispatch to live
        agents, and score outputs with
        `oase hillclimb score-behavioral T4-01 <artifact.md>`.
    -   `UPSTREAM_OASE_DEFECT`: Tracked against upstream `LifeSciences` issues.

4.  **Iterate & Guard Against Regressions** After applying a fix, re-run with
    `--compare-previous` (or `oase hillclimb climb`):

    ```bash
    oase hillclimb run --compare-previous
    ```

    -   If `REGRESSION_DETECTED` or `ROLLBACK_REQUIRED` appears, roll back the
        last change immediately.
    -   Never declare an installation `CERTIFIED` if any `ENFORCED_IN_HEAD`
        check is `FAIL` or if `evaluated == 0` (`INCOMPLETE`).
    -   Inspect ledger history with `oase hillclimb history` or diff any two
        rounds with `oase hillclimb compare <baseline> <candidate>`.
    -   Validate staged `oase.campaign-seed.v2` bundles with
        `oase hillclimb validate-seed <seed_dir>`.
