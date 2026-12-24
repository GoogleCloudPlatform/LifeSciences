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

"""Scientist-to-Scientist collaboration models, SHA-256 attestations, and audit trail for oase.

All records are stored as append-only NDJSON inside the shared `oase` campaign WebDAV
workspace (`<program_slug>/program-state/*.ndjson` + `<program_slug>/wetlab-uploads/*`),
so every scientist interacting through Gemini Agent, Antigravity, or Science Workbench shares the exact
same tamper-evident record without needing direct admin access to the oase portal.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from scicore import figure_waiver

PEER_REVIEW_SCHEMA = "oase.peer-review.v1"
COSIGN_GATE_SCHEMA = "oase.cosign-gate.v1"
SCIENTIST_HANDOFF_SCHEMA = "oase.scientist-handoff.v1"
SCIENTIST_NOTE_SCHEMA = "oase.scientist-note.v1"
WETLAB_SUBMISSION_SCHEMA = "oase.wetlab-submission.v1"

COLLAB_DAV_PATHS: dict[str, str] = {
    "peer_reviews": "program-state/peer-reviews.ndjson",
    "cosign_gates": "program-state/cosign-gates.ndjson",
    "handoffs": "program-state/scientist-handoffs.ndjson",
    "notes": "program-state/scientist-notes.ndjson",
    "wetlab_submissions": "program-state/wetlab-submissions.ndjson",
}

COLLAB_STREAM_SCHEMAS: dict[str, str] = {
    "peer_reviews": PEER_REVIEW_SCHEMA,
    "cosign_gates": COSIGN_GATE_SCHEMA,
    "handoffs": SCIENTIST_HANDOFF_SCHEMA,
    "notes": SCIENTIST_NOTE_SCHEMA,
    "wetlab_submissions": WETLAB_SUBMISSION_SCHEMA,
}

COLLAB_DAV_PATH_SCHEMAS: dict[str, str] = {
    path: COLLAB_STREAM_SCHEMAS[key] for key, path in COLLAB_DAV_PATHS.items()
}

VALID_REVIEW_TARGET_KINDS = ("work_order", "decision", "artifact")
VALID_REVIEW_STANCES = ("COMMENT", "CONCUR", "REQUEST_CHANGES")
VALID_COSIGN_ACTIONS = ("SIGN", "REQUEST_COSIGN", "DISSENT")
VALID_HANDOFF_PRIORITIES = ("NORMAL", "URGENT")
VALID_HANDOFF_STATUSES = ("OPEN", "ACKNOWLEDGED", "RESOLVED")
VALID_HANDOFF_RESOLUTION_STATUSES = ("ACKNOWLEDGED", "RESOLVED")

_MENTION_RE = re.compile(r"@([A-Za-z0-9._+-]+(?:@[A-Za-z0-9.-]+)?)")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
COLLAB_HMAC_DOMAIN = b"oase.collab-record.hmac-sha256.v1\x00"
_MAX_COLLAB_HMAC_KEY_BYTES = 4096
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_KEY_UNSET = object()


def _now_utc_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_record_bytes(obj: Mapping[str, Any]) -> bytes:
    clean = {k: v for k, v in obj.items() if k not in ("sha256", "hmac_sha256")}
    return json.dumps(
        clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _canonical_sha256(obj: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_record_bytes(obj)).hexdigest()


def _env_truthy(var_name: str) -> bool:
    return os.environ.get(var_name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _env_require_hmac() -> bool:
    return _env_truthy("OASE_COLLAB_REQUIRE_HMAC")


def _env_require_chain() -> bool:
    return _env_truthy("OASE_COLLAB_REQUIRE_CHAIN")


def _resolve_collab_hmac_key(hmac_key: bytes | None = None) -> bytes | None:
    """Resolve optional shared HMAC key from argument, private `0600` key file, or environment.

    Prefer `OASE_COLLAB_HMAC_KEY_FILE` (validated via `figure_waiver.read_private_file_bytes`)
    over raw `OASE_COLLAB_HMAC_KEY` environment variables in production.
    """
    if hmac_key is not None:
        if not isinstance(hmac_key, (bytes, bytearray)) or len(hmac_key) < 16:
            raise ValueError("Collaboration HMAC key must be at least 16 bytes.")
        return bytes(hmac_key)

    key_file = os.environ.get("OASE_COLLAB_HMAC_KEY_FILE", "").strip()
    if key_file:
        source = f"OASE_COLLAB_HMAC_KEY_FILE {key_file}"
        try:
            raw = figure_waiver.read_private_file_bytes(
                key_file,
                max_bytes=_MAX_COLLAB_HMAC_KEY_BYTES,
                source=source,
                migrate_legacy_oase_parent=True,
            )
        except OSError as exc:
            raise ValueError(f"Cannot load {source}: {exc}") from None
        return figure_waiver.decode_secret_key_bytes(raw, source=source)

    raw_env = os.environ.get("OASE_COLLAB_HMAC_KEY", "").strip()
    if raw_env:
        return figure_waiver.decode_secret_key_bytes(
            raw_env.encode("utf-8"), source="OASE_COLLAB_HMAC_KEY"
        )
    return None


def _hmac_from_canonical(canonical: bytes, key: bytes) -> str:
    return hmac.new(key, COLLAB_HMAC_DOMAIN + canonical, hashlib.sha256).hexdigest()


def sign_collab_record(
    rec: dict[str, Any],
    *,
    hmac_key: Any = _KEY_UNSET,
    require_hmac: bool = False,
    stream_seq: int | None = None,
    prev_record_sha256: str | None = None,
) -> dict[str, Any]:
    """Attach optional stream chain fields, canonical `sha256`, and keyed `hmac_sha256` to *rec*."""
    if stream_seq is not None:
        rec["stream_seq"] = int(stream_seq)
        rec["prev_record_sha256"] = prev_record_sha256
    if hmac_key is _KEY_UNSET:
        key = _resolve_collab_hmac_key(None)
    elif hmac_key is None:
        key = None
    else:
        key = _resolve_collab_hmac_key(hmac_key)
    if key is None and (require_hmac or _env_require_hmac()):
        raise ValueError(
            "Collaboration HMAC signing is required (OASE_COLLAB_REQUIRE_HMAC) "
            "but no HMAC key is configured."
        )
    canonical = _canonical_record_bytes(rec)
    rec["sha256"] = hashlib.sha256(canonical).hexdigest()
    if key is not None:
        rec["hmac_sha256"] = _hmac_from_canonical(canonical, key)
    else:
        rec.pop("hmac_sha256", None)
    return rec


def _verify_collab_record_core(
    rec: Mapping[str, Any],
    *,
    key: bytes | None,
    effective_require_hmac: bool,
    expected_schema: str | None,
    expected_project_id: str | None,
    expected_program_slug: str | None,
) -> None:
    if not isinstance(rec, Mapping):
        raise ValueError(
            f"Expected collaboration record mapping, got {type(rec).__name__}"
        )
    if expected_schema is not None:
        exp_schema = str(expected_schema).strip()
        rec_schema = str(rec.get("schema") or "").strip()
        if not exp_schema or rec_schema != exp_schema:
            raise ValueError(
                f"Collaboration record schema mismatch: got {rec_schema!r}, expected {exp_schema!r}."
            )
    if expected_project_id is not None:
        exp_pid = str(expected_project_id).strip()
        rec_pid = str(rec.get("project_id") or "").strip()
        if not exp_pid or rec_pid != exp_pid:
            raise ValueError(
                f"Collaboration record project_id mismatch: got {rec_pid!r}, expected {exp_pid!r}."
            )
    if expected_program_slug is not None:
        rec_slug = str(rec.get("program_slug") or "").strip()
        if rec_slug != str(expected_program_slug).strip():
            raise ValueError(
                f"Collaboration record program_slug mismatch: got {rec_slug!r}, expected {expected_program_slug!r}."
            )

    recorded_sha = str(rec.get("sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.match(recorded_sha):
        raise ValueError("Collaboration record missing valid 64-hex `sha256` digest.")
    canonical = _canonical_record_bytes(rec)
    expected_sha = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(recorded_sha, expected_sha):
        raise ValueError("Collaboration record `sha256` verification failed.")

    raw_hmac = rec.get("hmac_sha256")
    if key is None:
        if effective_require_hmac:
            raise ValueError(
                "Collaboration HMAC verification required but no HMAC key is configured."
            )
        if raw_hmac is not None and str(raw_hmac).strip() != "":
            raise ValueError(
                "Collaboration record carries `hmac_sha256` but no HMAC key is configured to verify it."
            )
        return
    recorded_hmac = str(raw_hmac or "").strip().lower()
    if not _SHA256_HEX_RE.match(recorded_hmac):
        raise ValueError(
            "Collaboration record missing valid 64-hex `hmac_sha256` signature."
        )
    expected_hmac = _hmac_from_canonical(canonical, key)
    if not hmac.compare_digest(recorded_hmac, expected_hmac):
        raise ValueError("Collaboration record `hmac_sha256` verification failed.")


def verify_collab_record(
    rec: Mapping[str, Any],
    *,
    hmac_key: bytes | None = None,
    require_hmac: bool = False,
    expected_schema: str | None = None,
    expected_project_id: str | None = None,
    expected_program_slug: str | None = None,
) -> None:
    """Verify canonical `sha256`, stream binding, and keyed `hmac_sha256`; raises ValueError on mismatch."""
    _verify_collab_record_core(
        rec,
        key=_resolve_collab_hmac_key(hmac_key),
        effective_require_hmac=bool(require_hmac or _env_require_hmac()),
        expected_schema=expected_schema,
        expected_project_id=expected_project_id,
        expected_program_slug=expected_program_slug,
    )


def normalize_scientist_principal(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("user:"):
        return s
    if s.startswith("@"):
        s = s[1:].strip()
    return f"user:{s}" if s else ""


def extract_mentions(text: str) -> list[str]:
    seen: list[str] = []
    for m in _MENTION_RE.finditer(str(text or "")):
        tok = "@" + m.group(1)
        if tok not in seen:
            seen.append(tok)
    return seen


def _verify_stream_chain_link(
    obj: Mapping[str, Any], *, record_idx: int, prev_sha: str | None
) -> None:
    seq_val = obj.get("stream_seq")
    if (
        isinstance(seq_val, bool)
        or not isinstance(seq_val, int)
        or seq_val != record_idx
    ):
        raise ValueError(
            f"Collaboration stream chain sequence mismatch: got {seq_val!r}, "
            f"expected {record_idx}."
        )
    rec_prev = obj.get("prev_record_sha256")
    if record_idx == 1:
        if rec_prev is not None:
            raise ValueError(
                "Collaboration stream chain broken at record 1: "
                "expected prev_record_sha256=None."
            )
    elif rec_prev != prev_sha:
        raise ValueError(
            f"Collaboration stream chain broken at record {record_idx}: "
            "prev_record_sha256 mismatch (possible deletion or reordering)."
        )


def parse_ndjson_records(
    raw_text: str,
    *,
    strict: bool = True,
    verify_integrity: bool = False,
    hmac_key: Any = _KEY_UNSET,
    require_hmac: bool = False,
    expected_schema: str | None = None,
    expected_project_id: str | None = None,
    expected_program_slug: str | None = None,
    require_chain: bool = False,
) -> list[dict[str, Any]]:
    """Parses NDJSON lines fail-closed by default, with optional per-record digest/stream/chain/HMAC verification."""
    should_verify = bool(
        verify_integrity
        or require_hmac
        or require_chain
        or (hmac_key is not _KEY_UNSET and hmac_key is not None)
        or expected_schema is not None
        or expected_project_id is not None
        or expected_program_slug is not None
    )
    effective_require_hmac = bool(
        require_hmac or (should_verify and _env_require_hmac())
    )
    effective_require_chain = bool(
        require_chain
        or effective_require_hmac
        or (should_verify and _env_require_chain())
    )
    if not should_verify:
        resolved_key: bytes | None = None
    elif hmac_key is _KEY_UNSET:
        resolved_key = _resolve_collab_hmac_key(None)
    elif hmac_key is None:
        resolved_key = None
    else:
        resolved_key = _resolve_collab_hmac_key(hmac_key)

    out: list[dict[str, Any]] = []
    chain_active = effective_require_chain
    prev_sha: str | None = None
    record_idx = 0
    for lineno, ln in enumerate(str(raw_text or "").splitlines(), start=1):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError as exc:
            if strict:
                raise ValueError(
                    f"Malformed NDJSON record at line {lineno}: {exc}"
                ) from exc
            continue
        if not isinstance(obj, dict):
            if strict:
                raise ValueError(
                    f"Malformed NDJSON record at line {lineno}: expected JSON object, "
                    f"got {type(obj).__name__}"
                )
            continue
        next_idx = record_idx + 1
        next_chain_active = chain_active or (
            "stream_seq" in obj or "prev_record_sha256" in obj
        )
        if should_verify:
            try:
                _verify_collab_record_core(
                    obj,
                    key=resolved_key,
                    effective_require_hmac=effective_require_hmac,
                    expected_schema=expected_schema,
                    expected_project_id=expected_project_id,
                    expected_program_slug=expected_program_slug,
                )
                if next_chain_active:
                    _verify_stream_chain_link(
                        obj, record_idx=next_idx, prev_sha=prev_sha
                    )
            except ValueError as exc:
                if strict:
                    raise ValueError(
                        f"Tampered or unverified NDJSON record at line {lineno}: {exc}"
                    ) from exc
                continue
        record_idx = next_idx
        chain_active = next_chain_active
        prev_sha = str(obj.get("sha256") or "").strip().lower() or None
        out.append(obj)
    return out


def build_peer_review_record(
    *,
    target_kind: str,
    target_id: str,
    author: str,
    body: str,
    stance: str = "COMMENT",
    notify_agent: bool = False,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    tk = str(target_kind or "").strip().lower()
    if tk not in VALID_REVIEW_TARGET_KINDS:
        raise ValueError(
            f"Invalid target_kind {tk!r}; expected one of {VALID_REVIEW_TARGET_KINDS}."
        )
    tid = str(target_id or "").strip()
    if not tid:
        raise ValueError("`target_id` is required for peer review.")
    clean_body = str(body or "").strip()
    if not clean_body:
        raise ValueError("`body` must be non-empty for peer review.")
    st = str(stance or "COMMENT").strip().upper()
    if st not in VALID_REVIEW_STANCES:
        raise ValueError(
            f"Invalid stance {st!r}; expected one of {VALID_REVIEW_STANCES}."
        )
    principal = normalize_scientist_principal(author)
    if not principal:
        raise ValueError("Authenticated scientist principal is required.")
    rec: dict[str, Any] = {
        "schema": PEER_REVIEW_SCHEMA,
        "review_id": f"REV-{uuid.uuid4().hex[:10].upper()}",
        "target_kind": tk,
        "target_id": tid,
        "author": principal,
        "stance": st,
        "body": clean_body,
        "mentions": extract_mentions(clean_body),
        "notify_agent": bool(notify_agent or st == "REQUEST_CHANGES"),
        "project_id": project_id,
        "program_slug": program_slug,
        "timestamp_utc": timestamp_utc or _now_utc_iso(),
    }
    return sign_collab_record(rec)


def build_cosign_gate_record(
    *,
    stage_id: str,
    stage_name: str,
    actor: str,
    actor_role: str,
    action: str = "SIGN",
    rationale: str = "",
    required_roles: Sequence[str] | None = None,
    quorum_min: int = 2,
    requested_colleague: str | None = None,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    sid = str(stage_id or "").strip()
    if not sid:
        raise ValueError("`stage_id` is required for co-sign gate record.")
    sname = str(stage_name or sid).strip()
    act = str(action or "SIGN").strip().upper()
    if act not in VALID_COSIGN_ACTIONS:
        raise ValueError(
            f"Invalid co-sign action {act!r}; expected one of {VALID_COSIGN_ACTIONS}."
        )
    principal = normalize_scientist_principal(actor)
    if not principal:
        raise ValueError("Authenticated scientist principal is required.")
    role = str(actor_role or "").strip() or UNASSIGNED_COSIGN_ROLE
    rat = str(rationale or "").strip()
    if act in ("SIGN", "DISSENT") and not rat:
        raise ValueError(f"`rationale` is required for co-sign action {act!r}.")
    req_col = (
        normalize_scientist_principal(requested_colleague)
        if requested_colleague
        else None
    )
    if act == "REQUEST_COSIGN" and not req_col:
        raise ValueError(
            "`requested_colleague` is required for action 'REQUEST_COSIGN'."
        )
    norm_roles = [
        str(r).strip() for r in (required_roles or []) if str(r or "").strip()
    ]
    qmin = max(2, int(quorum_min or 2))
    rec: dict[str, Any] = {
        "schema": COSIGN_GATE_SCHEMA,
        "cosign_id": f"CSG-{uuid.uuid4().hex[:10].upper()}",
        "stage_id": sid,
        "stage_name": sname,
        "action": act,
        "actor": principal,
        "actor_role": role,
        "rationale": rat,
        "required_roles": norm_roles,
        "quorum_min": qmin,
        "requested_colleague": req_col,
        "project_id": project_id,
        "program_slug": program_slug,
        "timestamp_utc": timestamp_utc or _now_utc_iso(),
    }
    return sign_collab_record(rec)


UNASSIGNED_COSIGN_ROLE = "unassigned"


def is_verified_cosign_role(role: Any) -> bool:
    return str(role or "").strip().lower() not in ("", UNASSIGNED_COSIGN_ROLE)


def aggregate_cosign_gates(
    records: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Computes live multi-scientist quorum status per `stage_id`."""
    by_stage: dict[str, dict[str, Any]] = {}
    stage_idx: dict[str, dict[str, Any]] = {}
    for r in records or []:
        if not isinstance(r, Mapping):
            continue
        sid = str(r.get("stage_id") or "").strip()
        if not sid:
            continue
        entry = by_stage.get(sid)
        if entry is None:
            entry = {
                "stage_id": sid,
                "stage_name": str(r.get("stage_name") or sid),
                "quorum_min": 2,
                "required_roles": [],
                "signatures": [],
                "dissents": [],
                "pending_requests": [],
                "quorum_met": False,
            }
            by_stage[sid] = entry
            stage_idx[sid] = {
                "sigs": {},
                "dissents": {},
                "verified_sigs": set(),
                "verified_dissents": set(),
                "pending_colleagues": set(),
                "req_seen": set(),
            }
        idx = stage_idx[sid]
        actor_role = str(r.get("actor_role") or "").strip() or UNASSIGNED_COSIGN_ROLE
        is_verified = is_verified_cosign_role(actor_role)
        if is_verified:
            if r.get("quorum_min"):
                entry["quorum_min"] = max(entry["quorum_min"], int(r["quorum_min"]))
            for role in r.get("required_roles") or []:
                rs = str(role).strip()
                if rs and rs not in idx["req_seen"]:
                    idx["req_seen"].add(rs)
                    entry["required_roles"].append(rs)
        act = str(r.get("action") or "").upper()
        actor = str(r.get("actor") or "")
        has_verified_vote = (
            actor in idx["verified_sigs"] or actor in idx["verified_dissents"]
        )
        if act == "SIGN":
            vote = {
                "actor": actor,
                "actor_role": actor_role,
                "rationale": str(r.get("rationale") or ""),
                "timestamp_utc": str(r.get("timestamp_utc") or ""),
                "sha256": str(r.get("sha256") or ""),
            }
            if is_verified:
                # Verified vote supersedes any prior SIGN/DISSENT and clears pending requests.
                idx["sigs"].pop(actor, None)
                idx["dissents"].pop(actor, None)
                idx["verified_dissents"].discard(actor)
                idx["sigs"][actor] = vote
                idx["verified_sigs"].add(actor)
                if actor in idx["pending_colleagues"]:
                    entry["pending_requests"] = [
                        p
                        for p in entry["pending_requests"]
                        if p.get("requested_colleague") != actor
                    ]
                    idx["pending_colleagues"].discard(actor)
            elif not has_verified_vote:
                # Unverified SIGN is recorded for visibility only; never clears verified votes or requests.
                idx["sigs"].pop(actor, None)
                idx["dissents"].pop(actor, None)
                idx["sigs"][actor] = vote
        elif act == "DISSENT":
            vote = {
                "actor": actor,
                "actor_role": actor_role,
                "rationale": str(r.get("rationale") or ""),
                "timestamp_utc": str(r.get("timestamp_utc") or ""),
                "sha256": str(r.get("sha256") or ""),
            }
            if is_verified:
                # Verified vote supersedes any prior SIGN/DISSENT by the same actor.
                idx["sigs"].pop(actor, None)
                idx["dissents"].pop(actor, None)
                idx["verified_sigs"].discard(actor)
                idx["dissents"][actor] = vote
                idx["verified_dissents"].add(actor)
            elif not has_verified_vote:
                idx["sigs"].pop(actor, None)
                idx["dissents"].pop(actor, None)
                idx["dissents"][actor] = vote
        elif act == "REQUEST_COSIGN" and r.get("requested_colleague"):
            req_col = str(r.get("requested_colleague"))
            if req_col not in idx["verified_sigs"]:
                entry["pending_requests"].append(
                    {
                        "requested_by": actor,
                        "requested_colleague": req_col,
                        "rationale": str(r.get("rationale") or ""),
                        "timestamp_utc": str(r.get("timestamp_utc") or ""),
                    }
                )
                idx["pending_colleagues"].add(req_col)

    for sid, entry in by_stage.items():
        idx = stage_idx[sid]
        entry["signatures"] = list(idx["sigs"].values())
        entry["dissents"] = list(idx["dissents"].values())
        verified_signatures = [
            s
            for s in entry["signatures"]
            if is_verified_cosign_role(s.get("actor_role"))
        ]
        verified_dissents = [
            d for d in entry["dissents"] if is_verified_cosign_role(d.get("actor_role"))
        ]
        signed_roles = {
            str(s.get("actor_role") or "").strip().lower() for s in verified_signatures
        }
        entry["pending_roles"] = [
            role for role in entry["required_roles"] if role.lower() not in signed_roles
        ]
        entry["signed_count"] = len(verified_signatures)
        entry["dissent_count"] = len(verified_dissents)
        entry["quorum_met"] = (
            entry["signed_count"] >= entry["quorum_min"]
            and len(entry["pending_roles"]) == 0
            and entry["dissent_count"] == 0
        )
    return by_stage


