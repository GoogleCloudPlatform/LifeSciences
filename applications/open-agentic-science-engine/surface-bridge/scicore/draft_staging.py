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

"""Governed draft-stage write-back with `DraftStagingReceipt` and human sign-off.

Implements the canonical `oase.draft-staging-receipt.v1` contract (GitHub #345):
- Stages validated, ready-to-import draft payloads behind a tamper-resistant human
  sign-off gate with zero autonomous finalization or write-back.
- Cryptographically binds every staged artifact (SHA-256), optional evidence lock
  (SHA-256), human sign-off decision (`signature_sha256`), and append-only audit trail
  (`entry_sha256` hash chain).
- Fail-closed on every error condition: empty/missing payload, invalid target,
  unapproved promotion (`DraftNotApprovedError`), post-approval payload tampering
  (`DraftIntegrityError`), or attempting to re-decide an already-rejected receipt.

Engineering Integrity Guarantees:
- Stdlib-only (`packages/scicore` zero-third-party-dependency contract).
- Never fabricates external ELN/LIMS/CRO API responses or synthetic approvals.
- Strictly `LOGGED_NOT_GATED` for cost policy; `human_signoff_required` is always `True`.
- Capability state: `LOCAL_DETERMINISTIC` for local staging, cryptographic verification,
  and human-approved promotion into a local destination directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DRAFT_STAGING_RECEIPT_SCHEMA = "oase.draft-staging-receipt.v1"
GATE_POLICY_LOGGED_NOT_GATED = "LOGGED_NOT_GATED"
CAPABILITY_LOCAL_DETERMINISTIC = "LOCAL_DETERMINISTIC"
CAPABILITY_LIVE_OPERATIONAL = "LIVE_OPERATIONAL"
CAPABILITY_UNAVAILABLE = "UNAVAILABLE"

STATUS_STAGED = "STAGED_AWAITING_SIGN_OFF"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_PROMOTED = "PROMOTED"

DRAFT_STAGING_STATUSES: tuple[str, ...] = (
    STATUS_STAGED,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_PROMOTED,
)
SIGN_OFF_DECISIONS: tuple[str, ...] = (STATUS_APPROVED, STATUS_REJECTED)
KNOWN_DRAFT_FORMATS: tuple[str, ...] = (
    "allotrope_adf",
    "benchling_json",
    "benchling_sdf",
    "cro_order_manifest",
    "ecl_sll",
    "markdown_dossier",
    "json",
    "text",
    "binary",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TARGET_SYSTEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class DraftStagingError(RuntimeError):
    """Base fail-closed error for governed draft-stage write-back operations."""


class DraftNotApprovedError(PermissionError, DraftStagingError):
    """Raised when promotion is attempted without a valid human `APPROVED` sign-off."""


class DraftIntegrityError(DraftStagingError):
    """Raised when SHA-256 payload, evidence lock, sign-off, or audit-chain checks fail."""


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path | str) -> tuple[str, int]:
    """Computes lowercase 64-hex SHA-256 digest and byte size of a regular file."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"File does not exist: {p}")
    if not p.is_file():
        raise DraftStagingError(f"Expected a regular file, got: {p}")
    h = hashlib.sha256()
    total = 0
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def compute_sign_off_signature(
    *,
    receipt_id: str,
    payload_sha256: str,
    decision: str,
    reviewer: str,
    decided_at_utc: str,
    rationale: str,
) -> str:
    """Computes the deterministic SHA-256 chain digest binding a human sign-off."""
    canonical = _canonical_json_bytes(
        {
            "receipt_id": str(receipt_id),
            "payload_sha256": str(payload_sha256),
            "decision": str(decision),
            "reviewer": str(reviewer),
            "decided_at_utc": str(decided_at_utc),
            "rationale": str(rationale),
        }
    )
    return _sha256_hex(canonical)


def _compute_audit_entry_hash(entry_without_hash: Mapping[str, Any]) -> str:
    return _sha256_hex(_canonical_json_bytes(dict(entry_without_hash)))


def _make_audit_entry(
    *,
    seq: int,
    event: str,
    from_status: str | None,
    to_status: str,
    timestamp_utc: str,
    actor: str,
    details: dict[str, Any],
    prev_entry_sha256: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "seq": int(seq),
        "event": str(event),
        "from_status": from_status,
        "to_status": str(to_status),
        "timestamp_utc": str(timestamp_utc),
        "actor": str(actor),
        "details": dict(details),
        "prev_entry_sha256": prev_entry_sha256,
    }
    body["entry_sha256"] = _compute_audit_entry_hash(body)
    return body


def infer_draft_format(path: Path, target_system: str) -> str:
    """Infers a canonical `draft_format` from file extension and target system."""
    suffix = path.suffix.lower()
    target_lc = target_system.lower()
    if suffix == ".adf" or "allotrope" in target_lc:
        return "allotrope_adf"
    if suffix == ".sdf":
        return "benchling_sdf"
    if suffix in (".sll", ".wl", ".m") or "ecl" in target_lc:
        return "ecl_sll"
    if suffix == ".json":
        if "benchling" in target_lc:
            return "benchling_json"
        if "cro" in target_lc:
            return "cro_order_manifest"
        return "json"
    if suffix in (".md", ".markdown"):
        return "markdown_dossier"
    if suffix in (".txt", ".csv", ".tsv", ".yaml", ".yml", ".xml"):
        return "text"
    return "binary"


