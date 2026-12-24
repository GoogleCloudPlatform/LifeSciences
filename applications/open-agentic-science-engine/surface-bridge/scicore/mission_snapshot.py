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

"""OASE Mission Control snapshot normalization, work-order synthesis, and RBAC assembly."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from scicore.surface_envelope import (
    _STAGE_RE,
    _WO_RE,
    OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA,
    OASE_SURFACE_ENVELOPE_SCHEMA,
    ROSTER_STATES,
    _base_wo,
    _clean_agent_name,
    _events_to_corpus,
    _infer_message_severity,
    _map_runtime_agent_state,
    _normalize_dav_rel_path,
    _now_utc_iso,
    _parse_events_ndjson_lines,
    _verify_tri_card_summary,
    build_oase_surface_envelope,
    compute_verbatim_sha256,
    sanitize_human_view,
)

_GENERIC_WO_TITLE_RE = re.compile(
    r"^(?:Work\s+Order\s+)?WO-[A-Za-z0-9]+(?:-r\d+)?(?:\s+Execution)?$",
    re.IGNORECASE,
)


def _is_generic_wo_title(title: Any) -> bool:
    s = str(title or "").strip()
    return (not s) or bool(_GENERIC_WO_TITLE_RE.match(s))


def _normalize_wo_doc_status(raw_state: Any) -> str:
    s = str(raw_state or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not s:
        return "Working"
    if any(
        tok in s
        for tok in (
            "gate_required",
            "needs_you",
            "awaiting_sign",
            "awaiting_approval",
            "sign_off",
        )
    ):
        return "Needs You"
    if any(
        tok in s
        for tok in (
            "blocked",
            "failed",
            "fail",
            "error",
            "alert",
            "critical",
            "rejected",
        )
    ):
        return "Alert"
    if any(
        tok in s
        for tok in (
            "scientifically_accepted",
            "completed",
            "complete",
            "done",
            "accepted",
            "approved",
            "pass",
        )
    ):
        return "Done"
    if any(
        tok in s
        for tok in (
            "waiting",
            "pending",
            "queued",
            "paused",
            "idle",
            "draft",
            "created",
        )
    ):
        return "Waiting"
    if any(
        tok in s
        for tok in (
            "running",
            "in_progress",
            "working",
            "active",
            "executing",
            "dispatched",
            "started",
        )
    ):
        return "Working"
    return "Working"


def _synthesize_work_orders_from_campaign(
    *,
    storyline: Sequence[dict[str, Any]],
    roster: Sequence[dict[str, Any]],
    events_tail: Sequence[dict[str, Any]],
    work_order_docs: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically synthesizes deduplicated `WO-*` records from real campaign data (never fabricates)."""
    wo_map: dict[str, dict[str, Any]] = {}
    wo_order: list[str] = []
    authoritative_doc_keys: set[str] = set()

    _STATE_PRIORITY = {
        "Needs You": 4,
        "Alert": 3,
        "Working": 2,
        "Waiting": 1,
        "Done": 0,
    }

    def _extract_wo(raw_val: Any) -> str | None:
        s = str(raw_val or "").strip()
        if not s:
            return None
        m = _WO_RE.search(s)
        return m.group(1) if m else None

    def _ensure_wo(
        wo_id: str, *, default_stage: str, default_title: str, default_status: str
    ) -> dict[str, Any]:
        key = _base_wo(wo_id) or wo_id
        if key not in wo_map:
            wo_order.append(key)
            wo_map[key] = {
                "work_order_id": wo_id,
                "title": default_title or f"Work Order {wo_id}",
                "stage": default_stage or "Work Orders",
                "status": default_status or "Working",
                "agents": [],
                "updated_at": "",
                "summary": "",
                "provenance_chips": [],
            }
        return wo_map[key]

    def _merge_title(rec: dict[str, Any], candidate: Any) -> None:
        cand = str(candidate or "").strip()
        if not cand:
            return
        if _is_generic_wo_title(rec.get("title")) and not _is_generic_wo_title(cand):
            rec["title"] = cand

    def _merge_agent(rec: dict[str, Any], raw_ag: Any) -> None:
        if not raw_ag:
            return
        cleaned = _clean_agent_name(raw_ag)
        if cleaned and cleaned != "unknown-agent" and cleaned not in rec["agents"]:
            rec["agents"].append(cleaned)

    def _merge_chip(rec: dict[str, Any], chip: dict[str, Any]) -> None:
        existing = {
            (c.get("kind"), c.get("ref"), c.get("artifact_path"))
            for c in rec["provenance_chips"]
        }
        ck = (chip.get("kind"), chip.get("ref"), chip.get("artifact_path"))
        if ck not in existing:
            rec["provenance_chips"].append(dict(chip))

    def _merge_status(rec: dict[str, Any], candidate: str | None) -> None:
        cand = str(candidate or "").strip()
        if not cand:
            return
        cur = str(rec.get("status") or "")
        key = _base_wo(rec.get("work_order_id")) or str(rec.get("work_order_id") or "")
        if (
            key in authoritative_doc_keys
            and cur == "Done"
            and cand not in ("Needs You", "Alert")
        ):
            return
        if _STATE_PRIORITY.get(cand, -1) > _STATE_PRIORITY.get(cur, -1):
            rec["status"] = cand

    # 0. Authoritative WebDAV work-order documents (`WO-*-r*.json`)
    for doc in work_order_docs or []:
        if not isinstance(doc, dict):
            continue
        wo_id = (
            _extract_wo(doc.get("work_order_id") or doc.get("id"))
            or str(doc.get("work_order_id") or doc.get("id") or "").strip()
        )
        if not wo_id:
            continue
        dq = str(doc.get("decision_question") or "").strip()
        raw_title = str(doc.get("title") or "").strip()
        best_title = (
            dq
            if dq
            else (
                raw_title
                if not _is_generic_wo_title(raw_title)
                else (raw_title or f"Work Order {wo_id}")
            )
        )
        raw_state = str(doc.get("state") or "").strip()
        norm_status = str(doc.get("status") or "").strip() or _normalize_wo_doc_status(
            raw_state
        )
        if norm_status not in ROSTER_STATES:
            norm_status = _normalize_wo_doc_status(norm_status)
        st_label = str(doc.get("stage") or "Work Orders").strip() or "Work Orders"
        rec = _ensure_wo(
            wo_id,
            default_stage=st_label,
            default_title=best_title,
            default_status=norm_status,
        )
        key = _base_wo(wo_id) or wo_id
        authoritative_doc_keys.add(key)
        rec["work_order_id"] = wo_id
        rec["title"] = best_title
        rec["stage"] = st_label
        rec["status"] = norm_status
        if doc.get("revision") is not None:
            rec["revision"] = doc["revision"]
        rec["decision_question"] = dq
        rec["requested_role"] = str(doc.get("requested_role") or "").strip()
        if "cycle" in doc:
            rec["cycle"] = doc["cycle"]
        rec["state"] = raw_state
        if "context" in doc:
            rec["context"] = json.loads(json.dumps(doc["context"]))
        src_path = str(doc.get("source_path") or "").strip()
        if src_path:
            rec["source_path"] = src_path
            _merge_chip(
                rec,
                {
                    "label": src_path.split("/")[-1],
                    "kind": "work_order",
                    "ref": src_path,
                    "sha256": compute_verbatim_sha256(
                        str(doc.get("full_text") or src_path)
                    ),
                    "agent": _clean_agent_name(
                        doc.get("requested_role") or "controller"
                    ),
                    "artifact_path": src_path,
                },
            )
        if doc.get("full_text"):
            rec["full_text"] = str(doc["full_text"])
        ts = str(doc.get("updated_at") or "").strip()
        if ts and ts > rec["updated_at"]:
            rec["updated_at"] = ts
        summ = str(doc.get("summary") or dq or "").strip()
        if summ:
            rec["summary"] = summ
        if doc.get("requested_role"):
            _merge_agent(rec, doc.get("requested_role"))
        for ag in doc.get("agents") or []:
            _merge_agent(rec, ag)
        for chip in doc.get("provenance_chips") or []:
            if isinstance(chip, dict):
                _merge_chip(rec, chip)

    # 1. Storyline milestones carrying WO-* IDs
    for ms in storyline or []:
        if not isinstance(ms, dict):
            continue
        wo_id = _extract_wo(ms.get("work_order_id"))
        if not wo_id:
            continue
        rec = _ensure_wo(
            wo_id,
            default_stage=str(ms.get("stage") or "Work Orders").strip(),
            default_title=str(ms.get("title") or f"Work Order {wo_id}").strip(),
            default_status=str(ms.get("status") or "Working").strip(),
        )
        _merge_title(rec, ms.get("title"))
        if rec["stage"] == "Work Orders" and ms.get("stage"):
            rec["stage"] = str(ms["stage"]).strip()
        _merge_status(rec, ms.get("status"))
        ts = str(ms.get("updated_at") or "").strip()
        if ts and ts > rec["updated_at"]:
            rec["updated_at"] = ts
        summ = str(ms.get("summary") or ms.get("title") or "").strip()
        if summ and not rec["summary"]:
            rec["summary"] = summ
        for ag in ms.get("agents") or []:
            _merge_agent(rec, ag)
        for chip in ms.get("provenance_chips") or []:
            if isinstance(chip, dict):
                _merge_chip(rec, chip)

    # 2. Roster entries assigned to a WO-*
    for r in roster or []:
        if not isinstance(r, dict):
            continue
        wo_id = _extract_wo(r.get("work_order_id"))
        if not wo_id:
            continue
        r_task = str(r.get("task_summary") or "").strip()
        r_state = str(r.get("state") or "Working").strip()
        rec = _ensure_wo(
            wo_id,
            default_stage="Work Orders",
            default_title=r_task or f"Work Order {wo_id}",
            default_status=r_state,
        )
        _merge_title(rec, r_task)
        _merge_agent(rec, r.get("name"))
        _merge_status(rec, r_state)
        ts = str(r.get("updated_at") or "").strip()
        if ts and ts > rec["updated_at"]:
            rec["updated_at"] = ts
        if r_task and not rec["summary"]:
            rec["summary"] = r_task
        latest_env = r.get("latest_envelope")
        if isinstance(latest_env, dict):
            hv = latest_env.get("human_view")
            if isinstance(hv, dict):
                for chip in hv.get("provenance_chips") or []:
                    if isinstance(chip, dict):
                        _merge_chip(rec, chip)

    # 3. Events tail entries referencing a WO-*
    for ev in events_tail or []:
        if not isinstance(ev, dict):
            continue
        wo_id = _extract_wo(ev.get("work_order_id"))
        if not wo_id:
            continue
        ev_status_raw = str(ev.get("status") or ev.get("event") or "").strip().lower()
        if "gate" in ev_status_raw or "needs_you" in ev_status_raw:
            mapped_ev_status = "Needs You"
        elif (
            "fail" in ev_status_raw
            or "alert" in ev_status_raw
            or "error" in ev_status_raw
        ):
            mapped_ev_status = "Alert"
        elif "accepted" in ev_status_raw or ev_status_raw in (
            "completed",
            "pass",
            "done",
        ):
            mapped_ev_status = "Done"
        elif "wait" in ev_status_raw or "block" in ev_status_raw:
            mapped_ev_status = "Waiting"
        else:
            mapped_ev_status = "Working"
        st_label = str(ev.get("stage") or "Work Orders").strip()
        rec = _ensure_wo(
            wo_id,
            default_stage=st_label,
            default_title=f"{wo_id} Execution",
            default_status=mapped_ev_status,
        )
        if rec["stage"] == "Work Orders" and ev.get("stage"):
            rec["stage"] = str(ev["stage"]).strip()
        _merge_agent(rec, ev.get("agent"))
        _merge_status(rec, mapped_ev_status)
        ts = str(ev.get("timestamp_utc") or "").strip()
        if ts and ts > rec["updated_at"]:
            rec["updated_at"] = ts
        if not rec["summary"] and ev.get("event"):
            rec["summary"] = f"Latest event: {ev.get('event')}"
        _merge_chip(
            rec,
            {
                "label": wo_id,
                "kind": "work_order",
                "ref": wo_id,
                "sha256": str(ev.get("sha256") or ""),
                "agent": _clean_agent_name(ev.get("agent")),
                "artifact_path": ev.get("artifact_path"),
            },
        )
        if ev.get("artifact_path"):
            rel_art = str(ev["artifact_path"])
            _merge_chip(
                rec,
                {
                    "label": rel_art.split("/")[-1],
                    "kind": "artifact",
                    "ref": rel_art,
                    "sha256": str(ev.get("sha256") or ""),
                    "agent": _clean_agent_name(ev.get("agent")),
                    "artifact_path": rel_art,
                },
            )

    records = [wo_map[k] for k in wo_order]
    urgent_wo = [w for w in records if w["status"] in ("Needs You", "Alert")]
    urgent_wo.sort(
        key=lambda w: (
            0 if w["status"] == "Needs You" else 1,
            str(w.get("work_order_id") or ""),
        )
    )
    normal_wo = [w for w in records if w["status"] not in ("Needs You", "Alert")]
    normal_wo.sort(key=lambda w: str(w.get("updated_at") or ""), reverse=True)
    return urgent_wo + normal_wo


