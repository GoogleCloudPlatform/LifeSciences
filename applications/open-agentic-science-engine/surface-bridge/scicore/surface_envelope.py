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

"""OASE surface envelope builder, verbatim SHA-256 preservation, and grounding sanitizer."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

OASE_SURFACE_ENVELOPE_SCHEMA = "oase.surface-envelope.v1"
OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA = "oase.mission-control-snapshot.v1"

ROSTER_STATES: tuple[str, ...] = (
    "Needs You",
    "Working",
    "Waiting",
    "Done",
    "Alert",
)

_WO_RE = re.compile(r"\b(WO-\d+(?:-r\d+)?)\b")
_WO_BASE_RE = re.compile(r"^(WO-\d+)")
_DEC_RE = re.compile(r"\b(DEC-\d+(?:\.\d+)?)\b")
_STAGE_RE = re.compile(r"\b(Stage\s+\d+|stage\d+(?:_[A-Za-z0-9]+)?)\b", re.IGNORECASE)
_WORKSPACE_PATH_RE = re.compile(r"(/workspace/[A-Za-z0-9_./-]+)")
_STATUS_TOKEN_RE = re.compile(
    r"\b(GATE_REQUIRED|CRITICAL_ALERT|ALERT|SCIENTIFICALLY_ACCEPTED|PASS|FAIL|BLOCKED|WAITING|COMPLETED)\b"
)
_METRIC_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])([A-Za-z][A-Za-z0-9_./%-]{1,39})\s*=\s*"
    r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?:\s*(?:%|nM|uM|pM|mM|mg/kg|kcal/mol|ms|s|h))?"
    r"|PASS|FAIL|GATE_REQUIRED|SCIENTIFICALLY_ACCEPTED|SUPPORTED|PARTIALLY_SUPPORTED)(?![A-Za-z0-9_])"
)
_IGNORED_METRIC_KEYS: set[str] = {
    "project",
    "project_id",
    "program",
    "sender",
    "recipient",
    "type",
    "message_id",
    "created_at",
    "updated_at",
    "timestamp",
    "http",
    "https",
    "id",
    "schema",
    "version",
}


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        val = str(raw or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _clean_agent_name(raw_agent: Any) -> str:
    val = str(raw_agent or "").strip()
    if val.startswith("agent:"):
        val = val[len("agent:") :].strip()
    if val.startswith("@"):
        val = val[1:].strip()
    return val or "unknown-agent"


def _normalize_dav_rel_path(raw_path: str) -> str:
    cleaned = str(raw_path or "").strip()
    cleaned = cleaned.rstrip(".,;:)]}'\"")
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    return cleaned.lstrip("/")


def compute_verbatim_sha256(text: str) -> str:
    """Returns the canonical lowercase 64-hex UTF-8 SHA-256 digest of `text`."""
    if not isinstance(text, str):
        raise TypeError(f"`text` must be str, got {type(text).__name__}")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _detect_status_from_text(verbatim_raw: str) -> str:
    matches = [
        m.group(1).upper() for m in _STATUS_TOKEN_RE.finditer(verbatim_raw or "")
    ]
    if "GATE_REQUIRED" in matches:
        return "GATE_REQUIRED"
    if "CRITICAL_ALERT" in matches or "ALERT" in matches:
        return "ALERT"
    if "FAIL" in matches:
        return "FAIL"
    if "BLOCKED" in matches or "WAITING" in matches:
        return "WAITING"
    if (
        "SCIENTIFICALLY_ACCEPTED" in matches
        or "PASS" in matches
        or "COMPLETED" in matches
    ):
        return "PASS"
    return "PROGRESS"


def _map_severity_to_state(norm_severity: str, detected_status: str) -> str:
    """Maps envelope severity and detected status into the 5-state pill."""
    if norm_severity in ("GATE_REQUIRED", "NEEDS_YOU", "APPROVAL_REQUIRED"):
        return "Needs You"
    if norm_severity in (
        "ALERT",
        "CRITICAL_ALERT",
        "ERROR",
        "CRITICAL",
        "FAIL",
        "FAILED",
    ):
        return "Alert"
    if norm_severity in ("WAITING", "BLOCKED", "IDLE", "PAUSED", "SLEEPING"):
        return "Waiting"
    if norm_severity in (
        "DONE",
        "PASS",
        "PASSED",
        "COMPLETED",
        "ACCEPTED",
        "SCIENTIFICALLY_ACCEPTED",
    ):
        return "Done"
    if detected_status == "GATE_REQUIRED":
        return "Needs You"
    if detected_status in ("ALERT", "FAIL"):
        return "Alert"
    if detected_status == "WAITING":
        return "Waiting"
    if detected_status == "PASS":
        return "Done"
    return "Working"


def _extract_metrics_from_verbatim(verbatim_raw: str) -> list[dict[str, Any]]:
    metrics: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for m in _METRIC_KV_RE.finditer(verbatim_raw or ""):
        key = m.group(1).strip()
        val = m.group(2).strip()
        if key.lower() in _IGNORED_METRIC_KEYS:
            continue
        pair = (key, val)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        metrics.append(
            {
                "key": key,
                "value": val,
                "raw_match": m.group(0),
            }
        )
    return metrics


def _normalize_supplied_metrics(raw_metrics: Any) -> list[dict[str, Any]]:
    if raw_metrics is None:
        return []
    out: list[dict[str, Any]] = []
    if isinstance(raw_metrics, dict):
        for k, v in raw_metrics.items():
            out.append({"key": str(k).strip(), "value": str(v).strip()})
        return out
    if isinstance(raw_metrics, (list, tuple)):
        for item in raw_metrics:
            if isinstance(item, dict):
                k = str(
                    item.get("key") or item.get("label") or item.get("name") or ""
                ).strip()
                v = str(
                    item.get("value") if item.get("value") is not None else ""
                ).strip()
                entry: dict[str, Any] = {"key": k or "metric", "value": v}
                if item.get("unit"):
                    entry["unit"] = str(item["unit"]).strip()
                if item.get("raw_match"):
                    entry["raw_match"] = str(item["raw_match"])
                out.append(entry)
    return out


def _extract_headline_and_bullets(
    verbatim_raw: str,
    *,
    agent: str,
) -> tuple[str, list[str]]:
    lines: list[str] = []
    for raw_ln in (verbatim_raw or "").splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        if s.startswith("----- BEGIN VERBATIM") or s.startswith("----- END VERBATIM"):
            continue
        if s.startswith("[OASE_INBOUND_MESSAGE ") or s.startswith(
            "MANDATORY VERBATIM RELAY"
        ):
            continue
        lines.append(s)
    if not lines:
        return f"Update from {agent}", []
    first = re.sub(r"^#+\s*", "", lines[0]).strip()
    if len(first) > 160:
        first = first[:157].rstrip() + "..."
    bullets: list[str] = []
    for ln in lines[1:] if len(lines) > 1 else lines[:1]:
        cleaned = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", ln).strip()
        if cleaned and cleaned not in bullets:
            bullets.append(
                cleaned if len(cleaned) <= 220 else (cleaned[:217].rstrip() + "...")
            )
        if len(bullets) >= 5:
            break
    return first, bullets


def build_oase_surface_envelope(
    *,
    agent: str,
    verbatim_raw: str,
    severity: str = "PROGRESS",
    work_order_id: str | None = None,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
    artifact_paths: Sequence[str] | None = None,
    human_headline: str | None = None,
    summary_bullets: Sequence[str] | None = None,
    metrics: Sequence[dict[str, Any]] | None = None,
    actions: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Builds a schema `oase.surface-envelope.v1` record preserving `verbatim_raw` bit-for-bit."""
    if not isinstance(verbatim_raw, str):
        raise TypeError(
            f"`verbatim_raw` must be str, got {type(verbatim_raw).__name__}"
        )

    clean_agent = _clean_agent_name(agent)
    sha256_verbatim = compute_verbatim_sha256(verbatim_raw)
    norm_severity = str(severity or "PROGRESS").strip().upper()
    detected_status = _detect_status_from_text(verbatim_raw)
    auto_expand_verbatim = norm_severity in ("ALERT", "GATE_REQUIRED")
    state_pill = _map_severity_to_state(norm_severity, detected_status)

    extracted_wos = _dedupe_preserve_order(
        m.group(1) for m in _WO_RE.finditer(verbatim_raw)
    )
    extracted_decs = _dedupe_preserve_order(
        m.group(1) for m in _DEC_RE.finditer(verbatim_raw)
    )
    extracted_ws_paths = _dedupe_preserve_order(
        p.rstrip(".,;:)]}'\"")
        for p in (m.group(1) for m in _WORKSPACE_PATH_RE.finditer(verbatim_raw))
    )

    explicit_wo = str(work_order_id).strip() if work_order_id else None
    resolved_wo = explicit_wo or (extracted_wos[0] if extracted_wos else None)
    if explicit_wo and explicit_wo not in extracted_wos:
        all_wos = [explicit_wo, *extracted_wos]
    else:
        all_wos = list(extracted_wos)

    supplied_paths = [str(p).strip() for p in (artifact_paths or []) if str(p).strip()]
    merged_artifacts = _dedupe_preserve_order(list(extracted_ws_paths) + supplied_paths)

    auto_headline, auto_bullets = _extract_headline_and_bullets(
        verbatim_raw, agent=clean_agent
    )
    resolved_headline = (
        str(human_headline).strip() if human_headline is not None else auto_headline
    )
    resolved_bullets = (
        [str(b).strip() for b in summary_bullets if str(b).strip()]
        if summary_bullets is not None
        else auto_bullets
    )
    resolved_metrics = (
        _normalize_supplied_metrics(metrics)
        if metrics is not None
        else _extract_metrics_from_verbatim(verbatim_raw)
    )

    provenance_chips: list[dict[str, Any]] = []
    for wo in extracted_wos:
        provenance_chips.append(
            {
                "label": wo,
                "kind": "work_order",
                "ref": wo,
                "sha256": sha256_verbatim,
                "agent": clean_agent,
                "artifact_path": None,
            }
        )
    for dec in extracted_decs:
        dec_rel = (
            f"{program_slug}/program-state/decision-log.md" if program_slug else None
        )
        provenance_chips.append(
            {
                "label": dec,
                "kind": "decision",
                "ref": dec,
                "sha256": sha256_verbatim,
                "agent": clean_agent,
                "artifact_path": dec_rel,
            }
        )
    for ws_path in extracted_ws_paths:
        rel_p = _normalize_dav_rel_path(ws_path)
        label_name = rel_p.split("/")[-1] if rel_p else ws_path
        provenance_chips.append(
            {
                "label": label_name,
                "kind": "artifact",
                "ref": ws_path,
                "sha256": sha256_verbatim,
                "agent": clean_agent,
                "artifact_path": rel_p or None,
            }
        )
    for sp in supplied_paths:
        if sp in verbatim_raw and sp not in extracted_ws_paths:
            rel_p = _normalize_dav_rel_path(sp)
            provenance_chips.append(
                {
                    "label": rel_p.split("/")[-1] if rel_p else sp,
                    "kind": "artifact",
                    "ref": sp,
                    "sha256": sha256_verbatim,
                    "agent": clean_agent,
                    "artifact_path": rel_p or None,
                }
            )

    gate_fields: list[dict[str, Any]] = []
    if norm_severity == "GATE_REQUIRED" or state_pill == "Needs You":
        gate_fields.append(
            {
                "key": "agent",
                "label": "Reporting Agent",
                "value": clean_agent,
                "readonly": True,
            }
        )
        gate_fields.append(
            {
                "key": "work_order_id",
                "label": "Work Order ID",
                "value": resolved_wo or "UNSPECIFIED",
                "readonly": True,
            }
        )
        gate_fields.append(
            {
                "key": "sha256_verbatim",
                "label": "Verbatim SHA-256",
                "value": sha256_verbatim,
                "readonly": True,
            }
        )
        for m_item in resolved_metrics:
            gate_fields.append(
                {
                    "key": str(m_item.get("key") or "metric"),
                    "label": str(m_item.get("key") or "Metric"),
                    "value": str(m_item.get("value") or ""),
                    "readonly": True,
                }
            )

    if actions is not None:
        resolved_actions = [dict(a) for a in actions if isinstance(a, dict)]
    elif norm_severity == "GATE_REQUIRED" or state_pill == "Needs You":
        resolved_actions = [
            {
                "action_id": "gate_approve",
                "decision": "APPROVE",
                "label": "Approve Gate",
                "variant": "primary",
                "work_order_id": resolved_wo,
                "agent": clean_agent,
                "sha256_verbatim": sha256_verbatim,
            },
            {
                "action_id": "gate_revise",
                "decision": "REVISE",
                "label": "Request Revision",
                "variant": "secondary",
                "work_order_id": resolved_wo,
                "agent": clean_agent,
                "sha256_verbatim": sha256_verbatim,
            },
            {
                "action_id": "gate_defer",
                "decision": "DEFER",
                "label": "Defer Decision",
                "variant": "outline",
                "work_order_id": resolved_wo,
                "agent": clean_agent,
                "sha256_verbatim": sha256_verbatim,
            },
        ]
    else:
        resolved_actions = []

    envelope: dict[str, Any] = {
        "schema": OASE_SURFACE_ENVELOPE_SCHEMA,
        "agent": clean_agent,
        "project_id": project_id,
        "program_slug": program_slug,
        "work_order_id": resolved_wo,
        "severity": norm_severity,
        "state": state_pill,
        "detected_status": detected_status,
        "timestamp_utc": str(timestamp_utc).strip()
        if timestamp_utc
        else _now_utc_iso(),
        "auto_expand_verbatim": auto_expand_verbatim,
        "verbatim_raw": verbatim_raw,
        "sha256_verbatim": sha256_verbatim,
        "artifact_paths": merged_artifacts,
        "human_view": {
            "headline": resolved_headline,
            "summary_bullets": resolved_bullets,
            "metrics": resolved_metrics,
            "work_order_ids": all_wos,
            "decision_ids": extracted_decs,
            "provenance_chips": provenance_chips,
            "gate_fields": gate_fields,
            "actions": resolved_actions,
        },
    }
    return sanitize_human_view(envelope)