def _build_diff_summary(
    *,
    source_path: Path,
    payload_bytes: int,
    target_system: str,
    target_path_or_uri: str,
    draft_format: str,
) -> dict[str, Any]:
    """Computes deterministic, non-fabricated payload metadata for human review."""
    raw = source_path.read_bytes()
    is_binary = b"\x00" in raw
    line_count: int | None = None
    preview_lines: list[str] = []
    if not is_binary:
        try:
            text = raw.decode("utf-8")
            lines = text.splitlines()
            line_count = len(lines)
            preview_lines = [ln[:200] for ln in lines[:5]]
        except UnicodeDecodeError:
            is_binary = True
    return {
        "source_filename": source_path.name,
        "payload_bytes": int(payload_bytes),
        "is_binary": is_binary,
        "line_count": line_count,
        "preview_lines": preview_lines,
        "target_system": target_system,
        "target_path_or_uri": target_path_or_uri,
        "draft_format": draft_format,
    }


def _build_readonly_review_fields(
    *,
    receipt_id: str,
    target_system: str,
    target_path_or_uri: str,
    draft_format: str,
    payload_sha256: str,
    payload_bytes: int,
    evidence_lock_sha256: str | None,
    capability_state: str,
) -> tuple[dict[str, Any], ...]:
    fields: list[dict[str, Any]] = [
        {
            "key": "receipt_id",
            "label": "Draft Receipt ID",
            "value": receipt_id,
            "readonly": True,
        },
        {
            "key": "target_system",
            "label": "Target System",
            "value": target_system,
            "readonly": True,
        },
        {
            "key": "draft_format",
            "label": "Draft Format",
            "value": draft_format,
            "readonly": True,
        },
        {
            "key": "target_path_or_uri",
            "label": "Target Path / URI",
            "value": target_path_or_uri,
            "readonly": True,
        },
        {
            "key": "payload_sha256",
            "label": "Payload SHA-256",
            "value": payload_sha256,
            "readonly": True,
        },
        {
            "key": "payload_bytes",
            "label": "Payload Bytes",
            "value": str(payload_bytes),
            "readonly": True,
        },
        {
            "key": "human_signoff_required",
            "label": "Human Sign-Off Required",
            "value": "true",
            "readonly": True,
        },
        {
            "key": "capability_state",
            "label": "Capability State",
            "value": capability_state,
            "readonly": True,
        },
    ]
    if evidence_lock_sha256:
        fields.append(
            {
                "key": "evidence_lock_sha256",
                "label": "Evidence Lock SHA-256",
                "value": evidence_lock_sha256,
                "readonly": True,
            }
        )
    return tuple(fields)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    encoded = (
        json.dumps(dict(payload), indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    )
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


@dataclass(frozen=True)
class DraftStagingReceipt:
    """Immutable governed draft-stage write-back receipt (`oase.draft-staging-receipt.v1`)."""

    schema: str
    receipt_id: str
    created_at_utc: str
    status: str
    target_system: str
    target_path_or_uri: str
    draft_format: str
    human_signoff_required: bool
    payload_sha256: str
    payload_bytes: int
    evidence_lock_sha256: str | None
    evidence_lock_path: str | None
    staged_artifact_path: str
    source_path: str
    diff_summary: dict[str, Any]
    readonly_review_fields: tuple[dict[str, Any], ...]
    capability_state: str
    gate_policy: str
    sign_off: dict[str, Any] | None
    promoted_artifact_path: str | None
    promoted_at_utc: str | None
    audit_trail: tuple[dict[str, Any], ...]

    @property
    def sha256_payload(self) -> str:
        """Canonical alias for `payload_sha256`."""
        return self.payload_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "created_at_utc": self.created_at_utc,
            "status": self.status,
            "target_system": self.target_system,
            "target_path_or_uri": self.target_path_or_uri,
            "draft_format": self.draft_format,
            "human_signoff_required": self.human_signoff_required,
            "payload_sha256": self.payload_sha256,
            "sha256_payload": self.payload_sha256,
            "payload_bytes": self.payload_bytes,
            "evidence_lock_sha256": self.evidence_lock_sha256,
            "evidence_lock_path": self.evidence_lock_path,
            "staged_artifact_path": self.staged_artifact_path,
            "source_path": self.source_path,
            "diff_summary": json.loads(json.dumps(self.diff_summary)),
            "readonly_review_fields": [dict(f) for f in self.readonly_review_fields],
            "capability_state": self.capability_state,
            "gate_policy": self.gate_policy,
            "sign_off": dict(self.sign_off)
            if isinstance(self.sign_off, dict)
            else None,
            "promoted_artifact_path": self.promoted_artifact_path,
            "promoted_at_utc": self.promoted_at_utc,
            "audit_trail": [json.loads(json.dumps(e)) for e in self.audit_trail],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DraftStagingReceipt:
        if not isinstance(raw, Mapping):
            raise DraftStagingError(
                f"Receipt payload must be a JSON object, got {type(raw).__name__}"
            )
        schema = str(raw.get("schema") or "").strip()
        if schema != DRAFT_STAGING_RECEIPT_SCHEMA:
            raise DraftStagingError(
                f"Invalid receipt schema {schema!r}; expected {DRAFT_STAGING_RECEIPT_SCHEMA!r}."
            )
        receipt_id = str(raw.get("receipt_id") or "").strip()
        if not receipt_id:
            raise DraftStagingError("Receipt missing required non-empty `receipt_id`.")
        created_at_utc = str(raw.get("created_at_utc") or "").strip()
        if not created_at_utc:
            raise DraftStagingError("Receipt missing required `created_at_utc`.")
        status = str(raw.get("status") or "").strip()
        if status not in DRAFT_STAGING_STATUSES:
            raise DraftStagingError(
                f"Invalid receipt status {status!r}; expected one of {DRAFT_STAGING_STATUSES}."
            )
        target_system = str(raw.get("target_system") or "").strip()
        if not target_system or not _TARGET_SYSTEM_RE.match(target_system):
            raise DraftStagingError(
                f"Invalid or empty `target_system`: {target_system!r}."
            )
        target_path_or_uri = str(raw.get("target_path_or_uri") or "").strip()
        if not target_path_or_uri:
            raise DraftStagingError(
                "Receipt missing required non-empty `target_path_or_uri`."
            )
        draft_format = str(raw.get("draft_format") or "").strip()
        if not draft_format:
            raise DraftStagingError(
                "Receipt missing required non-empty `draft_format`."
            )

        if raw.get("human_signoff_required") is not True:
            raise DraftIntegrityError(
                "Fail-closed: `human_signoff_required` must strictly be `true` on every DraftStagingReceipt."
            )

        payload_sha256 = (
            str(raw.get("payload_sha256") or raw.get("sha256_payload") or "")
            .strip()
            .lower()
        )
        if not _SHA256_HEX_RE.match(payload_sha256):
            raise DraftIntegrityError(f"Invalid `payload_sha256`: {payload_sha256!r}.")
        if raw.get("sha256_payload") is not None:
            alias_sha = str(raw.get("sha256_payload") or "").strip().lower()
            if alias_sha != payload_sha256:
                raise DraftIntegrityError(
                    f"Mismatched `payload_sha256` ({payload_sha256}) vs `sha256_payload` ({alias_sha})."
                )

        payload_bytes_raw = raw.get("payload_bytes")
        if (
            isinstance(payload_bytes_raw, bool)
            or not isinstance(payload_bytes_raw, int)
            or payload_bytes_raw <= 0
        ):
            raise DraftStagingError(
                f"`payload_bytes` must be a positive integer, got {payload_bytes_raw!r}."
            )

        ev_sha_raw = raw.get("evidence_lock_sha256")
        ev_sha: str | None = None
        if ev_sha_raw is not None:
            ev_sha = str(ev_sha_raw).strip().lower()
            if not _SHA256_HEX_RE.match(ev_sha):
                raise DraftIntegrityError(
                    f"Invalid `evidence_lock_sha256`: {ev_sha_raw!r}."
                )
        ev_path = (
            str(raw.get("evidence_lock_path")).strip()
            if raw.get("evidence_lock_path")
            else None
        )

        staged_artifact_path = str(raw.get("staged_artifact_path") or "").strip()
        if not staged_artifact_path:
            raise DraftStagingError("Receipt missing required `staged_artifact_path`.")
        source_path = str(raw.get("source_path") or "").strip()

        diff_summary = raw.get("diff_summary")
        if not isinstance(diff_summary, dict):
            raise DraftStagingError("Receipt missing required object `diff_summary`.")

        raw_fields = raw.get("readonly_review_fields")
        if not isinstance(raw_fields, list):
            readonly_fields = _build_readonly_review_fields(
                receipt_id=receipt_id,
                target_system=target_system,
                target_path_or_uri=target_path_or_uri,
                draft_format=draft_format,
                payload_sha256=payload_sha256,
                payload_bytes=payload_bytes_raw,
                evidence_lock_sha256=ev_sha,
                capability_state=str(
                    raw.get("capability_state") or CAPABILITY_LOCAL_DETERMINISTIC
                ),
            )
        else:
            readonly_fields = tuple(dict(f) for f in raw_fields if isinstance(f, dict))

        capability_state = str(
            raw.get("capability_state") or CAPABILITY_LOCAL_DETERMINISTIC
        ).strip()
        gate_policy = str(
            raw.get("gate_policy") or GATE_POLICY_LOGGED_NOT_GATED
        ).strip()

        sign_off_raw = raw.get("sign_off")
        sign_off: dict[str, Any] | None = (
            dict(sign_off_raw) if isinstance(sign_off_raw, dict) else None
        )

        promoted_artifact_path = (
            str(raw.get("promoted_artifact_path")).strip()
            if raw.get("promoted_artifact_path")
            else None
        )
        promoted_at_utc = (
            str(raw.get("promoted_at_utc")).strip()
            if raw.get("promoted_at_utc")
            else None
        )

        raw_trail = raw.get("audit_trail")
        if not isinstance(raw_trail, list) or not raw_trail:
            raise DraftIntegrityError(
                "Receipt missing required non-empty `audit_trail`."
            )
        if not all(isinstance(e, dict) for e in raw_trail):
            raise DraftIntegrityError(
                "Receipt `audit_trail` must contain only JSON object entries."
            )
        audit_trail = tuple(dict(e) for e in raw_trail)

        return cls(
            schema=schema,
            receipt_id=receipt_id,
            created_at_utc=created_at_utc,
            status=status,
            target_system=target_system,
            target_path_or_uri=target_path_or_uri,
            draft_format=draft_format,
            human_signoff_required=True,
            payload_sha256=payload_sha256,
            payload_bytes=payload_bytes_raw,
            evidence_lock_sha256=ev_sha,
            evidence_lock_path=ev_path,
            staged_artifact_path=staged_artifact_path,
            source_path=source_path,
            diff_summary=json.loads(json.dumps(diff_summary)),
            readonly_review_fields=readonly_fields,
            capability_state=capability_state,
            gate_policy=gate_policy,
            sign_off=sign_off,
            promoted_artifact_path=promoted_artifact_path,
            promoted_at_utc=promoted_at_utc,
            audit_trail=audit_trail,
        )


def load_receipt(receipt_path: Path | str) -> DraftStagingReceipt:
    """Loads and validates a `DraftStagingReceipt` JSON file fail-closed."""
    p = Path(receipt_path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"DraftStagingReceipt not found: {p}")
    try:
        parsed = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DraftIntegrityError(
            f"Malformed DraftStagingReceipt JSON at {p}: {exc}"
        ) from exc
    return DraftStagingReceipt.from_dict(parsed)


def stage_draft(
    input_path: Path | str,
    *,
    target_system: str,
    target_path_or_uri: str | None = None,
    draft_format: str | None = None,
    evidence_lock_path: Path | str | None = None,
    staging_dir: Path | str | None = None,
    campaign_dir: Path | str | None = None,
    actor: str | None = None,
) -> tuple[DraftStagingReceipt, Path]:
    """Stages a validated draft payload into a governed staging directory with a SHA-256 receipt.

    Never promotes or writes to an external system; initial status is strictly
    `STAGED_AWAITING_SIGN_OFF` with `human_signoff_required=True`.
    """
    src = Path(input_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Draft input file does not exist: {src}")
    if not src.is_file():
        raise DraftStagingError(f"Draft input must be a regular file: {src}")

    payload_sha256, payload_bytes = compute_file_sha256(src)
    if payload_bytes <= 0:
        raise DraftStagingError(
            f"Refusing to stage empty (0-byte) draft payload: {src}"
        )

    norm_target = str(target_system or "").strip()
    if not norm_target or not _TARGET_SYSTEM_RE.match(norm_target):
        raise ValueError(
            f"Invalid `target_system` {target_system!r}; must be non-empty alphanumeric/._:/- identifier."
        )

    safe_name = _SAFE_FILENAME_RE.sub("_", src.name).strip("._") or "staged_draft.dat"
    if not Path(safe_name).suffix and src.suffix:
        safe_name = f"{safe_name}{src.suffix}"

    norm_target_path = (
        str(target_path_or_uri or "").strip() or f"{norm_target}://drafts/{safe_name}"
    )
    norm_format = str(draft_format or "").strip() or infer_draft_format(
        src, norm_target
    )
    if not norm_format:
        raise ValueError("`draft_format` must be non-empty.")

    ev_sha: str | None = None
    ev_resolved_str: str | None = None
    if evidence_lock_path is not None and str(evidence_lock_path).strip():
        ev_p = Path(evidence_lock_path).expanduser().resolve()
        if not ev_p.exists() or not ev_p.is_file():
            raise FileNotFoundError(f"Evidence lock file does not exist: {ev_p}")
        ev_sha, ev_bytes = compute_file_sha256(ev_p)
        if ev_bytes <= 0:
            raise DraftIntegrityError(f"Evidence lock file is empty (0 bytes): {ev_p}")
        if ev_p.suffix.lower() == ".json":
            try:
                json.loads(ev_p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise DraftIntegrityError(
                    f"Evidence lock JSON at {ev_p} is malformed: {exc}"
                ) from exc
        ev_resolved_str = str(ev_p)

    now_utc = _now_utc_iso()
    ts_compact = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    receipt_id = f"draft-{ts_compact}-{payload_sha256[:12]}-{secrets.token_hex(3)}"

    if staging_dir is not None and str(staging_dir).strip():
        base_staging = Path(staging_dir).expanduser().resolve()
    elif campaign_dir is not None and str(campaign_dir).strip():
        base_staging = Path(campaign_dir).expanduser().resolve() / "staged_drafts"
    else:
        base_staging = Path.cwd().resolve() / "staged_drafts"

    receipt_dir = base_staging / receipt_id
    receipt_dir.mkdir(parents=True, exist_ok=True)

    staged_artifact = receipt_dir / safe_name
    shutil.copy2(src, staged_artifact)

    # Verify bit-exact parity of the staged copy immediately after copy
    copied_sha, copied_bytes = compute_file_sha256(staged_artifact)
    if copied_sha != payload_sha256 or copied_bytes != payload_bytes:
        raise DraftIntegrityError(
            f"Staged copy hash mismatch: source={payload_sha256} ({payload_bytes} B) "
            f"!= staged={copied_sha} ({copied_bytes} B)"
        )

    diff_summary = _build_diff_summary(
        source_path=src,
        payload_bytes=payload_bytes,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
    )
    readonly_fields = _build_readonly_review_fields(
        receipt_id=receipt_id,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
        payload_sha256=payload_sha256,
        payload_bytes=payload_bytes,
        evidence_lock_sha256=ev_sha,
        capability_state=CAPABILITY_LOCAL_DETERMINISTIC,
    )
    first_entry = _make_audit_entry(
        seq=1,
        event="DRAFT_STAGED",
        from_status=None,
        to_status=STATUS_STAGED,
        timestamp_utc=now_utc,
        actor=str(actor or os.environ.get("USER") or "oase-staging"),
        details={
            "source_path": str(src),
            "staged_artifact_path": str(staged_artifact),
            "payload_sha256": payload_sha256,
            "payload_bytes": payload_bytes,
            "evidence_lock_sha256": ev_sha,
        },
        prev_entry_sha256=None,
    )

    receipt = DraftStagingReceipt(
        schema=DRAFT_STAGING_RECEIPT_SCHEMA,
        receipt_id=receipt_id,
        created_at_utc=now_utc,
        status=STATUS_STAGED,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
        human_signoff_required=True,
        payload_sha256=payload_sha256,
        payload_bytes=payload_bytes,
        evidence_lock_sha256=ev_sha,
        evidence_lock_path=ev_resolved_str,
        staged_artifact_path=str(staged_artifact),
        source_path=str(src),
        diff_summary=diff_summary,
        readonly_review_fields=readonly_fields,
        capability_state=CAPABILITY_LOCAL_DETERMINISTIC,
        gate_policy=GATE_POLICY_LOGGED_NOT_GATED,
        sign_off=None,
        promoted_artifact_path=None,
        promoted_at_utc=None,
        audit_trail=(first_entry,),
    )

    receipt_path = receipt_dir / f"{receipt_id}.receipt.json"
    _atomic_write_json(receipt_path, receipt.to_dict())
    return receipt, receipt_path


def _normalize_decision(decision: str) -> str:
    raw = str(decision or "").strip().upper()
    if raw in ("APPROVE", "APPROVED"):
        return STATUS_APPROVED
    if raw in ("REJECT", "REJECTED"):
        return STATUS_REJECTED
    raise ValueError(
        f"Invalid sign-off decision {decision!r}; expected 'approve'/'APPROVED' or 'reject'/'REJECTED'."
    )


def _verify_staged_artifact_hash(receipt: DraftStagingReceipt) -> None:
    staged = Path(receipt.staged_artifact_path)
    if not staged.exists() or not staged.is_file():
        raise DraftIntegrityError(f"Staged artifact missing: {staged}")
    actual_sha, actual_bytes = compute_file_sha256(staged)
    if actual_sha != receipt.payload_sha256 or actual_bytes != receipt.payload_bytes:
        raise DraftIntegrityError(
            f"Staged artifact tampered: expected sha256={receipt.payload_sha256} ({receipt.payload_bytes} B), "
            f"observed sha256={actual_sha} ({actual_bytes} B) at {staged}"
        )


def _verify_evidence_lock_hash(receipt: DraftStagingReceipt) -> None:
    if receipt.evidence_lock_sha256 is None:
        return
    if not receipt.evidence_lock_path:
        raise DraftIntegrityError(
            "Receipt binds `evidence_lock_sha256` without `evidence_lock_path`."
        )
    ev_p = Path(receipt.evidence_lock_path)
    if not ev_p.exists() or not ev_p.is_file():
        raise DraftIntegrityError(f"Bound evidence lock file missing: {ev_p}")
    actual_sha, _ = compute_file_sha256(ev_p)
    if actual_sha != receipt.evidence_lock_sha256:
        raise DraftIntegrityError(
            f"Evidence lock hash mismatch: expected {receipt.evidence_lock_sha256}, observed {actual_sha}"
        )


def _verify_sign_off_signature(
    receipt: DraftStagingReceipt, *, check_status_consistency: bool = True
) -> None:
    if receipt.status == STATUS_STAGED and receipt.sign_off is not None:
        raise DraftIntegrityError(
            f"Receipt in status {STATUS_STAGED!r} must not carry a `sign_off` block."
        )
    if receipt.sign_off is None:
        raise DraftIntegrityError("Receipt missing required `sign_off` block.")
    so = receipt.sign_off
    reviewer = str(so.get("reviewer") or "").strip()
    rationale = str(so.get("rationale") or "").strip()
    decision = str(so.get("decision") or "").strip().upper()
    decided_at = str(so.get("decided_at_utc") or "").strip()
    sig = str(so.get("signature_sha256") or "").strip().lower()
    if (
        not reviewer
        or not rationale
        or decision not in SIGN_OFF_DECISIONS
        or not decided_at
    ):
        raise DraftIntegrityError("Incomplete `sign_off` block on DraftStagingReceipt.")
    expected_sig = compute_sign_off_signature(
        receipt_id=receipt.receipt_id,
        payload_sha256=receipt.payload_sha256,
        decision=decision,
        reviewer=reviewer,
        decided_at_utc=decided_at,
        rationale=rationale,
    )
    if sig != expected_sig:
        raise DraftIntegrityError(
            f"Sign-off signature verification failed: recorded={sig!r} != expected={expected_sig!r}"
        )
    if check_status_consistency and (
        (
            receipt.status in (STATUS_APPROVED, STATUS_PROMOTED)
            and decision != STATUS_APPROVED
        )
        or (receipt.status == STATUS_REJECTED and decision != STATUS_REJECTED)
    ):
        raise DraftIntegrityError(
            f"Sign-off decision {decision!r} contradicts receipt status {receipt.status!r}."
        )


def _verify_audit_chain(receipt: DraftStagingReceipt) -> None:
    prev_hash: str | None = None
    for idx, entry in enumerate(receipt.audit_trail, start=1):
        if entry.get("seq") != idx:
            raise DraftIntegrityError(
                f"Audit trail sequence gap at index {idx}: got seq={entry.get('seq')!r}"
            )
        if entry.get("prev_entry_sha256") != prev_hash:
            raise DraftIntegrityError(
                f"Audit trail chain broken at seq={idx}: prev={entry.get('prev_entry_sha256')!r} != {prev_hash!r}"
            )
        recorded_hash = str(entry.get("entry_sha256") or "").strip().lower()
        body = {k: v for k, v in entry.items() if k != "entry_sha256"}
        expected_hash = _compute_audit_entry_hash(body)
        if recorded_hash != expected_hash:
            raise DraftIntegrityError(
                f"Audit trail entry tampered at seq={idx}: recorded={recorded_hash!r} != expected={expected_hash!r}"
            )
        prev_hash = recorded_hash
    if receipt.audit_trail:
        last_to = str(receipt.audit_trail[-1].get("to_status") or "").strip().upper()
        if last_to != receipt.status:
            raise DraftIntegrityError(
                f"Audit trail final to_status {last_to!r} contradicts receipt status {receipt.status!r}."
            )


def record_sign_off(
    receipt_path: Path | str,
    *,
    decision: str,
    reviewer: str,
    rationale: str,
) -> DraftStagingReceipt:
    """Records an auditable human sign-off (`APPROVED` or `REJECTED`) on a staged draft receipt."""
    norm_decision = _normalize_decision(decision)
    norm_reviewer = str(reviewer or "").strip()
    norm_rationale = str(rationale or "").strip()
    if not norm_reviewer:
        raise ValueError("Human sign-off requires a non-empty `reviewer`.")
    if not norm_rationale:
        raise ValueError("Human sign-off requires a non-empty `rationale`.")

    rpath = Path(receipt_path).expanduser().resolve()
    receipt = load_receipt(rpath)

    if receipt.status == STATUS_REJECTED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already REJECTED; cannot transition to {norm_decision}."
        )
    if receipt.status == STATUS_PROMOTED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already PROMOTED; sign-off is immutable."
        )
    if receipt.status == STATUS_APPROVED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already APPROVED; cannot re-sign."
        )
    if receipt.status != STATUS_STAGED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is in status {receipt.status!r}; expected {STATUS_STAGED!r}."
        )

    # Verify staged payload & audit chain integrity BEFORE accepting a human sign-off
    _verify_staged_artifact_hash(receipt)
    _verify_evidence_lock_hash(receipt)
    _verify_audit_chain(receipt)

    decided_at = _now_utc_iso()
    sig_sha256 = compute_sign_off_signature(
        receipt_id=receipt.receipt_id,
        payload_sha256=receipt.payload_sha256,
        decision=norm_decision,
        reviewer=norm_reviewer,
        decided_at_utc=decided_at,
        rationale=norm_rationale,
    )
    sign_off_block: dict[str, Any] = {
        "reviewer": norm_reviewer,
        "decision": norm_decision,
        "decided_at_utc": decided_at,
        "rationale": norm_rationale,
        "signature_sha256": sig_sha256,
    }
    prev_hash = receipt.audit_trail[-1]["entry_sha256"]
    new_entry = _make_audit_entry(
        seq=len(receipt.audit_trail) + 1,
        event=f"HUMAN_SIGN_OFF_{norm_decision}",
        from_status=receipt.status,
        to_status=norm_decision,
        timestamp_utc=decided_at,
        actor=norm_reviewer,
        details={
            "decision": norm_decision,
            "rationale": norm_rationale,
            "signature_sha256": sig_sha256,
        },
        prev_entry_sha256=prev_hash,
    )

    updated = DraftStagingReceipt(
        schema=receipt.schema,
        receipt_id=receipt.receipt_id,
        created_at_utc=receipt.created_at_utc,
        status=norm_decision,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        human_signoff_required=True,
        payload_sha256=receipt.payload_sha256,
        payload_bytes=receipt.payload_bytes,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        evidence_lock_path=receipt.evidence_lock_path,
        staged_artifact_path=receipt.staged_artifact_path,
        source_path=receipt.source_path,
        diff_summary=receipt.diff_summary,
        readonly_review_fields=receipt.readonly_review_fields,
        capability_state=receipt.capability_state,
        gate_policy=receipt.gate_policy,
        sign_off=sign_off_block,
        promoted_artifact_path=None,
        promoted_at_utc=None,
        audit_trail=(*receipt.audit_trail, new_entry),
    )
    _atomic_write_json(rpath, updated.to_dict())
    return updated


