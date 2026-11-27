# OASE Surface Bridge (`surface-bridge`)

Zero-runtime-dependency MCP server (`scion`), CLI (`oase-bridge`), client skill, and multi-surface installer for connecting external AI agent harnesses to **OASE (Open Agentic Science Engine)** running on [Scion](https://github.com/GoogleCloudPlatform/scion):

1. **Antigravity**
2. **Gemini Agent**
3. **Science Workbench**
4. **Any MCP-compatible agent harness** *(e.g. Gemini CLI, Claude Code, IDEs supporting MCP stdio or Streamable HTTP)*

---

## 1. Prerequisites & Zero-Dependency Design

- **Python `>= 3.13`** (100% Python standard library at runtime — zero external PyPI packages required).
- **Scion Hub Authentication** (any one of):
  - **Google ADC**: `gcloud auth application-default login` (automatically exchanges your Google ADC token at `/api/v1/auth/login` and caches `~/.scion/credentials.json` with `0600` permissions).
  - **Bearer Token**: `SCION_HUB_URL` + `SCION_BEARER_TOKEN` environment variables (ideal for Science Workbench, containers, or CI).
- **No Go `scion` Binary Required**: Direct Scion Hub REST + WebDAV is used by default for all OASE operations; set `SCION_PREFER_CLI=1` to delegate to a `scion` Go CLI binary on `PATH` instead. (You can optionally download a SHA-256-verified official `GoogleCloudPlatform/scion` release binary with `--ensure-scion-cli`.)

---

## 2. One-Command Install & Configuration

From `applications/open-agentic-science-engine/surface-bridge`:

```bash
# 1. Install into every detected agent harness + configure your OASE Scion Hub URL:
python3 scripts/install_oase.py \
  --hub-url "https://<YOUR_SCION_HUB_HOST>" \
  --gcp-project "<YOUR_GCP_PROJECT_ID>"

# 2. Verify configuration, harness wiring, and live Scion Hub connectivity:
~/.local/bin/oase-bridge doctor --live
```

Configuration is persisted with `0600` permissions at `~/.config/oase/config.toml` (override with `OASE_CONFIG` or `SCION_HUB_URL`).

---

## 3. Harness-by-Harness Setup

### A. Antigravity
- **Configured by `install_oase.py --surface antigravity`**:
  - `~/.gemini/antigravity/skills/scion` (`SKILL.md`)
  - `~/.gemini/antigravity/rules/oase-surface-governance.md`
  - `~/.gemini/antigravity/mcp_config.json` (`mcpServers.scion`)

### B. Gemini Agent
- **Configured by `install_oase.py --surface gemini_agent`**:
  - Copies `skills/scion/` (with embedded stdlib runtime) and `rules/oase-surface-governance.md` into the Gemini Agent workspace (`$OASE_GEMINI_AGENT_WORKSPACE`, defaulting to `~/gemini-agent-workspace`).
  - Installs standalone `scion_mcp_server` + `scicore_pkg` into `.gemini-agent/bin/`, registers `scion` in `.gemini-agent/mcp_servers.json`, and allowlists the `scion` MCP tools in `.gemini-agent/policies.jsonl`.

### C. Science Workbench
See [`workbench/WORKBENCH_ONBOARDING.md`](workbench/WORKBENCH_ONBOARDING.md):
1. In **Settings > Permissions > Allowed domains**, add `<YOUR_SCION_HUB_HOST>`.
2. In **Settings > Credentials**, add `SCION_HUB_URL` (and `SCION_BEARER_TOKEN` if needed).
3. Run `python3 scripts/install_oase.py --surface workbench` (or publish to Google Cloud Agent Registry with `--publish-agent-registry --workbench-project <PROJECT_ID>`).
4. Add [`workbench/oase-drug-discovery-workflow.md`](workbench/oase-drug-discovery-workflow.md) in **Settings > Workflows > New workflow**.

### D. Any MCP-Compatible Harness (Gemini CLI, Claude Code, IDEs)
Register `tools/scion_mcp_server.py` as an MCP stdio server:

```json
{
  "mcpServers": {
    "scion": {
      "command": "python3",
      "args": ["/path/to/applications/open-agentic-science-engine/surface-bridge/tools/scion_mcp_server.py"],
      "env": {
        "PYTHONUNBUFFERED": "1",
        "SCION_HUB_URL": "https://<YOUR_SCION_HUB_HOST>"
      }
    }
  }
}
```

Or run in Streamable HTTP mode (`POST /mcp`, protected by an auto-generated `0600` bearer token at `~/.config/oase/scion_mcp_http.token`):

```bash
python3 tools/scion_mcp_server.py --http --host 127.0.0.1 --port 8765
```

---

## 4. Examples & Runnable Walkthrough

Complete copy-pasteable scientist prompts, behind-the-scenes MCP tool payloads, a Bring-Your-Own (`oase.campaign-seed.v1`) template, and a runnable verification script live in [`examples/oase_interaction/`](examples/oase_interaction/README.md):

```bash
# Offline 8-step MCP protocol walkthrough (zero network calls):
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode dry-run

# Live read-only Hub & project check against your configured SCION_HUB_URL:
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode live-read
```

---

## 5. Exposed `scion` MCP Tools & `oase-bridge` Commands

| MCP Tool (`scion`) | `oase-bridge` Subcommand | Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `hub_status` | `oase-bridge status` | Read | Verify Hub connectivity & authentication |
| `list_projects` | `oase-bridge projects` | Read | List accessible Scion Hub projects |
| `list_agents` | `oase-bridge agents` | Read | List agents & runtime phases in a project |
| `agent_logs` | `oase-bridge logs` | Read | Tail `agent.log` from an OASE agent |
| `list_conversations` | `oase-bridge conversations` | Read | List project DM conversations |
| `get_messages` | `oase-bridge messages` | Read | Read inbox / conversation messages |
| `dav_list` | `oase-bridge dav-list` | Read | List `/workspace/` directory over WebDAV |
| `dav_read` | `oase-bridge dav-read` | Read | Sliced / ETag-cached WebDAV file read |
| `decision_log` | `oase-bridge decision-log` | Read | Structured `DEC-###` decision-log reader |
| `dde_finding` | `oase-bridge finding` | Read | Validate `WO-*` run record & finding provenance |
| `send_message` | `oase-bridge message` | Write (`<10 KB`) | Send A2A message to an OASE agent |
| `request_work_order` | `oase-bridge request-work-order` | Write (`<10 KB`) | Submit decision-grade work-order request |
| `start_agent` | `oase-bridge start-agent` | Write | Start or resume a Scion agent |
| `create_project` | `oase-bridge create-project` | Write | 4-step atomic Hub project + SA + template setup |
| `bootstrap_campaign` | `oase-bridge bootstrap-campaign` | Write | Controller-first campaign bootstrap (`hypex`, `bring_your_own`, `sciarchitect`) |
| `open_oase_mission_control` | *(MCP App)* | Read | Launch interactive OASE Mission Control UI |
| `oase_mission_snapshot` | *(MCP App)* | Read | Live snapshot fetcher for Mission Control UI |
| `oase_mission_action` | *(MCP App)* | Write | Mission Control action dispatcher |

---

## 6. Testing

```bash
uv sync --frozen
uv run --frozen pytest tests -q
uv run --frozen python tools/scion_mcp_server.py --self-test
```
