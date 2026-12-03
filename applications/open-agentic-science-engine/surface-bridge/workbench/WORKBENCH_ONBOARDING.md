# Science Workbench Onboarding Guide for OASE Drug Discovery

This guide walks through connecting **Science Workbench** to **OASE (Open Agentic Science Engine)** running on Scion Hub.

---

## 1. Configure Science Workbench Permissions & Credentials (One-Time Setup)

Open **Settings** in Science Workbench and configure:

1. **Settings > Permissions > Allowed domains**:
   - Add your OASE Scion Hub hostname (for example, `<your-scion-hub-host>`, without `https://`) so the Workbench sandbox permits HTTPS/WebDAV calls to your Hub.
   - If your Hub is behind IAP and you use refresh-token auto-minting (`SCION_IAP_*`), also add `oauth2.googleapis.com` so `oase-bridge` can mint fresh 1-hour user ID tokens automatically.
2. **Settings > Credentials**:
   - Add **`SCION_HUB_URL`** set to your full HTTPS Scion Hub endpoint (`https://<your-scion-hub-host>`).
   - **If your Hub is behind Identity-Aware Proxy (IAP)** *(default OASE deployment)*:
     - **Option 1 — User-identity OAuth refresh (recommended)**: Create a Desktop OAuth client allowlisted in IAP `accessSettings.oauthSettings.programmaticClients`, run `oase-bridge iap-login --client-secrets-file /path/to/client_secret.json` once on your workstation to obtain a refresh token (`~/.config/oase/iap_credentials.json`), and add **`SCION_IAP_CLIENT_ID`**, **`SCION_IAP_CLIENT_SECRET`**, and **`SCION_IAP_REFRESH_TOKEN`** in Workbench Credentials. For a Hub running `auth.mode: proxy`, no separate `SCION_BEARER_TOKEN` / `SCION_HUB_TOKEN` is required.
     - **Option 2 — Transport token / SA impersonation**: Add **`SCION_TRANSPORT_MODE=iap`** and **`SCION_TRANSPORT_TOKEN`** (or **`SCION_TRANSPORT_TOKEN_FILE`**), plus **`SCION_HUB_TOKEN`** (or **`SCION_BEARER_TOKEN`**) with your Hub User Access Token (UAT) if the transport token belongs to a shared service account.
   - **If your Hub is reachable without IAP**:
     - Add **`SCION_BEARER_TOKEN`** (or **`SCION_HUB_TOKEN`**); plain Google ADC (`gcloud auth application-default login`) only works against non-IAP Hubs where `/api/v1/auth/login` is directly reachable.
   - *(Optional, for creating new Scion Hub projects)* Add **`SCION_GCP_PROJECT_ID`** and **`SCION_SERVICE_ACCOUNT_EMAIL`** so `create-project` and `bootstrap-campaign --create-project` know which GCP agent identity to register and assign.
3. **Settings > Capabilities**:
   - Enable **Subagents** if you want parallel synthesis alongside OASE campaigns.

---

## 2. Provision the OASE Surface Bridge into Science Workbench

Choose **Mode A** (direct in-session install) or **Mode B** (Google Cloud Agent Registry publishing):

### Mode A — In-Session Install (`/workspace/skills` or `/home/sandbox/skills`)

From the `applications/open-agentic-science-engine/surface-bridge` directory (or ask the Workbench agent in chat):

```bash
python3 scripts/install_oase.py --surface workbench
oase-bridge doctor --live
```

What `install_oase.py --surface workbench` installs:
- `<skills_dir>/scion/` (`SKILL.md` + bundled self-contained stdlib `runtime/`)
- `<skills_dir>/../bin/scion_mcp_server`, `<skills_dir>/../bin/oase-bridge`, and `<skills_dir>/../bin/scicore_pkg/scicore/` (**requires zero Go `scion` binary**)
- `~/.local/bin/oase-bridge` and `~/.local/bin/scion-mcp-server`
- `<skills_dir>/../workflows/oase-drug-discovery.md` (and persistent `/workspace/artifacts/gcs/artifacts/oase_workspace/` when GCS artifacts are mounted)

### Mode B — Fleet Publishing via Google Cloud Agent Registry

> **Capability State Disclosure**: `publish_oase_skill_registry` uses the `agentregistry.googleapis.com/v1alpha` API (`SCAFFOLDING_ONLY` until verified with 2xx against your target GCP project's Agent Registry). Use `--dry-run-registry` first to inspect the deterministic archive SHA-256 without network writes.

From an authenticated workstation with `gcloud auth application-default login`:

```bash
# Dry-run archive verification (no network calls):
python3 scripts/install_oase.py \
  --publish-agent-registry \
  --workbench-project "<YOUR_WORKBENCH_GCP_PROJECT_ID>" \
  --dry-run-registry

# Live publish of the self-contained `scion` skill to Agent Registry:
python3 scripts/install_oase.py \
  --publish-agent-registry \
  --workbench-project "<YOUR_WORKBENCH_GCP_PROJECT_ID>"
```

Once published and bound with `roles/agentregistry.viewer`, Workbench sessions mount `/workspace/skills/scion` automatically, including the embedded `runtime/` directory (`python3 /workspace/skills/scion/runtime/oase_cli.py ...`).

---

## 3. Add the `/oase-drug-discovery` Custom Workflow in the Workbench UI

1. Open **Settings > Workflows > New workflow** in Science Workbench.
2. Paste the contents of [`oase-drug-discovery-workflow.md`](oase-drug-discovery-workflow.md) and save it as `oase-drug-discovery`.
3. In any Workbench chat session, type **`/oase-drug-discovery`** to launch a guided OASE campaign, inspect decision logs, dispatch decision-grade work orders, and receive verbatim OASE science-agent reports.