def promote_draft(
    receipt_path: Path | str,
    *,
    destination_dir: Path | str,
    actor: str | None = None,
) -> DraftStagingReceipt:
    """Promotes an `APPROVED` draft to `destination_dir` after full cryptographic verification.

    Fail-closed:
    - Refuses with `DraftNotApprovedError` (subclass of `PermissionError`) if status != `APPROVED`.
    - Refuses with `DraftIntegrityError` if staged file hash, evidence lock hash, sign-off
      signature, or audit chain has been tampered with.
    """
    rpath = Path(receipt_path).expanduser().resolve()
    receipt = load_receipt(rpath)

    if receipt.status != STATUS_APPROVED:
        raise DraftNotApprovedError(
            f"Fail-closed: cannot promote draft {receipt.receipt_id} in status {receipt.status!r}; "
            f"explicit human sign-off (`{STATUS_APPROVED}`) is required first."
        )

    _verify_sign_off_signature(receipt, check_status_consistency=False)
    if str((receipt.sign_off or {}).get("decision") or "").upper() != STATUS_APPROVED:
        raise DraftNotApprovedError(
            f"Fail-closed: receipt {receipt.receipt_id} sign_off.decision is not {STATUS_APPROVED}."
        )
    _verify_staged_artifact_hash(receipt)
    _verify_evidence_lock_hash(receipt)
    _verify_audit_chain(receipt)

    dest_dir = Path(destination_dir).expanduser().resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    staged_file = Path(receipt.staged_artifact_path)
    if staged_file.is_symlink():
        raise DraftIntegrityError(
            f"Refusing to promote symlinked staged artifact: {staged_file}"
        )
    dest_file = dest_dir / staged_file.name
    if dest_file.is_symlink():
        raise DraftIntegrityError(
            f"Refusing to overwrite symlinked promotion target: {dest_file}"
        )
    shutil.copy2(staged_file, dest_file)

    promoted_sha, promoted_bytes = compute_file_sha256(dest_file)
    if (
        promoted_sha != receipt.payload_sha256
        or promoted_bytes != receipt.payload_bytes
    ):
        raise DraftIntegrityError(
            f"Promoted artifact hash mismatch at {dest_file}: expected {receipt.payload_sha256}, "
            f"observed {promoted_sha}"
        )

    promoted_at = _now_utc_iso()
    prev_hash = receipt.audit_trail[-1]["entry_sha256"]
    promo_entry = _make_audit_entry(
        seq=len(receipt.audit_trail) + 1,
        event="DRAFT_PROMOTED",
        from_status=receipt.status,
        to_status=STATUS_PROMOTED,
        timestamp_utc=promoted_at,
        actor=str(
            actor
            or (receipt.sign_off or {}).get("reviewer")
            or os.environ.get("USER")
            or "oase-promote"
        ),
        details={
            "destination_dir": str(dest_dir),
            "promoted_artifact_path": str(dest_file),
            "payload_sha256": promoted_sha,
            "payload_bytes": promoted_bytes,
        },
        prev_entry_sha256=prev_hash,
    )

    updated = DraftStagingReceipt(
        schema=receipt.schema,
        receipt_id=receipt.receipt_id,
        created_at_utc=receipt.created_at_utc,
        status=STATUS_PROMOTED,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        human_signoff_required=True,
        payload_sha256=receipt.payload_sha256,
        payload_bytes=receipt.payload_bytes,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        evidence_lock_path=receipt.evidence_lock_path,
        staged_artifact_path=receipt.staged_artifact_path,
        source_path=receipt.source_path,
        diff_summary=receipt.diff_summary,
        readonly_review_fields=receipt.readonly_review_fields,
        capability_state=receipt.capability_state,
        gate_policy=receipt.gate_policy,
        sign_off=receipt.sign_off,
        promoted_artifact_path=str(dest_file),
        promoted_at_utc=promoted_at,
        audit_trail=(*receipt.audit_trail, promo_entry),
    )
    _atomic_write_json(rpath, updated.to_dict())
    return updated


