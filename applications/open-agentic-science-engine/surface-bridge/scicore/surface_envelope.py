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
    r"([+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+\-\u2212]?\d+)?(?:\s*(?:%|nM|uM|pM|mM|mg/kg|kcal/mol|ms|s|h))?"
    r"|PASS|FAIL|GATE_REQUIRED|SCIENTIFICALLY_ACCEPTED|SUPPORTED|PARTIALLY_SUPPORTED)(?![A-Za-z0-9_])(?![.,]\d)"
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
_ENVELOPE_META_GATE_LABELS: dict[str, str] = {
    "agent": "Reporting Agent",
    "work_order_id": "Work Order ID",
    "sha256_verbatim": "Verbatim SHA-256",
    "project_id": "Project ID",
    "program_slug": "Program",
    "timestamp_utc": "Timestamp (UTC)",
}
_SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_ISO_UTC_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)
_SIGN_CHARS = frozenset("-+\u2212")
_CURRENCY_PREFIX_CHARS = frozenset("$€£¥")
_NUMERIC_PREFIX_BLOCK_CHARS = frozenset("<>≤≥±~≠≈≪≫≮≯≰≱")
_UNARY_SIGN_PRECEDERS = frozenset("=:(,;[")
_ASCII_DIGITS = frozenset("0123456789")


def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _is_token_edge_char(ch: str) -> bool:
    return _is_word_char(ch) or ch in (".", ",") or ch in _SIGN_CHARS


def _ends_with_sci_exponent_prefix(val: str) -> bool:
    """Return True if *val* ends with a numeric scientific-notation mantissa + ``e``/``E``."""
    if len(val) < 2 or val[-1] not in ("e", "E"):
        return False
    return val[-2] in _ASCII_DIGITS or (
        val[-2] == "." and len(val) >= 3 and val[-3] in _ASCII_DIGITS
    )


def _starts_with_numeric_literal(val: str) -> bool:
    """Return True if *val* begins with an optional sign, optional currency, and digit/decimal."""
    if not val:
        return False
    idx = 1 if val[0] in _SIGN_CHARS else 0
    if idx >= len(val):
        return False
    ch = val[idx]
    if ch in _ASCII_DIGITS:
        return True
    if ch == "." and idx + 1 < len(val) and val[idx + 1] in _ASCII_DIGITS:
        return True
    return (
        ch in _CURRENCY_PREFIX_CHARS
        and idx + 1 < len(val)
        and val[idx + 1] in _ASCII_DIGITS
    )


def _left_boundary_blocked(
    corpus: str,
    idx: int,
    *,
    starts_with_digit: bool,
    starts_numeric: bool,
    starts_with_eq: bool,
) -> bool:
    if idx <= 0:
        return False
    prev = corpus[idx - 1]
    if starts_with_eq:
        return prev in ("<", ">", "!", "=")
    if _is_word_char(prev) or prev == "." or prev in _SIGN_CHARS:
        return True
    if (
        starts_with_digit
        and prev == ","
        and idx >= 2
        and corpus[idx - 2] in _ASCII_DIGITS
    ):
        return True
    if not starts_numeric:
        return False
    k = idx - 1
    crossed_currency = False
    if k >= 0 and corpus[k] in _CURRENCY_PREFIX_CHARS:
        crossed_currency = True
        k -= 1
    if crossed_currency and k >= 0 and corpus[k] in _SIGN_CHARS:
        return True
    while k >= 0 and corpus[k] in (" ", "\t"):
        k -= 1
    if k < 0:
        return False
    ch = corpus[k]
    if ch in _NUMERIC_PREFIX_BLOCK_CHARS:
        # Exclude prose arrows (`->`, `=>`) so e.g. `IC50 -> 10 nM` is not falsely blocked.
        if ch == ">" and k >= 1 and corpus[k - 1] in ("-", "="):
            return False
        return True
    if ch == "=" and k >= 1 and corpus[k - 1] in ("<", ">", "!"):
        return True
    if ch == "\u2212":
        return True
    if ch in ("-", "+"):
        # Block space-separated unary sign (`net_delta = - $50M`) without flagging prose dashes (`A - 10 nM`).
        j = k - 1
        while j >= 0 and corpus[j] in (" ", "\t"):
            j -= 1
        if j < 0 or corpus[j] in _UNARY_SIGN_PRECEDERS:
            return True
    return False


