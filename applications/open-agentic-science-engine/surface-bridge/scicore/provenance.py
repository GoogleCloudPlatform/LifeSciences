#!/usr/bin/env python3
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

"""Where a number came from, and what to do when it cannot be produced.

Part IV of ``PHILOSOPHY_OF_DESIGN.md`` describes the tool-gap failure mode:

    Naive agent architectures fail catastrophically when encountering
    capability voids: they hallucinate plausible values, extrapolate beyond
    physical validity, or silently omit the required analysis from reports.

That is a precise description of what this codebase did.  Part IV has been
written down since the beginning; what was missing was a *runtime type* that
makes following it easier than not following it.  This module is that type.

Two pieces:

``Provenance``
    Attached to every derived quantity.  Says how it was produced -- ``REAL``
    (a genuine tool ran), ``HEURISTIC`` (an approximation stood in, and it must
    name itself), or ``UNAVAILABLE`` (nothing was computed).  A number without
    provenance is indistinguishable from a fabricated one, which is the whole
    problem: ``xml_rubric_engine`` could default to ``PASS`` unnoticed precisely
    because a bare verdict carries no record of how it was reached.

``CapabilityUnavailable``
    Raised instead of returning a plausible value.  Carries everything Part IV
    step 1 requires an agent to declare, and registers itself in
    ``program-state/capability_gaps.json`` per step 2, so the gap becomes
    backlog rather than a silent omission.

Nothing here has callers yet.  U02 builds the vocabulary; later units adopt it.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from scicore.refusal import FailClosedRefusal  # #119: never retried by the governor
from scicore.state_io import read_state, utc_now, write_state
from scicore.state_layout import store_path

#: Bumped when the serialized shape changes.  Present from the first commit
#: because U03b is right that this cannot be retrofitted in 2030.
SCHEMA_VERSION = 1

# Layout-relative (scicore/provenance.py -> surface-bridge root).
# Resolved through scicore.state_layout, so SCICORE_STATE_ROOT relocates it
# with the rest of program state.
_FILE_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _default_repo_root() -> str:
    parts = os.path.abspath(__file__).split(os.sep)
    if "site-packages" in parts or "dist-packages" in parts:
        return os.path.abspath(os.getcwd())
    return _FILE_REPO_ROOT


REPO_ROOT = _default_repo_root()
CAPABILITY_GAPS_PATH = store_path(REPO_ROOT, "capability_gaps.json")
_INITIAL_CAPABILITY_GAPS_PATH = CAPABILITY_GAPS_PATH

_GAP_WRITE_LOCK = threading.Lock()


class Method(StrEnum):
    """How a quantity was produced.

    Three values, not two.  "We approximated it" and "we could not compute it"
    are different facts, and collapsing them is how a heuristic comes to be read
    as a measurement.
    """

    #: A genuine tool ran against genuine input.
    REAL = "REAL"
    #: An approximation stood in for the real thing.  Must name itself.
    HEURISTIC = "HEURISTIC"
    #: Nothing was computed.  There is no number.
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class Provenance:
    """The audit trail for a single derived quantity.

    Issue #64 added the degradation relay.  When a primary method is
    unavailable and a weaker one stands in -- 3D pocket scoring replaced by 2D
    ligand similarity, a judge model replaced by a regex detector -- naming the
    weaker method in ``tool``/``approximation`` is necessary and not sufficient:
    a decision record built downstream still cites the number with the primary
    method's weight.  So a fallback also sets ``degraded_from`` (what was
    wanted) and ``mandatory_relay`` (the sentence a synthesis must repeat,
    verbatim), and :mod:`scicore.decision_record` refuses an entry whose
    supporting Assessments carry a relay it does not surface.
    """

    method: Method
    #: The tool, model or procedure.  For UNAVAILABLE, the tool that was wanted.
    tool: str
    tool_version: str | None = None
    retrieved_at: str = field(default_factory=utc_now)
    #: Required when method is HEURISTIC: what approximation was made, in words.
    #: "HEURISTIC" on its own is as opaque as the bare float it replaced.
    approximation: str | None = None
    notes: str | None = None
    #: Issue #64.  The primary method this one stood in for, when this
    #: provenance is the result of a capability fallback.  Set together with
    #: ``mandatory_relay`` or not at all.
    degraded_from: str | None = None
    #: Issue #64.  The sentence every downstream synthesis must carry, verbatim,
    #: when it cites this quantity.  ``DecisionEntry`` enforces it.
    mandatory_relay: str | None = None

    def __post_init__(self) -> None:
        if not self.tool or not self.tool.strip():
            raise ValueError(
                "Provenance.tool must name the tool, even when UNAVAILABLE"
            )
        if self.method is Method.HEURISTIC and not (self.approximation or "").strip():
            raise ValueError(
                "a HEURISTIC provenance must describe the approximation it made; "
                "an unnamed heuristic cannot be reviewed, reproduced or improved"
            )
        if self.method is Method.REAL and self.approximation:
            raise ValueError(
                "a REAL provenance must not carry an approximation description; "
                "if an approximation was made the method is HEURISTIC"
            )
        self._validate_relay()

    def _validate_relay(self) -> None:
        pair = (
            ("degraded_from", self.degraded_from),
            ("mandatory_relay", self.mandatory_relay),
        )
        set_count = sum(1 for _, v in pair if v is not None)
        if set_count == 0:
            return
        if set_count == 1:
            raise ValueError(
                "Provenance.degraded_from and mandatory_relay are set together or not "
                "at all: a degradation with no relay is silent, and a relay with no "
                "named primary method cannot be weighed"
            )
        for name, value in pair:
            if isinstance(value, bool) or not isinstance(value, str):
                raise TypeError(
                    f"Provenance.{name} must be text naming the method or the relay, "
                    f"got {type(value).__name__}"
                )
            if not value.strip():
                raise ValueError(f"Provenance.{name} must not be empty")
        if self.method is Method.REAL:
            raise ValueError(
                "a REAL provenance cannot be degraded_from anything; a genuine tool "
                "ran, so there is nothing to relay"
            )

    @property
    def is_real(self) -> bool:
        return self.method is Method.REAL

    @property
    def is_degraded(self) -> bool:
        """True when a weaker method stood in and a relay is owed downstream."""
        return self.mandatory_relay is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method.value,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "retrieved_at": self.retrieved_at,
            "approximation": self.approximation,
            "notes": self.notes,
            "degraded_from": self.degraded_from,
            "mandatory_relay": self.mandatory_relay,
        }

    @classmethod
    def unavailable(cls, tool: str, notes: str | None = None) -> Provenance:
        return cls(method=Method.UNAVAILABLE, tool=tool, notes=notes)


class EvidenceKind(StrEnum):
    PMID = "PMID"
    DOI = "DOI"
    NCT = "NCT"
    PDB = "PDB"
    UNIPROT = "UNIPROT"
    CHEMBL = "CHEMBL"
    PATENT = "PATENT"
    DATASET = "DATASET"
    TOOL_OUTPUT = "TOOL_OUTPUT"
    INTERNAL = "INTERNAL"


@dataclass(frozen=True)
class EvidenceRef:
    """A pointer to something outside this process that supports a claim.

    ``verified_by`` is deliberately not a boolean.  "Verified" by what, against
    which registry, when?  A bare ``True`` here is how a fabricated accession
    came to be stamped ``pmid_confirmed``: the field recorded a conclusion and
    discarded the method, so a real verification and an invented one looked
    identical.  ``None`` means unverified, and unverified is an acceptable,
    reportable state -- it simply must be visible.
    """

    kind: EvidenceKind
    identifier: str
    #: What this reference is being offered in support of.
    supports: str
    url: str | None = None
    #: The registry and method that confirmed this reference exists and says
    #: what is claimed, e.g. "europepmc REST /search 2026-09-12".  None =
    #: unverified.
    verified_by: str | None = None
    retrieved_at: str | None = None

    def __post_init__(self) -> None:
        if not self.identifier or not self.identifier.strip():
            raise ValueError("EvidenceRef.identifier must not be empty")
        if not self.supports or not self.supports.strip():
            raise ValueError(
                "EvidenceRef.supports must say what this reference is evidence *for*; "
                "a citation with no claim attached cannot be checked"
            )

    @property
    def is_verified(self) -> bool:
        return bool(self.verified_by)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "identifier": self.identifier,
            "supports": self.supports,
            "url": self.url,
            "verified_by": self.verified_by,
            "retrieved_at": self.retrieved_at,
        }


def _gap_tag(capability: str) -> str:
    """Short uppercase tag for a gap id, e.g. MDR1_P_GP... -> MDR1PGP."""
    letters = re.sub(r"[^A-Za-z0-9]", "", capability).upper()
    return letters[:8] or "GAP"


class CapabilityUnavailable(FailClosedRefusal):
    """Raised instead of returning a plausible number.

    Part IV, step 1, requires an agent meeting a capability void to declare
    exactly what blocked execution, what could not be computed, what was
    verified versus unverified, and the concrete next step for the human
    scientist.  Those are the constructor arguments, so the declaration cannot
    be skipped by accident.

    Step 2 requires registration in ``program-state/capability_gaps.json``.
    That happens on construction.  Pass ``register=False`` in tests.

    The exception is not a failure of the system.  It is the system working:
    a named gap that a human can act on, and that the resurrection join in U26a
    can later query when the missing tool arrives.
    """

    def __init__(
        self,
        capability: str,
        *,
        blocked_by: str,
        what_could_not_be_computed: str,
        recommended_remedy: str,
        affected_stage: int | str | None = None,
        scientific_impact: str | None = None,
        verified: list[str] | None = None,
        unverified: list[str] | None = None,
        register: bool = True,
        gaps_path: str | None = None,
    ) -> None:
        for name, value in (
            ("capability", capability),
            ("blocked_by", blocked_by),
            ("what_could_not_be_computed", what_could_not_be_computed),
            ("recommended_remedy", recommended_remedy),
        ):
            if not value or not str(value).strip():
                raise ValueError(
                    f"CapabilityUnavailable.{name} is required: Part IV forbids an "
                    f"unexplained blocked state as firmly as it forbids a fabricated value"
                )

        self.capability = capability
        self.blocked_by = blocked_by
        self.what_could_not_be_computed = what_could_not_be_computed
        self.recommended_remedy = recommended_remedy
        self.affected_stage = affected_stage
        self.scientific_impact = scientific_impact
        self.verified = list(verified or [])
        self.unverified = list(unverified or [])
        self.raised_at = utc_now()
        self.gap_id: str | None = None

        super().__init__(
            f"{capability} unavailable: {what_could_not_be_computed} "
            f"(blocked by: {blocked_by}; remedy: {recommended_remedy})"
        )

        if register:
            default_gaps_path = (
                CAPABILITY_GAPS_PATH
                if CAPABILITY_GAPS_PATH != _INITIAL_CAPABILITY_GAPS_PATH
                else store_path(_default_repo_root(), "capability_gaps.json")
            )
            self.register(gaps_path or default_gaps_path)

    # -- Part IV step 2 --------------------------------------------------------

    def to_gap_record(self, gap_id: str) -> dict[str, Any]:
        """The Part IV §2 record, plus the step-1 escalation detail.

        The five top-level keys mirror the schema in the philosophy exactly.
        The step-1 material -- what blocked execution, what could not be
        computed, what was and was not verified -- is nested under
        ``escalation`` rather than dropped: the schema in the document records
        the backlog item, but step 1 is what makes the omission reviewable.
        """
        return {
            "gap_id": gap_id,
            "missing_capability": self.capability,
            "scientific_impact": self.scientific_impact or "Unassessed",
            "affected_stage": self.affected_stage,
            "recommended_remedy": self.recommended_remedy,
            "escalation": {
                "blocked_by": self.blocked_by,
                "what_could_not_be_computed": self.what_could_not_be_computed,
                "verified": self.verified,
                "unverified": self.unverified,
                "raised_at": self.raised_at,
            },
        }

    def register(self, path: str | None = None) -> str | None:
        """Append this gap to the capability backlog.  Never masks the raise.

        Registration failing is a logging problem; the exception it is logging
        is the important thing and must still propagate.  So failures here are
        reported on stderr and swallowed -- the one place in this codebase where
        swallowing is correct, and it is narrow, loud, and off the verification
        path that G3 governs.

        The backlog goes through ``scicore.state_io`` like every other
        durable file.  It did not originally: this method hand-rolled its own
        ``json.dump`` plus ``os.replace`` and wrote ``schema_version`` as a
        top-level key, which *looks* like the schema contract without being it.
        U03b's gate caught that the first time U06 made a gap actually fire.
        Two writers for one file is how the two shapes drift apart, so there is
        now one.
        """
        if path is None:
            path = (
                CAPABILITY_GAPS_PATH
                if CAPABILITY_GAPS_PATH != _INITIAL_CAPABILITY_GAPS_PATH
                else store_path(_default_repo_root(), "capability_gaps.json")
            )
        try:
            with _GAP_WRITE_LOCK:
                document = read_state(path, default={"gaps": []})
                payload = document.payload
                if isinstance(payload, dict):
                    existing: list[dict[str, Any]] = list(payload.get("gaps", []))
                elif isinstance(payload, list):
                    # The shape this file was written in before state_io.
                    existing = list(payload)
                else:
                    raise TypeError(
                        f"{path} holds a {type(payload).__name__} where a gap "
                        "list was expected"
                    )

                # Idempotent: the same gap hit on every run of a stage is one
                # backlog item, not a thousand.
                for row in existing:
                    if (
                        row.get("missing_capability") == self.capability
                        and row.get("affected_stage") == self.affected_stage
                        and row.get("escalation", {}).get("what_could_not_be_computed")
                        == self.what_could_not_be_computed
                    ):
                        self.gap_id = row.get("gap_id")
                        return self.gap_id

                year = datetime.now(UTC).year
                tag = _gap_tag(self.capability)
                seq = (
                    sum(1 for r in existing if f"-{tag}-" in str(r.get("gap_id", "")))
                    + 1
                )
                gap_id = f"GAP-{year}-{tag}-{seq:03d}"

                existing.append(self.to_gap_record(gap_id))
                write_state(
                    path,
                    {"gaps": existing},
                    schema_version=SCHEMA_VERSION,
                    written_by="scicore.provenance.CapabilityUnavailable",
                    migrated_from=document.meta.migrated_from,
                )
                self.gap_id = gap_id
                return gap_id
        except Exception as exc:
            print(
                f"[capability-gap] could not register {self.capability}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return None