def build_scientist_handoff_record(
    *,
    from_scientist: str,
    to_scientist: str,
    question: str,
    target_ref: str | None = None,
    priority: str = "NORMAL",
    status: str = "OPEN",
    handoff_id: str | None = None,
    resolution_note: str | None = None,
    resolved_by: str | None = None,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    frm = normalize_scientist_principal(from_scientist)
    to = normalize_scientist_principal(to_scientist)
    if not frm:
        raise ValueError("`from_scientist` is required.")
    if not to:
        raise ValueError("`to_scientist` (colleague email or @handle) is required.")
    st = str(status or "OPEN").strip().upper()
    if st not in VALID_HANDOFF_STATUSES:
        raise ValueError(
            f"Invalid status {st!r}; expected one of {VALID_HANDOFF_STATUSES}."
        )
    q = str(question or "").strip()
    if not q and st == "OPEN":
        raise ValueError("`question` is required for a scientist handoff.")
    pri = str(priority or "NORMAL").strip().upper()
    if pri not in VALID_HANDOFF_PRIORITIES:
        raise ValueError(
            f"Invalid priority {pri!r}; expected one of {VALID_HANDOFF_PRIORITIES}."
        )
    hid = str(handoff_id or "").strip() or f"HND-{uuid.uuid4().hex[:10].upper()}"
    rec: dict[str, Any] = {
        "schema": SCIENTIST_HANDOFF_SCHEMA,
        "handoff_id": hid,
        "from_scientist": frm,
        "to_scientist": to,
        "target_ref": str(target_ref or "").strip() or None,
        "question": q,
        "priority": pri,
        "status": st,
        "resolution_note": str(resolution_note or "").strip() or None,
        "resolved_by": normalize_scientist_principal(resolved_by)
        if resolved_by
        else None,
        "project_id": project_id,
        "program_slug": program_slug,
        "timestamp_utc": timestamp_utc or _now_utc_iso(),
    }
    return sign_collab_record(rec)


HANDOFF_ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "OPEN": ("ACKNOWLEDGED", "RESOLVED"),
    "ACKNOWLEDGED": ("RESOLVED",),
    "RESOLVED": (),
}