def _normalize_scion_decisions(
    scion_decisions_raw: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Normalizes raw Scion Hub decisions (`tab=pending` and `tab=made`) into snapshot schema."""
    empty: dict[str, Any] = {
        "supported": False,
        "counts": {"waiting_on_you": 0, "waiting_on_others": 0},
        "pending": [],
        "made": [],
    }
    if not isinstance(scion_decisions_raw, Mapping):
        return empty
    if scion_decisions_raw.get("supported") is False:
        return empty

    raw_counts = (
        scion_decisions_raw.get("counts")
        if isinstance(scion_decisions_raw.get("counts"), Mapping)
        else {}
    )
    waiting_on_you = int(
        raw_counts.get("waiting_on_you")
        if raw_counts.get("waiting_on_you") is not None
        else (raw_counts.get("waitingOnYou") or 0)
    )
    waiting_on_others = int(
        raw_counts.get("waiting_on_others")
        if raw_counts.get("waiting_on_others") is not None
        else (raw_counts.get("waitingOnOthers") or 0)
    )

    pending_out: list[dict[str, Any]] = []
    raw_prompts = scion_decisions_raw.get("pending_prompts")
    if raw_prompts is None:
        raw_prompts = scion_decisions_raw.get("prompts")
    if isinstance(raw_prompts, list):
        for prompt in raw_prompts:
            if not isinstance(prompt, Mapping):
                continue
            prompt_msg_id = str(
                prompt.get("promptMessageId") or prompt.get("prompt_message_id") or ""
            ).strip()
            asker_agent_id = str(
                prompt.get("askerAgentId") or prompt.get("asker_agent_id") or ""
            ).strip()
            asker_agent_name = str(
                prompt.get("askerAgentName") or prompt.get("asker_agent_name") or ""
            ).strip()
            created_at = str(
                prompt.get("createdAt") or prompt.get("created_at") or ""
            ).strip()
            conversation_label = str(
                prompt.get("conversationLabel")
                or prompt.get("conversation_label")
                or ""
            ).strip()
            p_waiting_on_you = bool(
                prompt.get("waitingOnYou")
                if "waitingOnYou" in prompt
                else prompt.get("waiting_on_you", False)
            )
            p_can_answer = bool(
                prompt.get("canAnswer")
                if "canAnswer" in prompt
                else prompt.get("can_answer", False)
            )
            p_disabled_reason = str(
                prompt.get("disabledReason") or prompt.get("disabled_reason") or ""
            ).strip()
            raw_wr = (
                prompt.get("waitingReasons")
                if "waitingReasons" in prompt
                else prompt.get("waiting_reasons")
            )
            if isinstance(raw_wr, list):
                p_waiting_reason = "; ".join(
                    str(x).strip() for x in raw_wr if str(x or "").strip()
                )
            else:
                p_waiting_reason = str(raw_wr or "").strip()

            raw_decs = prompt.get("decisions")
            if not isinstance(raw_decs, list):
                continue
            for dec in raw_decs:
                if not isinstance(dec, Mapping):
                    continue
                raw_choices = (
                    dec.get("choices") if isinstance(dec.get("choices"), list) else []
                )
                norm_choices: list[dict[str, str]] = []
                for c in raw_choices:
                    if not isinstance(c, Mapping):
                        continue
                    cid = str(c.get("id") or "").strip()
                    clabel = str(c.get("label") or cid).strip()
                    cdesc = str(c.get("description") or "").strip()
                    if cid or clabel:
                        norm_choices.append(
                            {"id": cid, "label": clabel, "description": cdesc}
                        )

                other_raw = dec.get("other")
                if isinstance(other_raw, Mapping):
                    other_enabled = bool(other_raw.get("enabled", True))
                    other_label = str(
                        other_raw.get("label") or ("Other" if other_enabled else "")
                    ).strip()
                    other_placeholder = str(other_raw.get("placeholder") or "").strip()
                elif isinstance(other_raw, bool):
                    other_enabled = other_raw
                    other_label = "Other" if other_enabled else ""
                    other_placeholder = ""
                else:
                    other_enabled = False
                    other_label = ""
                    other_placeholder = ""

                is_single_choice_signoff = len(norm_choices) == 1 and not other_enabled
                pending_out.append(
                    {
                        "row_id": str(
                            dec.get("rowId") or dec.get("row_id") or ""
                        ).strip(),
                        "message_id": str(
                            dec.get("messageId")
                            or dec.get("message_id")
                            or prompt_msg_id
                        ).strip(),
                        "key": str(dec.get("key") or "").strip(),
                        "ref": str(dec.get("ref") or "").strip(),
                        "version": int(dec.get("version") or 1),
                        "status": str(dec.get("status") or "pending").strip(),
                        "question": str(dec.get("question") or "").strip(),
                        "asker_agent_id": asker_agent_id,
                        "asker_agent_name": asker_agent_name,
                        "created_at": created_at,
                        "conversation_label": conversation_label,
                        "waiting_on_you": p_waiting_on_you,
                        "can_answer": p_can_answer,
                        "disabled_reason": p_disabled_reason,
                        "waiting_reason": p_waiting_reason,
                        "default_choice_id": str(
                            dec.get("defaultChoiceId")
                            or dec.get("default_choice_id")
                            or ""
                        ).strip(),
                        "choices": norm_choices,
                        "other_enabled": other_enabled,
                        "other_label": other_label,
                        "other_placeholder": other_placeholder,
                        "is_single_choice_signoff": is_single_choice_signoff,
                        "dismiss_available_at": str(
                            dec.get("dismissAvailableAt")
                            or dec.get("dismiss_available_at")
                            or ""
                        ).strip(),
                    }
                )

    made_out: list[dict[str, Any]] = []
    raw_made = scion_decisions_raw.get("made_entries")
    if raw_made is None:
        raw_made = scion_decisions_raw.get("entries")
    if isinstance(raw_made, list):
        for entry in raw_made:
            if not isinstance(entry, Mapping):
                continue
            dec_obj = (
                entry.get("decision")
                if isinstance(entry.get("decision"), Mapping)
                else {}
            )
            made_out.append(
                {
                    "answer_id": str(
                        entry.get("answerId") or entry.get("answer_id") or ""
                    ).strip(),
                    "row_id": str(
                        dec_obj.get("rowId")
                        or dec_obj.get("row_id")
                        or entry.get("rowId")
                        or entry.get("row_id")
                        or ""
                    ).strip(),
                    "prompt_message_id": str(
                        dec_obj.get("promptMessageId")
                        or dec_obj.get("prompt_message_id")
                        or entry.get("promptMessageId")
                        or entry.get("prompt_message_id")
                        or ""
                    ).strip(),
                    "ref": str(dec_obj.get("ref") or entry.get("ref") or "").strip(),
                    "question": str(
                        dec_obj.get("question") or entry.get("question") or ""
                    ).strip(),
                    "asker_agent_name": str(
                        dec_obj.get("askerAgentName")
                        or dec_obj.get("asker_agent_name")
                        or entry.get("askerAgentName")
                        or entry.get("asker_agent_name")
                        or ""
                    ).strip(),
                    "choice_id": str(
                        entry.get("choiceId") or entry.get("choice_id") or ""
                    ).strip(),
                    "label": str(entry.get("label") or "").strip(),
                    "other_text": str(
                        entry.get("otherText") or entry.get("other_text") or ""
                    ).strip(),
                    "matched_default": bool(
                        entry.get("matchedDefault")
                        if "matchedDefault" in entry
                        else entry.get("matched_default", False)
                    ),
                    "answered_by_name": str(
                        entry.get("answeredByName")
                        or entry.get("answered_by_name")
                        or ""
                    ).strip(),
                    "provenance": str(entry.get("provenance") or "").strip(),
                    "outcome": str(entry.get("outcome") or "").strip(),
                    "dismiss_reason": str(
                        entry.get("dismissReason") or entry.get("dismiss_reason") or ""
                    ).strip(),
                    "surface": str(entry.get("surface") or "").strip(),
                    "awaiting_confirmation": bool(
                        entry.get("awaitingConfirmation")
                        if "awaitingConfirmation" in entry
                        else entry.get("awaiting_confirmation", False)
                    ),
                    "at": str(entry.get("at") or "").strip(),
                }
            )

    return {
        "supported": True,
        "counts": {
            "waiting_on_you": waiting_on_you,
            "waiting_on_others": waiting_on_others,
        },
        "pending": pending_out,
        "made": made_out,
    }


_LIABILITY_HEADING_RE = re.compile(
    r"^##[ \t]+(L-\d+(?:\.\d+)?)[ \t]*(?:[:—\u2013-][ \t]*(.*))?$",
    re.MULTILINE,
)
_LIABILITY_FIELD_RE = re.compile(r"^\s*[-*]\s*\*\*([^*]+?)\*\*\s*:?\s*(.*)$")
_LIABILITY_KEY_MAP: dict[str, str] = {
    "liability": "liability",
    "source": "source",
    "affected series": "affected_series",
    "affected_series": "affected_series",
    "severity": "severity",
    "receiving role(s)": "receiving_roles",
    "receiving roles": "receiving_roles",
    "receiving role": "receiving_roles",
    "receiving_roles": "receiving_roles",
    "status": "status",
    "resolution": "resolution",
}
_CLOSED_LIABILITY_STATUSES: set[str] = {"mitigated", "closed", "resolved", "retired"}
_PROJECT_ROLE_RANK: dict[str, int] = {
    "project-owner": 3,
    "project-admin": 2,
    "project-member": 1,
}


def _parse_liability_tracker_md(
    md_text: str | None,
    dav_path: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministically parses `## L-NNN: Title` sections from `liability-tracker.md`."""
    if not isinstance(md_text, str) or not md_text.strip():
        return []
    matches = list(_LIABILITY_HEADING_RE.finditer(md_text))
    if not matches:
        # Also support concise bullet-list format:
        # `- **L-001 (TREX1 Toxicity):** Description. **Status:** Monitored/Avoided. Resolution...`
        # or `- **L-001: Title** — Description.`
        bullet_re = re.compile(
            r"(?m)^\s*[-*]\s+\*\*(L-\d+[A-Za-z0-9_-]*)(?:\s*\(([^)]+)\)|\s*[:\-—]\s*([^*]+?))?:?\*\*:?\s*(.+)$"
        )
        status_re = re.compile(r"\*\*Status:?\*\*:?\s*([^.\n]+)(?:\.\s*(.*))?$", re.I)
        sev_re = re.compile(r"\*\*Severity:?\*\*:?\s*([^.\n]+)", re.I)
        bullet_matches = list(bullet_re.finditer(md_text))
        if not bullet_matches:
            return []
        out_b: list[dict[str, Any]] = []
        for bm in bullet_matches:
            liab_id = bm.group(1).strip()
            title = (bm.group(2) or bm.group(3) or liab_id).strip().rstrip(":").strip()
            rest = bm.group(4).strip()
            status = "Open"
            resolution = ""
            liability_desc = rest
            sm = status_re.search(rest)
            if sm:
                liability_desc = rest[: sm.start()].strip().rstrip(".")
                status = sm.group(1).strip()
                resolution = (sm.group(2) or "").strip()
            severity = ""
            svm = sev_re.search(rest)
            if svm:
                severity = svm.group(1).strip()
            elif re.search(r"\b(severe|critical|escalat)", rest, re.I):
                severity = "High"
            elif re.search(r"\b(monitor|avoid|park)", rest, re.I):
                severity = "Monitor"
            out_b.append(
                {
                    "id": liab_id,
                    "title": title,
                    "liability": liability_desc,
                    "source": "",
                    "affected_series": "",
                    "severity": severity,
                    "receiving_roles": "",
                    "status": status,
                    "resolution": resolution,
                    "body_markdown": bm.group(0).strip(),
                    "dav_path": str(dav_path).strip() if dav_path else None,
                }
            )
        return out_b
    out: list[dict[str, Any]] = []
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(md_text)
        section = md_text[start:end].strip()
        liab_id = m.group(1).strip()
        title = str(m.group(2) or "").strip() or liab_id
        fields: dict[str, str] = {
            "liability": "",
            "source": "",
            "affected_series": "",
            "severity": "",
            "receiving_roles": "",
            "status": "",
            "resolution": "",
        }
        for ln in section.splitlines()[1:]:
            fm = _LIABILITY_FIELD_RE.match(ln)
            if not fm:
                continue
            raw_key = fm.group(1).strip().rstrip(":").strip().lower()
            mapped_key = _LIABILITY_KEY_MAP.get(raw_key)
            if mapped_key:
                fields[mapped_key] = fm.group(2).strip()
        if not fields["status"]:
            fields["status"] = "Open"
        out.append(
            {
                "id": liab_id,
                "title": title,
                "liability": fields["liability"],
                "source": fields["source"],
                "affected_series": fields["affected_series"],
                "severity": fields["severity"],
                "receiving_roles": fields["receiving_roles"],
                "status": fields["status"],
                "resolution": fields["resolution"],
                "body_markdown": section,
                "dav_path": str(dav_path).strip() if dav_path else None,
            }
        )
    return out


def _normalize_project_members_and_rbac(
    auth_me_raw: Mapping[str, Any] | None,
    project_members_raw: Mapping[str, Any] | None,
    admin_roles_raw: Any | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalizes Hub `/auth/me`, `/projects/{id}/members`, and `/admin/roles` into `rbac` & `project_members`."""
    me_src: dict[str, Any] = {}
    if isinstance(auth_me_raw, Mapping):
        user_sub = auth_me_raw.get("user")
        if isinstance(user_sub, Mapping):
            me_src.update(user_sub)
        for k, v in auth_me_raw.items():
            if k != "user" and v is not None:
                me_src[k] = v

    user_id = str(
        me_src.get("id") or me_src.get("userId") or me_src.get("user_id") or ""
    ).strip()
    email = str(me_src.get("email") or "").strip()
    display_name = str(
        me_src.get("displayName")
        or me_src.get("display_name")
        or me_src.get("name")
        or email
        or user_id
    ).strip()
    hub_role = str(me_src.get("role") or "unknown").strip().lower() or "unknown"
    is_admin = hub_role == "admin"

    # Normalize available project roles from GET /api/v1/admin/roles
    raw_roles_list: list[Any] = []
    if isinstance(admin_roles_raw, Mapping):
        cand = admin_roles_raw.get("roles")
        if not isinstance(cand, list):
            cand = admin_roles_raw.get("items")
        if isinstance(cand, list):
            raw_roles_list = cand
    elif isinstance(admin_roles_raw, list):
        raw_roles_list = admin_roles_raw

    available_roles: list[dict[str, Any]] = []
    for r in raw_roles_list:
        if not isinstance(r, Mapping):
            continue
        scope = str(r.get("scopeType") or r.get("scope_type") or "").strip().lower()
        if scope != "project":
            continue
        rid = str(r.get("id") or "").strip()
        rname = str(r.get("name") or "").strip()
        if not rid or not rname:
            continue
        available_roles.append(
            {
                "id": rid,
                "name": rname,
                "scope_type": "project",
                "display_name": str(
                    r.get("displayName") or r.get("display_name") or rname
                ).strip(),
            }
        )

    # Normalize project members from GET /api/v1/projects/{projectId}/members
    raw_items: list[Any] = []
    raw_caps: Mapping[str, Any] = {}
    total_count: int | None = None
    if isinstance(project_members_raw, Mapping):
        if isinstance(project_members_raw.get("items"), list):
            raw_items = project_members_raw["items"]
        if project_members_raw.get("totalCount") is not None:
            try:
                total_count = int(project_members_raw["totalCount"])
            except (TypeError, ValueError):
                total_count = None
        elif project_members_raw.get("total_count") is not None:
            try:
                total_count = int(project_members_raw["total_count"])
            except (TypeError, ValueError):
                total_count = None
        caps_cand = project_members_raw.get("_capabilities")
        if not isinstance(caps_cand, Mapping):
            caps_cand = project_members_raw.get("capabilities")
        if isinstance(caps_cand, Mapping):
            raw_caps = caps_cand
    elif isinstance(project_members_raw, list):
        raw_items = project_members_raw

    norm_items: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, Mapping):
            continue
        p_id = str(it.get("principalId") or it.get("principal_id") or "").strip()
        norm_items.append(
            {
                "binding_id": str(it.get("id") or it.get("binding_id") or "").strip(),
                "principal_id": p_id,
                "principal_type": str(
                    it.get("principalType") or it.get("principal_type") or "user"
                ).strip()
                or "user",
                "display_name": str(
                    it.get("principalDisplayName") or it.get("display_name") or p_id
                ).strip(),
                "role_name": str(
                    it.get("roleName") or it.get("role_name") or ""
                ).strip(),
                "role_definition_id": str(
                    it.get("roleDefinitionId") or it.get("role_definition_id") or ""
                ).strip(),
                "source": str(it.get("source") or "").strip(),
                "created_at": str(
                    it.get("createdAt") or it.get("created_at") or ""
                ).strip(),
            }
        )

    def _cap_bool(camel: str, snake: str) -> bool:
        if camel in raw_caps and raw_caps.get(camel) is not None:
            return bool(raw_caps.get(camel))
        return bool(raw_caps.get(snake, False))

    capabilities: dict[str, Any] = {
        "can_manage_members": _cap_bool("canManageMembers", "can_manage_members"),
        "can_manage_admins": _cap_bool("canManageAdmins", "can_manage_admins"),
        "can_manage_owners": _cap_bool("canManageOwners", "can_manage_owners"),
        "can_transfer": _cap_bool("canTransfer", "can_transfer"),
        "actions": [
            str(a).strip()
            for a in (raw_caps.get("actions") or [])
            if str(a or "").strip()
        ],
    }

    # Derive caller's project_role by matching user_id or email
    caller_ids = {v.lower() for v in (user_id, email) if v}
    project_role: str | None = None
    best_rank = -1
    if caller_ids:
        for it in norm_items:
            pid_l = str(it.get("principal_id") or "").strip().lower()
            if pid_l and pid_l in caller_ids:
                rname = str(it.get("role_name") or "").strip()
                rank = _PROJECT_ROLE_RANK.get(rname.lower(), 0)
                if rname and rank > best_rank:
                    best_rank = rank
                    project_role = rname

    proj_role_l = (project_role or "").lower()
    can_kickoff_campaign = is_admin  # strictly hub_role == "admin"
    can_manage_members = bool(
        is_admin
        or capabilities["can_manage_members"]
        or proj_role_l in ("project-owner", "project-admin")
    )
    can_manage_admins = bool(
        is_admin or capabilities["can_manage_admins"] or proj_role_l == "project-owner"
    )
    can_manage_owners = bool(
        is_admin or capabilities["can_manage_owners"] or proj_role_l == "project-owner"
    )

    rbac: dict[str, Any] = {
        "user_id": user_id,
        "email": email,
        "display_name": display_name,
        "hub_role": hub_role,
        "project_role": project_role,
        "is_admin": is_admin,
        "can_kickoff_campaign": can_kickoff_campaign,
        "can_manage_members": can_manage_members,
        "can_manage_admins": can_manage_admins,
        "can_manage_owners": can_manage_owners,
    }
    project_members: dict[str, Any] = {
        "total_count": total_count if total_count is not None else len(norm_items),
        "capabilities": capabilities,
        "available_roles": available_roles,
        "items": norm_items,
    }
    return rbac, project_members


def build_mission_control_snapshot(
    *,
    projects: Sequence[dict[str, Any]],
    selected_project_id: str | None,
    program_slug: str | None,
    agents: Sequence[dict[str, Any]],
    messages: Sequence[dict[str, Any]],
    events_ndjson_lines: Sequence[str],
    findings: Sequence[dict[str, Any]] | None = None,
    rtt_ms: float | None = None,
    hub_url: str | None = None,
    economics: dict[str, Any] | None = None,
    staged_drafts: list[dict[str, Any]] | None = None,
    tri_card_summary: dict[str, Any] | None = None,
    operating_plan: dict[str, Any] | None = None,
    agent_hierarchy: list[dict[str, Any]] | None = None,
    team_pod: list[dict[str, Any]] | None = None,
    wet_lab_gate: dict[str, Any] | None = None,
    bench_artifacts: dict[str, Any] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    experiment_sop: dict[str, Any] | None = None,
    decision_log: list[dict[str, Any]] | None = None,
    work_orders: list[dict[str, Any]] | None = None,
    work_order_docs: Sequence[dict[str, Any]] | None = None,
    collaboration: dict[str, Any] | None = None,
    scion_decisions_raw: Mapping[str, Any] | None = None,
    liabilities_md: str | None = None,
    liabilities_dav_path: str | None = None,
    liabilities: Sequence[dict[str, Any]] | None = None,
    auth_me_raw: Mapping[str, Any] | None = None,
    project_members_raw: Mapping[str, Any] | None = None,
    admin_roles_raw: Any | None = None,
) -> dict[str, Any]:
    """Builds the unified Hybrid B + C Mission Control state model (`oase.mission-control-snapshot.v1`)."""
    norm_projects: list[dict[str, Any]] = []
    selected_project_name: str | None = None
    for p in projects or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("project_id") or "").strip()
        if not pid:
            continue
        pslug = str(p.get("slug") or "").strip()
        pname = str(p.get("name") or pslug or pid).strip()
        norm_projects.append({"id": pid, "slug": pslug or pname, "name": pname})
        if selected_project_id and pid == selected_project_id:
            selected_project_name = pname

    events_tail = _parse_events_ndjson_lines(events_ndjson_lines or [])
    events_corpus = _events_to_corpus(events_tail)
    known_events_arg = (events_corpus,) if events_corpus else None

    known_agent_names: set[str] = set()
    for ag in agents or []:
        if isinstance(ag, dict):
            for k in ("name", "slug", "id"):
                v = str(ag.get(k) or "").strip()
                if v:
                    known_agent_names.add(_clean_agent_name(v))

    envelopes: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if msg.get("schema") == OASE_SURFACE_ENVELOPE_SCHEMA and isinstance(
            msg.get("verbatim_raw"), str
        ):
            env_copy = json.loads(json.dumps(msg))
            sanitize_human_view(
                env_copy,
                known_agents=known_agent_names if known_agent_names else None,
                known_events=known_events_arg,
                expected_project_id=selected_project_id,
                expected_program_slug=program_slug,
            )
            envelopes.append(env_copy)
            continue
        raw_body = str(
            msg.get("msg")
            if msg.get("msg") is not None
            else (msg.get("verbatim_raw") or "")
        )
        if not raw_body.strip():
            continue
        sender = _clean_agent_name(
            msg.get("sender") or msg.get("agent") or "unknown-agent"
        )
        sev = str(msg.get("severity") or "").strip().upper() or _infer_message_severity(
            raw_body, str(msg.get("type") or "")
        )
        env_item = build_oase_surface_envelope(
            agent=sender,
            verbatim_raw=raw_body,
            severity=sev,
            work_order_id=str(msg.get("work_order_id") or "").strip() or None,
            project_id=selected_project_id,
            program_slug=program_slug,
            timestamp_utc=str(
                msg.get("createdAt") or msg.get("timestamp_utc") or ""
            ).strip()
            or None,
        )
        if msg.get("id"):
            env_item["message_id"] = str(msg["id"])
        sanitize_human_view(
            env_item,
            known_agents=known_agent_names if known_agent_names else None,
            known_events=known_events_arg,
            expected_project_id=selected_project_id,
            expected_program_slug=program_slug,
        )
        envelopes.append(env_item)

    envelopes.sort(key=lambda e: str(e.get("timestamp_utc") or ""), reverse=True)

    latest_env_by_agent: dict[str, dict[str, Any]] = {}
    for env_item in envelopes:
        ag_key = _clean_agent_name(env_item.get("agent")).lower()
        if ag_key not in latest_env_by_agent:
            latest_env_by_agent[ag_key] = env_item

    latest_wo_by_agent: dict[str, str] = {}
    for ev in reversed(events_tail):
        ev_ag = _clean_agent_name(ev.get("agent")).lower()
        ev_wo = ev.get("work_order_id")
        if ev_ag and ev_wo and ev_ag not in latest_wo_by_agent:
            latest_wo_by_agent[ev_ag] = str(ev_wo)

    roster: list[dict[str, Any]] = []
    for ag in agents or []:
        if not isinstance(ag, dict):
            continue
        ag_name = _clean_agent_name(
            ag.get("name") or ag.get("slug") or ag.get("id") or "agent"
        )
        ag_id = str(ag.get("id") or ag_name).strip()
        ag_key = ag_name.lower()
        latest_env = latest_env_by_agent.get(ag_key)
        mapped_state = _map_runtime_agent_state(ag, latest_env)

        raw_activity = str(ag.get("activity") or "").strip()
        status_message = str(
            ag.get("message")
            or ag.get("statusMessage")
            or ag.get("status_message")
            or ag.get("waitingReason")
            or ag.get("waiting_reason")
            or ag.get("blockedReason")
            or ag.get("blocked_reason")
            or ""
        ).strip()
        error_detail = str(
            ag.get("error")
            or ag.get("lastError")
            or ag.get("last_error")
            or ag.get("alert_message")
            or ""
        ).strip()
        hub_task_summary = str(
            ag.get("taskSummary") or ag.get("task_summary") or ""
        ).strip()
        applied_cfg = (
            ag.get("appliedConfig") if isinstance(ag.get("appliedConfig"), dict) else {}
        )
        assigned_task = str(ag.get("task") or applied_cfg.get("task") or "").strip()
        container_status = str(
            ag.get("containerStatus") or ag.get("container_status") or ""
        ).strip()
        started_at = str(ag.get("startedAt") or ag.get("started_at") or "").strip()
        env_headline = (
            str((latest_env.get("human_view") or {}).get("headline") or "").strip()
            if isinstance(latest_env, dict)
            else ""
        )

        if mapped_state in ("Waiting", "Alert", "Needs You"):
            task_text = (
                status_message
                or error_detail
                or hub_task_summary
                or env_headline
                or raw_activity
                or str(ag.get("template") or "").strip()
            )
        else:
            task_text = (
                hub_task_summary
                or status_message
                or env_headline
                or raw_activity
                or assigned_task
                or str(ag.get("template") or "").strip()
            )
        if len(task_text) > 200:
            task_text = task_text[:197].rstrip() + "..."

        waiting_reason = ""
        if mapped_state in ("Waiting", "Alert", "Needs You"):
            waiting_reason = (
                status_message
                or error_detail
                or env_headline
                or (
                    hub_task_summary
                    if hub_task_summary.lower()
                    not in ("", "blocked", "waiting", "idle")
                    else ""
                )
            )

        wo_scan_text = " ".join(
            x for x in (status_message, hub_task_summary, task_text, assigned_task) if x
        )
        wo_match = _WO_RE.search(wo_scan_text)
        ag_wo = (
            str(ag.get("work_order_id") or "").strip()
            or (wo_match.group(1) if wo_match else "")
            or (str(latest_env.get("work_order_id") or "") if latest_env else "")
            or latest_wo_by_agent.get(ag_key, "")
            or None
        )
        phase_str = str(
            ag.get("phase") or ag.get("status") or ag.get("state") or "unknown"
        ).strip()
        updated_at = str(
            ag.get("updatedAt")
            or ag.get("updated_at")
            or ag.get("lastSeenAt")
            or (latest_env.get("timestamp_utc") if latest_env else "")
            or started_at
            or ""
        ).strip()

        roster.append(
            {
                "id": ag_id,
                "name": ag_name,
                "template": str(ag.get("template") or "").strip() or None,
                "state": mapped_state,
                "work_order_id": ag_wo,
                "task_summary": task_text or "Awaiting assignment",
                "activity": raw_activity or None,
                "status_message": status_message or None,
                "waiting_reason": waiting_reason or None,
                "error": error_detail or None,
                "last_task_summary": hub_task_summary or None,
                "container_status": container_status or None,
                "started_at": started_at or None,
                "assigned_task": (
                    (assigned_task[:260].rstrip() + "...")
                    if len(assigned_task) > 260
                    else (assigned_task or None)
                ),
                "phase": phase_str,
                "updated_at": updated_at,
                "latest_envelope": latest_env,
            }
        )

    scion_decisions = _normalize_scion_decisions(scion_decisions_raw)
    scion_signoffs_pending = len(scion_decisions["pending"])

    if liabilities is not None:
        parsed_liabilities = [
            json.loads(json.dumps(x)) for x in liabilities if isinstance(x, dict)
        ]
    elif liabilities_md:
        parsed_liabilities = _parse_liability_tracker_md(
            liabilities_md, liabilities_dav_path
        )
    else:
        parsed_liabilities = []

    liabilities_open = sum(
        1
        for li in parsed_liabilities
        if str(li.get("status") or "Open").strip().lower()
        not in _CLOSED_LIABILITY_STATUSES
    )
    rbac, project_members = _normalize_project_members_and_rbac(
        auth_me_raw,
        project_members_raw,
        admin_roles_raw,
    )

    summary_counts = {
        "needs_you": sum(1 for r in roster if r["state"] == "Needs You")
        + scion_signoffs_pending,
        "scion_signoffs_pending": scion_signoffs_pending,
        "working": sum(1 for r in roster if r["state"] == "Working"),
        "waiting": sum(1 for r in roster if r["state"] == "Waiting"),
        "done": sum(1 for r in roster if r["state"] == "Done"),
        "alert": sum(1 for r in roster if r["state"] == "Alert"),
        "total_agents": len(roster),
        "liabilities": len(parsed_liabilities),
        "liabilities_open": liabilities_open,
    }

    attention_queue: list[dict[str, Any]] = [
        env_item
        for env_item in envelopes
        if env_item.get("state") in ("Needs You", "Alert")
        or env_item.get("severity") in ("GATE_REQUIRED", "ALERT")
    ]
    for aq in attention_queue:
        aq["auto_expand_verbatim"] = True

    # Proposal C: Build stage / work-order grouped Scientific Storyline
    milestones_map: dict[str, dict[str, Any]] = {}
    milestone_order: list[str] = []

    def _ensure_milestone(
        key: str, *, default_stage: str, wo_id: str | None, default_title: str
    ) -> dict[str, Any]:
        if key not in milestones_map:
            milestone_order.append(key)
            milestones_map[key] = {
                "milestone_id": f"ms-{re.sub(r'[^A-Za-z0-9_-]+', '-', key).strip('-') or 'item'}",
                "stage": default_stage,
                "work_order_id": wo_id,
                "title": default_title,
                "status": "Working",
                "updated_at": "",
                "summary": "",
                "agents": [],
                "provenance_chips": [],
                "envelopes": [],
            }
        return milestones_map[key]

    def _add_chip(ms: dict[str, Any], chip: dict[str, Any]) -> None:
        existing_keys = {
            (c.get("kind"), c.get("ref"), c.get("artifact_path"))
            for c in ms["provenance_chips"]
        }
        ck = (chip.get("kind"), chip.get("ref"), chip.get("artifact_path"))
        if ck not in existing_keys:
            ms["provenance_chips"].append(chip)

    def _add_agent(ms: dict[str, Any], ag_name: str | None) -> None:
        if not ag_name:
            return
        cleaned = _clean_agent_name(ag_name)
        if cleaned and cleaned not in ms["agents"]:
            ms["agents"].append(cleaned)

    # 1. Seed storyline from structured findings (if supplied)
    for f_item in findings or []:
        if not isinstance(f_item, dict):
            continue
        wo_raw = str(f_item.get("work_order_id") or "").strip()
        wo_key = _base_wo(wo_raw) or "findings"
        st_label = str(f_item.get("stage") or "Validated Finding").strip()
        dq = str(
            f_item.get("decision_question")
            or f_item.get("title")
            or f"Work Order {wo_key}"
        ).strip()
        ms = _ensure_milestone(
            wo_key, default_stage=st_label, wo_id=wo_raw or None, default_title=dq
        )
        ms["title"] = dq
        f_state = str(f_item.get("state") or "").lower()
        if "accepted" in f_state or f_state == "pass":
            ms["status"] = "Done"
        _add_agent(ms, f_item.get("requested_role") or f_item.get("agent"))
        prov = (
            f_item.get("provenance")
            if isinstance(f_item.get("provenance"), dict)
            else {}
        )
        acc_at = str(prov.get("accepted_at") or f_item.get("updated_at") or "")
        if acc_at and acc_at > ms["updated_at"]:
            ms["updated_at"] = acc_at
        ctx_sha = str(
            prov.get("context_sha256")
            or compute_verbatim_sha256(json.dumps(f_item, sort_keys=True))
        )
        for path_key in ("work_order_path", "run_record_path"):
            p_val = str(prov.get(path_key) or "").strip()
            if p_val:
                rel_p = _normalize_dav_rel_path(p_val)
                _add_chip(
                    ms,
                    {
                        "label": rel_p.split("/")[-1],
                        "kind": "artifact",
                        "ref": p_val,
                        "sha256": ctx_sha,
                        "agent": _clean_agent_name(
                            f_item.get("requested_role") or "finding-validator"
                        ),
                        "artifact_path": rel_p,
                    },
                )

    # 2. Fold events_tail into storyline milestones
    for ev in events_tail:
        wo_raw = ev.get("work_order_id")
        st_raw = ev.get("stage") or ("Work Orders" if wo_raw else "Control Plane")
        key = _base_wo(wo_raw) or f"stage:{st_raw}"
        default_title = f"{wo_raw} Execution" if wo_raw else f"{st_raw} Activity"
        ms = _ensure_milestone(
            key, default_stage=str(st_raw), wo_id=wo_raw, default_title=default_title
        )
        _add_agent(ms, ev.get("agent"))
        ts = str(ev.get("timestamp_utc") or "")
        if ts and ts > ms["updated_at"]:
            ms["updated_at"] = ts
        if not ms["summary"]:
            ms["summary"] = f"Latest event: {ev.get('event')}"
        ev_status = str(ev.get("status") or ev.get("event") or "").lower()
        if "accepted" in ev_status or ev_status in ("completed", "pass", "done"):
            if ms["status"] not in ("Needs You", "Alert"):
                ms["status"] = "Done"
        elif "fail" in ev_status or "alert" in ev_status or "error" in ev_status:
            ms["status"] = "Alert"
        if wo_raw:
            _add_chip(
                ms,
                {
                    "label": str(wo_raw),
                    "kind": "work_order",
                    "ref": str(wo_raw),
                    "sha256": str(ev.get("sha256") or ""),
                    "agent": _clean_agent_name(ev.get("agent")),
                    "artifact_path": ev.get("artifact_path"),
                },
            )
        if ev.get("artifact_path"):
            rel_art = str(ev["artifact_path"])
            _add_chip(
                ms,
                {
                    "label": rel_art.split("/")[-1],
                    "kind": "artifact",
                    "ref": rel_art,
                    "sha256": str(ev.get("sha256") or ""),
                    "agent": _clean_agent_name(ev.get("agent")),
                    "artifact_path": rel_art,
                },
            )

    # 3. Fold verified surface envelopes into storyline milestones
    for env_item in reversed(envelopes):
        wo_raw = env_item.get("work_order_id")
        m_st = _STAGE_RE.search(str(env_item.get("verbatim_raw") or ""))
        st_raw = (
            m_st.group(1)
            if m_st
            else ("Work Orders" if wo_raw else "Program Communications")
        )
        decs = env_item.get("human_view", {}).get("decision_ids") or []
        key = _base_wo(wo_raw) or (decs[0] if decs else f"comm:{env_item.get('agent')}")
        headline = str(env_item.get("human_view", {}).get("headline") or key)
        ms = _ensure_milestone(
            key, default_stage=st_raw, wo_id=wo_raw, default_title=headline
        )
        ms["title"] = headline
        ms["summary"] = headline
        _add_agent(ms, env_item.get("agent"))
        ts = str(env_item.get("timestamp_utc") or "")
        if ts and ts >= ms["updated_at"]:
            ms["updated_at"] = ts
        env_state = str(env_item.get("state") or "Working")
        if env_state == "Needs You":
            ms["status"] = "Needs You"
        elif env_state == "Alert" and ms["status"] != "Needs You":
            ms["status"] = "Alert"
        elif env_state == "Done" and ms["status"] not in ("Needs You", "Alert"):
            ms["status"] = "Done"
        ms["envelopes"].insert(0, env_item)
        for chip in env_item.get("human_view", {}).get("provenance_chips") or []:
            if isinstance(chip, dict):
                _add_chip(ms, dict(chip))

    storyline = [milestones_map[k] for k in milestone_order]
    storyline.sort(
        key=lambda m: (
            0 if m["status"] == "Needs You" else (1 if m["status"] == "Alert" else 2),
            "" if not m["updated_at"] else m["updated_at"],
        )
    )
    # Within non-urgent group, show newest updated_at first
    urgent = [m for m in storyline if m["status"] in ("Needs You", "Alert")]
    normal = [m for m in storyline if m["status"] not in ("Needs You", "Alert")]
    normal.sort(key=lambda m: str(m.get("updated_at") or ""), reverse=True)
    storyline = urgent + normal

    verified_count = sum(
        1 for e in envelopes if e.get("verification", {}).get("status") == "VERIFIED"
    )
    unverified_count = len(envelopes) - verified_count
    checked_sum = sum(
        int(e.get("verification", {}).get("checked_items") or 0) for e in envelopes
    )
    unverified_items_sum = sum(
        len(e.get("verification", {}).get("unverified_items") or []) for e in envelopes
    )

    verified_tri = _verify_tri_card_summary(
        tri_card_summary,
        known_agents=known_agent_names if known_agent_names else None,
        known_events=events_tail,
    )

    resolved_decision_log = [
        json.loads(json.dumps(d)) for d in (decision_log or []) if isinstance(d, dict)
    ]
    if work_orders is not None:
        resolved_work_orders = [
            json.loads(json.dumps(w)) for w in work_orders if isinstance(w, dict)
        ]
    else:
        resolved_work_orders = _synthesize_work_orders_from_campaign(
            storyline=storyline,
            roster=roster,
            events_tail=events_tail,
            work_order_docs=work_order_docs,
        )

    wo_lookup: dict[str, dict[str, Any]] = {}
    for w_item in resolved_work_orders:
        wid = str(w_item.get("work_order_id") or "").strip()
        if wid:
            wo_lookup[wid.upper()] = w_item
            bw = _base_wo(wid)
            if bw:
                wo_lookup.setdefault(bw.upper(), w_item)
    for r_item in roster:
        r_wo = str(r_item.get("work_order_id") or "").strip()
        if r_wo:
            matched_wo = wo_lookup.get(r_wo.upper()) or wo_lookup.get(
                (_base_wo(r_wo) or "").upper()
            )
            if matched_wo:
                w_title = str(
                    matched_wo.get("decision_question") or matched_wo.get("title") or ""
                ).strip()
                if w_title and not _is_generic_wo_title(w_title):
                    r_item["work_order_title"] = w_title
                w_stage = str(matched_wo.get("stage") or "").strip()
                if w_stage:
                    r_item["work_order_stage"] = w_stage

    return {
        "schema": OASE_MISSION_CONTROL_SNAPSHOT_SCHEMA,
        "capability_state": "LIVE_OPERATIONAL",
        "generated_at_utc": _now_utc_iso(),
        "hub_url": hub_url,
        "rtt_ms": round(float(rtt_ms), 2) if rtt_ms is not None else None,
        "projects": norm_projects,
        "selected_project_id": selected_project_id,
        "selected_project_name": selected_project_name or selected_project_id,
        "program_slug": program_slug,
        "summary_counts": summary_counts,
        "sanitize_summary": {
            "total_envelopes": len(envelopes),
            "verified_envelopes": verified_count,
            "unverified_envelopes": unverified_count,
            "checked_items": checked_sum,
            "unverified_items": unverified_items_sum,
        },
        "attention_queue": attention_queue,
        "roster": roster,
        "storyline": storyline,
        "events_tail": events_tail,
        "decision_log": resolved_decision_log,
        "work_orders": resolved_work_orders,
        "economics": json.loads(json.dumps(economics))
        if isinstance(economics, dict)
        else None,
        "staged_drafts": [
            json.loads(json.dumps(d))
            for d in (staged_drafts or [])
            if isinstance(d, dict)
        ],
        "tri_card_summary": verified_tri,
        "operating_plan": json.loads(json.dumps(operating_plan))
        if isinstance(operating_plan, dict)
        else None,
        "agent_hierarchy": [
            json.loads(json.dumps(n))
            for n in (agent_hierarchy or [])
            if isinstance(n, dict)
        ],
        "team_pod": [
            json.loads(json.dumps(m)) for m in (team_pod or []) if isinstance(m, dict)
        ],
        "wet_lab_gate": json.loads(json.dumps(wet_lab_gate))
        if isinstance(wet_lab_gate, dict)
        else None,
        "bench_artifacts": json.loads(json.dumps(bench_artifacts))
        if isinstance(bench_artifacts, dict)
        else None,
        "artifacts": [
            json.loads(json.dumps(a)) for a in (artifacts or []) if isinstance(a, dict)
        ],
        "experiment_sop": json.loads(json.dumps(experiment_sop))
        if isinstance(experiment_sop, dict)
        else None,
        "scion_decisions": scion_decisions,
        "liabilities": parsed_liabilities,
        "rbac": rbac,
        "project_members": project_members,
        "collaboration": json.loads(json.dumps(collaboration))
        if isinstance(collaboration, dict)
        else {
            "peer_reviews": [],
            "cosign_gates": {},
            "cosign_records": [],
            "handoffs": [],
            "open_handoffs_count": 0,
            "notes": [],
            "wetlab_submissions": [],
            "audit_trail": [],
            "scientists": [],
        },
    }


__all__ = [
    "build_mission_control_snapshot",
]
