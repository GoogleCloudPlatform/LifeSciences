# Interacting with OASE & Starting Projects from Antigravity, Gemini Agent, and MCP Harnesses

This directory contains end-to-end conversational prompts, surface-specific MCP tool-call walkthroughs, a Bring-Your-Own (`oase.campaign-seed.v1`) seed template, and a runnable verification script demonstrating how to **start a new project in OASE (Open Agentic Science Engine)** and **interact with live OASE drug discovery campaigns** from:

- **Gemini Agent** (`$OASE_GEMINI_AGENT_WORKSPACE`, default `~/gemini-agent-workspace`)
- **Antigravity**
- **Science Workbench** and other MCP-compatible agent harnesses

> **Zero CLI Burden on Scientists**: Human scientists never run shell commands to use OASE. You talk to your agent in plain English in **Antigravity**, **Gemini Agent**, or **Science Workbench**; the surface agent invokes the `scion` MCP server tools on your behalf, presents interactive UI cards when campaign parameters need your input, and relays every OASE coordinator and science-agent message or alert **verbatim and in full**.

---

## Contents of This Directory

| File | Purpose | Capability State |
| :--- | :--- | :--- |
| [`README.md`](README.md) | Copy-pasteable scientist prompts + exact behind-the-scenes MCP traces for **Gemini Agent** and **Antigravity** across project creation, all 3 bootstrap seed modes, WebDAV artifact reads, work orders, and verbatim gatekeeper relays | Reference Guide |
| [`oase_surface_walkthrough.py`](oase_surface_walkthrough.py) | Runnable zero-dependency Python walkthrough exercising the `scion` MCP protocol (`--mode dry-run` offline end-to-end simulation, `--mode preview-bootstrap` offline A2UI card preview, and `--mode live-read` live read-only Hub inspection) | `LOCAL_DETERMINISTIC` (`dry-run`, `preview-bootstrap`) / `LIVE_OPERATIONAL` (`live-read`) |
| [`byo_campaign_seed_template.json`](byo_campaign_seed_template.json) | Annotated `oase.campaign-seed.v1` JSON template (with `<REPLACE_WITH_...>` placeholders) for `seed_mode="bring_your_own"` campaigns | `LOCAL_DETERMINISTIC` Template |

---

## Core Surface Rules (Enforced Automatically)

1. **1 Hub Project : 1 OASE Campaign : 1 Chat Session (`SESSION_PROJECT_LOCKED`)**:
   - Every new OASE campaign runs in its own isolated Scion Hub project (`/workspace/<program-slug>/`).
   - Once a chat session creates or attaches to a Scion Hub project, all subsequent `scion` calls in that chat session automatically target that project, and any attempt to target a second project in the same chat session fails closed with `SESSION_PROJECT_LOCKED`. Open a new chat tab for a second campaign.
2. **Why Surfaces Route Through the `scion` MCP Server**:
   - On **Gemini Agent**, the host-side `scion` MCP server (`~/gemini-agent-workspace/.gemini-agent/bin/scion_mcp_server`) runs with your host Application Default Credentials (ADC) or bearer token and is pre-allowlisted in `.gemini-agent/policies.jsonl`.
   - On **Antigravity** and other MCP harnesses, `mcp_config.json` spawns the exact same `scion` MCP server over stdio.
3. **Single-Writer State Contract (`<10 KB` Outbound Messages)**:
   - Surfaces **read** `/workspace/` artifacts directly over Scion Hub WebDAV (`decision_log`, `dav_list`, `dav_read`, `dde_finding`).
   - Surfaces **never** edit `decision-log.md`, `.oase/control/events.ndjson`, or findings over WebDAV. All instructions, stage-gate sign-offs, and new work orders are sent via `request_work_order` or `send_message` (`< 10,240` bytes).
4. **Mandatory Verbatim Relay**:
   - Every campaign reply, gate package, or blocker alert from `science-program-lead`, `controller`, `<program-slug>-head-of-discovery`, `hypex-supervisor`, `finding-validator`, or domain specialists is shown to you **verbatim and in full** before any surface commentary.

---

## Part 1 — Starting a New Project & Campaign in OASE