def _right_boundary_blocked(
    corpus: str, end: int, *, ends_with_digit: bool, sci_prefix: bool
) -> bool:
    corpus_len = len(corpus)
    if end >= corpus_len:
        return False
    nxt = corpus[end]
    if _is_word_char(nxt):
        return True
    has_next_digit = end + 1 < corpus_len and corpus[end + 1] in _ASCII_DIGITS
    if nxt == "." and has_next_digit:
        return True
    if ends_with_digit and nxt == "," and has_next_digit:
        return True
    return sci_prefix and nxt in _SIGN_CHARS and has_next_digit


def _token_grounded(val: str, corpus: str) -> bool:
    """Return True if *val* occurs in *corpus* on Unicode/numeric token boundaries."""
    if not val:
        return False
    first = val[0]
    last = val[-1]
    starts_with_eq = first == "="
    check_left = (
        _is_token_edge_char(first) or first in _CURRENCY_PREFIX_CHARS or starts_with_eq
    )
    check_right = _is_token_edge_char(last)
    if not check_left and not check_right:
        return val in corpus
    starts_with_digit = first in _ASCII_DIGITS
    ends_with_digit = last in _ASCII_DIGITS
    starts_numeric = _starts_with_numeric_literal(val)
    sci_prefix = _ends_with_sci_exponent_prefix(val)
    val_len = len(val)
    pos = 0
    while (idx := corpus.find(val, pos)) >= 0:
        pos = idx + 1
        if check_left and _left_boundary_blocked(
            corpus,
            idx,
            starts_with_digit=starts_with_digit,
            starts_numeric=starts_numeric,
            starts_with_eq=starts_with_eq,
        ):
            continue
        if check_right and _right_boundary_blocked(
            corpus,
            idx + val_len,
            ends_with_digit=ends_with_digit,
            sci_prefix=sci_prefix,
        ):
            continue
        return True
    return False


def _validate_context_gate_field(
    field_name: str,
    gf_s: str,
    *,
    envelope: dict[str, Any],
    auth_val: str | None,
    combined_corpus: str,
) -> bool:
    env_val = str(envelope.get(field_name) or "").strip()
    if auth_val is not None:
        return bool(auth_val) and gf_s == auth_val and env_val == auth_val
    return bool(env_val) and gf_s == env_val and _token_grounded(gf_s, combined_corpus)


def _validate_metadata_gate_field(
    gf_k: str,
    gf_v: Any,
    *,
    label_clean: str,
    envelope: dict[str, Any],
    expected_sha: str,
    auth_project_id: str | None,
    auth_program_slug: str | None,
    combined_corpus: str,
) -> dict[str, Any] | None:
    if gf_v is None or isinstance(gf_v, (bool, dict, list)):
        return {
            "kind": "gate_field",
            "key": gf_k,
            "value": gf_v,
            "reason": "metadata gate_field has missing or non-scalar value",
        }
    gf_s = str(gf_v).strip()
    expected_label = _ENVELOPE_META_GATE_LABELS[gf_k]
    if label_clean and label_clean not in (expected_label, gf_k):
        return {
            "kind": "gate_field",
            "key": gf_k,
            "label": label_clean,
            "value": gf_s,
            "reason": f"metadata gate_field {gf_k!r} has unexpected label {label_clean!r}",
        }
    if not gf_s:
        return {
            "kind": "gate_field",
            "key": gf_k,
            "value": gf_s,
            "reason": f"metadata gate_field {gf_k!r} has empty value",
        }
    if gf_k == "sha256_verbatim":
        if gf_s != expected_sha:
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'sha256_verbatim' does not match verbatim SHA-256",
            }
        return None
    if gf_k == "agent":
        clean_env_agent = _clean_agent_name(envelope.get("agent"))
        if (
            not clean_env_agent
            or _clean_agent_name(gf_s) != clean_env_agent
            or gf_s != clean_env_agent
            or not _SAFE_AGENT_ID_RE.match(clean_env_agent)
        ):
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'agent' does not match validated envelope agent",
            }
        return None
    if gf_k == "work_order_id":
        raw_wo = envelope.get("work_order_id")
        if raw_wo is not None and not isinstance(raw_wo, str):
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "envelope 'work_order_id' must be a string or null",
            }
        expected_wo = (raw_wo or "").strip() or "UNSPECIFIED"
        if gf_s != expected_wo:
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'work_order_id' does not match authoritative envelope field",
            }
        return None
    if gf_k == "timestamp_utc":
        env_ts = str(envelope.get("timestamp_utc") or "").strip()
        if not env_ts or gf_s != env_ts or not _ISO_UTC_TS_RE.match(gf_s):
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'timestamp_utc' must be an ISO-8601 UTC timestamp matching envelope",
            }
        return None
    if gf_k == "project_id":
        if not _validate_context_gate_field(
            "project_id",
            gf_s,
            envelope=envelope,
            auth_val=auth_project_id,
            combined_corpus=combined_corpus,
        ):
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'project_id' is not verified against authoritative project context",
            }
        return None
    if gf_k == "program_slug":
        if not _validate_context_gate_field(
            "program_slug",
            gf_s,
            envelope=envelope,
            auth_val=auth_program_slug,
            combined_corpus=combined_corpus,
        ):
            return {
                "kind": "gate_field",
                "key": gf_k,
                "value": gf_s,
                "reason": "metadata gate_field 'program_slug' is not verified against authoritative program context",
            }
        return None
    return None


