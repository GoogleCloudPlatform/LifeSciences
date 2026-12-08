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

"""Core data models for OASE hill-climbing certification and iterative loops.

Every rate and coverage count carries an explicit denominator (passed, failed,
known_upstream_gap, not_evaluated) so zero-item checks can never silently
report PASS.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class CheckStatus(str, Enum):
    """Explicit 4-state verdict for every verification probe."""

    PASS = "PASS"
    FAIL = "FAIL"
    KNOWN_UPSTREAM_GAP = "KNOWN_UPSTREAM_GAP"
    NOT_EVALUATED = "NOT_EVALUATED"


class CapabilityState(str, Enum):
    """Honest capability classification for each probed subsystem."""

    LIVE_OPERATIONAL = "LIVE_OPERATIONAL"
    LOCAL_DETERMINISTIC = "LOCAL_DETERMINISTIC"
    SCAFFOLDING_ONLY = "SCAFFOLDING_ONLY"
    UNAVAILABLE = "UNAVAILABLE"


class RemediationLayer(str, Enum):
    """Narrowest layer where a detected defect should be remediated."""

    INSTALL_ENV = "INSTALL_ENV"
    CONFIG_POLICY = "CONFIG_POLICY"
    UPSTREAM_OASE_DEFECT = "UPSTREAM_OASE_DEFECT"
    HUB_ORCHESTRATOR = "HUB_ORCHESTRATOR"
    AGENT_BEHAVIOR = "AGENT_BEHAVIOR"
    NONE = "NONE"


class CertificationVerdict(str, Enum):
    """Overall installation readiness verdict."""

    CERTIFIED = "CERTIFIED"
    CONDITIONAL = "CONDITIONAL"
    FAILED = "FAILED"
    INCOMPLETE = "INCOMPLETE"


@dataclass
class CheckResult:
    """Outcome of a single red/green verification probe."""

    check_id: str
    tier: str
    title: str
    status: CheckStatus
    capability_state: CapabilityState
    remediation_layer: RemediationLayer
    summary: str
    maturity: str = "ENFORCED_IN_HEAD"  # "ENFORCED_IN_HEAD" | "STAGED_NOT_MERGED"
    red_green_pair: dict[str, str] = field(default_factory=dict)
    provenance_refs: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    remediation_steps: list[str] = field(default_factory=list)
    verification_cmd: str = ""
    not_evaluated_reason: str = ""
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        d["capability_state"] = self.capability_state.value
        d["remediation_layer"] = self.remediation_layer.value
        return d


@dataclass
class TierSummary:
    """Three-figure + upstream-gap coverage summary for one tier."""

    tier: str
    total: int
    passed: int
    failed: int
    known_upstream_gap: int
    not_evaluated: int

    @property
    def evaluated(self) -> int:
        return self.passed + self.failed + self.known_upstream_gap

    @property
    def pass_rate_of_evaluated(self) -> float | None:
        if self.evaluated == 0:
            return None
        return round(self.passed / self.evaluated, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "total": self.total,
            "evaluated": self.evaluated,
            "passed": self.passed,
            "failed": self.failed,
            "known_upstream_gap": self.known_upstream_gap,
            "not_evaluated": self.not_evaluated,
            "pass_rate_of_evaluated": self.pass_rate_of_evaluated,
        }


@dataclass
class CertificationReport:
    """Full installation certification report for one hill-climbing round."""

    schema: str
    run_id: str
    timestamp_utc: str
    verdict: CertificationVerdict
    target_info: dict[str, Any]
    tiers: list[TierSummary]
    checks: list[CheckResult]
    total_checks: int
    passed: int
    failed: int
    known_upstream_gap: int
    not_evaluated: int
    readiness_score: float | None
    strict_readiness_score: float | None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "timestamp_utc": self.timestamp_utc,
            "verdict": self.verdict.value,
            "target_info": self.target_info,
            "summary": {
                "total_checks": self.total_checks,
                "evaluated": self.passed + self.failed + self.known_upstream_gap,
                "passed": self.passed,
                "failed": self.failed,
                "known_upstream_gap": self.known_upstream_gap,
                "not_evaluated": self.not_evaluated,
                "readiness_score": self.readiness_score,
                "strict_readiness_score": self.strict_readiness_score,
            },
            "tiers": [t.to_dict() for t in self.tiers],
            "checks": [c.to_dict() for c in self.checks],
            "notes": self.notes,
        }


@dataclass
class HillclimbDelta:
    """Comparison between a candidate run and a prior baseline/best run."""

    baseline_run_id: str
    candidate_run_id: str
    baseline_passed: int
    candidate_passed: int
    baseline_failed: int
    candidate_failed: int
    newly_passing: list[str]
    regressions: list[str]
    resolved_upstream_gaps: list[str]
    new_upstream_gaps: list[str]
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
