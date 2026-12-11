---
name: citation-verification
description: >
  Verify that citations in a document resolve to real records and that claimed
  titles match. Use before trusting a document's reference list.
---

## 1. When to use, and when not

Use when you need to verify whether citations in a document are real and accurate.

Do NOT use when:
- You need to resolve a single identifier to its record → use `citation-resolution` skill.
- You need to search for literature by topic → use `literature-search` skill.

## 2. Preconditions

A file (JSON, Markdown, or text) containing citations or references.

## 3. Tool invocations

| Question | Run | Writes to |
|---|---|---|
| Are the citations in this document real? | `oase cite verify <FILE>` | `raw/literature/<slug>.citations.json` |
| Do the cited papers support each claim? | `oase cite verify <FILE> --check-claims` | `raw/literature/<slug>.citations.json` |
| Are a Hypex hypothesis's citations real? | `oase cite verify <run-dir>/hypotheses/H-XXXX.json --hypex-run <run-dir>` | `<run-dir>/citations/H-XXXX.json` (sidecar in `<run-dir>/meta/citations/H-XXXX.meta.json`; analyze runs via `oase hypex ingest` / `oase hypex analyze`) |
| What is the verification assessment? | `oase cite analyze --from raw/literature/` | `raw/literature/<slug>.analysis.json` (in-project manifests only) |

`--check-claims` fetches abstracts (or ClinicalTrials.gov study summaries), falls back to open-access PubMed Central full-text XML when the abstract is missing or inconclusive, and evaluates claim support with Gemini via `google-genai` (`--claim-model` / `OASE_CLAIM_CHECK_MODEL`, default `gemini-4-hydrogen`, bounded by `--max-claims` defaulting to 50, honoring `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_USE_ENTERPRISE=true`, or legacy `GOOGLE_GENAI_USE_VERTEXAI=true` credentials).

## 4. Interpretation contract

### Statuses
- **verified** — citation resolved and title matched within tolerance (and when `--check-claims` is passed, the retrieved text supports the cited claim).
- **unsupported-claim** — citation resolved and title matched, but the retrieved abstract or open-access full text does not support the cited claim (`reason: "claim_not_supported"`). Distinct from `phantom` (the paper exists) and `unverified`.
- **suspect-title-match** — citation resolved but title similarity is between suspect floor and match tolerance. Do NOT treat as verified.
- **phantom** — citation did not resolve to any real record, or title completely mismatched.
- **unverified** — could not check due to network error or timeout, or (with `--check-claims`) due to `no_claim_context`, `no_source_text`, `insufficient_evidence`, `ungrounded_quote`, `claim_limit_exceeded`, `claim_check_unavailable`, or `claim_check_error`.

### Verdicts
- `all-verified` — every citation verified, none suspect, unsupported, phantom, or unverified.
- `unsupported-claims-present` — at least one citation resolved to a real record that does not support its claim.
- `suspect-matches-present` — at least one suspect title match.
- `phantom-citations-present` — at least one phantom citation.
- `partially-unresolved` — some citations could not be checked.
- `no-citations-found` — no extractable citations found.

### Mandatory relays

| Relay code | Kind | Fires when | Obligation |
|---|---|---|---|
| `cite.phantom_citation` | Defect | any phantom | Name the phantom references. A phantom citation invalidates the claim resting on it. |
| `cite.unsupported_claim` | Defect | any `unsupported-claim` | Name the references that resolved but did not support the cited claim. Revise, remove, or re-ground the claim against a supporting source. |
| `cite.suspect_title_match` | Qualifier | any suspect-title-match | State that the reference resolved but the title did not match. Do not report it as verified. |
| `cite.unresolved_offline` | Qualifier | any unverified from network error | Confine verification claim to references that resolved. |
| `cite.claim_check_incomplete` | Qualifier | any unverified from a `--check-claims` failure or gap | Confine claim-support conclusions to citations with a completed verdict. |
| `cite.extraction_incomplete` | Qualifier | extraction_basis is not "structured" | State that references were recovered by pattern match. Missed references were not checked. |

### Threshold set: `citation-verification@1.0`

| Threshold | Default | Meaning |
|---|---|---|
| `title_match_tolerance` | 0.75 | Boundary between verified and suspect |
| `title_suspect_floor` | 0.45 | Boundary between suspect and phantom |
| `max_phantom_citations` | 0 | Maximum acceptable phantom count |
| `max_suspect_citations` | UNRESOLVED | Not yet calibrated |
