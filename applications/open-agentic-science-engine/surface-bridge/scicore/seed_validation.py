# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Campaign seed validation, BYO/SciArchitect seed builders, and safe WebDAV path helpers."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from scicore import hub_transport as _ht
from scicore import platform_config as PC
from scicore import timeouts as _timeouts
from scicore.provenance import CapabilityUnavailable

CAPABILITY = "gcp_dde_work_order"

#: Environment variables that configure the route. There are deliberately no
#: defaults: a default Hub project would send work orders into someone's
#: program without anyone choosing it.
ENV_HUB_URL = PC.ENV_HUB_URL
ENV_PROJECT = "DDE_HUB_PROJECT_ID"
ENV_OASE_PROJECT = "OASE_PROJECT"
ENV_PROGRAM = "DDE_PROGRAM_SLUG"
ENV_OASE_PROGRAM = "OASE_PROGRAM_SLUG"

#: Run states the controller writes (``.oase/control/runs/WO-*-r*-run*.json`` or ``.dde/control/runs/...``).
ACCEPTED_STATES = frozenset({"scientifically_accepted"})
FAILED_STATES = frozenset(
    {
        "failed",
        "rejected",
        "scientifically_rejected",
        "validation_failed",
        "cancelled",
        "abandoned",
    }
)

#: Negotiated campaign seed schema & initiation modes (OASE controller contract).
CAMPAIGN_SEED_SCHEMA = "dde.campaign-seed.v1"
OASE_CAMPAIGN_SEED_SCHEMA = "oase.campaign-seed.v1"
OASE_CAMPAIGN_SEED_V2_SCHEMA = "oase.campaign-seed.v2"
VALID_CAMPAIGN_SEED_SCHEMAS = (
    CAMPAIGN_SEED_SCHEMA,
    OASE_CAMPAIGN_SEED_SCHEMA,
    OASE_CAMPAIGN_SEED_V2_SCHEMA,
)
CAMPAIGN_SEED_VERSION = 1
CAMPAIGN_SEED_CHECKSUM_ALGORITHM = (
    "sha256 over RFC-8785/JCS compact sorted-key JSON with "
    "provenance.checksum and provenance.checksum_algorithm omitted"
)
SSO_INLINE_DATA_LIMIT_BYTES = 32768
VALID_SEED_MODES = ("hypex", "sciarchitect", "bring_your_own")
VALID_STAGE_ENTRY_POINTS = ("stage0_hypex", "stage0_verification", "stage1_direct")
VALID_SPONSOR_GATE_POLICIES = ("manual", "pre-authorized", "budget-gated")
VALID_HARNESS_CONFIGS = ("claude", "gemini-cli", "antigravity", "codex")
# Keep in sync with `tools.mcp_server.project_bootstrap.PINNED_OASE_TEMPLATE_COMMIT`.
# Two-step pin lifecycle: bump to the merged commit SHA after landing manifest updates.
PINNED_OASE_TEMPLATE_COMMIT = "e385984b7b814d10facf1eb951be0f0b970ae924"
DEFAULT_OASE_TEMPLATE_SOURCE_URLS = (
    f"https://github.com/GoogleCloudPlatform/LifeSciences/tree/{PINNED_OASE_TEMPLATE_COMMIT}/applications/open-agentic-science-engine/templates",
)
CRITICAL_OASE_TEMPLATES = (
    "research-operations-controller",
    "science-program-lead",
    "bootstrapper",
    "head-of-discovery",
    "finding-validator",
    "hypex-supervisor",
)
#: Model size aliases scion-cli recognises (``KnownModelAliases`` =
#: small/medium/large/extra-large, with s/m/l/xl aliases). Each harness resolves
#: them through its ``harnesses/<harness>/config.yaml`` ``model_aliases`` table.
#: scion-cli passes any other string to the harness unchanged as a concrete model
#: name. Which concrete names a harness accepts is up to that harness, so none
#: is listed here.
VALID_AGENT_MODELS = (
    "small",
    "medium",
    "large",
    "extra-large",
    "s",
    "m",
    "l",
    "xl",
)
DEFAULT_AGENT_MODEL = "large"

_WO_ID = re.compile(r"^WO-\d{3,}$")
_RUN_NAME = re.compile(r"^(WO-\d{3,})-r(\d+)-run(\d+)\.json$")


def _unavailable(
    blocked_by: str, remedy: str, what: str = "a DDE work-order result", **kw: Any
) -> CapabilityUnavailable:
    return CapabilityUnavailable(
        CAPABILITY,
        blocked_by=blocked_by,
        what_could_not_be_computed=what,
        recommended_remedy=remedy,
        register=kw.pop("register", False),
        **kw,
    )