def _validate_grounded_item(
    kind: str,
    *,
    key: str,
    label: str,
    value: str,
    corpus: str,
    unit: str = "",
    required_fields: frozenset[str] = frozenset({"value"}),
) -> dict[str, Any] | None:
    """Verify key, label, value, and optional unit against *corpus* on token boundaries."""
    val_ok = _token_grounded(value, corpus)
    unit_ok = (not unit) or _token_grounded(unit, corpus)
    is_default_metric = key.lower() == "metric" and label.lower() in ("", "metric")
    key_ok = (
        is_default_metric
        or (not key and "key" not in required_fields)
        or (bool(key) and _token_grounded(key, corpus))
    )
    label_ok = (
        (not label)
        or (label == key)
        or is_default_metric
        or _token_grounded(label, corpus)
    )
    if val_ok and unit_ok and key_ok and label_ok:
        return None
    if not val_ok:
        reason = f"{kind} value not found in verbatim_raw or known_events"
    elif not unit_ok:
        reason = f"{kind} unit not found in verbatim_raw or known_events"
    elif not key_ok:
        reason = f"{kind} key not found in verbatim_raw or known_events"
    else:
        reason = f"{kind} label not found in verbatim_raw or known_events"
    entry: dict[str, Any] = {
        "kind": kind,
        "key": key,
        "label": label or None,
        "value": value,
        "reason": reason,
    }
    if unit:
        entry["unit"] = unit
    return entry


def _validate_content_gate_field(
    gf_k: str,
    gf_v: Any,
    *,
    label_clean: str,
    combined_corpus: str,
) -> dict[str, Any] | None:
    if gf_v is None or isinstance(gf_v, (bool, dict, list)):
        return {
            "kind": "gate_field",
            "key": gf_k,
            "value": gf_v,
            "reason": "gate_field has missing or non-scalar value",
        }
    gf_s = str(gf_v).strip()
    if not gf_s:
        return {
            "kind": "gate_field",
            "key": gf_k,
            "value": gf_s,
            "reason": "gate_field has empty value",
        }
    return _validate_grounded_item(
        "gate_field",
        key=gf_k,
        label=label_clean,
        value=gf_s,
        corpus=combined_corpus,
        required_fields=frozenset({"value", "key"}),
    )


