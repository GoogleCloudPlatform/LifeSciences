---
name: oase-drug-discovery
description: Orchestrate an Open Agentic Science Engine (OASE) drug discovery campaign from Science Workbench — verify Hub status, bootstrap or attach to a dedicated Scion Hub project, submit decision-grade work orders, read WebDAV findings/decision logs, and relay OASE agent responses verbatim.
---

# `/oase-drug-discovery` — Science Workbench OASE Campaign Workflow

Use this workflow whenever the scientist wants to start, monitor, steer, or audit a drug discovery campaign on **OASE (Open Agentic Science Engine)** from **Science Workbench**.

## Step 1 — Load the `scion` Skill & Verify OASE Hub Connectivity
1. Read `SKILL.md` in your installed `scion` skill directory (`/workspace/skills/scion/SKILL.md` or `/home/sandbox/skills/scion/SKILL.md`).
2. Run a fail-closed connectivity check using `oase-bridge`:
   ```bash
   oase-bridge status || python3 /workspace/skills/scion/runtime/oase_cli.py status
   ```
   - If `OaseHubNotConfigured`, `SCION_HUB_IAP_ERROR`, or HTTP 401/403 is returned, stop immediately (never fabricate campaign output) and tell the scientist which Science Workbench UI setting is needed:
     - **Settings > Permissions > Allowed domains**: add your OASE Scion Hub hostname (without `https://`), plus `oauth2.googleapis.com` if using IAP OAuth refresh credentials.
     - **Settings > Credentials**: add `SCION_HUB_URL` (full `https://...` URL), plus:
       - For an **IAP-protected Hub** (`SCION_HUB_IAP_ERROR`): add `SCION_IAP_CLIENT_ID`, `SCION_IAP_CLIENT_SECRET`, and `SCION_IAP_REFRESH_TOKEN` (from a Desktop OAuth client allowlisted in IAP `programmaticClients`), or `SCION_TRANSPORT_MODE=iap` + `SCION_TRANSPORT_TOKEN` (with `SCION_HUB_TOKEN` / `SCION_BEARER_TOKEN` if using service-account impersonation).
       - For a **Hub reachable without IAP**: add `SCION_BEARER_TOKEN` (or ensure Google ADC is enabled for your Hub).

## Step 2 — Bind or Bootstrap One Dedicated OASE Project for This Session
1. List accessible projects with `oase-bridge projects`.
2. Enforce **One Scion Hub Project per Chat Session (`SESSION_PROJECT_LOCKED`)**:
   - **Attaching to an existing campaign**: confirm the target `project_name` / `project_id` and `program_slug`, then inspect active agents (`oase-bridge agents --project "<project>"`) and the latest decisions (`oase-bridge decision-log --project "<project>" --program-slug "<slug>"`).
   - **Starting a new campaign**: if any required initiation field is missing (`project_name`, `program_slug`, `program_directive`, `sponsor_gate_policy` in `manual`/`pre-authorized`/`budget-gated`, `seed_mode` in `hypex`/`bring_your_own`/`sciarchitect`, or `service_account_email`), ask the scientist in chat with clear options before calling `oase-bridge bootstrap-campaign --create-project ...`. Never bootstrap a new campaign into an already-occupied single-program project.

## Step 3 — Steer Research via Single-Writer Work Orders & Read via WebDAV
1. **Reads (WebDAV)**:
   - Latest decisions (always start here — compact structured JSON/Markdown):
     `oase-bridge decision-log --project "<project>" --program-slug "<slug>"`
   - Workspace directory listing & sliced reads:
     `oase-bridge dav-list --project "<project>" --path "<slug>"`
     `oase-bridge dav-read --project "<project>" --path "<slug>/program-state/decision-log.md" --section "DEC-001"`
   - Validated work-order finding & provenance check:
     `oase-bridge finding --project "<project>" --program-slug "<slug>" --work-order-id "WO-001"`
   - Persistent Workbench copies: when saving artifacts or A2UI cards inside Science Workbench, write them under `/workspace/artifacts/gcs/artifacts/` when mounted so they persist across session restarts.
2. **Writes (`<10 KB` A2A Messages Only)**:
   - Never write directly to `/workspace/` over WebDAV `PUT` (except automated `.seed/` staging inside `bootstrap-campaign`).
   - Submit structured work orders to `science-program-lead`:
     ```bash
     oase-bridge request-work-order \
       --project "<project>" \
       --program-slug "<slug>" \
       --decision-question "<concrete scientific question>" \
       --requested-role "<specialist role>" \
       --subject "<target / pathway / series>" \
       --why-decision-grade "<gate or falsification rationale>"
     ```

## Step 4 — Mandatory Verbatim Campaign & Alert Relay
Whenever you read messages (`oase-bridge messages --project "<project>"`) or relay a response/alert from `science-program-lead`, `controller`, `<slug>-head-of-discovery`, or any OASE specialist agent about the course of the campaign:
1. Quote the OASE agent's complete message **verbatim** inside a clearly labeled block.
2. Surface any OASE alert, validation failure, or sponsor stage-gate question immediately and verbatim before adding your own synthesis.
