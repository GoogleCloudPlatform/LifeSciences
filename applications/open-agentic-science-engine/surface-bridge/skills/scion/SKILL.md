---
name: scion
description: "Connect to Scion Hub and Open Agentic Science Engine (OASE) via the scion MCP server or oase-bridge CLI. Use when checking Scion Hub status, reading WebDAV workspace artifacts or decision logs, bootstrapping projects/campaigns, or sending work orders to OASE agents. Do not use with hardcoded hub URLs."
---

# scion (OASE Scion Hub Connector)

Interact with an **OASE (Open Agentic Science Engine)** deployment running on **Scion Hub** (URL resolved from `SCION_HUB_URL` or `[oase] hub_url` in `~/.config/oase/config.toml`) from **Antigravity**, **Gemini Agent**, **Science Workbench**, or any MCP-compatible agent harness.

> [!NOTE]
> **Configuration-Driven Endpoints & Direct HTTPS Transport:** Every code path resolves the Hub URL via `scicore.platform_config.oase_hub_url()` (`SCION_HUB_URL`, else `[oase] hub_url` in `${XDG_CONFIG_HOME:-~/.config}/oase/config.toml`, overrideable with `$OASE_CONFIG`). Unset or malformed URLs fail closed (`OaseHubNotConfigured` / `OaseHubConfigInvalid`). For **IAP-protected Hubs** (the default OASE deployment), configure IAP transport via `oase-bridge iap-login` (recommended, user-identity Desktop OAuth client allowlisted in IAP `programmaticClients`) or `SCION_TRANSPORT_MODE=iap` + `SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN` (sends `Proxy-Authorization: Bearer <id_token>`; app-layer `Authorization` is omitted in `auth.mode: proxy` unless `SCION_BEARER_TOKEN` / `SCION_HUB_TOKEN` is set). For Hubs reachable **without** IAP, authentication uses `SCION_BEARER_TOKEN` / `SCION_HUB_TOKEN`, cached `~/.scion/credentials.json`, or Google ADC (`gcloud auth application-default print-access-token` exchanged at `/api/v1/auth/login`). Direct Scion Hub REST + WebDAV is used by default once Hub auth/transport is configured (no Go `scion` binary is required); set `SCION_PREFER_CLI=1` to delegate to a `scion` Go CLI binary on `PATH`.

> [!IMPORTANT]
> **Surface Invocation Rules, Single-Writer State Contract & Zero-Hardcoded-Data Invariant:**
> 1. **Prefer the `scion` MCP Server:** Call MCP tools on the `"scion"` server (`call_mcp_tool("scion", ...)` in Gemini Agent, `mcp_scion_<tool>` in Antigravity, or standard MCP tool invocation in any MCP harness).
> 2. **CLI Alternative (`oase-bridge`):** In terminal or Science Workbench environments, run `oase-bridge <subcommand>` (or `python3 /workspace/skills/scion/runtime/oase_cli.py <subcommand>`).
> 3. **Single-Writer State Contract:** External harnesses read program artifacts directly over Hub WebDAV (`dav_list`, `dav_read`, `decision_log`, `dde_finding`), and write **only** by sending bounded messages (`< 10,240` bytes) via `request_work_order` or `send_message`. Never mutate `decision-log.md`, `.oase/control/events.ndjson`, or `/workspace` program files directly over WebDAV `PUT`/`PROPPATCH` (the only narrow exceptions are automated `.seed/<slug>/campaign-seed.json` staging during `bootstrap_campaign` before `controller` starts, and via `oase_mission_action`, optimistic-concurrency `If-Match` appends to `<program-slug>/program-state/{peer-reviews,cosign-gates,scientist-handoffs,scientist-notes,wetlab-submissions}.ndjson` plus wet-lab uploads under `<program-slug>/wetlab-uploads/*`).
> 4. **Zero Hardcoded Data:** Never hardcode Hub URLs, Scion project UUIDs, GCP project IDs, GCP service account emails, targets, indications, or campaign results. Discover live projects via `list_projects` and resolve infrastructure identities strictly from configuration.