def _validate_metric_entry(
    m_obj: dict[str, Any], *, combined_corpus: str
) -> dict[str, Any] | None:
    raw_key = str(m_obj.get("key") or "").strip()
    raw_label = str(m_obj.get("label") or "").strip()
    m_key = raw_key or raw_label
    raw_val = m_obj.get("value")
    if raw_val is None or isinstance(raw_val, (bool, dict, list)):
        return {
            "kind": "metric",
            "key": m_key,
            "value": raw_val,
            "reason": "metric has missing or non-scalar value",
        }
    m_val = str(raw_val).strip()
    raw_unit = m_obj.get("unit")
    if raw_unit is not None and isinstance(raw_unit, (bool, dict, list)):
        return {
            "kind": "metric",
            "key": m_key,
            "unit": raw_unit,
            "value": m_val,
            "reason": "metric unit has non-scalar value",
        }
    m_unit = str(raw_unit).strip() if raw_unit is not None else ""
    return _validate_grounded_item(
        "metric",
        key=m_key,
        label=raw_label,
        value=m_val,
        unit=m_unit,
        corpus=combined_corpus,
    )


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
    expected_project_id: str | None = None,
    expected_program_slug: str | None = None,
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

    if expected_project_id is not None:
        exp_pid = str(expected_project_id).strip()
        env_pid_top = str(envelope.get("project_id") or "").strip()
        checked_items += 1
        if env_pid_top != exp_pid:
            unverified_items.append(
                {
                    "kind": "project_id",
                    "claimed": envelope.get("project_id"),
                    "expected": exp_pid,
                    "reason": "envelope project_id does not match expected project context",
                }
            )

    if expected_program_slug is not None:
        exp_slug = str(expected_program_slug).strip()
        env_slug_top = str(envelope.get("program_slug") or "").strip()
        checked_items += 1
        if env_slug_top != exp_slug:
            unverified_items.append(
                {
                    "kind": "program_slug",
                    "claimed": envelope.get("program_slug"),
                    "expected": exp_slug,
                    "reason": "envelope program_slug does not match expected program context",
                }
            )

    human_view = envelope.get("human_view")
    if not isinstance(human_view, dict):
        human_view = {}
        envelope["human_view"] = human_view

    # 1. Verify every metric in human_view["metrics"]
    metrics_list = human_view.get("metrics")
    if isinstance(metrics_list, list):
        for m_obj in metrics_list:
            checked_items += 1
            if not isinstance(m_obj, dict):
                unverified_items.append(
                    {
                        "kind": "metric",
                        "key": "",
                        "value": m_obj,
                        "reason": "metric entry must be an object",
                    }
                )
                continue
            err = _validate_metric_entry(m_obj, combined_corpus=combined_corpus)
            m_obj["verified"] = err is None
            if err is not None:
                unverified_items.append(err)
    elif metrics_list is not None:
        checked_items += 1
        unverified_items.append(
            {
                "kind": "metric",
                "key": "",
                "value": metrics_list,
                "reason": "human_view.metrics must be a list",
            }
        )

    # 1b. Verify human_view["gate_fields"] (list of {key, value} dicts or dict) if present
    gate_fields = human_view.get("gate_fields")
    auth_project_id = (
        str(expected_project_id).strip() if expected_project_id is not None else None
    )
    auth_program_slug = (
        str(expected_program_slug).strip()
        if expected_program_slug is not None
        else None
    )

    def _check_gate_field(gf_k: str, gf_v: Any, *, gf_label: str | None = None) -> None:
        nonlocal checked_items
        checked_items += 1
        label_clean = str(gf_label or "").strip()
        if gf_k in _ENVELOPE_META_GATE_LABELS:
            err = _validate_metadata_gate_field(
                gf_k,
                gf_v,
                label_clean=label_clean,
                envelope=envelope,
                expected_sha=expected_sha,
                auth_project_id=auth_project_id,
                auth_program_slug=auth_program_slug,
                combined_corpus=combined_corpus,
            )
        else:
            err = _validate_content_gate_field(
                gf_k,
                gf_v,
                label_clean=label_clean,
                combined_corpus=combined_corpus,
            )
        if err is not None:
            unverified_items.append(err)

    if isinstance(gate_fields, list):
        for gf in gate_fields:
            if not isinstance(gf, dict):
                checked_items += 1
                unverified_items.append(
                    {
                        "kind": "gate_field",
                        "key": "",
                        "value": gf,
                        "reason": "gate_field entry must be an object",
                    }
                )
                continue
            raw_key = str(gf.get("key") or "").strip()
            raw_label = str(gf.get("label") or "").strip()
            gf_k = raw_key or raw_label
            _check_gate_field(gf_k, gf.get("value"), gf_label=raw_label or None)
    elif isinstance(gate_fields, dict):
        for gf_k, gf_v in gate_fields.items():
            _check_gate_field(str(gf_k).strip(), gf_v)
    elif gate_fields is not None:
        checked_items += 1
        unverified_items.append(
            {
                "kind": "gate_field",
                "key": "",
                "value": gate_fields,
                "reason": "human_view.gate_fields must be a list or object",
            }
        )

    # 2. Verify every work_order_id in human_view["work_order_ids"] and envelope["work_order_id"]
    wo_candidates: list[str] = []
    raw_env_wo = envelope.get("work_order_id")
    if raw_env_wo is not None:
        if not isinstance(raw_env_wo, str):
            checked_items += 1
            unverified_items.append(
                {
                    "kind": "work_order_id",
                    "value": raw_env_wo,
                    "reason": "envelope work_order_id must be a string or null",
                }
            )
        elif raw_env_wo.strip():
            wo_candidates.append(raw_env_wo.strip())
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