def collapse_scientist_handoffs(
    records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Folds append-only handoff updates by `handoff_id` into current state monotonically."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for r in records or []:
        if not isinstance(r, Mapping):
            continue
        hid = str(r.get("handoff_id") or "").strip()
        if not hid:
            continue
        if hid not in by_id:
            order.append(hid)
            by_id[hid] = dict(r)
            continue
        cur = by_id[hid]
        cur_status = str(cur.get("status") or "OPEN").strip().upper()
        new_status = str(r.get("status") or "").strip().upper()
        # Only accept monotonic forward transitions; never revert RESOLVED or
        # apply status-less/unknown follow-up records.
        if new_status not in HANDOFF_ALLOWED_TRANSITIONS.get(cur_status, ()):
            continue
        cur["status"] = new_status
        if r.get("resolution_note"):
            cur["resolution_note"] = r["resolution_note"]
        if r.get("resolved_by"):
            cur["resolved_by"] = r["resolved_by"]
        if r.get("timestamp_utc"):
            cur["updated_at_utc"] = r["timestamp_utc"]
        if r.get("sha256"):
            cur["latest_sha256"] = r["sha256"]
    # Open/urgent first, then newest
    items = [by_id[k] for k in order]
    items.sort(
        key=lambda x: str(x.get("updated_at_utc") or x.get("timestamp_utc") or ""),
        reverse=True,
    )
    items.sort(
        key=lambda x: (
            0
            if x.get("status") == "OPEN"
            else (1 if x.get("status") == "ACKNOWLEDGED" else 2),
            0 if x.get("priority") == "URGENT" else 1,
        )
    )
    return items


def build_scientist_note_record(
    *,
    author: str,
    body: str,
    topic: str = "Program Discussion",
    promoted_to_agent: str | None = None,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    principal = normalize_scientist_principal(author)
    if not principal:
        raise ValueError("Authenticated scientist principal is required.")
    clean_body = str(body or "").strip()
    if not clean_body:
        raise ValueError("`body` must be non-empty for a discussion note.")
    clean_topic = str(topic or "Program Discussion").strip() or "Program Discussion"
    promo = str(promoted_to_agent or "").strip() or None
    rec: dict[str, Any] = {
        "schema": SCIENTIST_NOTE_SCHEMA,
        "note_id": f"NOTE-{uuid.uuid4().hex[:10].upper()}",
        "author": principal,
        "topic": clean_topic,
        "body": clean_body,
        "mentions": extract_mentions(clean_body),
        "promoted_to_agent": promo,
        "project_id": project_id,
        "program_slug": program_slug,
        "timestamp_utc": timestamp_utc or _now_utc_iso(),
    }
    return sign_collab_record(rec)


def sanitize_wetlab_filename(filename: str) -> str:
    base = str(filename or "").strip().split("/")[-1].split("\\")[-1]
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        raise ValueError("A valid `filename` (e.g. 'spr_kinetics.csv') is required.")
    return cleaned[:120]


def build_wetlab_submission_record(
    *,
    submitted_by: str,
    filename: str,
    payload_text: str,
    assay_name: str = "Wet-Lab Assay",
    work_order_id: str | None = None,
    summary: str = "",
    resume_agents: bool = True,
    project_id: str | None = None,
    program_slug: str | None = None,
    timestamp_utc: str | None = None,
) -> tuple[dict[str, Any], str, bytes]:
    principal = normalize_scientist_principal(submitted_by)
    if not principal:
        raise ValueError("Authenticated scientist principal is required.")
    safe_name = sanitize_wetlab_filename(filename)
    raw_bytes = str(payload_text or "").encode("utf-8")
    if not raw_bytes.strip():
        raise ValueError(
            "`payload_text` must be non-empty wet-lab data (CSV/JSON/TSV/Markdown)."
        )
    if len(raw_bytes) > 200_000:
        raise ValueError(
            f"Wet-lab upload exceeds 200 KB inline limit ({len(raw_bytes)} bytes)."
        )
    sub_id = f"WET-{uuid.uuid4().hex[:10].upper()}"
    rel_dav_path = f"wetlab-uploads/{sub_id}_{safe_name}"
    payload_sha = hashlib.sha256(raw_bytes).hexdigest()
    rec: dict[str, Any] = {
        "schema": WETLAB_SUBMISSION_SCHEMA,
        "submission_id": sub_id,
        "work_order_id": str(work_order_id or "").strip() or None,
        "assay_name": str(assay_name or "Wet-Lab Assay").strip() or "Wet-Lab Assay",
        "filename": safe_name,
        "artifact_dav_path": rel_dav_path,
        "payload_sha256": payload_sha,
        "payload_bytes": len(raw_bytes),
        "summary": str(summary or "").strip()
        or f"Uploaded {safe_name} ({len(raw_bytes)} bytes)",
        "submitted_by": principal,
        "resume_agents": bool(resume_agents),
        "project_id": project_id,
        "program_slug": program_slug,
        "timestamp_utc": timestamp_utc or _now_utc_iso(),
    }
    sign_collab_record(rec)
    return rec, rel_dav_path, raw_bytes


def build_scientist_audit_trail(
    *,
    peer_reviews: Sequence[Mapping[str, Any]] = (),
    cosign_gates: Sequence[Mapping[str, Any]] = (),
    handoffs: Sequence[Mapping[str, Any]] = (),
    notes: Sequence[Mapping[str, Any]] = (),
    wetlab_submissions: Sequence[Mapping[str, Any]] = (),
    decision_log: Sequence[Mapping[str, Any]] = (),
    scientist_filter: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Builds a unified chronological audit trail of all scientist actions plus unique scientist list."""
    entries: list[dict[str, Any]] = []
    scientists_set = set()

    def _add(
        *,
        kind: str,
        actor: str,
        timestamp: str,
        title: str,
        detail: str,
        ref_id: str,
        sha256: str = "",
    ) -> None:
        norm_actor = normalize_scientist_principal(actor)
        if norm_actor:
            scientists_set.add(norm_actor)
        entries.append(
            {
                "kind": kind,
                "actor": norm_actor or "unknown",
                "timestamp_utc": str(timestamp or ""),
                "title": title,
                "detail": detail,
                "ref_id": ref_id,
                "sha256": sha256,
            }
        )

    for r in peer_reviews or []:
        _add(
            kind="peer_review",
            actor=str(r.get("author") or ""),
            timestamp=str(r.get("timestamp_utc") or ""),
            title=f"[{r.get('stance', 'COMMENT')}] Review on {r.get('target_id', '')}",
            detail=str(r.get("body") or ""),
            ref_id=str(r.get("target_id") or r.get("review_id") or ""),
            sha256=str(r.get("sha256") or ""),
        )
    for c in cosign_gates or []:
        _add(
            kind="cosign_gate",
            actor=str(c.get("actor") or ""),
            timestamp=str(c.get("timestamp_utc") or ""),
            title=f"[{c.get('action', 'SIGN')}] Stage Gate {c.get('stage_name') or c.get('stage_id', '')} ({c.get('actor_role', 'Scientist')})",
            detail=str(
                c.get("rationale")
                or (
                    f"Requested co-sign from {c.get('requested_colleague')}"
                    if c.get("requested_colleague")
                    else ""
                )
            ),
            ref_id=str(c.get("stage_id") or c.get("cosign_id") or ""),
            sha256=str(c.get("sha256") or ""),
        )
    for h in handoffs or []:
        act = str(h.get("resolved_by") or h.get("from_scientist") or "")
        _add(
            kind="handoff",
            actor=act,
            timestamp=str(h.get("updated_at_utc") or h.get("timestamp_utc") or ""),
            title=f"[{h.get('status', 'OPEN')}] Handoff {h.get('from_scientist', '')} -> {h.get('to_scientist', '')}",
            detail=str(h.get("resolution_note") or h.get("question") or ""),
            ref_id=str(h.get("target_ref") or h.get("handoff_id") or ""),
            sha256=str(h.get("latest_sha256") or h.get("sha256") or ""),
        )
    for n in notes or []:
        promo = (
            f" (promoted -> @{n['promoted_to_agent']})"
            if n.get("promoted_to_agent")
            else ""
        )
        _add(
            kind="scientist_note",
            actor=str(n.get("author") or ""),
            timestamp=str(n.get("timestamp_utc") or ""),
            title=f"Discussion: {n.get('topic', 'Program Discussion')}{promo}",
            detail=str(n.get("body") or ""),
            ref_id=str(n.get("note_id") or ""),
            sha256=str(n.get("sha256") or ""),
        )
    for w in wetlab_submissions or []:
        _add(
            kind="wetlab_submission",
            actor=str(w.get("submitted_by") or ""),
            timestamp=str(w.get("timestamp_utc") or ""),
            title=f"Wet-Lab Upload: {w.get('assay_name', 'Assay')} ({w.get('filename', '')})",
            detail=str(w.get("summary") or ""),
            ref_id=str(w.get("work_order_id") or w.get("submission_id") or ""),
            sha256=str(w.get("payload_sha256") or w.get("sha256") or ""),
        )
    for d in decision_log or []:
        dec_by = str(d.get("decided_by") or d.get("owner") or "").strip()
        if dec_by and ("@" in dec_by or dec_by.startswith("user:")):
            _add(
                kind="decision",
                actor=dec_by,
                timestamp=str(d.get("date") or ""),
                title=f"[{d.get('id', 'DEC')}] {d.get('title', 'Decision')}",
                detail=str(d.get("summary") or d.get("outcome") or ""),
                ref_id=str(d.get("id") or ""),
            )

    entries.sort(key=lambda e: e["timestamp_utc"], reverse=True)
    filt = normalize_scientist_principal(scientist_filter) if scientist_filter else ""
    if filt:
        entries = [e for e in entries if e["actor"].lower() == filt.lower()]
    return entries, sorted(scientists_set)


def build_collaboration_bundle(
    *,
    peer_reviews: Sequence[Mapping[str, Any]] = (),
    cosign_gates: Sequence[Mapping[str, Any]] = (),
    handoffs: Sequence[Mapping[str, Any]] = (),
    notes: Sequence[Mapping[str, Any]] = (),
    wetlab_submissions: Sequence[Mapping[str, Any]] = (),
    decision_log: Sequence[Mapping[str, Any]] = (),
    integrity_errors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Assembles the unified `collaboration` object attached to every Mission Control snapshot."""
    norm_reviews = [dict(r) for r in peer_reviews or [] if isinstance(r, Mapping)]
    norm_cosigns = [dict(c) for c in cosign_gates or [] if isinstance(c, Mapping)]
    collapsed_handoffs = collapse_scientist_handoffs(handoffs)
    norm_notes = sorted(
        [dict(n) for n in notes or [] if isinstance(n, Mapping)],
        key=lambda x: str(x.get("timestamp_utc") or ""),
        reverse=True,
    )
    norm_wetlab = sorted(
        [dict(w) for w in wetlab_submissions or [] if isinstance(w, Mapping)],
        key=lambda x: str(x.get("timestamp_utc") or ""),
        reverse=True,
    )
    audit_trail, scientists = build_scientist_audit_trail(
        peer_reviews=norm_reviews,
        cosign_gates=norm_cosigns,
        handoffs=collapsed_handoffs,
        notes=norm_notes,
        wetlab_submissions=norm_wetlab,
        decision_log=decision_log,
    )
    return {
        "peer_reviews": norm_reviews,
        "cosign_gates": aggregate_cosign_gates(norm_cosigns),
        "cosign_records": norm_cosigns,
        "handoffs": collapsed_handoffs,
        "open_handoffs_count": sum(
            1 for h in collapsed_handoffs if h.get("status") == "OPEN"
        ),
        "notes": norm_notes,
        "wetlab_submissions": norm_wetlab,
        "audit_trail": audit_trail,
        "scientists": scientists,
        "integrity_errors": dict(integrity_errors or {}),
    }
