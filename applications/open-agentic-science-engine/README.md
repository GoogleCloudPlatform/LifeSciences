# OASE (Open Agentic Science Engine)

Agentic pre-clinical pharmaceutical R&D system built on [Scion](https://github.com/GoogleCloudPlatform/scion).

OASE provides the agent templates, skills, tools, and artifact conventions needed to stand up a coordinated multi-agent research team for any drug discovery program. Give the Research Operations Controller a program directive — a disease indication, target hypothesis, and modality — and it bootstraps the tools environment, launches the Science Program Lead, and supervises ephemeral specialists through versioned scientific work orders. The Science Program Lead keeps sole authority over evidence acceptance and program decisions.

This README covers installation paths, configuration, and architectural overview. [**docs/oase-plan.md**](docs/oase-plan.md) is the source of truth for the system design.

---

## Getting Started

Setting up OASE requires a running [Scion](https://github.com/GoogleCloudPlatform/scion) Hub and a GCP service account for OASE agents, followed by choosing how you want to create projects and interact with campaigns.

### Step 1: Deploy a Scion Hub

Deploy a Scion Hub using the official upstream Scion documentation (most OASE deployments use a single-node GCE VM behind Google Cloud Identity-Aware Proxy):

- **[Choosing a Scion Deployment Mode](https://googlecloudplatform.github.io/scion/choosing-a-mode/)** — compare single-node VM, Cloud Run, and HA Terraform topologies
- **[Single-Node GCE VM Deployment Guide](https://googlecloudplatform.github.io/scion/hosted/single-node/hub-setup-gce/)** — full deployment instructions and prerequisites
- **[Agent Runbook: Single-Node VM Deployment](https://github.com/GoogleCloudPlatform/scion/blob/main/docs/deploy/agent-runbook-single-node-vm.md)** — end-to-end runbook designed for an AI agent or operator
- **[Scion Authentication & GCP Identity](https://googlecloudplatform.github.io/scion/hosted/single-node/auth/)** and **[IAP Auth Proxy Guide](https://googlecloudplatform.github.io/scion/hosted/ha/auth-proxy-iap/)** — Hub login, IAM, and Identity-Aware Proxy configuration

Once your Scion Hub is running, note its HTTPS URL (for example, `https://<your-scion-hub-host>`) and the Hub's VM/runtime service account email.

### Step 2: Create a GCP Service Account for OASE Agents

Scion assigns GCP identities to agent containers through [metadata server emulation](https://googlecloudplatform.github.io/scion/hosted/single-node/auth/) rather than static JSON keys. Create a dedicated service account for OASE agents and grant it Gemini platform access plus token-minting permissions for the Scion Hub and orchestrator agents:

```bash
export PROJECT_ID="your-gcp-project-id"
export HUB_NAME="your-scion-hub-name"   # from Step 1
export AGENT_SA_NAME="oase-agent-sa"
export AGENT_SA_EMAIL="${AGENT_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
export HUB_SA_EMAIL="scion-hub-${HUB_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

# 1. Enable Gemini platform (aiplatform) and IAM Credentials APIs
gcloud services enable \
  aiplatform.googleapis.com \
  iamcredentials.googleapis.com \
  --project="${PROJECT_ID}"

# 2. Create the agent service account
gcloud iam service-accounts create "${AGENT_SA_NAME}" \
  --display-name="OASE Agent Service Account" \
  --project="${PROJECT_ID}"

# 3. Grant access to the Gemini platform (models, AlphaFold 3, AlphaGenome)
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${AGENT_SA_EMAIL}" \
  --role="roles/aiplatform.user"

# 4. Allow the Scion Hub service account to mint short-lived tokens for the agent SA
gcloud iam service-accounts add-iam-policy-binding "${AGENT_SA_EMAIL}" \
  --member="serviceAccount:${HUB_SA_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --project="${PROJECT_ID}"

# 5. Allow orchestrator agents to spawn specialist sub-agents with the same identity
gcloud iam service-accounts add-iam-policy-binding "${AGENT_SA_EMAIL}" \
  --member="serviceAccount:${AGENT_SA_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --project="${PROJECT_ID}"
```

### Step 3: Choose Your Setup & Interaction Path

| Path | Best For | What It Covers | Guide |
|---|---|---|---|
| **A. External Agent Harness (`surface-bridge/`)** | Scientists & developers using **Antigravity**, **Gemini Agent**, **Science Workbench**, **Claude Code**, or any MCP client | Installs the zero-dependency `scion` MCP server & `oase-bridge` CLI (Linux, macOS, Windows), supports IAP-protected & direct Hubs, and can **automatically create/configure OASE Hub projects** or attach to existing ones | [`surface-bridge/README.md`](surface-bridge/README.md) |
| **B. Scion Web UI (Browser-Only)** | Operators configuring and chatting with OASE directly in the Scion Dashboard | Manual project configuration in the Scion Web UI and starting `controller` from the browser | See summary below & [`docs/scion-ui-walkthrough.md`](docs/scion-ui-walkthrough.md) |
| **C. Local / Container `oase` CLI Setup** | Tool developers or custom container builds provisioning the `oase` CLI manually *(normally automated inside Scion by the `bootstrapper` agent)* | OS prerequisites, `tools/bootstrap-preflight.sh`, `tools/install.sh`, `env.sh`, and `oase doctor` | [`tools/BOOTSTRAP.md`](tools/BOOTSTRAP.md) |

#### Path A: Connect from an External Agent Harness (`surface-bridge/`)

Follow [`surface-bridge/README.md`](surface-bridge/README.md) to install the bridge, authenticate to your Scion Hub (including one-time `oase-bridge iap-login` for IAP-protected Hubs), and connect your harness. Once connected, you can create dedicated OASE projects and launch campaigns directly in chat (`bootstrap_campaign` / `create_project`) without clicking through the Scion Web UI.

#### Path B: Configure Directly in the Scion Web UI

If you prefer to set up an OASE project manually in the Scion Dashboard (see the [Scion Hosted User Guide](https://googlecloudplatform.github.io/scion/hosted/user/hosted-user/) for general Hub UI usage, or [`docs/scion-ui-walkthrough.md`](docs/scion-ui-walkthrough.md) for annotated screenshots), apply these OASE-specific settings:

| Scion Setting | OASE Value |
|---|---|
| **Project Name / Slug** | `open-agentic-science-engine` (or a dedicated campaign slug), Workspace Type: **Hub-managed Workspace** |
| **GCP Service Account** | Register `oase-agent-sa@<PROJECT_ID>.iam.gserviceaccount.com` and assign it as the project's **Default Service Account** under **Auth & Security** |
| **Shared Directory** | Name: `tools`, leave **Read-only** and **Mount in workspace** unchecked (mounts read-write at `/scion-volumes/tools`) |
| **Templates (Import from URL)** | `https://github.com/GoogleCloudPlatform/LifeSciences/tree/main/applications/open-agentic-science-engine/templates` (import all templates) |
| **Initial Agent** | Name: `controller`, Template: `research-operations-controller (project)` |

Once `controller` is running, open a **Chat** thread targeting `controller` and send your program directive. See [`docs/quickstart-pilot.md`](docs/quickstart-pilot.md) for what `controller` automates next and how to monitor a running program.

---

## How It Works

OASE uses **controller-first startup**. You start (or message) the Research Operations Controller with a scientific objective — via the Scion Web UI, [`surface-bridge`](surface-bridge/README.md), or the `scion` CLI:

```bash
scion start controller --type research-operations-controller \
  "Program directive: Investigate PCSK9 as a target for familial hypercholesterolemia. \
   Modality: small molecule. Program directory: /workspace/pcsk9-program"
```

1. **`controller`** spawns the single-run **`bootstrapper`** agent to provision the shared `oase` tools environment (`/scion-volumes/tools`), verify readiness with `oase doctor`, and initialize the program directory (`oase init`).
2. Once `bootstrapper` reports `READY`, **`controller`** starts the persistent **`science-program-lead`** and the advisory **`head-of-discovery`** with the directive and verified capability profile.
3. **`science-program-lead`** defines decision questions and commits versioned work orders with immutable context snapshots; **`controller`** dispatches ephemeral specialists, validates deliverables mechanically, and publishes accepted artifacts. The Science Program Lead retains sole authority over evidence acceptance, program state, and stage gates.

For detailed runtime verification and providing pre-existing data, see [`docs/quickstart-pilot.md`](docs/quickstart-pilot.md).

---

## The Pipeline

### Stage 0: Hypothesis Entry

Before the four invariant stages begin, a program acquires its initial hypothesis set through one of four strategies: sponsor-supplied adoption, charter-authored hypotheses, a Co-Scientist tournament export, or a Hypex tournament run within the program.

### The Four Invariant Stages

OASE follows the pre-clinical drug discovery value chain. The stages are invariant and modality-independent; which roles participate and how work is sequenced depend on the evolving scientific context.

| Stage | Objective | Gate question |
|---|---|---|
| **1. Identify & Validate the Intervention Point** | Link a molecular intervention point to the disease and confirm it is tractable for the modality | Is the causal evidence sufficient, and is the intervention point tractable? |
| **2. Find Starting Matter** | Identify active entities that engage the intervention point, confirm activity, and remove artifacts | Do we have confirmed, tractable starting matter with a path to optimization? |
| **3. Multiparameter Optimization** | Evolve starting matter into entities that meet efficacy, safety, and developability needs together | Does an optimized entity meet all critical quality attributes? |
| **4. Demonstrate Human Readiness** | Produce the safety, efficacy, pharmacology, and regulatory package for first-in-human studies | Is the risk-benefit acceptable for human dosing? |

Gate criteria are named constants with program overrides in `.oase/thresholds.yaml`. Every analysis output records the threshold set it applied. See [docs/oase-plan.md §3](docs/oase-plan.md) for gate criteria across modalities.

---

## Agent Roles

Specialist roles are stage-agnostic. Each definition describes *who the specialist is*, while stage-specific questions and context arrive through versioned work orders. Inspect `templates/*/scion-agent.yaml` for each role's granted capability skills.

| Role | Template | Description |
|---|---|---|
| **Research Operations Controller** | `research-operations-controller` | Persistent operational controller: bootstraps programs, manages agent lifecycle, validates artifacts, and builds publication outputs. Entry point for starting a program. |
| **Bootstrapper** | `bootstrapper` | Single-run agent invoked by `controller` to provision the `oase` CLI environment, run `oase doctor`, and initialize the program directory. |
| **Hillclimb Verifier** | `hillclimb-verifier` | Post-installation verification and iterative hill-climbing agent that certifies Tiers 0–4 and emits `INSTALLATION_CERTIFIED.json` before discovery campaigns start. |
| **Science Program Lead** | `science-program-lead` | Sole scientific authority: owns work planning, evidence acceptance, Layer 2 program state, and stage-gate decisions. |
| **Head of Discovery** | `head-of-discovery` | Strategic scientific advisor started alongside the Science Program Lead to challenge assumptions and propose high-leverage directions. |
| **Finding Validator** | `finding-validator` | Automated verification agent checking specialist findings against Layer 0 provenance, checksums, and mandatory relay obligations. |
| **Scientific Reviewer** | `scientific-reviewer` | Independent evidence audit for gate-critical, high-impact, or disputed findings. |
| **Structural Biologist** | `structural-biologist` | Protein structure prediction, druggability assessment, co-crystal SAR interpretation, selectivity engineering. |
| **Computational Biologist** | `computational-biologist` | Genomic target nomination, GWAS fine-mapping, multi-omic analysis, variant interpretation. |
| **Computational Chemist** | `computational-chemist` | Virtual screening, docking campaigns, FEP/RBFE calculations, ML ADMET prediction. |
| **Medicinal Chemist** | `medicinal-chemist` | Hit tractability, scaffold selection, SAR-driven analog design, bioisostere strategy. |
| **Experimental Biologist** | `experimental-biologist` | CRISPR validation, HTS execution, dose-response, cellular potency assays, in vivo efficacy models. |
| **ADMET/DMPK Scientist** | `admet-dmpk-scientist` | Metabolic stability, CYP inhibition, permeability, in vivo PK, DDI risk assessment. |
| **Preclinical Toxicologist** | `preclinical-toxicologist` | GLP toxicology study design, NOAEL determination, safety pharmacology, risk assessment. |
| **Regulatory Scientist** | `regulatory-scientist` | IND dossier assembly, GLP compliance, CMC documentation, regulatory strategy. |
| **Project Curator** | `project-curator` | Optional editorial role for executive narrative or stakeholder views; deterministic tools maintain site synchronization. |
| **Hypex Supervisor & Subgraph** | `hypex-supervisor`, `hypex-{generation,reflection,proximity,tournament,evolution,meta-review}` | Bounded multi-epoch Stage 0 hypothesis-exploration subgraph published through `oase hypex ingest` and `analyze`. See [`docs/hypex-integration.md`](docs/hypex-integration.md). |

---

## Design Principles

Six principles shape the system (see [docs/oase-plan.md §2](docs/oase-plan.md) for the full rationale):

- **Do not re-teach the LLM what it knows.** Role templates provide a persona trigger, capability grant, and output contract — not re-taught domain knowledge.
- **Invariant structure, dynamic content.** The four stages are fixed; work selection within them is driven by the Science Program Lead from evolving program state.
- **Separate reporting from reasoning.** Gate documents are retrospective deliverables; the Science Program Lead reasons against living program state.
- **Ephemeral specialists, rich task context.** Each specialist receives an immutable work order with a bounded, checksummed context snapshot.
- **Computation in tools, judgment in skills.** Anything computable belongs in the `oase` CLI; thresholds belong in configuration.
- **One scientific authority, separate operational control.** The controller executes; it cannot change a question, accept an interpretation, or advance a gate.

---

## Artifact Architecture

Project artifacts are organized into five layers of increasing abstraction:

| Layer | Name | Contents |
|---|---|---|
| **0** | Raw Tool I/O | Everything a tool writes: structures, docking outputs, descriptors, assay CSVs, provenance sidecars, and analysis verdicts under `raw/` |
| **1** | Specialist Findings | The prose conclusion of a decision step after weighing Layer 0 output against program context |
| **2** | Program State | The Science Program Lead's decision surface: active series, liabilities, decision log, open questions |
| **3** | Stage Gate Documents | Intervention Validation Package, Starting Matter Declaration, Candidate Nomination Dossier, Human Readiness Package |
| **4** | Executive Summary | One-page program status for portfolio-level stakeholders |

The boundary between Layer 0 and Layer 1 separates *computed* from *judged*, allowing reviewers to re-run `analyze` against stored artifacts and verify claims directly. Orchestration records (work orders, run history, publication state) live separately under `.oase/control/`.

---

## Repository Structure

```text
open-agentic-science-engine/
├── templates/          # Scion agent templates (scion-agent.yaml, system-prompt.md, agents.md)
├── skills/             # OASE capability and convention skills (SKILL.md)
├── tools/              # The `oase` CLI, installer, preflight, and vendored Hypex source
├── surface-bridge/     # External agent-harness bridge (MCP server, oase-bridge CLI, installer, client skill)
├── artifact-templates/ # Markdown templates for findings, program state, gates, and summaries
├── docs/               # Setup guides, operating environment reference, and design specifications
└── README.md
```

Each agent template defines its capabilities strictly via the `skills:` list in `scion-agent.yaml` (alongside a concise `system-prompt.md` and role contract in `agents.md`).

---

## Tools (`oase` CLI)

The [`tools/`](tools/README.md) directory holds the `oase` CLI — the execution surface for every scientific computation and control-plane operation. Specialists never estimate computed values; if a required tool is unavailable, the task reports blocked.

Two rules shape every command:
- **Two phases.** `fetch` / `run` / `ingest` writes Layer 0 data plus a `.meta.json` provenance sidecar; `analyze` reads that stored artifact and applies named thresholds without repeating the network or compute step.
- **Layer 0 isolation.** Tool outputs land under `raw/` relative to `$OASE_PROJECT` (or `.oase/`), never the working directory.

For the full command index, see [`tools/README.md`](tools/README.md) (or run `oase --help`). For manual or container provisioning (`bootstrap-preflight.sh`, `install.sh`, `env.sh`, `oase doctor`, and `oase env`), see [`tools/BOOTSTRAP.md`](tools/BOOTSTRAP.md).

### Installation verification (`oase hillclimb`)

After provisioning the tools environment, run the fail-closed hill-climbing
verification gate before launching discovery campaigns:

```bash
./tools/post-install-hillclimb.sh                 # runs `oase hillclimb climb` and emits INSTALLATION_CERTIFIED.json
oase hillclimb run --json                         # one-shot Tiers 0-3 certification report (add --live / --hub-url)
oase hillclimb history                            # inspect prior hill-climbing rounds in the ledger
oase hillclimb scenarios --export scenarios.json  # export Tier 4 live-agent behavioral checks
```

The hill-climbing engine (`tools/oase/hillclimb/`) uses the Python standard
library only, so `PYTHONPATH=tools python3 -P -m oase.hillclimb.cli climb` can
still diagnose broken virtualenvs. See
[`skills/oase-hillclimb/SKILL.md`](skills/oase-hillclimb/SKILL.md) and
[`templates/hillclimb-verifier/`](templates/hillclimb-verifier/) for autonomous
post-install verification.

---

## Documentation

### Setup & Operations
- **[`surface-bridge/README.md`](surface-bridge/README.md)** — Connect Antigravity, Gemini Agent, Science Workbench, or any MCP harness to OASE (including IAP-protected Scion Hubs).
- **[`docs/scion-ui-walkthrough.md`](docs/scion-ui-walkthrough.md)** — Visual step-by-step Scion Web UI configuration guide.
- **[`docs/quickstart-pilot.md`](docs/quickstart-pilot.md)** — Starting, monitoring, and troubleshooting an OASE program run.
- **[`tools/BOOTSTRAP.md`](tools/BOOTSTRAP.md)** — Authoritative guide to provisioning the `oase` CLI environment (`install.sh`, `env.sh`, `oase doctor`).
- **[`tools/README.md`](tools/README.md)** — Index of `oase` control-plane and science CLI subcommands.
- **[`docs/operating-environment.md`](docs/operating-environment.md)** — Credential and access architecture for external scientific APIs and GCP services.

### Architecture & Design Specifications
- **[`docs/oase-plan.md`](docs/oase-plan.md)** — System architecture: stages, roles, artifact layers, and repository structure.
- **[`docs/orchestration-design-guidance.md`](docs/orchestration-design-guidance.md)** — Authority model, work-order contract, control plane, validation, and publication.
- **[`docs/skill-design-guidance.md`](docs/skill-design-guidance.md)** — Conventions for authoring capability skills.
- **[`docs/tool-design-guidance.md`](docs/tool-design-guidance.md)** — Conventions for the `oase` CLI, two-phase contract, provenance sidecars, and thresholds.
- **[`docs/hypex-integration.md`](docs/hypex-integration.md)** — Stage 0 Hypex subgraph vendoring, provisioning, and orchestration boundary.
- **[`docs/alphafold-complex-prediction.md`](docs/alphafold-complex-prediction.md)** — AlphaFold 3 Gemini platform complex prediction workflow.

---

## Contributing

See [CONTRIBUTING.md](../../CONTRIBUTING.md).

## License

Apache 2.0 — see [LICENSE](../../LICENSE).
