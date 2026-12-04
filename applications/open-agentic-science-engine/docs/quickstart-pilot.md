# Running an OASE Program

Start and monitor an OASE drug discovery program once your Scion Hub and OASE project are configured (see the [OASE README](../README.md#getting-started)).

One action starts the program — everything else (tools provisioning, verification, program initialization, and launching the Science Program Lead) is automated by `controller`.

---

## 1. Prerequisites

Before starting a program, confirm your setup matches your chosen path:

- **Scion Hub & OASE project configured** — either via [`surface-bridge`](../surface-bridge/README.md) (MCP `create_project` / `bootstrap_campaign` with `create_project=true`, or CLI `oase-bridge bootstrap-campaign --create-project`) or in the Scion Web UI ([`scion-ui-walkthrough.md`](scion-ui-walkthrough.md)), with the OASE agent GCP service account assigned, the `tools` shared directory mounted, and OASE templates imported.
- **External credentials (optional by capability)** — Gemini platform tools (AlphaFold 3, AlphaGenome Gemini platform backend) authenticate automatically via Scion's GCP service account metadata emulation (no static key file needed). Set `ALPHAGENOME_API_KEY` only if you need the AlphaGenome pip backend (`oase alphagenome ism`). See [`operating-environment.md`](operating-environment.md) for the full credential reference.

---

## 2. Starting a Program

Start or message the Research Operations Controller (`controller`) with a **program directive** describing:
- Scientific objective (target, indication, hypothesis)
- Modality (small molecule, biologic, etc.)
- Program directory path (e.g., `/workspace/<program-name>`)
- Any configuration overrides, seed data paths, or resource constraints

Choose whichever interface matches your setup:

- **External Agent Harness (`surface-bridge`)**: Ask your harness in plain English to start a new OASE campaign (or run `oase-bridge bootstrap-campaign ...`). See [`surface-bridge/examples/oase_interaction/README.md`](../surface-bridge/examples/oase_interaction/README.md).
- **Scion Web UI**: Open your `operations` chat thread targeting `controller` and send the program directive directly.
- **Scion CLI**:
  ```bash
  scion start controller --type research-operations-controller \
    "Program directive: Investigate <target> as a therapeutic target for <indication>. \
     Modality: small molecule. Program directory: /workspace/<program-name>"
  ```

---

## 3. What `controller` Automates

You do not need to run these steps manually — `controller` executes them automatically on first startup (`templates/research-operations-controller/agents.md` §0). Understanding the sequence helps when monitoring or troubleshooting:

1. **Runs `bootstrapper`** (`scion start bootstrap --type bootstrapper ...`):
   - Ensures the OASE `tools/` checkout is available at `/workspace/tools`.
   - Runs `tools/bootstrap-preflight.sh` and `tools/install.sh` into `${OASE_TOOLS_HOME}` (default `/scion-volumes/tools`), generating `env.sh` and the `ENV_VERSION` stamp.
   - Verifies the environment with `oase doctor --json` (any `FAIL` halts bootstrap; `WARN` advisories are recorded as capability limitations).
   - Initializes the program directory with `oase init <program-directory>` (or preserves an existing `.oase/` directory when resuming a prior phase).
   - Reports `BOOTSTRAP_RESULT: READY` (or `FAILED` with `FAILED_STEP`, `ERROR`, and `REMEDY`) back to `controller` and terminates.
2. **Starts `science-program-lead`**:
   - Writes a startup brief containing the directive, program directory, and any `oase doctor` capability warnings, starts `science-program-lead`, and waits for acknowledgment.
3. **Starts `<program>-head-of-discovery`**:
   - Launches the advisory Head of Discovery role alongside `science-program-lead`.
4. **Enters normal operations**:
   - Accepts versioned work orders from `science-program-lead`, dispatches ephemeral specialists and `finding-validator`, and publishes accepted outputs.

For details on how the `oase` CLI environment itself is provisioned, updated, or debugged, see [`tools/BOOTSTRAP.md`](../tools/BOOTSTRAP.md).

---

## 4. Verifying the Program Is Running

### Agent status

From `surface-bridge` (`oase-bridge agents --project "<project>"`), the Scion Web UI **Agents** page, or the `scion` CLI (`scion list`), expect these persistent agents after bootstrap completes:

| Agent | Status | Role |
|---|---|---|
| `controller` | running | Research Operations Controller |
| `science-program-lead` | running | Science Program Lead |
| `<program>-head-of-discovery` | running | Head of Discovery (advisory) |

(`bootstrap` terminates automatically once it reports `READY`.)

### Environment health

Inside an agent container or shell with the shared volume mounted:

```bash
source /scion-volumes/tools/env.sh
oase doctor
```

Judge health by the final verdict line: **`PROCEED`** means the environment is usable (warnings are expected for optional tools or credentials); **`STOP`** means a required prerequisite must be fixed before running.

### Program state

Check that `<program-directory>/.oase/` was created:

```text
.oase/
├── thresholds.yaml
├── program.yaml
└── control/
    ├── work-orders/
    ├── contexts/
    ├── runs/
    ├── validations/
    ├── leases/
    ├── events.ndjson
    └── publish-state.json
```

---

## 5. Providing Pre-Existing Data

### Continuing from a prior phase

Point `controller` at the existing program directory rather than re-running `oase init`. `bootstrapper` detects the existing `.oase/` marker and preserves the control state.

### External data (e.g., Co-Scientist or Hypex exports)

Place external inputs under the program's `raw/` tree before or during the run:

```text
<program-directory>/raw/
├── structures/       # PDB/mmCIF files, AlphaFold predictions
├── docking/          # Docking results
├── assays/           # Screening data, dose-response
├── compounds/        # Compound records and computed descriptors
├── literature/       # Literature references
└── hypotheses/       # Co-Scientist exports, adopted hypothesis sets
```

For Co-Scientist tournament exports:
1. Place the export under `raw/hypotheses/` (or the path named in your directive).
2. Mention the path in your directive so `science-program-lead` knows it is available.
3. Note whether the export is partial (e.g., 5 of 72 generated ideas) so downstream analysis accounts for the denominator.

*(If you use `surface-bridge`, `bootstrap_campaign` can also stage `bring_your_own` or `sciarchitect` seed packages automatically over WebDAV — see [`surface-bridge/examples/oase_interaction/README.md`](../surface-bridge/examples/oase_interaction/README.md).)*

---

## 6. Troubleshooting

| Symptom | Where to check | Next step |
|---|---|---|
| `controller` stops during bootstrap | `oase-bridge logs --project "<project>" --agent controller` / `scion logs controller` / Scion UI logs | `controller` halts at the first failing step and relays `bootstrapper`'s `FAILED_STEP`, `ERROR`, and `REMEDY`. |
| `bootstrap-preflight.sh`, `install.sh`, or `oase doctor` fails | Run `oase doctor --json` and inspect `remedy` fields | Follow the troubleshooting table in [`tools/BOOTSTRAP.md`](../tools/BOOTSTRAP.md#when-something-fails). |
| External API or Gemini platform credential warning | `oase doctor` output | Cross-check expected auth mechanisms in [`operating-environment.md`](operating-environment.md). |
| `surface-bridge` returns `SCION_HUB_IAP_ERROR` or `401`/`403` | Run `oase-bridge doctor --live` | Verify IAP or Hub credentials in [`surface-bridge/README.md`](../surface-bridge/README.md#3-authenticate-to-your-scion-hub--verify). |
| `science-program-lead` has not started | Check `controller` logs and agent list | Confirm `bootstrap` completed with `READY` and that all OASE templates were imported into the Scion project. |

---

## Reference

- Controller bootstrap sequence: [`templates/research-operations-controller/agents.md`](../templates/research-operations-controller/agents.md) §0
- Bootstrapper procedure: [`templates/bootstrapper/agents.md`](../templates/bootstrapper/agents.md) and [`tools/BOOTSTRAP.md`](../tools/BOOTSTRAP.md)
- Orchestration design: [`docs/orchestration-design-guidance.md`](orchestration-design-guidance.md)
- External API credentials: [`docs/operating-environment.md`](operating-environment.md)
