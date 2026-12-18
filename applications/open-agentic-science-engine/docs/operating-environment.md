# Operating Environment — Credential and Access Architecture

This document summarizes the authentication mechanism for each external service called by `oase` CLI tools. Use it alongside `oase doctor` to interpret credential warnings and verify which environment variables or GCP permissions are required for your workflow.

---

## GCP — Application Default Credentials (ADC)

**Mechanism:** GCP Application Default Credentials, resolved via `google.auth.default()`. In Scion Hub deployments, this resolves through Scion's metadata server emulation to the project's assigned GCP service account (`oase-agent-sa@<PROJECT_ID>.iam.gserviceaccount.com`), so no static JSON key file (`GOOGLE_APPLICATION_CREDENTIALS`) is required.

**Used by:**
- `oase alphafold predict` — calls `aiplatform.init(project=..., location=...)` using ADC (`alphafold.py`).
- `oase alphagenome score-variant`, `predict-interval` (Gemini platform backend, `--backend vertex`) — tries `google.auth.default(scopes=[...])` first, falling back to `gcloud auth print-access-token` if ADC is unavailable (`alphagenome.py`).

**Doctor check:** Checks `GOOGLE_APPLICATION_CREDENTIALS` if explicitly set (presence only), otherwise resolves `google.auth.default()` and reports the credential type resolved (metadata server, workload identity, or user ADC).

---

## AlphaGenome pip backend — API key (`ALPHAGENOME_API_KEY`)

**Mechanism:** API key read from the `ALPHAGENOME_API_KEY` environment variable (no ADC fallback).

**Used by:**
- `oase alphagenome ism` — uses the pip backend (the Gemini platform endpoint does not support `score_ism_variants`).
- `oase alphagenome score-variant --backend pip` — requires `ALPHAGENOME_API_KEY`, though the pip backend for `score-variant` is not yet implemented (use `--backend vertex`).

**Doctor check:** Checks `ALPHAGENOME_API_KEY` first (presence only; values are never printed). When unset, falls back to `google.auth.default()` and reports `OK` if GCP ADC resolves (Gemini platform backend), or `WARN` if neither authentication path is available.

---

## NCBI E-utilities — optional API key (`NCBI_API_KEY`)

**Mechanism:** Optional API key read from the `NCBI_API_KEY` environment variable and sent on NCBI E-utilities requests. Without it, requests are rate-limited to 3 QPS; with it, the limit increases to 10 QPS.

**Used by:** `oase pubmed`, `oase gwas` (ClinVar queries), and related NCBI E-utilities queries.

**Doctor check:** Checks `NCBI_API_KEY` presence only; emits a housekeeping `WARN` when unset (does not block `PROCEED`).

---

## EPO Open Patent Services (OPS) — optional OAuth2 client credentials (`EPO_OPS_CONSUMER_KEY`, `EPO_OPS_CONSUMER_SECRET`)

**Mechanism:** Optional OAuth2 `client_credentials` pair read from `EPO_OPS_CONSUMER_KEY` and `EPO_OPS_CONSUMER_SECRET` and exchanged at `https://ops.epo.org/3.2/auth/accesstoken` for an in-memory Bearer token (never persisted to disk or printed to stdout; sidecars record only `credential_source: "env"`). Without them, `oase patent search` defaults to the unauthenticated Google Patents XHR endpoint (preliminary).

**Used by:** `oase patent search --source epo-ops` (and its `fetch` alias).

**Doctor check:** Checks presence of both variables (values are never printed); emits a capability `WARN` when one or both are unset (does not block `PROCEED` or `--strict`).

---

## Public Scientific APIs (Unauthenticated HTTPS)

The following public scientific registries require no API key or authentication header (outbound HTTPS only):

| Dependency | Endpoint | Tool(s) |
|---|---|---|
| **AlphaFold DB (AFDB)** | `https://alphafold.ebi.ac.uk/api/prediction` | `oase alphafold fetch` |
| **UniProt** | `https://rest.uniprot.org/uniprotkb` | `oase alphafold fetch` (canonical sequence length cross-check) |
| **gnomAD** | `https://gnomad.broadinstitute.org/api` | `oase genetics fetch` |
| **GTEx** | `https://gtexportal.org/api/v2` | `oase gtex fetch` |
| **Human Protein Atlas (HPA)** | `https://www.proteinatlas.org` | `oase expression fetch`, `oase expression fetch-single-cell` |
| **PubChem (PUG REST)** | `https://pubchem.ncbi.nlm.nih.gov/rest/pug` | `oase pubchem fetch`, `oase pubchem annotate`, `oase assay bioactivity-fetch --source pubchem` |
| **Europe PMC** | `https://www.ebi.ac.uk/europepmc/webservices/rest/search` | `oase litref resolve` |
| **ClinicalTrials.gov** | `https://clinicaltrials.gov/api/v2/studies` | `oase litref resolve` |

*(Availability of the public APIs listed above is not probed by `oase doctor`; fetch failures surface at call time. `oase doctor` does actively probe GWAS Catalog, DisigNAtlas, and ASKCOS for reachability, and reports known upstream quirks for gnomAD and HPA as standing advisories.)*

---

## Summary Table

| Dependency | Auth mechanism | Env var / credential | Tool(s) |
|---|---|---|---|
| GCP (Gemini platform) | ADC (`google.auth.default()`) | Scion metadata emulation / workload identity | `alphafold predict`, `alphagenome` (Gemini platform backend) |
| AlphaGenome pip | API key | `ALPHAGENOME_API_KEY` | `alphagenome ism` (`score-variant --backend pip` not yet implemented) |
| NCBI E-utilities | Optional API key | `NCBI_API_KEY` (3 QPS without, 10 QPS with) | `pubmed`, `gwas` (ClinVar) |
| EPO Open Patent Services (OPS) | Optional OAuth2 client credentials | `EPO_OPS_CONSUMER_KEY`, `EPO_OPS_CONSUMER_SECRET` | `patent search --source epo-ops` |
| AlphaFold DB | Public, no auth | — | `alphafold fetch` |
| UniProt | Public, no auth | — | `alphafold fetch` (coverage cross-check) |
| gnomAD | Public, no auth | — | `genetics fetch` |
| GTEx | Public, no auth | — | `gtex fetch` |
| Human Protein Atlas | Public, no auth | — | `expression fetch`, `expression fetch-single-cell` |
| PubChem | Public, no auth | — | `pubchem fetch`, `pubchem annotate`, `assay bioactivity-fetch --source pubchem` |
| Europe PMC | Public, no auth | — | `litref resolve` |
| ClinicalTrials.gov | Public, no auth | — | `litref resolve` |
