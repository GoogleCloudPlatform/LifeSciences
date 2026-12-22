# OASE Surface Bridge (`surface-bridge`)

Zero-runtime-dependency MCP server (`scion`), CLI (`oase-bridge`), client skill, and multi-surface installer for connecting external AI agent harnesses to **OASE (Open Agentic Science Engine)** running on [Scion](https://github.com/GoogleCloudPlatform/scion):

1. **Antigravity**
2. **Gemini Agent**
3. **Science Workbench**
4. **Any MCP-compatible agent harness** *(e.g. Claude Code, or IDEs supporting MCP stdio or Streamable HTTP)*

Once installed and authenticated, you can either **create and bootstrap new OASE projects on your Scion Hub** directly from your harness (`create_project` / `bootstrap_campaign`) or **attach to an existing project** (`list_projects`).

---

## 1. Prerequisites & Platform Support

- **A running Scion Hub** — see [Step 1 of the OASE README](../README.md#step-1-deploy-a-scion-hub) and the [official Scion documentation](https://googlecloudplatform.github.io/scion/choosing-a-mode/).
- **Python `>= 3.13`** — uses only the Python standard library at runtime (no `pip install` or third-party packages required; `uv` is only needed to run unit tests).
- **Linux, macOS, and Windows** — the installer writes executable shims into `~/.local/bin/` (`.cmd` wrappers on Windows, falling back to file copies when symlinks are unavailable). If `gcloud` is not on your `PATH`, set `GCLOUD_BIN` to its path.
- **Direct HTTPS Client (No Go `scion` Binary Required)** — all OASE operations run over Scion Hub REST and WebDAV via Python stdlib HTTPS once Hub authentication (and IAP transport credentials, if applicable) is configured. Set `SCION_PREFER_CLI=1` to delegate to a `scion` Go CLI binary on `PATH` instead, or pass `--ensure-scion-cli` to download a SHA-256-verified official `GoogleCloudPlatform/scion` release binary.

---

## 2. Install & Configure

From `applications/open-agentic-science-engine/surface-bridge`:

**For Antigravity, Gemini Agent, or Science Workbench** (auto-detects present surfaces):

```bash
python3 scripts/install_oase.py \
  --hub-url "https://<YOUR_SCION_HUB_HOST>" \
  --gcp-project "<YOUR_GCP_PROJECT_ID>"
```

What `install_oase.py` does:
- Writes configuration (`0600` permissions) to `~/.config/oase/config.toml` (overrideable with `OASE_CONFIG` or `SCION_HUB_URL`). Pass `--set-hub-url` when re-running to overwrite previously saved `[oase]` values.
- Derives the default OASE agent service account email as `oase-agent-sa@<YOUR_GCP_PROJECT_ID>.iam.gserviceaccount.com` (pass `--service-account "<EMAIL>"` to use a different service account).
- Installs `oase-bridge` and `scion-mcp-server` wrappers into `~/.local/bin/` (make sure `~/.local/bin` is on your `PATH`).
- Wires every detected agent harness (or restrict with `--surface antigravity|gemini_agent|workbench`). Pass `--no-relay` to skip installing the optional `oase-inbound-relay.service` wakeup service.

**For other MCP harnesses (Claude Code, IDEs) or CLI-only workstations:** `install_oase.py` exits with `NO_SURFACE_FOUND` if none of Antigravity, Gemini Agent, or Science Workbench is detected. Configure directly with the stdlib CLI instead (pass `--force` to overwrite existing values), then register `tools/scion_mcp_server.py` per [§4D](#d-any-mcp-compatible-harness-claude-code-ides):

```bash
python3 tools/oase_cli.py configure \
  --hub-url "https://<YOUR_SCION_HUB_HOST>" \
  --gcp-project "<YOUR_GCP_PROJECT_ID>"
```

*(If `~/.local/bin/oase-bridge` is not installed on your `PATH`, substitute `python3 tools/oase_cli.py` for `oase-bridge` in the commands below.)*

---

## 3. Authenticate to Your Scion Hub & Verify

Choose the authentication flow that matches your Scion Hub topology (see [Scion Authentication](https://googlecloudplatform.github.io/scion/hosted/single-node/auth/) and [Scion IAP Proxy Auth](https://googlecloudplatform.github.io/scion/hosted/ha/auth-proxy-iap/)).

### IAP-Protected Hub

If your Scion Hub is deployed behind **Google Cloud Identity-Aware Proxy (IAP)** (the recommended topology in [Step 1 of the OASE README](../README.md#step-1-deploy-a-scion-hub)), every HTTP/REST/WebDAV request must carry an outer IAP OIDC ID token in `Proxy-Authorization: Bearer <id_token>` (leaving the app-layer `Authorization` header untouched). Plain `gcloud auth application-default login` tokens do not carry an IAP audience and will be rejected by IAP.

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
   oase-bridge iap-login --client-secrets-file /path/to/client_secret.json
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
```

### Hub Reachable Without IAP

For a direct OAuth or development Scion Hub without an IAP proxy in front, use either:
- **Google ADC**: run `gcloud auth application-default login` (`surface-bridge` exchanges the ADC token at `/api/v1/auth/login` and caches `~/.scion/credentials.json` with `0600` permissions).
- **Bearer Token**: export `SCION_HUB_URL` and `SCION_BEARER_TOKEN` (or `SCION_HUB_TOKEN`).

### Verify Connectivity

Run the preflight doctor check to verify configuration, harness wiring, transport credentials, and live Scion Hub reachability:

```bash
oase-bridge doctor --live
```

### Gate Sign-Off & Co-Sign Role Mapping

Mission Control gate sign-off (`approve_advance_gate`) and stage-gate co-signing
(`cosign_stage_gate`) never trust self-asserted `role` or `actor_role` arguments
from MCP callers. Instead, the caller's verified roles are resolved from:

1.  **Operator-configured `[signoff_roles]` in `~/.config/oase/config.toml`**
    (overrideable via `$OASE_CONFIG`, preserved across `oase-bridge configure`
    runs), for scientific discipline roles or local single-operator workflows
    where no Hub scientific role directory exists. Whenever `config.toml`
    exists, the file must be regular, user-owned, and free of symlinks or
    group/world write bits (`0600` recommended; e.g., `0644` also permitted);
    when `[signoff_roles]` is present, its parent and ancestor directory chain
    is also checked for user-owned symlinks and group/world write bits (`0700`
    recommended / `0755` permitted, with root-owned or sticky system ancestors
    such as `/` and `/tmp` allowed):

    ```toml
    [signoff_roles]
    "alice@example.org" = ["Sponsor", "MedChem Lead"]
    "bob@example.org" = ["DMPK Lead"]
    ```
2.  **Live Scion Hub RBAC** (`GET /api/v1/projects/{projectId}/members` project
    role such as `project-owner`, `project-admin`, or `project-member`, plus
    `GET /api/v1/auth/me` global role such as `admin` or `member`). Hub-mode
    `approve_advance_gate` (without `plan_path`) and operating-plan stages
    without `required_signoff_roles` require a `[signoff_roles]` entry or an
    elevated Hub role (`project-owner`, `project-admin`, or global `admin`);
    `project-member` and `member` apply to `cosign_stage_gate` or plan stages
    that explicitly list them in `required_signoff_roles`.

Passing a `role` or `actor_role` not verified for the authenticated principal
fails closed with `PermissionError`. When omitted in `cosign_stage_gate`, the
verified role is selected automatically (or `"unassigned"`, which does not count
toward quorum, if none is configured or returned by the Hub).

---

## 4. Harness-Specific Setup

### A. Antigravity

Configured automatically by `install_oase.py --surface antigravity`:

-   `~/.gemini/config/skills/scion` (`SKILL.md`)
-   `~/.gemini/config/rules/oase-surface-governance.md`
-   `~/.gemini/config/mcp_config.json` (`mcpServers.scion`)

*(Falls back automatically to `~/.gemini/antigravity` if `~/.gemini/config` does
not exist and `~/.gemini/antigravity` is present; override explicitly with
`OASE_ANTIGRAVITY_HOME`.)*

### B. Gemini Agent
Configured automatically by `install_oase.py --surface gemini_agent`:
- Copies `skills/scion/` (with embedded stdlib runtime) and `rules/oase-surface-governance.md` into the Gemini Agent workspace (`$OASE_GEMINI_AGENT_WORKSPACE`, defaulting to `~/gemini-agent-workspace`).
- Installs standalone `scion_mcp_server` + `scicore_pkg` into `.gemini-agent/bin/`, registers `scion` in `.gemini-agent/mcp_servers.json`, and allowlists the `scion` MCP tools in `.gemini-agent/policies.jsonl`.

### C. Science Workbench
Follow [`workbench/WORKBENCH_ONBOARDING.md`](workbench/WORKBENCH_ONBOARDING.md) for Science Workbench allowed domains, IAP/Hub credentials, in-session or Agent Registry provisioning (`--surface workbench` / `--publish-agent-registry`), and adding the `/oase-drug-discovery` workflow.

### D. Any MCP-Compatible Harness (Claude Code, IDEs)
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

*(On Windows, replace `"python3"` with the full path to your `python.exe`.)*

Or run in Streamable HTTP mode (`POST /mcp`, protected by an auto-generated `0600` bearer token at `~/.config/oase/scion_mcp_http.token`):

```bash
python3 tools/scion_mcp_server.py --http --host 127.0.0.1 --port 8765
```

---

## 5. Examples & Runnable Walkthrough

Copy-pasteable scientist prompts, behind-the-scenes MCP tool payloads, a Bring-Your-Own (`oase.campaign-seed.v1`) seed template, and a runnable verification script live in [`examples/oase_interaction/`](examples/oase_interaction/README.md):

```bash
# Offline 8-step MCP protocol walkthrough (zero network calls):
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode dry-run

# Live read-only Hub & project check against your configured SCION_HUB_URL:
python3 examples/oase_interaction/oase_surface_walkthrough.py --mode live-read
```

---

## 6. Exposed `scion` MCP Tools & `oase-bridge` Commands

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

`oase-bridge` also provides local setup and operations subcommands (`configure`, `iap-login`, `doctor`, `install`, `relay`, `poll-inbound`) — run `oase-bridge --help` for full usage.

---

## 7. Testing

```bash
uv sync --frozen
uv run --frozen pytest tests -q
uv run --frozen python tools/scion_mcp_server.py --self-test
```
