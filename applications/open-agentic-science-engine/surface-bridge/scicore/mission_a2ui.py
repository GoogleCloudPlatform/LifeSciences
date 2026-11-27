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

"""A2UI v0.9 Mission Control payload builder and static SEP-1865 MCP App HTML loader."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

_MISSION_CONTROL_HTML_PATH = (
    Path(__file__).resolve().parent / "assets" / "mission_control.html"
)


def build_a2ui_v09_mission_control(
    snapshot: dict[str, Any],
    *,
    surface_id: str = "oase-mission-control",
) -> list[dict[str, Any]]:
    """Emits native A2UI v0.9 JSONL message dicts (`createSurface`, `updateComponents`, `updateDataModel`).

    Compatible with Gemini Enterprise / ADK rendering (`skip_summarization = True`), enforcing
    `readonly: True` `MaterialInput` components for every gate parameter alongside signed
    `MaterialButton` gate actions.
    """
    if not isinstance(snapshot, dict):
        raise TypeError(f"`snapshot` must be dict, got {type(snapshot).__name__}")

    proj_label = str(
        snapshot.get("selected_project_name")
        or snapshot.get("selected_project_id")
        or "Unselected Campaign"
    )
    prog_label = str(snapshot.get("program_slug") or "")
    title_str = f"oase Mission Control — {proj_label}" + (
        f" ({prog_label})" if prog_label else ""
    )

    components: list[dict[str, Any]] = []
    canvas_children: list[str] = ["summary-card"]

    counts = snapshot.get("summary_counts") or {}
    san = snapshot.get("sanitize_summary") or {}
    work_orders = [
        w for w in (snapshot.get("work_orders") or []) if isinstance(w, dict)
    ]
    decision_log = [
        d for d in (snapshot.get("decision_log") or []) if isinstance(d, dict)
    ]
    components.append(
        {
            "id": "summary-card",
            "component": "MaterialCard",
            "type": "MaterialCard",
            "title": title_str,
            "subtitle": (
                f"Needs You: {counts.get('needs_you', 0)} | Working: {counts.get('working', 0)} | "
                f"Waiting: {counts.get('waiting', 0)} | Done: {counts.get('done', 0)} | "
                f"Alert: {counts.get('alert', 0)} | WOs: {len(work_orders)} | Decisions: {len(decision_log)} | "
                f"sanitizeView: {san.get('verified_envelopes', 0)}/{san.get('total_envelopes', 0)} verified"
            ),
            "refreshAction": {
                "name": "oase_mission_snapshot",
                "context": {
                    "project_id": snapshot.get("selected_project_id"),
                    "program_slug": snapshot.get("program_slug"),
                },
            },
            "children": [],
        }
    )

    wet_lab_gate = snapshot.get("wet_lab_gate")
    if isinstance(wet_lab_gate, dict) and bool(
        wet_lab_gate.get("wet_lab_gate_reached")
    ):
        canvas_children.append("wet-lab-gate-banner")
        components.append(
            {
                "id": "wet-lab-gate-banner",
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": "Wet-Lab Gate Reached — Autonomous Compute Paused",
                "subtitle": str(
                    wet_lab_gate.get("reason")
                    or "Autonomous compute paused pending wet-lab validation."
                ),
                "children": [],
            }
        )

    tri_card = snapshot.get("tri_card_summary")
    if isinstance(tri_card, dict):
        res_block = tri_card.get("results")
        if isinstance(res_block, dict):
            res_sub = str(
                res_block.get("headline")
                or res_block.get("summary")
                or "; ".join(str(b) for b in (res_block.get("bullets") or [])[:3])
                or "Latest experimental and computational results."
            )
        else:
            res_sub = str(res_block or "Latest experimental and computational results.")
        canvas_children.append("tri-card-results")
        components.append(
            {
                "id": "tri-card-results",
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": "Results",
                "subtitle": res_sub,
                "children": [],
            }
        )

        ai_block = tri_card.get("analysis_ai")
        if isinstance(ai_block, dict):
            ai_ver = (ai_block.get("verification") or {}).get(
                "status"
            ) or "NOT_ASSESSED"
            ai_sub = str(
                ai_block.get("headline")
                or ai_block.get("summary")
                or ai_block.get("text")
                or "AI-distilled scientific interpretation."
            )
            ai_verbatim = str(ai_block.get("verbatim_raw") or "")
        else:
            ai_ver = "NOT_ASSESSED"
            ai_sub = str(ai_block or "AI-distilled scientific interpretation.")
            ai_verbatim = ""
        canvas_children.append("tri-card-analysis-ai")
        ai_card_comp: dict[str, Any] = {
            "id": "tri-card-analysis-ai",
            "component": "MaterialCard",
            "type": "MaterialCard",
            "title": "Analysis (AI)",
            "subtitle": f"[{ai_ver}] {ai_sub}",
            "children": [],
        }
        if ai_verbatim:
            ai_card_comp["verbatimText"] = ai_verbatim
        components.append(ai_card_comp)

        dec_block = tri_card.get("decisions_needed")
        if isinstance(dec_block, dict):
            dec_sub = str(
                dec_block.get("headline")
                or dec_block.get("summary")
                or dec_block.get("prompt")
                or "Sponsor review and gate action required."
            )
            dec_stage_id = str(dec_block.get("stage_id") or "")
            dec_wo_id = str(dec_block.get("work_order_id") or "")
        elif isinstance(dec_block, list):
            dec_sub = (
                "; ".join(
                    str(x.get("title") or x.get("summary") or x)
                    if isinstance(x, dict)
                    else str(x)
                    for x in dec_block[:3]
                )
                or "Sponsor review and gate action required."
            )
            dec_stage_id = ""
            dec_wo_id = ""
        else:
            dec_sub = str(dec_block or "Sponsor review and gate action required.")
            dec_stage_id = ""
            dec_wo_id = ""

        tri_dec_btn_ids: list[str] = []
        for btn_id, btn_label, act_name, extra_ctx in (
            (
                "tri-dec-btn-approve-advance",
                "Approve & Advance Gate",
                "approve_advance_gate",
                {
                    "decision": "APPROVE",
                    "stage_id": dec_stage_id or None,
                    "work_order_id": dec_wo_id or None,
                },
            ),
            (
                "tri-dec-btn-request-revision",
                "Request Revision",
                "request_revision",
                {
                    "decision": "REVISE",
                    "stage_id": dec_stage_id or None,
                    "work_order_id": dec_wo_id or None,
                },
            ),
            (
                "tri-dec-btn-ask-lead",
                "Ask Science Program Lead",
                "ask_science_lead",
                {"agent": "science-program-lead", "stage_id": dec_stage_id or None},
            ),
        ):
            tri_dec_btn_ids.append(btn_id)
            ctx_map: dict[str, Any] = {
                "action": act_name,
                "project_id": snapshot.get("selected_project_id"),
                "program_slug": snapshot.get("program_slug"),
            }
            for k, v in extra_ctx.items():
                if v is not None:
                    ctx_map[k] = v
            components.append(
                {
                    "id": btn_id,
                    "component": "MaterialButton",
                    "type": "MaterialButton",
                    "label": btn_label,
                    "action": {
                        "name": "oase_mission_action",
                        "context": ctx_map,
                    },
                }
            )
        canvas_children.append("tri-card-decisions-needed")
        components.append(
            {
                "id": "tri-card-decisions-needed",
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": "Decisions Needed",
                "subtitle": dec_sub,
                "children": tri_dec_btn_ids,
            }
        )

    attention_queue = snapshot.get("attention_queue") or []
    for idx, aq in enumerate(attention_queue):
        if not isinstance(aq, dict):
            continue
        card_id = f"gate-card-{idx}"
        canvas_children.append(card_id)
        child_ids: list[str] = []

        gate_fields = list((aq.get("human_view") or {}).get("gate_fields") or [])
        if not gate_fields:
            gate_fields = [
                {
                    "key": "agent",
                    "label": "Reporting Agent",
                    "value": str(aq.get("agent") or ""),
                    "readonly": True,
                },
                {
                    "key": "work_order_id",
                    "label": "Work Order ID",
                    "value": str(aq.get("work_order_id") or "UNSPECIFIED"),
                    "readonly": True,
                },
                {
                    "key": "sha256_verbatim",
                    "label": "Verbatim SHA-256",
                    "value": str(aq.get("sha256_verbatim") or ""),
                    "readonly": True,
                },
            ]

        for f_idx, gf in enumerate(gate_fields):
            inp_id = f"{card_id}-input-{f_idx}"
            child_ids.append(inp_id)
            components.append(
                {
                    "id": inp_id,
                    "component": "MaterialInput",
                    "type": "MaterialInput",
                    "label": str(gf.get("label") or gf.get("key") or "Parameter"),
                    "name": str(gf.get("key") or f"param_{f_idx}"),
                    "value": str(
                        gf.get("value") if gf.get("value") is not None else ""
                    ),
                    "readonly": True,
                    "props": {
                        "label": str(gf.get("label") or gf.get("key") or "Parameter"),
                        "value": str(
                            gf.get("value") if gf.get("value") is not None else ""
                        ),
                        "readonly": True,
                    },
                }
            )

        for decision_code, btn_label in (
            ("APPROVE", "Approve Gate"),
            ("REVISE", "Request Revision"),
            ("DEFER", "Defer Decision"),
        ):
            btn_id = f"{card_id}-btn-{decision_code.lower()}"
            child_ids.append(btn_id)
            components.append(
                {
                    "id": btn_id,
                    "component": "MaterialButton",
                    "type": "MaterialButton",
                    "label": btn_label,
                    "action": {
                        "name": "oase_mission_action",
                        "context": {
                            "action": "gate_decision",
                            "project_id": snapshot.get("selected_project_id"),
                            "agent": aq.get("agent"),
                            "work_order_id": aq.get("work_order_id") or "UNSPECIFIED",
                            "decision": decision_code,
                            "sha256_verbatim": aq.get("sha256_verbatim"),
                        },
                    },
                }
            )

        components.append(
            {
                "id": card_id,
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": f"[{aq.get('state', 'Needs You')}] {aq.get('agent', 'agent')} — {aq.get('work_order_id') or 'Gate'}",
                "subtitle": f"SHA-256: {aq.get('sha256_verbatim', '')}",
                "verbatimText": aq.get("verbatim_raw", ""),
                "children": child_ids,
            }
        )

    staged_drafts = snapshot.get("staged_drafts") or []
    for d_idx, sd in enumerate(staged_drafts):
        if (
            not isinstance(sd, dict)
            or str(sd.get("status") or "") != "STAGED_AWAITING_SIGN_OFF"
        ):
            continue
        d_card_id = f"draft-card-{d_idx}"
        canvas_children.append(d_card_id)
        d_child_ids: list[str] = []
        d_fields = list(sd.get("readonly_review_fields") or [])
        if not d_fields:
            d_fields = [
                {
                    "key": "receipt_id",
                    "label": "Draft Receipt ID",
                    "value": str(sd.get("receipt_id") or ""),
                    "readonly": True,
                },
                {
                    "key": "target_system",
                    "label": "Target System",
                    "value": str(sd.get("target_system") or ""),
                    "readonly": True,
                },
                {
                    "key": "draft_format",
                    "label": "Draft Format",
                    "value": str(sd.get("draft_format") or ""),
                    "readonly": True,
                },
                {
                    "key": "payload_sha256",
                    "label": "Payload SHA-256",
                    "value": str(sd.get("payload_sha256") or ""),
                    "readonly": True,
                },
                {
                    "key": "human_signoff_required",
                    "label": "Human Sign-Off Required",
                    "value": "true",
                    "readonly": True,
                },
            ]
        for f_idx, df in enumerate(d_fields):
            inp_id = f"{d_card_id}-input-{f_idx}"
            d_child_ids.append(inp_id)
            components.append(
                {
                    "id": inp_id,
                    "component": "MaterialInput",
                    "type": "MaterialInput",
                    "label": str(df.get("label") or df.get("key") or "Field"),
                    "name": str(df.get("key") or f"draft_field_{f_idx}"),
                    "value": str(
                        df.get("value") if df.get("value") is not None else ""
                    ),
                    "readonly": True,
                    "props": {
                        "label": str(df.get("label") or df.get("key") or "Field"),
                        "value": str(
                            df.get("value") if df.get("value") is not None else ""
                        ),
                        "readonly": True,
                    },
                }
            )
        for decision_code, btn_label in (
            ("APPROVE", "Approve Draft"),
            ("REJECT", "Reject Draft"),
        ):
            btn_id = f"{d_card_id}-btn-{decision_code.lower()}"
            d_child_ids.append(btn_id)
            components.append(
                {
                    "id": btn_id,
                    "component": "MaterialButton",
                    "type": "MaterialButton",
                    "label": btn_label,
                    "action": {
                        "name": "oase_mission_action",
                        "context": {
                            "action": "draft_sign_off",
                            "project_id": snapshot.get("selected_project_id"),
                            "receipt_id": sd.get("receipt_id"),
                            "receipt_path": sd.get("receipt_path"),
                            "payload_sha256": sd.get("payload_sha256"),
                            "decision": decision_code,
                        },
                    },
                }
            )
        components.append(
            {
                "id": d_card_id,
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": f"[Draft Sign-Off] {sd.get('target_system', 'target')} — {sd.get('receipt_id', 'draft')}",
                "subtitle": f"Format: {sd.get('draft_format', 'unknown')} | SHA-256: {sd.get('payload_sha256', '')}",
                "children": d_child_ids,
            }
        )

    for s_idx, ms in enumerate((snapshot.get("storyline") or [])[:20]):
        if not isinstance(ms, dict):
            continue
        ms_card_id = f"storyline-card-{s_idx}"
        canvas_children.append(ms_card_id)
        components.append(
            {
                "id": ms_card_id,
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": f"[{ms.get('stage', 'Stage')}] {ms.get('title', 'Milestone')}",
                "subtitle": f"Status: {ms.get('status', 'Working')} | Agents: {', '.join(ms.get('agents') or [])}",
                "children": [],
            }
        )

    for w_idx, wo in enumerate(work_orders[:20]):
        wo_id = str(wo.get("work_order_id") or wo.get("id") or f"WO-{w_idx + 1}")
        wo_card_id = f"work-order-card-{w_idx}"
        canvas_children.append(wo_card_id)
        wo_agents = ", ".join(
            str(a) for a in (wo.get("agents") or []) if str(a).strip()
        )
        components.append(
            {
                "id": wo_card_id,
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": f"[{wo_id}] {wo.get('title') or wo_id}",
                "subtitle": (
                    f"Status: {wo.get('status') or 'Working'} | Stage: {wo.get('stage') or 'Work Orders'}"
                    + (f" | Agents: {wo_agents}" if wo_agents else "")
                ),
                "children": [],
            }
        )

    for d_idx, dec in enumerate(decision_log[:20]):
        dec_id = str(dec.get("decision_id") or dec.get("id") or f"DEC-{d_idx + 1:03d}")
        dec_card_id = f"decision-log-card-{d_idx}"
        canvas_children.append(dec_card_id)
        dec_status = str(dec.get("outcome") or dec.get("status") or "Recorded")
        dec_date = str(dec.get("date") or dec.get("timestamp_utc") or "")
        dec_owner = str(dec.get("owner") or dec.get("decided_by") or "")
        meta_bits = [f"Status: {dec_status}"]
        if dec_date:
            meta_bits.append(f"Date: {dec_date}")
        if dec_owner:
            meta_bits.append(f"Owner: {dec_owner}")
        components.append(
            {
                "id": dec_card_id,
                "component": "MaterialCard",
                "type": "MaterialCard",
                "title": f"[{dec_id}] {dec.get('title') or dec_id}",
                "subtitle": " | ".join(meta_bits),
                "children": [],
            }
        )

    waiting_items: list[dict[str, Any]] = []
    alert_items: list[dict[str, Any]] = []
    for r in snapshot.get("roster") or []:
        if not isinstance(r, dict):
            continue
        r_st = str(r.get("state") or "")
        if r_st == "Waiting":
            waiting_items.append(
                {
                    "agent": r.get("name"),
                    "work_order_id": r.get("work_order_id"),
                    "work_order_title": r.get("work_order_title"),
                    "reason": r.get("waiting_reason")
                    or r.get("status_message")
                    or r.get("task_summary")
                    or "",
                    "last_task_summary": r.get("last_task_summary"),
                    "activity": r.get("activity"),
                    "actions": [
                        {
                            "action": "address_waiting_item",
                            "resolution": "send_and_wake",
                        },
                        {
                            "action": "address_waiting_item",
                            "resolution": "approve_continue",
                        },
                    ],
                }
            )
        elif r_st == "Alert":
            alert_items.append(
                {
                    "agent": r.get("name"),
                    "work_order_id": r.get("work_order_id"),
                    "work_order_title": r.get("work_order_title"),
                    "reason": r.get("error")
                    or r.get("waiting_reason")
                    or r.get("status_message")
                    or r.get("task_summary")
                    or "",
                    "last_task_summary": r.get("last_task_summary"),
                    "activity": r.get("activity"),
                    "actions": [
                        {"action": "address_alert_item", "resolution": "resolve"},
                        {"action": "address_alert_item", "resolution": "retry"},
                        {"action": "address_alert_item", "resolution": "escalate"},
                    ],
                }
            )

    components.insert(
        0,
        {
            "id": "root-canvas",
            "component": "Canvas",
            "type": "Canvas",
            "children": canvas_children,
        },
    )

    return [
        {
            "version": "0.9",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": "a2ui.org:material_v0_9",
                "title": title_str,
                "skipSummarization": True,
            },
        },
        {
            "version": "0.9",
            "updateComponents": {
                "surfaceId": surface_id,
                "rootComponentId": "root-canvas",
                "components": components,
            },
        },
        {
            "version": "0.9",
            "updateDataModel": {
                "surfaceId": surface_id,
                "path": "/",
                "op": "replace",
                "data": {
                    "selected_project_id": snapshot.get("selected_project_id"),
                    "selected_project_name": snapshot.get("selected_project_name"),
                    "program_slug": snapshot.get("program_slug"),
                    "summary_counts": counts,
                    "sanitize_summary": san,
                    "attention_queue": attention_queue,
                    "roster": snapshot.get("roster") or [],
                    "storyline": snapshot.get("storyline") or [],
                    "decision_log": decision_log,
                    "work_orders": work_orders,
                    "waiting_items": waiting_items,
                    "alert_items": alert_items,
                    "economics": snapshot.get("economics"),
                    "staged_drafts": staged_drafts,
                    "tri_card_summary": snapshot.get("tri_card_summary"),
                    "operating_plan": snapshot.get("operating_plan"),
                    "agent_hierarchy": snapshot.get("agent_hierarchy") or [],
                    "team_pod": snapshot.get("team_pod") or [],
                    "wet_lab_gate": snapshot.get("wet_lab_gate"),
                    "bench_artifacts": snapshot.get("bench_artifacts"),
                    "collaboration": snapshot.get("collaboration") or {},
                },
            },
        },
    ]


@functools.lru_cache(maxsize=1)
def render_mission_control_mcp_app_html() -> str:
    """Return the self-contained SEP-1865 Mission Control HTML asset (zero external CDNs)."""
    return _MISSION_CONTROL_HTML_PATH.read_text(encoding="utf-8")


__all__ = [
    "build_a2ui_v09_mission_control",
    "render_mission_control_mcp_app_html",
]