*(Substitute `<target-gene>`, `<indication>`, `<modality>`, `<project-slug>`, `<program-slug>`, and `<colleague@example.org>` below with your own campaign's values — nothing in the platform depends on any particular target or disease.)*

### Example 1A: Start a New OASE Project with In-Container Hypothesis Generation (`seed_mode="hypex"`, Recommended Default)

#### What you type in chat (Gemini Agent or Antigravity)
> *"Start a new dedicated OASE project named `<project-slug>` (program slug `<program-slug>`) to discover and validate selective `<modality>` modulators of `<target-gene>` in `<indication>`. Add `<colleague@example.org>` to the project, use `hypex` Stage 0 hypothesis tournament seeding, `manual` stage-gate approvals, and the `claude` harness at `large` model size."*

*(Tip: If you simply say **"Start a new OASE campaign for `<target-gene>` in `<indication>`"** without specifying the seed mode, gate policy, or harness, your agent will NOT guess or ask you to run terminal commands — it will present an interactive UI card via `ask_user` in Gemini Agent or `ask_question` in Antigravity with `(Recommended)` defaults, or render an `A2UI_INPUT_REQUIRED` configurator card if required fields are missing.)*

#### What the agent executes under the hood

**In Gemini Agent:**
```python
# 1. Verify Scion Hub reachability & authenticated user (configured via SCION_HUB_URL / config.toml)
call_mcp_tool(server_name="scion", tool_name="hub_status", args={})

# 2. Atomically create the dedicated 1:1 Scion Hub project AND bootstrap controller:
call_mcp_tool(
    server_name="scion",
    tool_name="bootstrap_campaign",
    args={
        "create_project": True,
        "project_name": "<project-slug>",
        "program_slug": "<program-slug>",
        "program_directive": (
            "Discover and validate selective <modality> modulators of <target-gene> in <indication> "
            "with human genetic support, structural tractability, and clean off-target safety margins."
        ),
        "target": "<target-gene>",
        "indication": "<indication>",
        "modality": "<modality>",
        "seed_mode": "hypex",
        "stage_entry_point": "stage0_hypex",
        "sponsor_gate_policy": "manual",
        "default_harness_config": "claude",
        "default_model": "large",
        "members": ["<colleague@example.org>"],
    },
)
```

**In Antigravity & MCP Harnesses:**
```json
{
  "ServerName": "scion",
  "ToolName": "bootstrap_campaign",
  "Arguments": {
    "create_project": true,
    "project_name": "<project-slug>",
    "program_slug": "<program-slug>",
    "program_directive": "Discover and validate selective <modality> modulators of <target-gene> in <indication> with human genetic support, structural tractability, and clean off-target safety margins.",
    "target": "<target-gene>",
    "indication": "<indication>",
    "modality": "<modality>",
    "seed_mode": "hypex",
    "stage_entry_point": "stage0_hypex",
    "sponsor_gate_policy": "manual",
    "default_harness_config": "claude",
    "default_model": "large",
    "members": ["<colleague@example.org>"]
  }
}
```
*(When `mcp_config.json` registers `scion` eagerly, the agent invokes `mcp_scion_bootstrap_campaign` directly with the same `Arguments` object.)*

#### What `bootstrap_campaign(create_project=True)` guarantees (Fail-Closed 6-Gate Sequence)
1. **Creates Hub Project**: `POST /api/v1/projects` (`{name, slug, labels}`).
2. **Registers & Assigns Verified GCP Identity + Harness Settings**: Registers your configured `[oase] default_service_account_email` (`verified == true` required), merges `defaultGCPIdentityMode="assign"`, `defaultHarnessConfig`, and `defaultModel` into project settings, and grants `project-member` access to `members`.
3. **Mounts Shared `tools` Volume**: Provisions `{"name": "tools", "readOnly": false, "inWorkspace": false}` so `/scion-volumes/tools/env.sh` (`OASE_TOOLS_HOME` / `oase` CLI) is mounted inside every container.
4. **Imports & Verifies All 6 Critical OASE Templates by Name**: Imports `applications/open-agentic-science-engine/templates` and verifies `research-operations-controller`, `science-program-lead`, `bootstrapper`, `head-of-discovery`, `finding-validator`, and `hypex-supervisor` exist (failing closed with `OASE_TEMPLATES_MISSING` otherwise).
5. **Starts Only `controller` & Verifies Template**: Starts `controller` (`--type research-operations-controller`) and immediately checks `GET /api/v1/projects/{id}/agents` to confirm `template == "research-operations-controller"` (never `default`).
6. **Binds Session & Launches Autonomous Bootstrap**: Locks the current chat session (`SESSION_PROJECT_LOCKED`), while `controller` runs `bootstrapper` (`oase init` + `oase doctor`), spawns `science-program-lead` (`DEC-001` + `WO-001`), and spawns `<program-slug>-head-of-discovery`.

---

### Example 1B: Two-Step Project Provisioning (`create_project` Then `bootstrap_campaign`)

When a Project Owner wants to stand up the empty OASE Scion Hub project and add team members first — and kick off the campaign directive in a second step within the same chat session:

#### What you type in chat
> **Turn 1**: *"Create a new empty OASE project called `<project-slug>` using `gemini-cli` (`large`) and add `<colleague@example.org>` as a member, but don't start the campaign yet."*  
> **Turn 2**: *"Great — now bootstrap `<program-slug>` in this project with `pre-authorized` stage gates and `hypex` seeding for `<target-gene>` in `<indication>`."*

#### Under-the-hood MCP calls (Gemini Agent syntax; identical `Arguments` in Antigravity)
```python
# Turn 1 — Provision project infrastructure, SA, `tools` volume, 6 critical templates & members,
# and lock this chat session to `<project-slug>`:
call_mcp_tool(
    server_name="scion",
    tool_name="create_project",
    args={
        "slug": "<project-slug>",
        "name": "<Project Display Name>",
        "default_harness_config": "gemini-cli",
        "default_model": "large",
        "members": ["<colleague@example.org>"],
    },
)

# Turn 2 — Because the chat session is now bound to `<project-slug>`, `project_id` is resolved
# automatically from the session lock:
call_mcp_tool(
    server_name="scion",
    tool_name="bootstrap_campaign",
    args={
        "program_slug": "<program-slug>",
        "program_directive": "Evaluate <target-gene> therapeutic hypotheses in <indication>.",
        "target": "<target-gene>",
        "indication": "<indication>",
        "modality": "<modality>",
        "seed_mode": "hypex",
        "stage_entry_point": "stage0_hypex",
        "sponsor_gate_policy": "pre-authorized",
    },
)
```

---

### Example 1C: Start an OASE Project Seeded from a SciArchitect Tournament (`seed_mode="sciarchitect"`) or Bring-Your-Own Seed (`seed_mode="bring_your_own"`)

If you already ran a standalone **SciArchitect** hypothesis tournament (or prepared a structured seed based on [`byo_campaign_seed_template.json`](byo_campaign_seed_template.json)), `bootstrap_campaign` validates the seed payload + SHA-256 checksum, stages `/workspace/.seed/<program-slug>/campaign-seed.json` (plus full non-truncated tournament companion files and `CHECKSUMS.json` for SciArchitect runs) over WebDAV with `GET` read-back verification, and starts `controller` at `stage0_verification` (or `stage1_direct` when every hypothesis already carries `SUPPORTED` / `PARTIALLY_SUPPORTED` verification).

#### What you type in chat
> *"Create a new OASE project `<project-slug>` (`<program-slug>`) seeded from my SciArchitect tournament run `<run-id>` at `stage0_verification` with `manual` stage gates."*

#### Under-the-hood MCP call
```python
# Mode 2 — Package full SciArchitect run directory -> WebDAV `.seed/<program-slug>/` + CHECKSUMS.json:
call_mcp_tool(
    server_name="scion",
    tool_name="bootstrap_campaign",
    args={
        "create_project": True,
        "project_name": "<project-slug>",
        "program_slug": "<program-slug>",
        "program_directive": "Verify and advance ranked <indication> hypotheses into Stage 1 validation.",
        "indication": "<indication>",
        "seed_mode": "sciarchitect",
        "sciarchitect_run_dir": "~/.cache/sciarchitect/runs/<run-id>",
        "stage_entry_point": "stage0_verification",
        "sponsor_gate_policy": "manual",
    },
)

# Mode 3 — Stage a user-supplied `oase.campaign-seed.v1` JSON file (see `byo_campaign_seed_template.json`):
call_mcp_tool(
    server_name="scion",
    tool_name="bootstrap_campaign",
    args={
        "create_project": True,
        "project_name": "<project-slug>",
        "program_slug": "<program-slug>",
        "program_directive": "Validate lead mechanistic hypothesis for <target-gene> in <indication>.",
        "target": "<target-gene>",
        "indication": "<indication>",
        "seed_mode": "bring_your_own",
        "seed_file": "/path/to/populated_campaign_seed.json",
        "stage_entry_point": "stage0_verification",
        "sponsor_gate_policy": "manual",
    },
)
```

---

## Part 2 — Interacting with an Active OASE Campaign (Gemini Agent & Antigravity)

### Example 2A: Attach a New Chat Session to an Existing OASE Project & Check Live Agent Activity

#### What you type in chat
> *"List my OASE projects on Scion Hub, attach this chat to `<project-slug>`, show which specialist agents are currently running, and check the last 60 log lines from `science-program-lead`."*

#### Under-the-hood MCP sequence
```python
# 1. List accessible projects on Scion Hub (does not lock session yet)
call_mcp_tool(server_name="scion", tool_name="list_projects", args={})

# 2. First project-scoped call binds this chat session to `<project-slug>` (`SESSION_PROJECT_LOCKED`)
call_mcp_tool(server_name="scion", tool_name="list_agents", args={"project_id": "<project-slug>"})

# 3. Subsequent calls in the same chat session automatically inherit `project_id="<project-slug>"`
call_mcp_tool(
    server_name="scion",
    tool_name="agent_logs",
    args={"agent_name": "science-program-lead", "tail": 60},
)
```

---

### Example 2B: Read the Decision Log (`DEC-###`) & Inspect `/workspace/` Artifacts Over WebDAV

For "what was decided?" questions, the agent makes **one fast call** to `decision_log` (a few KB with ETag `304` caching) rather than downloading multi-hundred-KB markdown files. For large reports over 20 KB, `dav_read` returns a table of contents + line ranges so the agent slices only the requested section.

#### What you type in chat
> *"Show me the 5 most recent decisions in `<program-slug>`, read `DEC-004` verbatim, and inspect the executive summary in `/workspace/<program-slug>/executive/program-summary.md`."*

#### Under-the-hood MCP sequence
```json
[
  {
    "ServerName": "scion",
    "ToolName": "decision_log",
    "Arguments": {
      "project_id": "<project-slug>",
      "program_slug": "<program-slug>",
      "n": 5
    }
  },
  {
    "ServerName": "scion",
    "ToolName": "decision_log",
    "Arguments": {
      "program_slug": "<program-slug>",
      "id": "DEC-004",
      "include_text": true
    }
  },
  {
    "ServerName": "scion",
    "ToolName": "dav_list",
    "Arguments": {
      "path": "<program-slug>/executive"
    }
  },
  {
    "ServerName": "scion",
    "ToolName": "dav_read",
    "Arguments": {
      "path": "<program-slug>/executive/program-summary.md"
    }
  }
]
```

---

### Example 2C: Audit a Specialist Work-Order Finding (`WO-*`) & Provenance Sidecars

#### What you type in chat
> *"Fetch and validate the latest run record, finding report, and provenance status for `WO-003` in `<program-slug>`."*

#### Under-the-hood MCP call
```python
call_mcp_tool(
    server_name="scion",
    tool_name="dde_finding",
    args={
        "program_slug": "<program-slug>",
        "work_order_id": "WO-003",
    },
)
```

---

### Example 2D: Dispatch a Decision-Grade Work Order (`request_work_order`) vs. Exploratory Question

- **Quick exploratory lookup** (*consumed immediately in chat*): Your Antigravity or Gemini Agent surface answers directly in seconds using live registries.
- **Decision-grade evidence** (*will be cited in a Stage-Gate or `DEC-###` record*): Your surface dispatches a structured `request_work_order` (`<10 KB`) to `science-program-lead`, which mints the next monotonic `WO-###`, runs Phase-1 data fetch + Phase-2 isolated analysis + `finding-validator`, and wakes your chat verbatim when validated.

#### What you type in chat
> *"Ask `science-program-lead` to run a formal decision-grade single-cell expression and on-target safety liability work order on `<target-gene>` across primary human tissues before we sign off on Stage 1."*

#### Under-the-hood MCP call
```python
call_mcp_tool(
    server_name="scion",
    tool_name="request_work_order",
    args={
        "program_slug": "<program-slug>",
        "requested_role": "computational-biologist",
        "subject": "Indication and vital-organ single-cell expression profile for <target-gene>",
        "decision_question": (
            "Does <target-gene> show selective expression in disease-relevant cell states "
            "relative to vital-organ parenchymal lineages at donor-level resolution?"
        ),
        "why_decision_grade": "Required for Stage 1 Target Nomination Gate on-target safety assessment.",
    },
)
```

---

### Example 2E: Verbatim Inbound Wakeups & Answering a Stage-Gate Decision (`send_message`)

While OASE agents execute work orders (typically 15–45 minutes for full multi-specialist + `finding-validator` cycles), you do **not** need to poll or keep prompting:
- `oase-inbound-relay.service` (or `oase-bridge relay once`) polls Scion Hub for unread agent messages and delivers `[OASE_INBOUND_MESSAGE ...]` wakeups to your configured local gateway webhook or inbox.
- Your surface agent **immediately displays the OASE coordinator's message/alert verbatim** (for example, a Stage 1 Gate readiness memo or a `LOOP` / `STAGE_GATE_HOLD` question).

#### What you type in chat to approve or steer the gate
> *"Tell `science-program-lead` we approve `PROMOTE` from Stage 0 to Stage 1 for `IC-001` (`<target-gene>`), and hold `IC-002` as backup pending selectivity data."*

#### Under-the-hood MCP call (`<10 KB` single-writer message)
```python
call_mcp_tool(
    server_name="scion",
    tool_name="send_message",
    args={
        "recipient": "science-program-lead",
        "message": (
            "SPONSOR GATE DECISION (<program-slug>): PROMOTE IC-001 (<target-gene>) from Stage 0 "
            "to Stage 1 target validation. Place IC-002 on HOLD as backup pending selectivity data. "
            "Please record this decision in program-state/decision-log.md and mint Stage 1 work orders."
        ),
    },
)

# Read recent DM thread history at any time if needed:
call_mcp_tool(
    server_name="scion",
    tool_name="get_messages",
    args={"agent_name": "science-program-lead", "limit": 10},
)
```

---

## Part 3 — Operator CLI Reference & Runnable Verification Script

*(For developers, CI pipelines, and operators auditing what agents execute under the hood — scientists use the natural-language prompts above.)*

### A. Run the Companion End-to-End Walkthrough Script (`oase_surface_walkthrough.py`)

```bash
# 1. Offline end-to-end MCP protocol simulation (`LOCAL_DETERMINISTIC`, zero network calls):
#    Exercises Gemini Agent + Antigravity JSON-RPC framing across A2UI_INPUT_REQUIRED,
#    create_project + bootstrap_campaign, SESSION_PROJECT_LOCKED, decision_log,
#    dde_finding, request_work_order, inbound verbatim wakeup polling, and send_message.
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode dry-run

# 2. Offline A2UI Campaign Bootstrap Card preview (`LOCAL_DETERMINISTIC`, zero Hub writes):
python3 examples/oase_interaction/oase_surface_walkthrough.py \
  --mode preview-bootstrap \
  --program-slug "<program-slug>" \
  --directive "Discover selective <modality> modulators of <target-gene> in <indication>" \
  --target "<target-gene>" \
  --indication "<indication>" \
  --modality "<modality>" \
  --out-html /tmp/oase_bootstrap_preview.html

# 3. Live read-only Hub & project check (`LIVE_OPERATIONAL` against configured SCION_HUB_URL):
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode live-read
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode live-read --project "<project-slug>"
```

### B. Equivalent `oase-bridge` Operator Commands

```bash
# Check Hub health and list accessible projects
oase-bridge status
oase-bridge projects

# Dry-run preview a new project + campaign bootstrap without touching the Hub
oase-bridge bootstrap-campaign \
  --create-project \
  --project-name "<project-slug>" \
  --program-slug "<program-slug>" \
  --directive "Discover selective <modality> modulators of <target-gene> in <indication>" \
  --target "<target-gene>" \
  --indication "<indication>" \
  --modality "<modality>" \
  --seed-mode hypex \
  --gate-policy manual \
  --dry-run \
  --out-html /tmp/oase_bootstrap_card.html
```