def _installed_distribution_version(dist: str) -> str | None:
    """The installed version of ``dist``, or ``None`` when it is not installed (nothing is guessed)."""
    try:
        from importlib import metadata as _md

        return _md.version(dist)
    except Exception:
        return None


def labels_to_map(labels: Mapping[str, Any] | Sequence[str] | None) -> dict[str, str]:
    """Hub labels as the ``map[string]string`` the Hub decodes.

    scion-cli ``pkg/hub/handlers_projects_core.go`` ``CreateProjectRequest.Labels``
    is ``map[string]string``; a JSON list fails ``readJSON`` and the Hub answers
    400. Accepts a mapping or ``"key=value"`` strings; anything else is refused.
    """
    if not labels:
        return {}
    if isinstance(labels, Mapping):
        return {str(k): str(v) for k, v in labels.items()}
    out: dict[str, str] = {}
    for item in labels:
        key, sep, value = str(item).partition("=")
        if not sep or not key.strip():
            raise ValueError(
                f"label {item!r} is not 'key=value'; Hub labels are a key/value map"
            )
        out[key.strip()] = value.strip()
    return out


def compute_campaign_seed_checksum(seed: dict[str, Any]) -> str:
    """Compute canonical SHA-256 checksum over a `dde.campaign-seed.v1` / `oase.campaign-seed.v1` / `oase.campaign-seed.v2` payload excluding `provenance.checksum` and `provenance.checksum_algorithm`."""
    copied = json.loads(json.dumps(seed, ensure_ascii=False))
    prov = copied.get("provenance")
    if isinstance(prov, dict):
        prov.pop("checksum", None)
        prov.pop("checksum_algorithm", None)
    canonical = json.dumps(
        copied, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _extract_pmid_str(raw: Any) -> str:
    if isinstance(raw, dict):
        val = raw.get("pmid") or raw.get("id") or ""
    else:
        val = raw
    return re.sub(r"^\s*PMID\s*:?\s*", "", str(val or ""), flags=re.IGNORECASE).strip()


def _seed_pmids(seed: dict[str, Any]) -> list[str]:
    """Every PMID the seed's hypotheses cite, as bare digits, in first-seen order."""
    out: list[str] = []
    for h in seed.get("ranked_hypotheses") or []:
        cites = h.get("citations") if isinstance(h, dict) else None
        if not isinstance(cites, dict):
            continue
        raw_pmids = (
            cites.get("cited_pmids")
            if "cited_pmids" in cites
            else cites.get("verified_pmids")
        )
        for raw in raw_pmids if isinstance(raw_pmids, list) else []:
            pmid = _extract_pmid_str(raw)
            if pmid and pmid not in out:
                out.append(pmid)
    return out


def _lookup_pmid_ncbi(kind: str, ident: str) -> tuple[str, str | None]:
    """Query NCBI esummary over HTTPS for a numeric PMID, failing closed to UNVERIFIED."""
    if kind != "pmid" or not str(ident).isdigit():
        return "UNVERIFIED", "invalid pmid"
    import urllib.request

    url = (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
        f"?db=pubmed&id={ident}&retmode=json"
    )
    try:
        with _ht._default_https_urlopen(
            urllib.request.Request(url), timeout=_timeouts.get("registry_read_s")
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        result = payload.get("result") if isinstance(payload, dict) else None
        rec = result.get(str(ident)) if isinstance(result, dict) else None
        if isinstance(rec, dict) and not rec.get("error"):
            return "EXISTS", str(rec.get("title") or "")
        return "NOT_FOUND", None
    except Exception as exc:
        return "UNVERIFIED", str(exc)


def check_seed_pmids_exist(
    seed: dict[str, Any],
    *,
    lookup: Callable[[str, str], tuple[str, str | None]] | None = None,
) -> dict[str, str]:
    """Ask NCBI esummary whether each cited PMID exists (``LIVE_OPERATIONAL`` when it answers).

    Returns ``{pmid: "EXISTS" | "NOT_FOUND" | "UNVERIFIED"}``. A registry that
    cannot be reached, or a PMID that is not all digits, is ``UNVERIFIED`` --
    never ``EXISTS``.
    """
    if lookup is None:
        lookup = _lookup_pmid_ncbi
    result: dict[str, str] = {}
    for pmid in _seed_pmids(seed):
        if not pmid.isdigit():
            result[pmid] = "UNVERIFIED"
            continue
        status, _detail = lookup("pmid", pmid)
        result[pmid] = status if status in ("EXISTS", "NOT_FOUND") else "UNVERIFIED"
    return result


def validate_campaign_seed(
    seed: dict[str, Any],
    *,
    expected_seed_mode: str | None = None,
    verify_pmids_live: bool = False,
    pmid_lookup: Callable[[str, str], tuple[str, str | None]] | None = None,
) -> dict[str, Any]:
    """Validate a `dde.campaign-seed.v1`, `oase.campaign-seed.v1`, or `oase.campaign-seed.v2` payload against controller's negotiated Mode 2/3 contract.

    ``LOCAL_DETERMINISTIC``. Fails closed (`ValueError`) if required fields, falsifiable predictions,
    citations (`sciarchitect`), concept mappings (`sciarchitect`), provenance (`sciarchitect`), or
    `stage1_direct` verification status requirements are violated.

    What this does not establish: that a cited PMID exists, or that a hypothesis deserves the
    ``verification_status`` the producer gave it. ``citations.cited_pmids`` / ``citations.verified_pmids``
    is checked for structure and absence of ``seeded_by: "--seed-pmids"`` corpus contamination;
    if ``verify_pmids_live=True``, every PMID must come back ``EXISTS`` from NCBI esummary;
    ``NOT_FOUND`` or an unreachable registry (``UNVERIFIED``) refuses the seed.
    ``verification_status`` is the producer's claim and is passed through unchanged.

    An incoming ``provenance.checksum`` is verified against the payload and a mismatch is refused;
    the seed is then returned unchanged. Only a seed without a checksum is normalized (``created_at``,
    ``created_by``, ``provenance.source_system``/``export_timestamp``/``checksum_algorithm`` filled in)
    and given one.
    """
    if not isinstance(seed, dict):
        raise ValueError("campaign_seed must be a JSON object (dict)")
    schema = seed.get("schema")
    if schema not in VALID_CAMPAIGN_SEED_SCHEMAS:
        raise ValueError(
            f"campaign_seed.schema must be one of {VALID_CAMPAIGN_SEED_SCHEMAS!r}, got {schema!r}"
        )
    version = seed.get("version")
    allowed_versions = (
        (1, 2) if schema == OASE_CAMPAIGN_SEED_V2_SCHEMA else (CAMPAIGN_SEED_VERSION,)
    )
    if version not in allowed_versions or isinstance(version, bool):
        expected_desc = (
            f"integer {allowed_versions[0]}"
            if len(allowed_versions) == 1
            else f"integer {' or '.join(str(v) for v in allowed_versions)}"
        )
        raise ValueError(
            f"campaign_seed.version must be {expected_desc}, got {version!r}"
        )

    seed_mode = str(seed.get("seed_mode") or "").strip()
    if seed_mode not in ("sciarchitect", "bring_your_own"):
        raise ValueError(
            f"campaign_seed.seed_mode must be 'sciarchitect' or 'bring_your_own', got {seed_mode!r}"
        )
    if expected_seed_mode and expected_seed_mode != seed_mode:
        raise ValueError(
            f"campaign_seed.seed_mode {seed_mode!r} does not match expected seed_mode {expected_seed_mode!r}"
        )

    pctx = seed.get("program_context")
    if not isinstance(pctx, dict):
        raise ValueError("campaign_seed.program_context must be an object")
    if not str(pctx.get("indication") or "").strip():
        raise ValueError("campaign_seed.program_context.indication is required")
    if not str(pctx.get("scientific_objective") or "").strip():
        raise ValueError(
            "campaign_seed.program_context.scientific_objective is required"
        )

    stage_entry_point = str(seed.get("stage_entry_point") or "").strip()
    if stage_entry_point not in ("stage0_verification", "stage1_direct"):
        raise ValueError(
            "campaign_seed.stage_entry_point must be 'stage0_verification' or 'stage1_direct' "
            f"for seed_mode={seed_mode!r}, got {stage_entry_point!r}"
        )

    hyps = seed.get("ranked_hypotheses")
    if not isinstance(hyps, list):
        raise ValueError("campaign_seed.ranked_hypotheses must be a list")
    min_hyps = 2 if seed_mode == "sciarchitect" else 1
    if len(hyps) < min_hyps:
        raise ValueError(
            f"campaign_seed.ranked_hypotheses requires at least {min_hyps} item(s) for "
            f"seed_mode={seed_mode!r}, got {len(hyps)}"
        )

    hyp_ids: set[str] = set()
    for idx, h in enumerate(hyps):
        if not isinstance(h, dict):
            raise ValueError(f"ranked_hypotheses[{idx}] must be an object")
        hid = str(h.get("id") or f"H-{idx + 1:03d}").strip()
        hyp_ids.add(hid)
        stmt = str(h.get("statement") or "").strip()
        if not stmt:
            raise ValueError(
                f"ranked_hypotheses[{idx}] ({hid}) requires a non-empty 'statement'"
            )
        moa = h.get("mechanism_of_action")
        if not isinstance(moa, dict) or not str(moa.get("target_gene") or "").strip():
            raise ValueError(
                f"ranked_hypotheses[{idx}] ({hid}) requires 'mechanism_of_action.target_gene' "
                "(canonical HGNC symbol)"
            )
        preds = h.get("falsifiable_predictions")
        if schema == OASE_CAMPAIGN_SEED_V2_SCHEMA and seed_mode == "sciarchitect":
            min_preds = 0
        elif seed_mode == "sciarchitect":
            min_preds = 2
        else:
            min_preds = 1
        if (
            not isinstance(preds, list)
            or len([p for p in preds if str(p or "").strip()]) < min_preds
        ):
            raise ValueError(
                f"ranked_hypotheses[{idx}] ({hid}) requires at least {min_preds} non-empty "
                f"'falsifiable_predictions' for seed_mode={seed_mode!r}"
            )
        if seed_mode == "sciarchitect":
            cites = h.get("citations")
            if not isinstance(cites, dict):
                raise ValueError(
                    f"ranked_hypotheses[{idx}] ({hid}) requires a 'citations' object for seed_mode='sciarchitect'"
                )
            has_cited = "cited_pmids" in cites
            raw_pmids = (
                cites.get("cited_pmids") if has_cited else cites.get("verified_pmids")
            )
            if not isinstance(raw_pmids, list):
                raise ValueError(
                    f"ranked_hypotheses[{idx}] ({hid}) requires 'citations.cited_pmids' or 'citations.verified_pmids' "
                    "to be a list for seed_mode='sciarchitect'"
                )
            for item in raw_pmids:
                if isinstance(item, dict) and item.get("seeded_by") == "--seed-pmids":
                    raise ValueError(
                        f"ranked_hypotheses[{idx}] ({hid}) includes a corpus-seeded reference "
                        "(seeded_by='--seed-pmids') inside per-hypothesis citations; move corpus "
                        "reading-list references to 'corpus_references' / 'citations/corpus-references.json'"
                    )
            clean_pmids = [
                _extract_pmid_str(p) for p in raw_pmids if _extract_pmid_str(p)
            ]
            # Only enforce >= 3 when stage_entry_point == 'stage1_direct' or when legacy verified_pmids is used without cited_pmids
            if (stage_entry_point == "stage1_direct" or not has_cited) and len(
                clean_pmids
            ) < 3:
                raise ValueError(
                    f"ranked_hypotheses[{idx}] ({hid}) requires at least 3 'citations.verified_pmids' "
                    "for seed_mode='sciarchitect' (or pass 'citations.cited_pmids' with "
                    "stage_entry_point='stage0_verification' when fewer than 3 target-specific papers exist)"
                )
            if h.get("elo") is None and not isinstance(h.get("scores"), dict):
                raise ValueError(
                    f"ranked_hypotheses[{idx}] ({hid}) requires 'elo' or 'scores' for seed_mode='sciarchitect'"
                )
        vgate_check = (
            h.get("verification_gate")
            if isinstance(h.get("verification_gate"), dict)
            else {}
        )
        vg_verdict = (
            vgate_check.get("verdict")
            if isinstance(vgate_check.get("verdict"), dict)
            else {}
        )
        vg_objs = list(
            vg_verdict.get("objections") or vgate_check.get("objections") or []
        )
        has_sustained_vg_obj = (
            any(
                isinstance(o, dict)
                and str(o.get("kind") or "").lower() in ("contradicts", "unsupported")
                and o.get("sustained", True) is not False
                for o in vg_objs
            )
            or str(vgate_check.get("gate_status") or "").upper()
            in ("CONTRADICTED", "UNSUPPORTED_CLAIMS", "OBJECTIONS_SUSTAINED")
            or str(vgate_check.get("decision") or "").upper() == "GATE_REJECTED"
        )
        raw_vstat = str(h.get("verification_status") or "").strip()
        if has_sustained_vg_obj and raw_vstat in ("SUPPORTED", "PARTIALLY_SUPPORTED"):
            raise ValueError(
                f"ranked_hypotheses[{idx}] ({hid}) carries sustained verification_gate objections "
                f"(gate_status={vgate_check.get('gate_status')!r}) and cannot claim "
                f"verification_status={raw_vstat!r}"
            )
        if stage_entry_point == "stage1_direct":
            vstat = raw_vstat
            vjust = str(h.get("verification_justification") or "").strip()
            if vstat not in ("SUPPORTED", "PARTIALLY_SUPPORTED"):
                raise ValueError(
                    f"stage_entry_point='stage1_direct' requires ranked_hypotheses[{idx}] ({hid}) "
                    f"to have verification_status in ('SUPPORTED', 'PARTIALLY_SUPPORTED'), got {vstat!r}; "
                    "use stage_entry_point='stage0_verification' for UNVERIFIED hypotheses"
                )
            if not vjust:
                raise ValueError(
                    f"stage_entry_point='stage1_direct' requires ranked_hypotheses[{idx}] ({hid}) "
                    "to provide a non-empty 'verification_justification'"
                )

    concepts = seed.get("concept_mapping")
    if seed_mode == "sciarchitect":
        if not isinstance(concepts, list) or len(concepts) < 1:
            raise ValueError(
                "campaign_seed.concept_mapping requires at least 1 concept (IC-001...) for seed_mode='sciarchitect'"
            )
    if isinstance(concepts, list):
        for c_idx, c in enumerate(concepts):
            if not isinstance(c, dict):
                raise ValueError(f"concept_mapping[{c_idx}] must be an object")
            cid = str(c.get("concept_id") or "").strip()
            if not cid.startswith("IC-"):
                raise ValueError(
                    f"concept_mapping[{c_idx}].concept_id must start with 'IC-', got {cid!r}"
                )
            if not str(c.get("target_gene") or "").strip():
                raise ValueError(
                    f"concept_mapping[{c_idx}] ({cid}) requires 'target_gene'"
                )
            src_hyps = c.get("source_hypotheses")
            if not isinstance(src_hyps, list) or not src_hyps:
                raise ValueError(
                    f"concept_mapping[{c_idx}] ({cid}) requires non-empty 'source_hypotheses'"
                )

    if seed_mode == "sciarchitect":
        in_prov = (
            seed.get("provenance") if isinstance(seed.get("provenance"), dict) else {}
        )
        if not str(in_prov.get("source_run_id") or "").strip():
            raise ValueError(
                "campaign_seed.provenance.source_run_id is required for seed_mode='sciarchitect'"
            )

    if verify_pmids_live:
        statuses = check_seed_pmids_exist(seed, lookup=pmid_lookup)
        failing = {p: s for p, s in statuses.items() if s != "EXISTS"}
        if failing:
            raise ValueError(
                "campaign_seed cites PMIDs that NCBI esummary did not confirm: "
                + ", ".join(f"{p}={s}" for p, s in failing.items())
                + " (UNVERIFIED means the registry could not be asked; it is not a pass)"
            )

    in_prov = seed.get("provenance") if isinstance(seed.get("provenance"), dict) else {}
    claimed = str(in_prov.get("checksum") or "").strip()
    if claimed:
        actual = compute_campaign_seed_checksum(seed)
        if claimed != actual:
            raise ValueError(
                f"campaign_seed.provenance.checksum {claimed!r} does not match the payload "
                f"({actual}); the seed was altered after export or the checksum was not computed "
                "over this payload. Re-export the seed rather than editing it."
            )
        return json.loads(json.dumps(seed))

    normalized = json.loads(json.dumps(seed))
    if not normalized.get("created_at"):
        normalized["created_at"] = _dt.datetime.now(_dt.UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    if not normalized.get("created_by"):
        normalized["created_by"] = (
            f"surface:{os.environ.get('OASE_SURFACE') or ('gemini_agent' if os.environ.get('GEMINI_AGENT_SESSION_ID') else 'antigravity')}"
        )

    prov = normalized.get("provenance")
    if not isinstance(prov, dict):
        prov = {}
        normalized["provenance"] = prov
    if not prov.get("source_system"):
        prov["source_system"] = (
            "sciarchitect" if seed_mode == "sciarchitect" else "user_authored"
        )
    if not prov.get("export_timestamp"):
        prov["export_timestamp"] = normalized["created_at"]
    if not prov.get("checksum_algorithm"):
        prov["checksum_algorithm"] = CAMPAIGN_SEED_CHECKSUM_ALGORITHM
    prov["checksum"] = compute_campaign_seed_checksum(normalized)
    return normalized


WEBDAV_MKCOL_OK = frozenset({201, 405})
WEBDAV_PUT_OK = frozenset({201, 204})
WEBDAV_MAX_PUT_BYTES = 2_000_000
WEBDAV_HARD_CEILING_BYTES = 2_200_000

_MULTI_PMID_PROSE_RE = re.compile(
    r"\bPMIDs?\s*:?\s*(\d{5,9}(?:\s*(?:,|;|/|\band\b)\s*(?:PMIDs?\s*:?\s*)?\d{5,9})+)\b",
    flags=re.IGNORECASE,
)


def normalize_pmid_lists_in_markdown(md_text: str) -> str:
    """Normalize prose multi-PMID lists (`PMIDs 111, 222` -> `PMID:111, PMID:222`) for `oase cite verify`."""
    if not md_text:
        return ""

    def _expand(match: re.Match[str]) -> str:
        nums = re.findall(r"\b(\d{5,9})\b", match.group(1))
        seen: list[str] = []
        for n in nums:
            if n not in seen:
                seen.append(n)
        return ", ".join(f"PMID:{n}" for n in seen)

    out_lines: list[str] = []
    in_fence = False
    for line in str(md_text).splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        out_lines.append(_MULTI_PMID_PROSE_RE.sub(_expand, line))
    return "".join(out_lines)


def _derive_sciarchitect_verification_status(hyp: Mapping[str, Any]) -> str:
    """Derive honest per-hypothesis verification_status from verification_gate & citations."""
    vgate = (
        hyp.get("verification_gate")
        if isinstance(hyp.get("verification_gate"), Mapping)
        else {}
    )
    verdict = vgate.get("verdict") if isinstance(vgate.get("verdict"), Mapping) else {}
    objs = list(verdict.get("objections") or vgate.get("objections") or [])
    has_contra = (
        any(
            isinstance(o, Mapping)
            and str(o.get("kind") or "").lower() == "contradicts"
            and o.get("sustained", True) is not False
            for o in objs
        )
        or str(vgate.get("gate_status") or "").upper() == "CONTRADICTED"
    )
    if has_contra:
        return "CONTRADICTED_BY_LOCKED_PASSAGE"
    has_unsup = (
        any(
            isinstance(o, Mapping)
            and str(o.get("kind") or "").lower() == "unsupported"
            and o.get("sustained", True) is not False
            for o in objs
        )
        or str(vgate.get("gate_status") or "").upper()
        in ("UNSUPPORTED_CLAIMS", "OBJECTIONS_SUSTAINED")
        or str(vgate.get("decision") or "").upper() == "GATE_REJECTED"
    )
    if has_unsup:
        return "UNSUPPORTED_CITATION_FLAGGED"

    explicit = str(hyp.get("verification_status") or "").strip()
    if explicit and explicit not in ("SUPPORTED", "PARTIALLY_SUPPORTED"):
        return explicit
    if explicit in ("SUPPORTED", "PARTIALLY_SUPPORTED"):
        # Allow SUPPORTED/PARTIALLY_SUPPORTED only when verification_gate explicitly passed with zero objections
        # or when caller provided explicit justification without an unrun/failed gate.
        gate_st = str(vgate.get("gate_status") or "").upper()
        if gate_st in ("VERIFIED", "EVIDENCE_CONSISTENT", "PASSED") or (
            not vgate and str(hyp.get("verification_justification") or "").strip()
        ):
            return explicit
    cites = hyp.get("citations") if isinstance(hyp.get("citations"), Mapping) else {}
    raw_c = (
        cites.get("cited_pmids")
        if "cited_pmids" in cites
        else cites.get("verified_pmids")
    )
    if isinstance(raw_c, list) and any(_extract_pmid_str(x) for x in raw_c):
        return "PARTIALLY_VERIFIED"
    return "UNVERIFIED"


def build_campaign_seed_from_sciarchitect(
    *,
    indication: str,
    scientific_objective: str,
    ranked_hypotheses: list[dict[str, Any]],
    concept_mapping: list[dict[str, Any]],
    source_run_id: str,
    tournament_id: str | None = None,
    stage_entry_point: str = "stage0_verification",
    resistance_context: str | None = None,
    modality_preference: str | None = None,
    excluded_modalities: list[str] | None = None,
    patient_population: str | None = None,
    proposed_work_orders: list[dict[str, Any]] | None = None,
    target_product_profile: dict[str, Any] | None = None,
    created_by: str = "surface:sciarchitect",
    schema: str = CAMPAIGN_SEED_SCHEMA,
) -> dict[str, Any]:
    """Construct and validate a Mode 2 (`sciarchitect`) campaign seed payload (`dde.campaign-seed.v1` or `oase.campaign-seed.v1`)."""
    now_iso = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sanitized_hyps: list[dict[str, Any]] = []
    for raw_h in ranked_hypotheses or []:
        if not isinstance(raw_h, dict):
            sanitized_hyps.append(raw_h)
            continue
        h_copy = dict(raw_h)
        h_copy["verification_status"] = _derive_sciarchitect_verification_status(h_copy)
        sanitized_hyps.append(h_copy)
    seed: dict[str, Any] = {
        "schema": schema,
        "version": CAMPAIGN_SEED_VERSION,
        "seed_mode": "sciarchitect",
        "created_at": now_iso,
        "created_by": created_by,
        "program_context": {
            "indication": indication,
            "scientific_objective": scientific_objective,
            "resistance_context": resistance_context,
            "modality_preference": modality_preference,
            "excluded_modalities": list(excluded_modalities or []),
            "patient_population": patient_population,
        },
        "ranked_hypotheses": sanitized_hyps,
        "concept_mapping": concept_mapping,
        "proposed_work_orders": list(proposed_work_orders or []),
        "target_product_profile": dict(target_product_profile or {}),
        "stage_entry_point": stage_entry_point,
        "provenance": {
            "source_system": "sciarchitect",
            "source_run_id": source_run_id,
            "tournament_id": tournament_id or source_run_id,
            "export_timestamp": now_iso,
        },
    }
    version = _installed_distribution_version("sciarchitect")
    if version:
        seed["provenance"]["source_version"] = f"sciarchitect {version}"
    return validate_campaign_seed(seed, expected_seed_mode="sciarchitect")


def build_campaign_seed_from_byo(
    *,
    indication: str,
    scientific_objective: str,
    target_gene: str,
    hypothesis_statement: str,
    falsifiable_predictions: list[str],
    title: str | None = None,
    modality: str = "small_molecule_inhibitor",
    pathway: str | None = None,
    verified_pmids: list[str] | None = None,
    stage_entry_point: str = "stage0_verification",
    verification_status: str = "UNVERIFIED",
    verification_justification: str | None = None,
    proposed_work_orders: list[dict[str, Any]] | None = None,
    target_product_profile: dict[str, Any] | None = None,
    created_by: str = "user:byo",
    schema: str = CAMPAIGN_SEED_SCHEMA,
) -> dict[str, Any]:
    """Construct and validate a Mode 3 (`bring_your_own`) campaign seed payload (`dde.campaign-seed.v1` or `oase.campaign-seed.v1`)."""
    now_iso = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    hyp: dict[str, Any] = {
        "id": "H-001",
        "rank": 1,
        "title": title or f"{target_gene} {modality} hypothesis for {indication}",
        "statement": hypothesis_statement,
        "mechanism_of_action": {
            "target_gene": target_gene,
            "pathway": pathway or "",
            "proposed_modality": modality,
        },
        "falsifiable_predictions": list(falsifiable_predictions),
        "citations": {
            "verified_pmids": list(verified_pmids or []),
            "verified_dois": [],
            "unverified_claims": [],
        },
        "verification_status": verification_status,
    }
    if verification_justification:
        hyp["verification_justification"] = verification_justification
    seed: dict[str, Any] = {
        "schema": schema,
        "version": CAMPAIGN_SEED_VERSION,
        "seed_mode": "bring_your_own",
        "created_at": now_iso,
        "created_by": created_by,
        "program_context": {
            "indication": indication,
            "scientific_objective": scientific_objective,
            "modality_preference": modality,
        },
        "ranked_hypotheses": [hyp],
        "concept_mapping": [
            {
                "concept_id": "IC-001",
                "source_hypotheses": ["H-001"],
                "target_gene": target_gene,
                "modality": modality,
                "rationale": hypothesis_statement,
            }
        ],
        "proposed_work_orders": list(proposed_work_orders or []),
        "target_product_profile": dict(target_product_profile or {}),
        "stage_entry_point": stage_entry_point,
        "provenance": {
            "source_system": "user_authored",
            "export_timestamp": now_iso,
        },
    }
    return validate_campaign_seed(seed, expected_seed_mode="bring_your_own")


#: ``request(method, url, extra_headers, body) -> (http_status, body)``; the
#: caller adds authentication. ``None`` for the status means none was reported.
StatusRequest = Callable[[str, str, dict[str, str], str | None], tuple[int | None, str]]


_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_safe_slug(program_slug: str, *, what: str = "program_slug") -> str:
    """Validate ``program_slug`` as a single non-traversing path segment."""
    raw = str(program_slug or "").strip()
    if not raw:
        raise ValueError(f"{what} is required and must be non-empty")
    if "\x00" in raw or "/" in raw or "\\" in raw or "%" in raw:
        raise ValueError(
            f"Invalid {what} {program_slug!r}: path separators, percent-escapes, and NUL bytes are forbidden"
        )
    if raw in (".", "..") or ".." in raw or not _SAFE_SLUG_RE.match(raw):
        raise ValueError(
            f"Invalid {what} {program_slug!r}: must match {_SAFE_SLUG_RE.pattern!r} without '..'"
        )
    return raw


def _validate_safe_rel_path(rel_path: str) -> tuple[str, str]:
    """Validate a companion relative path against traversal and return ``(clean_posix, url_encoded)``."""
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"Invalid companion path {rel_path!r}: empty or contains NUL")
    if "\\" in raw or raw.startswith("/") or ":" in raw:
        raise ValueError(
            f"Invalid companion path {rel_path!r}: absolute paths, backslashes, and drive prefixes are forbidden"
        )
    decoded_once = urllib.parse.unquote(raw)
    if "\\" in decoded_once or "\x00" in decoded_once or decoded_once.startswith("/"):
        raise ValueError(
            f"Invalid companion path {rel_path!r}: encoded path traversal or separator detected"
        )
    parts = [seg for seg in raw.split("/") if seg != ""]
    if not parts or raw.endswith("/"):
        raise ValueError(f"Invalid companion path {rel_path!r}: must name a file")
    decoded_parts = [urllib.parse.unquote(seg) for seg in parts]
    for raw_seg, dec_seg in zip(parts, decoded_parts, strict=True):
        if (
            raw_seg in (".", "..")
            or dec_seg in (".", "..")
            or "/" in dec_seg
            or "\\" in dec_seg
            or "\x00" in dec_seg
            or "%" in raw_seg
            or not _SAFE_SEGMENT_RE.match(raw_seg)
        ):
            raise ValueError(
                f"Invalid companion path segment {raw_seg!r} in {rel_path!r}: traversal or unsafe characters forbidden"
            )
    clean_posix = "/".join(parts)
    encoded_posix = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
    return clean_posix, encoded_posix


def _normalize_companion_files(
    companion_files: Mapping[str, str | bytes | dict[str, Any] | list[Any]],
    seed_serialized: str,
    *,
    source_run_id: str | None = None,
) -> dict[str, str]:
    """Validate, serialize, and checksum companion seed files (plus ``CHECKSUMS.json``)."""
    if not isinstance(companion_files, Mapping):
        raise TypeError("companion_files must be a mapping of relative path -> content")
    normalized: dict[str, str] = {}
    staged_bytes: dict[str, bytes] = {
        "campaign-seed.json": seed_serialized.encode("utf-8"),
    }
    for raw_rel, content in sorted(companion_files.items()):
        clean_rel, _ = _validate_safe_rel_path(str(raw_rel))
        if clean_rel in ("campaign-seed.json", "CHECKSUMS.json"):
            continue
        if isinstance(content, (dict, list)):
            text_payload = (
                json.dumps(content, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            )
        elif isinstance(content, bytes):
            text_payload = content.decode("utf-8")
        else:
            text_payload = str(content)
        raw_bytes = text_payload.encode("utf-8")
        if len(raw_bytes) > WEBDAV_HARD_CEILING_BYTES:
            raise ValueError(
                f"Companion file {clean_rel!r} is {len(raw_bytes)} bytes "
                f"(exceeds {WEBDAV_HARD_CEILING_BYTES}-byte ceiling)"
            )
        normalized[clean_rel] = text_payload
        staged_bytes[clean_rel] = raw_bytes

    checksums_manifest = build_seed_checksums_manifest(
        staged_bytes, source_run_id=source_run_id
    )
    normalized["CHECKSUMS.json"] = (
        json.dumps(checksums_manifest, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n"
    )
    return normalized


SEED_CHECKSUMS_SCHEMA = "oase.seed-checksums.v1"
SEED_CHECKSUMS_DIGEST_FORMAT = "64-character lowercase hex sha256 (no 'sha256:' prefix)"
SEED_CHECKSUMS_MANIFEST_DIGEST_ALGORITHM = (
    "sha256 hex over compact sorted-key UTF-8 JSON of the `files` map "
    "(json.dumps(files, sort_keys=True, separators=(',', ':'), ensure_ascii=False))"
)


def build_seed_checksums_manifest(
    files_content_map: Mapping[str, str | bytes],
    *,
    source_run_id: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build ``CHECKSUMS.json`` for a staged seed bundle per ``SEED-HANDOFF-CONTRACT.md`` §1 & ``SEED-SURFACE-DEFECTS.md`` §6.

    Per ``controller``'s verification feedback (2026-10-20):
    - Every entry in ``files[rel_path]["sha256"]`` and ``manifest_digest`` is a bare 64-character
      lowercase hex SHA-256 digest (no ``"sha256:"`` prefix) so ``sha256sum`` and
      ``hashlib.sha256().hexdigest()`` match directly without string stripping.
    - ``digest_format`` and ``manifest_digest_algorithm`` are recorded explicitly in the manifest.
    - ``CHECKSUMS.json`` MUST be written LAST after every listed file has been written and verified.
    """
    now_iso = generated_at or _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    files_meta: dict[str, dict[str, Any]] = {}
    for rel_path in sorted(files_content_map.keys()):
        clean_rel = str(rel_path).strip().lstrip("/")
        if not clean_rel or clean_rel == "CHECKSUMS.json":
            continue
        raw = files_content_map[rel_path]
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        files_meta[clean_rel] = {
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
    canonical_files = json.dumps(
        files_meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest: dict[str, Any] = {
        "schema": SEED_CHECKSUMS_SCHEMA,
        "generated_at": now_iso,
        "written_last": True,
        "file_count": len(files_meta),
        "digest_format": SEED_CHECKSUMS_DIGEST_FORMAT,
        "manifest_digest_algorithm": SEED_CHECKSUMS_MANIFEST_DIGEST_ALGORITHM,
        "files": files_meta,
        "manifest_digest": hashlib.sha256(canonical_files).hexdigest(),
    }
    if source_run_id:
        manifest["source_run_id"] = source_run_id
    return manifest