def verify_receipt(receipt_path: Path | str) -> dict[str, Any]:
    """Audits a `DraftStagingReceipt` and its staged/promoted artifacts end-to-end."""
    rpath = Path(receipt_path).expanduser().resolve()
    errors: list[str] = []
    checks: dict[str, str] = {
        "schema": "FAIL",
        "staged_payload_sha256": "NOT_ASSESSED",
        "evidence_lock_sha256": "NOT_ASSESSED",
        "sign_off_signature": "NOT_ASSESSED",
        "audit_chain": "NOT_ASSESSED",
        "promoted_payload_sha256": "NOT_ASSESSED",
    }

    try:
        receipt = load_receipt(rpath)
        checks["schema"] = "PASS"
    except (FileNotFoundError, DraftStagingError, ValueError) as exc:
        errors.append(f"schema: {exc}")
        return {
            "valid": False,
            "receipt_path": str(rpath),
            "receipt_id": None,
            "status": None,
            "checks": checks,
            "errors": errors,
            "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
            "gate_policy": GATE_POLICY_LOGGED_NOT_GATED,
        }

    try:
        _verify_staged_artifact_hash(receipt)
        checks["staged_payload_sha256"] = "PASS"
    except (DraftIntegrityError, FileNotFoundError, OSError) as exc:
        checks["staged_payload_sha256"] = "FAIL"
        errors.append(f"staged_payload_sha256: {exc}")

    if receipt.evidence_lock_sha256 is not None:
        try:
            _verify_evidence_lock_hash(receipt)
            checks["evidence_lock_sha256"] = "PASS"
        except (DraftIntegrityError, FileNotFoundError, OSError) as exc:
            checks["evidence_lock_sha256"] = "FAIL"
            errors.append(f"evidence_lock_sha256: {exc}")

    if (
        receipt.status in (STATUS_APPROVED, STATUS_REJECTED, STATUS_PROMOTED)
        or receipt.sign_off is not None
    ):
        try:
            _verify_sign_off_signature(receipt)
            checks["sign_off_signature"] = "PASS"
        except DraftIntegrityError as exc:
            checks["sign_off_signature"] = "FAIL"
            errors.append(f"sign_off_signature: {exc}")

    try:
        _verify_audit_chain(receipt)
        checks["audit_chain"] = "PASS"
    except DraftIntegrityError as exc:
        checks["audit_chain"] = "FAIL"
        errors.append(f"audit_chain: {exc}")

    if receipt.status == STATUS_PROMOTED:
        if not receipt.promoted_artifact_path:
            checks["promoted_payload_sha256"] = "FAIL"
            errors.append(
                "promoted_payload_sha256: status is PROMOTED but `promoted_artifact_path` is empty."
            )
        else:
            pfile = Path(receipt.promoted_artifact_path)
            if not pfile.exists() or not pfile.is_file():
                checks["promoted_payload_sha256"] = "FAIL"
                errors.append(
                    f"promoted_payload_sha256: promoted artifact missing at {pfile}"
                )
            else:
                psha, pbytes = compute_file_sha256(pfile)
                if psha == receipt.payload_sha256 and pbytes == receipt.payload_bytes:
                    checks["promoted_payload_sha256"] = "PASS"
                else:
                    checks["promoted_payload_sha256"] = "FAIL"
                    errors.append(
                        f"promoted_payload_sha256: expected {receipt.payload_sha256} ({receipt.payload_bytes} B), "
                        f"observed {psha} ({pbytes} B)"
                    )

    return {
        "valid": len(errors) == 0,
        "receipt_path": str(rpath),
        "receipt_id": receipt.receipt_id,
        "status": receipt.status,
        "target_system": receipt.target_system,
        "draft_format": receipt.draft_format,
        "payload_sha256": receipt.payload_sha256,
        "human_signoff_required": receipt.human_signoff_required,
        "checks": checks,
        "errors": errors,
        "capability_state": receipt.capability_state,
        "gate_policy": receipt.gate_policy,
    }


def list_staged_drafts(
    staging_dir: Path | str,
    *,
    status_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Lists all `DraftStagingReceipt` JSON files under `staging_dir` (newest first).

    Never fabricates drafts when `staging_dir` does not exist or is empty.
    """
    base = Path(staging_dir).expanduser().resolve()
    if not base.exists() or not base.is_dir():
        return []

    norm_filter = str(status_filter or "").strip().upper() or None
    if norm_filter is not None and norm_filter not in DRAFT_STAGING_STATUSES:
        raise ValueError(
            f"Invalid status_filter {status_filter!r}; expected one of {DRAFT_STAGING_STATUSES}."
        )

    candidates: list[Path] = []
    candidates.extend(sorted(base.glob("*.receipt.json")))
    candidates.extend(sorted(base.glob("*/*.receipt.json")))

    seen: set[Path] = set()
    rows: list[dict[str, Any]] = []
    for rpath in candidates:
        resolved = rpath.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        receipt = load_receipt(resolved)
        if norm_filter is not None and receipt.status != norm_filter:
            continue
        entry = receipt.to_dict()
        entry["receipt_path"] = str(resolved)
        rows.append(entry)

    rows.sort(key=lambda r: str(r.get("created_at_utc") or ""), reverse=True)
    return rows
