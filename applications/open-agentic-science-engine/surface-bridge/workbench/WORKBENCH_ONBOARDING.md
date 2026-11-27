# Science Workbench Onboarding Guide for OASE Drug Discovery

This guide walks through connecting **Science Workbench** to **OASE (Open Agentic Science Engine)** running on Scion Hub.

---

## 1. Configure Science Workbench Permissions & Credentials (One-Time Setup)

Open **Settings** in Science Workbench and configure:

1. **Settings > Permissions > Allowed domains**:
   - Add your OASE Scion Hub hostname (for example, `<your-scion-hub-host>`, without `https://`) so the Workbench sandbox permits HTTPS/WebDAV calls to your Hub.
2. **Settings > Credentials**:
   - Add **`SCION_HUB_URL`** set to your full HTTPS Scion Hub endpoint (`https://<your-scion-hub-host>`).
   - Add **`SCION_BEARER_TOKEN`** if your Scion Hub requires a bearer token; if your Workbench service account authenticates directly to the Hub via Google ADC, `scion_mcp_server` and `oase-bridge` automatically exchange `gcloud auth application-default print-access-token` at `/api/v1/auth/login`.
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