---

## 1. Calling the `scion` MCP Server

Discover all 18 exposed tools (10 read-only core tools, 5 write/lifecycle tools, and 3 Mission Control MCP App tools) once per session:

```python
list_mcp_tools(server_name="scion")
call_mcp_tool(server_name="scion", tool_name="<tool>", args={...})
```

Read-only tools (`hub_status`, `list_projects`, `list_agents`, `agent_logs`, `list_conversations`, `get_messages`, `dav_list`, `dav_read`, `decision_log`, `dde_finding`, `open_oase_mission_control`) carry `readOnlyHint: true`. Write/lifecycle tools (`send_message`, `request_work_order`, `start_agent`, `create_project`, `bootstrap_campaign`) carry `readOnlyHint: false`.

---

## 2. Calling `oase-bridge` (CLI & Science Workbench)

```bash
# Verify Scion Hub health and authenticated user
oase-bridge status

# List accessible OASE Scion projects
oase-bridge projects

# List agents and their live status in a project
oase-bridge agents --project "<project-slug>"

# List files in a project's /workspace over Hub WebDAV
oase-bridge dav-list --project "<project-slug>" --path "<program-slug>"

# Read the latest decisions as structured records (default 5; --id DEC-012 or --since YYYY-MM-DD)
oase-bridge decision-log --project "<project-slug>" --program-slug "<program-slug>"

# Read a workspace file over Hub WebDAV (files over 20 KB return metadata + TOC + latest entries)
oase-bridge dav-read --project "<project-slug>" --path "<program-slug>/program-state/decision-log.md" --toc-only

# Fetch & validate an OASE work-order finding (WO-*) and its run records
oase-bridge finding --project "<project-slug>" --program-slug "<program-slug>" --work-order-id "WO-001"

# Submit a structured decision-grade work-order request to science-program-lead (<10 KB)
oase-bridge request-work-order \
  --project "<project-slug>" \
  --decision-question "Does target modulation sensitize resistant models?" \
  --requested-role "computational-biologist" \
  --subject "<TARGET> in <INDICATION>" \
  --why-decision-grade "Required for Stage 1 target nomination gate."

# Send an A2A message (<10 KB) to an OASE Scion agent
oase-bridge message \
  --project "<project-slug>" \
  --recipient "science-program-lead" \
  --message "Please summarize the current status of Stage 1 target nominations."

# Create a new isolated Scion Hub project (registers & binds SA, shared `tools` dir, and OASE templates)
oase-bridge create-project \
  --slug "<project-slug>" \
  --name "<Project Name>" \
  --harness-config "claude" \
  --model "large"

# Bootstrap a new OASE program/campaign under /workspace/<program_slug> via controller (hypex default)
oase-bridge bootstrap-campaign \
  --create-project \
  --project-name "<project-slug>" \
  --program-slug "<program-slug>" \
  --directive "Identify and validate selective modulators" \
  --gate-policy "manual" \
  --seed-mode "hypex" \
  --stage-entry-point "stage0_hypex" \
  --harness-config "claude" \
  --model "large" \
  --target "<TARGET>" \
  --indication "<INDICATION>" \
  --modality "small_molecule"
```

---

## 3. Project & Campaign Lifecycle Protocol

