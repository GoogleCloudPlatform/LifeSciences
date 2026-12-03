# OASE Surface Bridge (`surface-bridge`)

Zero-runtime-dependency MCP server (`scion`), CLI (`oase-bridge`), client skill, and multi-surface installer for connecting external AI agent harnesses to **OASE (Open Agentic Science Engine)** running on [Scion](https://github.com/GoogleCloudPlatform/scion):

1. **Antigravity**
2. **Gemini Agent**
3. **Science Workbench**
4. **Any MCP-compatible agent harness** *(e.g. Gemini CLI, Claude Code, IDEs supporting MCP stdio or Streamable HTTP)*

---

## 1. Prerequisites & Zero-Dependency Design

- **Python `>= 3.13`** (100% Python standard library at runtime — zero external PyPI packages required).
- **Scion Hub Authentication**:
  - **IAP-Protected Hub** *(recommended for the default OASE deployment in the [OASE README](../README.md#part-1-setting-up-scion))*: configure transport-layer IAP credentials using `oase-bridge iap-login` (preferred — preserves your user identity) or `SCION_TRANSPORT_MODE=iap` with `SCION_TRANSPORT_TOKEN_FILE` / `SCION_TRANSPORT_TOKEN`. See [§1.1 IAP-Protected Hub Setup](#11-iap-protected-hub-setup) below.
  - **Hub Reachable Without IAP** *(direct OAuth/dev Hub without an IAP proxy in front)*:
    - **Google ADC**: `gcloud auth application-default login` (automatically exchanges your Google ADC token at `/api/v1/auth/login` and caches `~/.scion/credentials.json` with `0600` permissions). Plain user ADC tokens do not carry an IAP audience and will be rejected if the Hub is behind IAP.
    - **Bearer Token**: `SCION_HUB_URL` + `SCION_BEARER_TOKEN` (or `SCION_HUB_TOKEN`) environment variables (for direct non-IAP Hubs, or paired with an IAP transport credential in dual-layer mode).
- **Direct HTTPS Client (No Go `scion` Binary Required)**: Direct Scion Hub REST + WebDAV over Python stdlib HTTPS is used by default for all OASE operations (once Hub authentication and, if applicable, IAP transport credentials are configured); set `SCION_PREFER_CLI=1` to delegate to a `scion` Go CLI binary on `PATH` instead. (You can optionally download a SHA-256-verified official `GoogleCloudPlatform/scion` release binary with `--ensure-scion-cli`.)

### 1.1 IAP-Protected Hub Setup

If your Scion Hub is deployed behind **Google Cloud Identity-Aware Proxy (IAP)** (the recommended topology in the [OASE README](../README.md#part-1-setting-up-scion)), every HTTP/REST/WebDAV request must carry an outer IAP OIDC ID token in `Proxy-Authorization: Bearer <id_token>` (leaving the app-layer `Authorization` header untouched).

#### Option A — User-Identity Programmatic IAP Auth (Recommended for Workstations)

Using IAP's [programmatic authentication for user accounts](https://cloud.google.com/iap/docs/authentication-howto) authenticates each request to IAP **as your own Google account** so per-user IAP IAM policies and Cloud Audit Logs stay intact. When your Hub runs with `auth.mode: proxy`, the Hub derives your identity directly from IAP's signed assertion, so no separate `SCION_BEARER_TOKEN` / `SCION_HUB_TOKEN` is required.

1. **Create a Desktop OAuth 2.0 Client** in the Google Cloud Console (**APIs & Services > Credentials > Create Credentials > OAuth client ID > Desktop app**) and download the JSON file (`client_secret_*.json`).
2. **Allowlist the Desktop Client on Your IAP Resource** (`accessSettings.oauthSettings.programmaticClients`):
   ```bash
   # For Cloud Run native IAP (default OASE single-node VM deployment):
   gcloud iap settings get \
     --project="<YOUR_GCP_PROJECT_ID>" \
     --resource-type=cloud-run \
     --region="<YOUR_REGION>" \
     --service="<YOUR_IAP_PROXY_SERVICE>" > iap-settings.yaml

   # (For GCE/GKE Load Balancer IAP, use --resource-type=backend-services --service="<BACKEND_SERVICE>")
   ```
   Add your Desktop OAuth client ID under `accessSettings.oauthSettings.programmaticClients`:
   ```yaml
   accessSettings:
     oauthSettings:
       programmaticClients:
       - "<DESKTOP_CLIENT_ID>.apps.googleusercontent.com"
   ```
   Apply the updated IAP settings (and ensure each user has `roles/iap.httpsResourceAccessor` on the resource):
   ```bash
   gcloud iap settings set iap-settings.yaml \
     --project="<YOUR_GCP_PROJECT_ID>" \
     --resource-type=cloud-run \
     --region="<YOUR_REGION>" \
     --service="<YOUR_IAP_PROXY_SERVICE>"
   ```
   *(Note: if your project's OAuth consent screen is External in "Testing" mode, refresh tokens expire after 7 days; Internal Workspace apps do not expire.)*
3. **Sign in once with `oase-bridge iap-login`**:
   ```bash
   oase-bridge configure --hub-url "https://<YOUR_SCION_HUB_HOST>"
   oase-bridge iap-login --client-secrets-file /path/to/client_secret.json
   oase-bridge doctor --live
   ```
   This runs a local loopback PKCE authorization-code flow (`openid email`), stores the refresh token with `0600` permissions in `~/.config/oase/iap_credentials.json`, and automatically mints and refreshes your user ID token (~1 hour TTL) on every REST/WebDAV request. Pass `--write-token-file ~/.scion/iap-transport-token` if you also want to share the refreshed token file with the `scion` CLI.

#### Option B — `scion` CLI-Compatible Transport Env Vars / Service-Account Impersonation (CI, Headless & Shared Setups)

`surface-bridge` honors the same transport variables and `~/.scion/context.yaml` settings (`hubs.<name>.transport: {mode: iap, audience: "<CLIENT_ID>"}`) as the [`scion` CLI IAP guide](https://googlecloudplatform.github.io/scion/hosted/ha/auth-proxy-iap/):

| Environment Variable | Purpose |
| :--- | :--- |
| `SCION_TRANSPORT_MODE` | `iap` (sends `Proxy-Authorization: Bearer <id_token>`) or `cloudrun_invoker` (sends `X-Serverless-Authorization: Bearer <id_token>`) |
| `SCION_TRANSPORT_TOKEN_FILE` | Path to a regular file (symlinks rejected) holding the OIDC ID token; automatically re-read when updated |
| `SCION_TRANSPORT_TOKEN` | Inline OIDC ID token string (fallback/alternative to `SCION_TRANSPORT_TOKEN_FILE`) |
| `SCION_TRANSPORT_AUDIENCE` | OIDC audience for service-account / impersonated-SA ADC or GCE metadata token minting |
| `SCION_IAP_CLIENT_ID`, `SCION_IAP_CLIENT_SECRET`, `SCION_IAP_REFRESH_TOKEN` | Headless/container env alternative to `oase-bridge iap-login` for auto-refreshing user ID tokens |
| `SCION_HUB_TOKEN` / `SCION_BEARER_TOKEN` | Optional app-layer Hub User Access Token (UAT/PAT) sent in `Authorization: Bearer ...` (required when impersonating a shared service account so the Hub identifies you, or when the Hub uses `auth.mode: oauth` behind IAP) |

Example using service-account impersonation (compatible with both `scion` CLI and `oase-bridge`):

```bash
mkdir -p ~/.scion
tmp="$(mktemp ~/.scion/iap-transport-token.XXXXXX)"
gcloud auth print-identity-token \
  --impersonate-service-account="<TRANSPORT_SA_EMAIL>" \
  --audiences="<IAP_OAUTH_CLIENT_ID>" \
  --include-email > "$tmp" && mv "$tmp" ~/.scion/iap-transport-token || rm -f "$tmp"

export SCION_HUB_URL="https://<YOUR_SCION_HUB_HOST>"
export SCION_TRANSPORT_MODE=iap
export SCION_TRANSPORT_TOKEN_FILE=~/.scion/iap-transport-token
export SCION_HUB_TOKEN="scion_pat_..."   # Your Hub User Access Token (UAT)
oase-bridge doctor --live
```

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
1. In **Settings > Permissions > Allowed domains**, add `<YOUR_SCION_HUB_HOST>` (and `oauth2.googleapis.com` if auto-refreshing IAP OAuth tokens).
2. In **Settings > Credentials**, add `SCION_HUB_URL`, plus either IAP transport credentials (`SCION_IAP_CLIENT_ID` / `SCION_IAP_CLIENT_SECRET` / `SCION_IAP_REFRESH_TOKEN`, or `SCION_TRANSPORT_MODE=iap` + `SCION_TRANSPORT_TOKEN`) for IAP-protected Hubs, or `SCION_BEARER_TOKEN` for non-IAP Hubs.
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
