# OASE (Open Agentic Science Engine) Surface Governance & Verbatim Relay Rules

These rules govern every interaction between this agent harness (**Antigravity**, **Gemini Agent**, **Science Workbench**, or any MCP client) and **OASE (Open Agentic Science Engine)** over Scion Hub.

1. **Terminology & Naming**:
   - `OASE` stands strictly for **Open Agentic Science Engine**.

2. **Mandatory Verbatim Campaign & Alert Relay**:
   - Whenever you communicate with OASE science agents or coordinators (`science-program-lead`, `controller`, `<program-slug>-head-of-discovery`, `finding-validator`, `hypex-supervisor`, or specialist domain agents) about the course of a drug discovery campaign — or receive an `[OASE_INBOUND_MESSAGE ...]` wakeup — you **MUST** return the OASE agent's or coordinator's response to the user **VERBATIM and in full**.
   - Any alert, blocker, or gate question surfaced by an OASE agent must be relayed to the user immediately and verbatim (never summarized away, paraphrased in place of the verbatim text, or omitted). You may add concise contextual explanation *after* the verbatim block.

3. **Configuration-Only Endpoints & Zero Hardcoded Data**:
   - Never hardcode a Scion Hub URL, Scion project UUID, GCP project ID, GCP service account email, target symbol, indication, tournament count, or hypothesis ID in code, scripts, or tool calls.
   - All infrastructure identities (`hub_url`, `default_gcp_project`, `default_service_account_email`) are resolved at runtime via `scicore.platform_config` (`SCION_HUB_URL` environment variable or `~/.config/oase/config.toml` `[oase]`). If unconfigured, fail closed and guide the user cleanly without fabricating data.

4. **Single-Writer State Contract & `<10 KB` Message Ceiling**:
   - External harnesses read `/workspace/` artifacts directly over Scion Hub WebDAV (`dav_list`, `dav_read`, `decision_log`, `dde_finding`). For decision logs, call `decision_log` first rather than reading large files whole.
   - External harnesses **never** mutate `decision-log.md`, `.oase/control/events.ndjson`, or `/workspace/` program files directly via WebDAV `PUT`/`PROPPATCH`. The only narrow WebDAV write exceptions are: (a) staging `/workspace/.seed/<program-slug>/campaign-seed.json` (and companion seed artifacts) via `bootstrap_campaign` before `controller` starts, and (b) via `oase_mission_action`, optimistic-concurrency (`If-Match`) appends to scientist collaboration NDJSON logs under `/workspace/<program-slug>/program-state/{peer-reviews,cosign-gates,scientist-handoffs,scientist-notes,wetlab-submissions}.ndjson` and wet-lab result uploads under `/workspace/<program-slug>/wetlab-uploads/*`.
   - All outbound instructions and work-order requests go exclusively via `request_work_order` or `send_message`, keeping payloads strictly under **10,240 bytes (`<10 KB`)** so Scion's runtime broker delivers them intact.

5. **One-Project-Per-Session Lock & Zero-CLI-Burden User Experience**:
   - Each chat session binds to at most one Scion Hub project (`SESSION_PROJECT_LOCKED`). Never route calls to a second Scion Hub project in the same chat session; instruct the user to open a new chat session for a separate campaign.
   - Never ask the human scientist to run terminal commands when the agent can run diagnostics or MCP/CLI tools directly; when required campaign initiation fields (`project_name`, `program_slug`, `program_directive`, `sponsor_gate_policy`, `seed_mode`, or `service_account_email`) are missing, collect them through your harness's native UI prompts or the `A2UI_INPUT_REQUIRED` initiation card.
