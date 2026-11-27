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

"""The decision record: rationale that survives personnel turnover (P3).

A campaign runs three to six years and changes hands. Whoever opens the record
in year four will not have been in the room and cannot ask anyone. "Killed:
undruggable" is useless to them. They need to know who decided, what else was
on the table and why it lost, what evidence was in hand, **what the decision
was contingent on**, what the system recommended, and whether a human
overrode that recommendation.

Each entry carries exactly those fields. The record is append-only JSONL. Each
line is hash-chained to the line before it, so an edit to history is detected
on read rather than silently believed. There is no API that rewrites an entry.
A decision is reversed by appending a new entry that ``supersedes`` it, and
both entries remain in the record.

The Resurrection Doctrine as a query
------------------------------------
``contingent_on`` names capabilities by their id in a capability registry
(pharma's ``capabilities.toml``). :func:`resurrection_candidates` joins the
live, unsuperseded decisions against that registry and sorts each one into:

* ``REVIVABLE``: every capability it was contingent on is now ``REAL``;
* ``PARTIALLY_UNBLOCKED``: some are, some are not;
* ``STILL_BLOCKED``: none are;
* ``UNRESOLVABLE``: at least one contingency names a capability the registry
  does not contain. The join says so rather than dropping the decision; a
  contingency that can never match is the year-four failure in another form.

The join surfaces decisions for the team to look at. It does not recommend
reviving anything; that is a decision, and it goes in this record like any
other.

What the chain does not catch: truncation of the newest lines. Nothing
inside the file can prove a line that is gone was ever there; that needs an
external anchor (a published tip hash), which is not built.

Degradation relays (issue #64)
------------------------------
A decision may name the ``Assessment`` objects it rests on in
``supporting_assessments``. When one of them was produced by a fallback
method, its ``Provenance`` carries a ``mandatory_relay``; the entry must
repeat every such relay verbatim in ``degradation_relays`` or construction
raises :class:`UnsurfacedDegradationRelay` (reason
``UNSURFACED_DEGRADATION_RELAY``). The check re-runs on read, so a row whose
relay list was stripped after the fact is reported as corrupt.

Capability state: LOCAL_DETERMINISTIC. The module reads and writes local files
and makes no network calls.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import tomllib
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

try:  # POSIX advisory lock for concurrent appenders; absent on Windows.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

RECORD_SCHEMA_VERSION = 1
GENESIS_HASH = "0" * 64

#: The only registry status that satisfies a contingency. HEURISTIC and
#: UNAVAILABLE are not "the capability arrived".
SATISFYING_STATUS = "REAL"

REVIVABLE = "REVIVABLE"
PARTIALLY_UNBLOCKED = "PARTIALLY_UNBLOCKED"
STILL_BLOCKED = "STILL_BLOCKED"
UNRESOLVABLE = "UNRESOLVABLE"


class CorruptDecisionRecordError(RuntimeError):
    """The record cannot be read as written: bad JSON, a broken chain, or an
    entry that fails validation. Never repaired silently."""


class CapabilityRegistryError(RuntimeError):
    """The capability registry cannot be read or is ambiguous."""


class UnsurfacedDegradationRelay(ValueError):
    """A supporting Assessment carries a ``mandatory_relay`` the decision does
    not repeat (issue #64).

    The relay exists because a weaker method stood in for the primary one.
    A decision that cites the weaker number without the relay gives it the
    primary method's weight -- the exact failure the relay was attached to
    prevent -- so the entry is refused at construction rather than written and
    hoped about.
    """

    REASON = "UNSURFACED_DEGRADATION_RELAY"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"DecisionEntry.{name} is required and must be non-empty text")
    return value


def _assessment_dict(item: Any) -> dict[str, Any]:
    """An Assessment, or its ``to_dict()`` form, as a mapping.

    Duck-typed on purpose: this module reads and writes a product-neutral
    record and must not grow a dependency to do so.  Anything else is refused;
    a supporting assessment that cannot be read cannot be checked.
    """
    if isinstance(item, dict):
        return item
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict) and getattr(item, "provenance", None) is not None:
        data = to_dict()
        if isinstance(data, dict):
            return data
    raise TypeError(
        "supporting_assessments entries must be Assessment objects or their "
        f"to_dict() mappings, got {type(item).__name__}"
    )


def relays_in(supporting: Iterable[Any]) -> list[str]:
    """Every active ``mandatory_relay`` across ``supporting``, first-seen order.

    Reads ``provenance.mandatory_relay`` off each Assessment (object or dict).
    A relay is active when it is non-empty text; ``None`` means the quantity
    was not the product of a fallback.
    """
    seen: list[str] = []
    for item in supporting:
        data = _assessment_dict(item)
        prov = data.get("provenance") or {}
        if not isinstance(prov, dict):
            raise TypeError("supporting assessment has no readable provenance mapping")
        relay = prov.get("mandatory_relay")
        if relay is None:
            continue
        if isinstance(relay, bool) or not isinstance(relay, str) or not relay.strip():
            raise ValueError(
                f"supporting assessment {data.get('quantity')!r} carries a "
                f"mandatory_relay that is not non-empty text: {relay!r}"
            )
        if relay not in seen:
            seen.append(relay)
    return seen


collect_degradation_relays = relays_in


@dataclasses.dataclass(frozen=True)
class Actor:
    """The human who made the decision, and the role they made it in."""

    human: str
    role: str

    def __post_init__(self) -> None:
        _require_text(self.human, "actor.human")
        _require_text(self.role, "actor.role")


@dataclasses.dataclass(frozen=True)
class RejectedAlternative:
    option: str
    because: str

    def __post_init__(self) -> None:
        _require_text(self.option, "alternatives_rejected[].option")
        _require_text(self.because, "alternatives_rejected[].because")


@dataclasses.dataclass(frozen=True)
class Contingency:
    """A capability the decision would be revisited on.

    ``capability`` is an id in the capability registry. ``tool`` and
    ``version`` record what the decider believed was missing or inadequate,
    so a reader can judge whether the capability that later arrived is the
    one that was needed.
    """

    capability: str
    tool: str | None = None
    version: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.capability, "contingent_on[].capability")


@dataclasses.dataclass(frozen=True)
class DecisionEntry:
    """One decision. No field that records a judgement has a default.

    ``human_overrode`` is required because leaving it out would let a
    reader infer "the human agreed with the system", which is a claim.
    ``system_recommended`` is required but may be ``None``, meaning the
    system made no recommendation. That is recorded as a fact, not left as a
    gap.

    ``supporting_assessments`` (issue #64) are the ``Assessment`` objects, or
    their ``to_dict()`` forms, the decision rests on.  Every active
    ``provenance.mandatory_relay`` among them must appear verbatim in
    ``degradation_relays``; otherwise construction raises
    :class:`UnsurfacedDegradationRelay`.  Verbatim, because a paraphrase is a
    judgement about how much the degradation matters, and that judgement is
    what the relay exists to keep out of the author's hands.
    """

    actor: Actor
    subject: str
    decision: str
    alternatives_rejected: Sequence[RejectedAlternative]
    evidence: Sequence[Any]
    contingent_on: Sequence[Contingency]
    system_recommended: str | None
    human_overrode: bool
    override_rationale: str | None = None
    supersedes: Sequence[str] = ()
    supporting_assessments: Sequence[Any] = ()
    degradation_relays: Sequence[str] = ()

    @property
    def active_relays(self) -> tuple[str, ...]:
        """Alias for ``degradation_relays`` as a tuple (#106)."""
        return tuple(self.degradation_relays)

    def __post_init__(self) -> None:
        if not isinstance(self.actor, Actor):
            raise TypeError("DecisionEntry.actor must be an Actor")
        _require_text(self.subject, "subject")
        _require_text(self.decision, "decision")
        if not isinstance(self.human_overrode, bool):
            raise TypeError(
                "DecisionEntry.human_overrode must be True or False, stated"
            )
        for alt in self.alternatives_rejected:
            if not isinstance(alt, RejectedAlternative):
                raise TypeError(
                    "alternatives_rejected entries must be RejectedAlternative"
                )
        for c in self.contingent_on:
            if not isinstance(c, Contingency):
                raise TypeError("contingent_on entries must be Contingency")
        for ev in self.evidence:
            if isinstance(ev, str):
                _require_text(ev, "evidence[]")
            elif isinstance(ev, dict):
                if not ev:
                    raise ValueError(
                        "DecisionEntry.evidence[] must not be an empty mapping"
                    )
            else:
                raise TypeError("evidence entries must be text or a mapping")
        if self.system_recommended is not None:
            _require_text(self.system_recommended, "system_recommended")
        if self.human_overrode:
            if self.system_recommended is None:
                raise ValueError(
                    "human_overrode=True with no system_recommended: there is "
                    "nothing recorded that was overridden"
                )
            _require_text(self.override_rationale, "override_rationale")
        for sid in self.supersedes:
            _require_text(sid, "supersedes[]")
        self._check_relays_surfaced()

    def _check_relays_surfaced(self) -> None:
        for r in self.degradation_relays:
            _require_text(r, "degradation_relays[]")
        # Normalise the stored form so the record holds mappings, never live
        # objects, and so reading a row back re-runs exactly this check.
        normalised = tuple(_assessment_dict(a) for a in self.supporting_assessments)
        object.__setattr__(self, "supporting_assessments", normalised)
        owed = relays_in(normalised)
        surfaced = set(self.degradation_relays)
        missing = [r for r in owed if r not in surfaced]
        if missing:
            carriers = []
            for a in normalised:
                prov = a.get("provenance") or {}
                if prov.get("mandatory_relay") in missing:
                    carriers.append(
                        f"{a.get('quantity')!r} via {prov.get('tool')!r} "
                        f"(degraded from {prov.get('degraded_from')!r})"
                    )
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: decision on {self.subject!r} "
                f"rests on {len(missing)} assessment(s) produced by a fallback "
                f"method and does not surface the relay each one carries. Repeat "
                f"each relay verbatim in degradation_relays. Missing: "
                + "; ".join(
                    f"{r!r} [{c}]" for r, c in zip(missing, carriers, strict=False)
                )
            )
        unknown = [r for r in self.degradation_relays if r not in owed]
        if unknown:
            raise ValueError(
                f"DecisionEntry.degradation_relays names a relay that no supporting "
                f"assessment carries: {unknown!r}. A relay is derived from the "
                f"assessments the decision rests on, not asserted on its own."
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor": dataclasses.asdict(self.actor),
            "subject": self.subject,
            "decision": self.decision,
            "alternatives_rejected": [
                dataclasses.asdict(a) for a in self.alternatives_rejected
            ],
            "evidence": list(self.evidence),
            "contingent_on": [dataclasses.asdict(c) for c in self.contingent_on],
            "system_recommended": self.system_recommended,
            "human_overrode": self.human_overrode,
            "override_rationale": self.override_rationale,
            "supersedes": list(self.supersedes),
            "supporting_assessments": [dict(a) for a in self.supporting_assessments],
            "degradation_relays": list(self.degradation_relays),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecisionEntry:
        required = (
            "actor",
            "subject",
            "decision",
            "alternatives_rejected",
            "evidence",
            "contingent_on",
            "system_recommended",
            "human_overrode",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"decision entry is missing {missing}")
        return cls(
            actor=Actor(**data["actor"]),
            subject=data["subject"],
            decision=data["decision"],
            alternatives_rejected=tuple(
                RejectedAlternative(**a) for a in data["alternatives_rejected"]
            ),
            evidence=tuple(data["evidence"]),
            contingent_on=tuple(Contingency(**c) for c in data["contingent_on"]),
            system_recommended=data["system_recommended"],
            human_overrode=data["human_overrode"],
            override_rationale=data.get("override_rationale"),
            supersedes=tuple(data.get("supersedes", ())),
            # Rows written before issue #64 carry neither key; an empty tuple
            # is the truthful reading (no assessment was attached, no relay owed).
            supporting_assessments=tuple(data.get("supporting_assessments", ())),
            degradation_relays=tuple(data.get("degradation_relays", ())),
        )


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _chain_hash(prev_hash: str, body: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(body)).encode("utf-8")).hexdigest()


def entry_id_for(entry_hash: str) -> str:
    """Derived from the chain hash, so an id cannot be minted independently of
    the content it names."""
    return "D-" + entry_hash[:16]


class DecisionRecord:
    """Append-only, hash-chained JSONL decision record at ``path``.

    ``path`` is required; this module does not know any product's directory
    layout. A missing file is an empty record. An unreadable one raises.
    """

    def __init__(self, path: str) -> None:
        if not path:
            raise ValueError(
                "DecisionRecord requires a path; there is no default record"
            )
        self.path = os.fspath(path)

    # -- reading ------------------------------------------------------------

    def rows(self) -> list[dict[str, Any]]:
        """Every line, validated and chain-checked, in order."""
        if not os.path.exists(self.path):
            return []
        rows: list[dict[str, Any]] = []
        prev = GENESIS_HASH
        with open(self.path, encoding="utf-8") as fh:
            for lineno, raw in enumerate(fh, start=1):
                if not raw.strip():
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: blank line in an append-only record"
                    )
                try:
                    row = json.loads(raw)
                except ValueError as exc:
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: not JSON: {exc}"
                    ) from exc
                if not isinstance(row, dict):
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: expected JSON object, got {type(row).__name__}"
                    )
                body = {k: row.get(k) for k in ("schema_version", "seq", "ts", "entry")}
                if row.get("prev_hash") != prev:
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: chain broken (prev_hash does not match the "
                        f"line before); an earlier entry was edited, removed or reordered"
                    )
                expected = _chain_hash(prev, body)
                if row.get("entry_hash") != expected:
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: entry_hash does not match its content; "
                        f"the entry was edited after it was written"
                    )
                if row.get("seq") != lineno:
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: seq {row.get('seq')!r}"
                    )
                if row.get("entry_id") != entry_id_for(expected):
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: entry_id does not match its hash"
                    )
                try:
                    DecisionEntry.from_dict(row["entry"])
                except (TypeError, ValueError, KeyError) as exc:
                    raise CorruptDecisionRecordError(
                        f"{self.path}:{lineno}: invalid entry: {exc}"
                    ) from exc
                rows.append(row)
                prev = expected
        return rows

    def entries(self) -> list[DecisionEntry]:
        return [DecisionEntry.from_dict(r["entry"]) for r in self.rows()]

    def get(self, entry_id: str) -> dict[str, Any]:
        for row in self.rows():
            if row["entry_id"] == entry_id:
                return row
        raise KeyError(f"no decision {entry_id!r} in {self.path}")

    def superseded_ids(self, rows: list[dict[str, Any]] | None = None) -> set:
        rows = self.rows() if rows is None else rows
        return {sid for r in rows for sid in r["entry"].get("supersedes", [])}

    def live_rows(self) -> list[dict[str, Any]]:
        """Rows not superseded by a later decision."""
        rows = self.rows()
        gone = self.superseded_ids(rows)
        return [r for r in rows if r["entry_id"] not in gone]

    # -- writing ------------------------------------------------------------

    def append(self, entry: DecisionEntry) -> dict[str, Any]:
        """Append one decision. Returns the written row.

        Holds an exclusive lock while it reads the chain tip and writes, so two
        concurrent appenders cannot both extend the same tip.
        """
        if not isinstance(entry, DecisionEntry):
            raise TypeError("append() takes a DecisionEntry")
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                rows = self.rows()
                known = {r["entry_id"] for r in rows}
                unknown = [sid for sid in entry.supersedes if sid not in known]
                if unknown:
                    raise KeyError(
                        f"supersedes names decisions not in the record: {unknown}"
                    )
                prev = rows[-1]["entry_hash"] if rows else GENESIS_HASH
                body = {
                    "schema_version": RECORD_SCHEMA_VERSION,
                    "seq": len(rows) + 1,
                    "ts": _utc_now(),
                    "entry": entry.to_dict(),
                }
                h = _chain_hash(prev, body)
                row = dict(body, prev_hash=prev, entry_hash=h, entry_id=entry_id_for(h))
                fh.seek(0, os.SEEK_END)
                fh.write(_canonical(row) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return row


# -- the resurrection join ----------------------------------------------------


def load_capability_registry(registry_path: str) -> dict[str, dict[str, Any]]:
    """``capabilities.toml`` as ``{id: entry}``. Raises on anything doubtful."""
    if not registry_path:
        raise CapabilityRegistryError("a capability registry path is required")
    try:
        with open(registry_path, "rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise CapabilityRegistryError(
            f"no capability registry at {registry_path}"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise CapabilityRegistryError(
            f"{registry_path} is not valid TOML: {exc}"
        ) from exc
    caps = doc.get("capability")
    if not isinstance(caps, list):
        raise CapabilityRegistryError(f"{registry_path} has no [[capability]] entries")
    out: dict[str, dict[str, Any]] = {}
    for cap in caps:
        cid = cap.get("id")
        if not cid or not cap.get("status"):
            raise CapabilityRegistryError(
                f"{registry_path}: capability without id or status: {cap!r}"
            )
        if cid in out:
            raise CapabilityRegistryError(
                f"{registry_path}: capability id {cid!r} appears twice"
            )
        out[cid] = cap
    return out


def _classify(contingencies: list[dict[str, Any]]) -> str:
    if any(c["registry_status"] is None for c in contingencies):
        return UNRESOLVABLE
    met = sum(1 for c in contingencies if c["satisfied"])
    if met == len(contingencies):
        return REVIVABLE
    if met:
        return PARTIALLY_UNBLOCKED
    return STILL_BLOCKED


def resurrection_candidates(
    record: DecisionRecord, registry_path: str, subjects: Iterable[str] | None = None
) -> dict[str, Any]:
    """Join live, contingent decisions against the capability registry.

    Returns every contingent decision in exactly one of four buckets, with
    each contingency shown against the registry entry it matched: the
    recorded tool and version next to the registry's status, module and
    ``real_tool``. It recommends nothing.
    """
    registry = load_capability_registry(registry_path)
    wanted = set(subjects) if subjects is not None else None
    rows = record.rows()
    gone = record.superseded_ids(rows)
    buckets: dict[str, list[dict[str, Any]]] = {
        REVIVABLE: [],
        PARTIALLY_UNBLOCKED: [],
        STILL_BLOCKED: [],
        UNRESOLVABLE: [],
    }
    superseded = 0
    for row in rows:
        entry = row["entry"]
        if not entry["contingent_on"]:
            continue
        if wanted is not None and entry["subject"] not in wanted:
            continue
        if row["entry_id"] in gone:
            superseded += 1
            continue
        contingencies = []
        for c in entry["contingent_on"]:
            reg = registry.get(c["capability"])
            status = reg.get("status") if reg else None
            contingencies.append(
                {
                    "capability": c["capability"],
                    "recorded_tool": c.get("tool"),
                    "recorded_version": c.get("version"),
                    "registry_status": status,
                    "registry_module": reg.get("module") if reg else None,
                    "registry_real_tool": reg.get("real_tool") if reg else None,
                    "satisfied": status == SATISFYING_STATUS,
                }
            )
        state = _classify(contingencies)
        buckets[state].append(
            {
                "entry_id": row["entry_id"],
                "decided_at": row["ts"],
                "subject": entry["subject"],
                "decision": entry["decision"],
                "actor": entry["actor"],
                "state": state,
                "contingencies": contingencies,
            }
        )
    return {
        "registry": os.fspath(registry_path),
        "record": record.path,
        "revivable": buckets[REVIVABLE],
        "partially_unblocked": buckets[PARTIALLY_UNBLOCKED],
        "still_blocked": buckets[STILL_BLOCKED],
        "unresolvable": buckets[UNRESOLVABLE],
        "superseded_skipped": superseded,
        "requires_team_decision": True,
    }