def _events_to_corpus(known_events: Iterable[Any] | None) -> str:
    if not known_events:
        return ""
    chunks: list[str] = []
    for ev in known_events:
        if isinstance(ev, str):
            chunks.append(ev)
        elif isinstance(ev, dict):
            chunks.append(json.dumps(ev, sort_keys=True, ensure_ascii=False))
        else:
            chunks.append(str(ev))
    return "\n".join(chunks)


def sanitize_human_view(
    envelope: dict[str, Any],
    *,
    known_agents: Iterable[str] | None = None,
    known_events: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Anti-hallucination verifier (`swarm_board` `sanitizeView` pattern).

    Verifies every metric value, work-order ID, decision ID, and provenance chip in
    `envelope["human_view"]` actually appears in `envelope["verbatim_raw"]` or `known_events`.
    Flags any ungrounded claim with `status: "UNVERIFIED_CLAIMS"` so fabricated metrics can
    never silently pass as verified.
    """
    if not isinstance(envelope, dict):
        raise TypeError(f"`envelope` must be dict, got {type(envelope).__name__}")

    verbatim_raw = envelope.get("verbatim_raw")
    if not isinstance(verbatim_raw, str):
        raise ValueError("`envelope['verbatim_raw']` must be a string.")

    events_corpus = _events_to_corpus(known_events)
    combined_corpus = (
        f"{verbatim_raw}\n{events_corpus}" if events_corpus else verbatim_raw
    )

    checked_items = 0
    unverified_items: list[dict[str, Any]] = []

    expected_sha = compute_verbatim_sha256(verbatim_raw)
    actual_sha = str(envelope.get("sha256_verbatim") or "")
    checked_items += 1
    if actual_sha != expected_sha:
        unverified_items.append(
            {
                "kind": "sha256_verbatim",
                "claimed": actual_sha,
                "expected": expected_sha,
                "reason": "sha256_verbatim does not match UTF-8 SHA-256 of verbatim_raw",
            }
        )

    if known_agents is not None:
        allowed_agents = {
            _clean_agent_name(a).lower() for a in known_agents if str(a).strip()
        }
        env_agent = _clean_agent_name(envelope.get("agent")).lower()
        checked_items += 1
        if allowed_agents and env_agent not in allowed_agents:
            unverified_items.append(
                {
                    "kind": "agent",
                    "claimed": envelope.get("agent"),
                    "reason": "envelope agent is not present in known_agents",
                }
            )

    human_view = envelope.get("human_view")
    if not isinstance(human_view, dict):
        human_view = {}
        envelope["human_view"] = human_view

    def _token_grounded(val: str, corpus: str) -> bool:
        if not val:
            return False
        left = r"(?<![A-Za-z0-9_.-])" if re.match(r"[A-Za-z0-9_.]", val[0]) else ""
        right = (
            r"(?![A-Za-z0-9_]|(?:\.[0-9]))"
            if re.match(r"[A-Za-z0-9_.]", val[-1])
            else ""
        )
        return re.search(left + re.escape(val) + right, corpus) is not None

    # 1. Verify every metric in human_view["metrics"]
    metrics_list = human_view.get("metrics")
    if isinstance(metrics_list, list):
        for m_obj in metrics_list:
            if not isinstance(m_obj, dict):
                continue
            m_key = str(m_obj.get("key") or m_obj.get("label") or "").strip()
            m_val = str(
                m_obj.get("value") if m_obj.get("value") is not None else ""
            ).strip()
            checked_items += 1
            val_grounded = _token_grounded(m_val, combined_corpus)
            key_grounded = (not m_key) or (m_key in combined_corpus)
            is_ok = bool(val_grounded and key_grounded)
            m_obj["verified"] = is_ok
            if not is_ok:
                unverified_items.append(
                    {
                        "kind": "metric",
                        "key": m_key,
                        "value": m_val,
                        "reason": (
                            "metric value not found in verbatim_raw or known_events"
                            if not val_grounded
                            else "metric key not found in verbatim_raw or known_events"
                        ),
                    }
                )

    # 1b. Verify human_view["gate_fields"] (list of {key, value} dicts or dict) if present
    gate_fields = human_view.get("gate_fields")
    _ENVELOPE_META_GATE_KEYS = frozenset(
        {
            "agent",
            "work_order_id",
            "sha256_verbatim",
            "timestamp_utc",
            "project_id",
            "program_slug",
        }
    )
    if isinstance(gate_fields, list):
        for gf in gate_fields:
            if not isinstance(gf, dict):
                continue
            gf_k = str(gf.get("key") or gf.get("label") or "").strip()
            gf_v = gf.get("value")
            if (
                gf_k in _ENVELOPE_META_GATE_KEYS
                or gf_v is None
                or isinstance(gf_v, (bool, dict, list))
            ):
                continue
            gf_s = str(gf_v).strip()
            if not gf_s:
                continue
            checked_items += 1
            if not _token_grounded(gf_s, combined_corpus):
                unverified_items.append(
                    {
                        "kind": "gate_field",
                        "key": gf_k,
                        "value": gf_s,
                        "reason": "gate_field value not found in verbatim_raw or known_events",
                    }
                )
    elif isinstance(gate_fields, dict):
        for gf_k, gf_v in gate_fields.items():
            if (
                str(gf_k) in _ENVELOPE_META_GATE_KEYS
                or gf_v is None
                or isinstance(gf_v, (bool, dict, list))
            ):
                continue
            gf_s = str(gf_v).strip()
            if not gf_s:
                continue
            checked_items += 1
            if not _token_grounded(gf_s, combined_corpus):
                unverified_items.append(
                    {
                        "kind": "gate_field",
                        "key": str(gf_k),
                        "value": gf_s,
                        "reason": "gate_field value not found in verbatim_raw or known_events",
                    }
                )

    # 2. Verify every work_order_id in human_view["work_order_ids"] and envelope["work_order_id"]
    wo_candidates: list[str] = []
    if envelope.get("work_order_id"):
        wo_candidates.append(str(envelope["work_order_id"]).strip())
    if isinstance(human_view.get("work_order_ids"), list):
        for w in human_view["work_order_ids"]:
            w_clean = str(w or "").strip()
            if w_clean and w_clean not in wo_candidates:
                wo_candidates.append(w_clean)
    for wo_id in wo_candidates:
        checked_items += 1
        if wo_id not in combined_corpus:
            unverified_items.append(
                {
                    "kind": "work_order_id",
                    "value": wo_id,
                    "reason": "work_order_id not found in verbatim_raw or known_events",
                }
            )

    # 3. Verify every decision_id in human_view["decision_ids"]
    if isinstance(human_view.get("decision_ids"), list):
        for dec_id in human_view["decision_ids"]:
            d_clean = str(dec_id or "").strip()
            if not d_clean:
                continue
            checked_items += 1
            if d_clean not in combined_corpus:
                unverified_items.append(
                    {
                        "kind": "decision_id",
                        "value": d_clean,
                        "reason": "decision_id not found in verbatim_raw or known_events",
                    }
                )

    # 4. Verify every provenance chip in human_view["provenance_chips"]
    chips = human_view.get("provenance_chips")
    if isinstance(chips, list):
        for chip in chips:
            if not isinstance(chip, dict):
                continue
            ref = str(chip.get("ref") or "").strip()
            label = str(chip.get("label") or "").strip()
            art = str(chip.get("artifact_path") or "").strip()
            checked_items += 1
            kind = str(chip.get("kind") or "").strip().lower()
            is_canonical_decision_log = (
                kind == "decision"
                and bool(ref)
                and ref in combined_corpus
                and art.endswith("program-state/decision-log.md")
            )
            art_ok = (not art) or (art in combined_corpus) or is_canonical_decision_log
            ref_or_label_ok = (
                (bool(ref) and ref in combined_corpus)
                or (bool(label) and label in combined_corpus)
                or (bool(art) and art in combined_corpus)
            )
            grounded = bool(art_ok and ref_or_label_ok)
            chip["verified"] = grounded
            if not grounded:
                unverified_items.append(
                    {
                        "kind": "provenance_chip",
                        "label": label,
                        "ref": ref,
                        "reason": (
                            "provenance chip artifact_path not found in verbatim_raw or known_events"
                            if not art_ok
                            else "provenance chip ref/label not found in verbatim_raw or known_events"
                        ),
                    }
                )

    envelope["verification"] = {
        "status": "VERIFIED" if not unverified_items else "UNVERIFIED_CLAIMS",
        "checked_items": checked_items,
        "unverified_items": unverified_items,
    }
    return envelope


def _infer_message_severity(msg_text: str, msg_type: str = "") -> str:
    mtype = str(msg_type or "").strip().upper()
    detected = _detect_status_from_text(msg_text)
    if detected == "GATE_REQUIRED" or "GATE" in mtype:
        return "GATE_REQUIRED"
    if detected in ("ALERT", "FAIL") or mtype in (
        "ALERT",
        "ERROR",
        "CRITICAL",
        "BLOCKER",
    ):
        return "ALERT"
    if detected == "WAITING" or mtype in ("WAITING", "BLOCKED"):
        return "WAITING"
    if detected == "PASS" or mtype in ("DONE", "COMPLETED", "TASK_COMPLETED"):
        return "DONE"
    return "PROGRESS"


def _parse_events_ndjson_lines(lines: Sequence[str]) -> list[dict[str, Any]]:
    parsed_events: list[dict[str, Any]] = []
    for idx, raw_ln in enumerate(lines or []):
        s = str(raw_ln or "").strip()
        if not s:
            continue
        line_sha = compute_verbatim_sha256(s)
        try:
            obj = json.loads(s)
        except ValueError as exc:
            parsed_events.append(
                {
                    "index": idx,
                    "event": "unparsed_line",
                    "raw_line": s,
                    "sha256": line_sha,
                    "parse_error": str(exc),
                }
            )
            continue
        if isinstance(obj, dict):
            ev_name = str(
                obj.get("event")
                or obj.get("type")
                or obj.get("action")
                or obj.get("state")
                or "event"
            )
            wo_val = (
                obj.get("work_order_id") or obj.get("wo_id") or obj.get("workOrderId")
            )
            if not wo_val:
                m_wo = _WO_RE.search(s)
                wo_val = m_wo.group(1) if m_wo else None
            st_val = obj.get("stage")
            if not st_val:
                m_st = _STAGE_RE.search(s)
                st_val = m_st.group(1) if m_st else None
            art_val = (
                obj.get("artifact_path")
                or obj.get("output_path")
                or obj.get("run_record_path")
                or obj.get("path")
            )
            parsed_events.append(
                {
                    "index": idx,
                    "event": ev_name,
                    "timestamp_utc": str(
                        obj.get("timestamp")
                        or obj.get("ts")
                        or obj.get("created_at")
                        or obj.get("at")
                        or ""
                    ),
                    "agent": _clean_agent_name(
                        obj.get("agent")
                        or obj.get("actor")
                        or obj.get("role")
                        or "controller"
                    ),
                    "work_order_id": str(wo_val).strip() if wo_val else None,
                    "stage": str(st_val).strip() if st_val else None,
                    "status": str(obj.get("status") or obj.get("state") or "").strip()
                    or None,
                    "artifact_path": _normalize_dav_rel_path(str(art_val))
                    if art_val
                    else None,
                    "payload": obj,
                    "raw_line": s,
                    "sha256": line_sha,
                }
            )
        else:
            parsed_events.append(
                {
                    "index": idx,
                    "event": "json_scalar",
                    "raw_line": s,
                    "sha256": line_sha,
                }
            )
    return parsed_events


def _map_runtime_agent_state(
    agent_obj: dict[str, Any],
    latest_env: dict[str, Any] | None,
) -> str:
    if latest_env is not None:
        if latest_env.get("state") == "Needs You":
            return "Needs You"
        if latest_env.get("state") == "Alert":
            return "Alert"

    primary_status = (
        str(
            agent_obj.get("status")
            or agent_obj.get("phase")
            or agent_obj.get("state")
            or ""
        )
        .strip()
        .lower()
    )
    activity_str = str(agent_obj.get("activity") or "").strip().lower()
    combined = f"{primary_status} {activity_str}".strip()

    if any(
        tok in combined
        for tok in ("gate_required", "needs_you", "approval", "awaiting_user")
    ):
        return "Needs You"
    if any(tok in combined for tok in ("error", "fail", "crash", "alert", "unhealthy")):
        return "Alert"

    if any(
        tok in primary_status for tok in ("block", "wait", "idle", "sleep", "pause")
    ):
        return "Waiting"
    if any(
        tok in primary_status
        for tok in ("complete", "done", "stop", "succeed", "terminat", "exited")
    ):
        return "Done"
    if any(
        tok in primary_status
        for tok in ("run", "work", "busy", "active", "start", "provision")
    ):
        if activity_str.startswith(
            ("blocked", "waiting", "idle", "sleeping", "paused")
        ):
            return "Waiting"
        if activity_str.startswith(("task_completed", "completed", "done")):
            return "Done"
        return "Working"

    if any(tok in activity_str for tok in ("block", "wait", "idle", "sleep", "pause")):
        return "Waiting"
    if any(
        tok in activity_str
        for tok in ("complete", "done", "stop", "succeed", "terminat", "exited")
    ):
        return "Done"
    if any(
        tok in activity_str
        for tok in ("run", "work", "busy", "active", "start", "provision")
    ):
        return "Working"

    if latest_env is not None and latest_env.get("state") in ROSTER_STATES:
        return str(latest_env["state"])
    return "Waiting"


def _base_wo(wo_id: str | None) -> str | None:
    if not wo_id:
        return None
    m = _WO_BASE_RE.match(str(wo_id).strip())
    return m.group(1) if m else str(wo_id).strip()


def _verify_tri_card_summary(
    tri_card_summary: dict[str, Any] | None,
    *,
    known_agents: Iterable[str] | None = None,
    known_events: Iterable[Any] | None = None,
) -> dict[str, Any] | None:
    """Deep-copies `tri_card_summary` and audits `analysis_ai` via `sanitize_human_view` when `verbatim_raw` is present."""
    if not isinstance(tri_card_summary, dict):
        return None
    tri_copy: dict[str, Any] = json.loads(json.dumps(tri_card_summary))
    analysis_raw = tri_copy.get("analysis_ai")
    if isinstance(analysis_raw, str):
        analysis_obj: dict[str, Any] = {"summary": analysis_raw}
        tri_copy["analysis_ai"] = analysis_obj
    elif isinstance(analysis_raw, dict):
        analysis_obj = analysis_raw
    else:
        return tri_copy

    v_raw = analysis_obj.get("verbatim_raw")
    if not isinstance(v_raw, str):
        parent_v = tri_copy.get("verbatim_raw")
        if isinstance(parent_v, str):
            v_raw = parent_v

    if not isinstance(v_raw, str):
        if "verification" not in analysis_obj:
            analysis_obj["verification"] = {
                "status": "NOT_ASSESSED",
                "checked_items": 0,
                "unverified_items": [],
            }
        return tri_copy

    # Assemble human_view claims from analysis_ai for fail-closed sanitize_human_view audit
    hv_src = (
        analysis_obj.get("human_view")
        if isinstance(analysis_obj.get("human_view"), dict)
        else {}
    )
    text_parts: list[str] = []
    for txt_key in ("headline", "summary", "text", "narrative"):
        val = analysis_obj.get(txt_key)
        if isinstance(val, str) and val.strip():
            text_parts.append(val)
    for b_key in ("bullets", "summary_bullets"):
        b_list = analysis_obj.get(b_key)
        if isinstance(b_list, list):
            text_parts.extend(str(x) for x in b_list if str(x or "").strip())
    combined_ai_text = "\n".join(text_parts)

    raw_metrics = (
        analysis_obj.get("metrics")
        if analysis_obj.get("metrics") is not None
        else hv_src.get("metrics")
    )
    norm_metrics = (
        _normalize_supplied_metrics(raw_metrics)
        if raw_metrics is not None
        else _extract_metrics_from_verbatim(combined_ai_text)
    )

    raw_wos = analysis_obj.get("work_order_ids") or hv_src.get("work_order_ids")
    if isinstance(raw_wos, list):
        norm_wos = _dedupe_preserve_order(str(w) for w in raw_wos)
    else:
        norm_wos = _dedupe_preserve_order(
            m.group(1) for m in _WO_RE.finditer(combined_ai_text)
        )

    raw_decs = analysis_obj.get("decision_ids") or hv_src.get("decision_ids")
    if isinstance(raw_decs, list):
        norm_decs = _dedupe_preserve_order(str(d) for d in raw_decs)
    else:
        norm_decs = _dedupe_preserve_order(
            m.group(1) for m in _DEC_RE.finditer(combined_ai_text)
        )

    raw_chips = (
        analysis_obj.get("provenance_chips") or hv_src.get("provenance_chips") or []
    )
    norm_chips = [dict(c) for c in raw_chips if isinstance(c, dict)]

    expected_sha = compute_verbatim_sha256(v_raw)
    supplied_sha = (
        str(analysis_obj.get("sha256_verbatim") or "").strip() or expected_sha
    )

    synth_env: dict[str, Any] = {
        "schema": OASE_SURFACE_ENVELOPE_SCHEMA,
        "agent": _clean_agent_name(analysis_obj.get("agent") or "science-program-lead"),
        "verbatim_raw": v_raw,
        "sha256_verbatim": supplied_sha,
        "work_order_id": str(analysis_obj.get("work_order_id") or "").strip() or None,
        "human_view": {
            "metrics": norm_metrics,
            "work_order_ids": norm_wos,
            "decision_ids": norm_decs,
            "provenance_chips": norm_chips,
        },
    }
    audited = sanitize_human_view(
        synth_env,
        known_agents=known_agents,
        known_events=known_events,
    )
    analysis_obj["verbatim_raw"] = v_raw
    analysis_obj["sha256_verbatim"] = supplied_sha
    analysis_obj["metrics"] = audited["human_view"]["metrics"]
    analysis_obj["provenance_chips"] = audited["human_view"]["provenance_chips"]
    analysis_obj["verification"] = audited["verification"]
    return tri_copy


__all__ = [
    "OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA",
    "OASE_SURFACE_ENVELOPE_SCHEMA",
    "ROSTER_STATES",
    "build_oase_surface_envelope",
    "compute_verbatim_sha256",
    "sanitize_human_view",
]