1. **Level 1 — New Scion Hub Project (`create_project`, 4-Step Atomic Sequence)**:
   1. Creates the Hub project (`POST /api/v1/projects`).
   2. Registers & verifies the configured GCP service account (`POST /api/v1/projects/{id}/gcp-service-accounts`) and merges `defaultGCPIdentityMode="assign"`, `defaultHarnessConfig`, and `defaultModel` into project settings (`PUT /api/v1/projects/{id}/settings`).
   3. Provisions the `tools` shared directory (`POST /api/v1/projects/{id}/shared-dirs`) so `/scion-volumes/tools/env.sh` is mounted in every agent container.
   4. Imports project-scoped OASE templates from `https://github.com/GoogleCloudPlatform/LifeSciences/tree/main/applications/open-agentic-science-engine/templates` and verifies all 6 critical templates by name (`research-operations-controller`, `science-program-lead`, `bootstrapper`, `head-of-discovery`, `finding-validator`, `hypex-supervisor`), failing closed with `OASE_TEMPLATES_MISSING` otherwise.
2. **Level 2 — New OASE Campaign (`bootstrap_campaign`, Controller-First Launch)**:
   - If any required initiation field is missing (`project_name`/`project_id`, `program_slug`, `program_directive`, `service_account_email`), refuses to touch the Hub and returns an `A2UI_INPUT_REQUIRED` card so the harness can prompt the user cleanly.
   - Binds the active chat session (`SESSION_PROJECT_LOCKED`, persisted in `~/.config/oase/sessions/{session_id}.json`) to a single Hub project.
   - Starts **only** `controller` (`--type research-operations-controller`) and immediately verifies `template == "research-operations-controller"` (deleting and failing closed with `CONTROLLER_TEMPLATE_MISMATCH` if the Hub fell back to `default`).
   - `controller` then runs `bootstrapper`, starts `science-program-lead`, and starts `<program_slug>-head-of-discovery`.
3. **Level 3 — Decision-Grade Work Orders (`request_work_order`) & Stage Gates (`send_message`)**:
   - All writes go through `< 10,240`-byte A2A messages to `science-program-lead` or `controller`.

---

## 4. Reading Large Files & Verbatim Relay

- For **"what was decided?"**, call `decision_log` first (compact structured JSON/Markdown, ETag-cached).
- For large workspace files (`> 20 KB`), `dav_read` returns metadata, a Markdown TOC with line ranges, and tail entries; fetch specific parts with `section`, `start_line`/`end_line`, `tail_lines`, or `toc_only=true`.
- **Mandatory Verbatim Relay**: Whenever you read messages (`get_messages`) or receive an `[OASE_INBOUND_MESSAGE ...]` wakeup from `science-program-lead`, `controller`, `<slug>-head-of-discovery`, or any specialist agent, relay the agent's message **verbatim and in full** to the user before adding commentary.

---

## 5. Fail-Closed Error Handling

Neither `scion_mcp_server` nor `oase-bridge` ever fabricates responses:
- **Unconfigured Hub URL (`OaseHubNotConfigured`)**: Run `oase-bridge configure --hub-url https://<your-scion-hub-host>` or set `SCION_HUB_URL`.
- **IAP rejection (`SCION_HUB_IAP_ERROR`, `Invalid IAP credentials`, `X-Goog-IAP-Generated-Response`, or redirect to `accounts.google.com`)**: Your Hub is behind Identity-Aware Proxy (IAP). Plain `gcloud auth application-default login` cannot traverse IAP. Configure IAP transport via `oase-bridge iap-login` (with a Desktop OAuth client allowlisted in IAP `accessSettings.oauthSettings.programmaticClients`), or export `SCION_TRANSPORT_MODE=iap` with `SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN` (see `surface-bridge/README.md` "IAP-Protected Hub" section). If a transport token was already sent, refresh it and verify `programmaticClients` / `roles/iap.httpsResourceAccessor`.
- **Hub app-layer authentication failure (non-IAP 401/403)**: For a Hub reachable without IAP, run `gcloud auth application-default login` or set `SCION_BEARER_TOKEN` / `SCION_HUB_TOKEN`. Behind IAP with service-account impersonation or `auth.mode: oauth`, also set `SCION_HUB_TOKEN` / `SCION_BEARER_TOKEN` to a valid Hub User Access Token (UAT).
- **Message exceeds `10,240` bytes**: Split into smaller parts under `10,240` bytes.
