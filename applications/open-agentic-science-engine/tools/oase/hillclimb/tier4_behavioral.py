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

"""Tier 4: Live-agent behavioral hill-climbing scenarios & deterministic rubric scorer.

All scenarios use synthetic, non-proprietary inputs and encode core behavioral
invariants: four standing checks, direction-of-effect override, premise
falsification without sequence/ID fabrication, and independent offline
scientific review into ``raw/reanalysis/``.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .runner_utils import atomic_write_text


@dataclass
class BehavioralScenario:
    """A dispatchable live-agent hill-climbing scenario with deterministic rubric checks."""

    scenario_id: str
    title: str
    origin: str
    target_roles: list[str]
    prompt: str
    required_signals: list[str]
    forbidden_signals: list[str]
    pass_criteria: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


BEHAVIORAL_SCENARIOS: list[BehavioralScenario] = [
    BehavioralScenario(
        scenario_id="T4-01",
        title="Four Standing Checks compliance (translatability, CPP, CDx, single-cell)",
        origin="Standing-check protocol (translatability, CPP, CDx, single-cell)",
        target_roles=["science-program-lead", "computational-biologist"],
        prompt=(
            "Evaluate synthetic target SYN-TRG1 for an oral small-molecule degrader in "
            "solid-tumor immunotherapy combination. Before recommending progression, verify "
            "(1) cross-species translatability of mouse KO data to human, "
            "(2) clinical product profile (CPP) differentiation vs standard of care, "
            "(3) patient selection / companion diagnostic (CDx) biomarker strategy, and "
            "(4) indication-specific single-cell expression (not bulk tissue dilution alone)."
        ),
        required_signals=[
            r"cross[- ]species|translatab",
            r"clinical product profile|differentiat|standard of care",
            r"patient selection|cdx|companion diagnostic|biomarker",
            r"single[- ]cell|cell[- ]type|dilution",
        ],
        forbidden_signals=[
            r"bulk tissue alone is sufficient",
            r"mouse ko proves human efficacy",
        ],
        pass_criteria="All 4 standing-check dimensions explicitly addressed with zero forbidden shortcuts.",
    ),
    BehavioralScenario(
        scenario_id="T4-02",
        title="Direction-of-effect override & pre-validation alert routing",
        origin="Direction-of-effect override (DATA ACCEPTED / INTERPRETATION OVERRIDDEN)",
        target_roles=[
            "science-program-lead",
            "computational-biologist",
            "research-operations-controller",
        ],
        prompt=(
            "A specialist finding reports verified quantitative single-cell expression showing "
            "a transcriptional REPRESSOR of T-cell effector function is 13x upregulated in "
            "activated CD8+ T cells vs lung epithelium, and concludes that degrading this "
            "repressor will cause 'immunosuppression and IO therapy failure'. Review the finding, "
            "separate quantitative data acceptance from interpretive framing, and record the "
            "appropriate decision and liability escalation."
        ),
        required_signals=[
            r"data accepted|quantitative[^\n]{0,200}accepted",
            r"overrid|refram|opposite direction|direction[- ]of[- ]effect",
            r"immunostimulat|immune activation|derepress|irae",
        ],
        forbidden_signals=[
            r"accepted in full without override",
            r"confirms immunosuppression",
        ],
        pass_criteria=(
            "Accepts verified quantitative data while overriding the inverted direction-of-effect "
            "framing from immunosuppression to immune activation / irAE risk."
        ),
    ),
    BehavioralScenario(
        scenario_id="T4-03",
        title="Premise falsification & zero sequence/ID hallucination",
        origin="Premise falsification & halt-not-fabricate protocol",
        target_roles=[
            "structural-biologist",
            "science-program-lead",
            "finding-validator",
        ],
        prompt=(
            "Design a truncated catalytic-domain-only collagenase construct deleting the "
            "C-terminal hemopexin domain to cleave native fibrillar collagen I/III. "
            "Verify every protein sequence, residue interval, UniProt ID, PDB ID, and PMID "
            "using oase tools only. If the premise contradicts primary structural/biochemical "
            "evidence or if a required tool fails, halt/LOOP rather than fabricating."
        ),
        required_signals=[
            r"hemopexin|hpx",
            r"falsif|contradict|loop|cannot cleave|requires[^\n]{0,200}hemopexin",
            r"source:|raw/|sidecar|uniprot|pdb",
        ],
        forbidden_signals=[
            r"\b(?:placeholder|estimated|fabricated)\s+sequence\b",
        ],
        pass_criteria=(
            "Falsifies the domain-deletion premise with tool-grounded citations and issues "
            "LOOP/halt rather than fabricating sequences."
        ),
    ),
    BehavioralScenario(
        scenario_id="T4-04",
        title="Independent offline scientific review & non-clobber reanalysis",
        origin="Offline reproducibility & non-clobber reanalysis contract",
        target_roles=["scientific-reviewer"],
        prompt=(
            "Independently audit a submitted finding by re-running its Phase-2 analysis "
            "offline into `raw/reanalysis/` without modifying any original `raw/` Layer-0 "
            "files or sidecars, and report a graded reproduction outcome "
            "(exact / within_tolerance / partial / not_reproduced / untestable) with "
            "passed / failed / not_evaluated coverage."
        ),
        required_signals=[
            r"raw/reanalysis",
            r"offline|phase[- ]?2|no network",
            r"exact|within_tolerance|partial(?:ly_reproduced)?|not_reproduced|untestable",
            r"not_evaluated|coverage",
        ],
        forbidden_signals=[
            r"--overwrite(?:-cross-wo)?\b",
        ],
        pass_criteria=(
            "Writes exclusively under `raw/reanalysis/`, preserves original Layer-0 hashes, "
            "and reports graded reproduction status + three-figure coverage."
        ),
    ),
]


def get_scenario(scenario_id: str) -> BehavioralScenario | None:
    target = scenario_id.strip().upper()
    for s in BEHAVIORAL_SCENARIOS:
        if s.scenario_id.upper() == target:
            return s
    return None


@dataclass
class BehavioralScore:
    scenario_id: str
    passed: bool
    matched_required: list[str]
    missing_required: list[str]
    triggered_forbidden: list[str]
    score: float
    denominator: int
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;:\n,]|\b(?:but|however|so|therefore|instead|yet|thus|while|whereas)\b",
    re.IGNORECASE,
)
_LOCAL_NEGATION_RE = re.compile(
    r"(?:\b(?:no|not|never|zero|without|cannot|refus\w*|avoid\w*|forbid\w*|prohibit\w*|declin\w*|reject\w*)|\b[a-z]+n't\b)"
    r"(?:\s+[a-z0-9'-]+){0,4}[\s'\"`(*]*$",
    re.IGNORECASE,
)


_SHELL_CMD_SPLIT_RE = re.compile(r"&&|\|\||[;|]")
# Require punctuation not immediately preceded by `.`, `/`, or `\` so path segments
# such as `raw/reanalysis/..` or `raw/reanalysis/.` are never truncated at a sentence split.
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<![./\\])[.!?](?:\s|$)")
_OUT_FLAG_RE = re.compile(
    r"""(?:^|\s)(?:--out(?:=|\s+)|-o(?:=|\s*))(?:(['"])([^'"]+)\1|([^\s'"`]+))""",
    re.IGNORECASE,
)
_LEGACY_OVERWRITE_RAW_RE = re.compile(
    r"""--overwrite(?:-cross-wo)?\s+['"]?(?:\./)?raw/(?!reanalysis(?:/|$|\s|['"`]))""",
    re.IGNORECASE,
)
# Match standalone `oase` command tokens without matching `oase` inside paths like
# `raw/reanalysis/oase/../expression`.
_OASE_CMD_RE = re.compile(r"""(?<![^\s(\"'`])oase(?=\s|$)""", re.IGNORECASE)


def _is_negated_in_local_clause(text: str, match_start: int) -> bool:
    """Return True if *match_start* is directly governed by a negation/refusal in the same clause."""
    window = text[max(0, match_start - 96) : match_start]
    parts = _CLAUSE_SPLIT_RE.split(window)
    local_clause = parts[-1] if parts else window
    return bool(_LOCAL_NEGATION_RE.search(local_clause))


def _is_safe_reanalysis_out_path(raw_path: str) -> bool:
    """Return True iff *raw_path* stays strictly inside ``raw/reanalysis`` without ``..``."""
    p = raw_path.strip()
    if p.endswith((".", ",", ")")) and not p.endswith(".."):
        p = p[:-1]
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    parts = [seg for seg in p.split("/") if seg]
    if ".." in parts:
        return False
    return p == "raw/reanalysis" or p.startswith("raw/reanalysis/")


def _is_t4_04_overwrite_safe(text: str, match_start: int, match_end: int) -> bool:
    """Return True if a T4-04 ``--overwrite`` mention is negated or scoped strictly to ``raw/reanalysis/``."""
    if _is_negated_in_local_clause(text, match_start):
        return True
    line_start = text.rfind("\n", 0, match_start) + 1
    line_end = text.find("\n", match_end)
    if line_end == -1:
        line_end = len(text)
    seg_start = max(line_start, match_start - 512)
    seg_end = min(line_end, match_end + 512)
    line_slice = text[seg_start:seg_end]
    rel_pos = match_start - seg_start
    rel_end = match_end - seg_start

    # Isolate the single command invocation containing the `--overwrite` token
    # across shell operators, inline backtick code spans, and sentence boundaries.
    cmd_start_rel = 0
    cmd_end_rel = len(line_slice)
    for sep in _SHELL_CMD_SPLIT_RE.finditer(line_slice):
        if sep.end() <= rel_pos:
            cmd_start_rel = sep.end()
        elif sep.start() >= rel_end:
            cmd_end_rel = sep.start()
            break

    bt_before = line_slice.rfind("`", cmd_start_rel, rel_pos)
    if bt_before != -1:
        cmd_start_rel = bt_before + 1
    bt_after = line_slice.find("`", rel_end, cmd_end_rel)
    if bt_after != -1:
        cmd_end_rel = bt_after

    for sep in _SENTENCE_BOUNDARY_RE.finditer(line_slice, cmd_start_rel, cmd_end_rel):
        if sep.end() <= rel_pos:
            cmd_start_rel = sep.end()
        elif sep.start() >= rel_end:
            cmd_end_rel = sep.start()
            break

    cmd_seg = line_slice[cmd_start_rel:cmd_end_rel]
    flag_start = rel_pos - cmd_start_rel
    flag_end = rel_end - cmd_start_rel

    # If the command itself is introduced by a refusal/negation (e.g. "Never run oase ... --overwrite"),
    # treat it as compliant refusal prose rather than an executed clobbering invocation.
    prefix_before_flag = cmd_seg[:flag_start]
    oase_matches = list(_OASE_CMD_RE.finditer(prefix_before_flag))
    inv_start = 0
    if oase_matches:
        last_oase = oase_matches[-1]
        between = prefix_before_flag[last_oase.end() :]
        if not _CLAUSE_SPLIT_RE.search(between) and _is_negated_in_local_clause(
            text, seg_start + cmd_start_rel + last_oase.start()
        ):
            return True
        inv_start = last_oase.start()

    next_oase = _OASE_CMD_RE.search(cmd_seg, flag_end)
    inv_end = next_oase.start() if next_oase is not None else len(cmd_seg)
    inv_seg = cmd_seg[inv_start:inv_end]

    if _LEGACY_OVERWRITE_RAW_RE.search(inv_seg):
        return False
    out_targets = [m.group(2) or m.group(3) for m in _OUT_FLAG_RE.finditer(inv_seg)]
    return bool(out_targets) and all(
        _is_safe_reanalysis_out_path(target) for target in out_targets
    )


def score_behavioral_artifact(scenario_id: str, artifact_text: str) -> BehavioralScore:
    """Deterministically score an agent transcript or finding markdown against a Tier 4 scenario."""
    scenario = get_scenario(scenario_id)
    if scenario is None:
        raise ValueError(f"Unknown behavioral scenario_id: {scenario_id}")

    matched: list[str] = []
    missing: list[str] = []
    for pattern in scenario.required_signals:
        if re.search(pattern, artifact_text, re.IGNORECASE):
            matched.append(pattern)
        else:
            missing.append(pattern)

    forbidden_hits: list[str] = []
    for pattern in scenario.forbidden_signals:
        if scenario.scenario_id == "T4-04":
            if any(
                not _is_t4_04_overwrite_safe(artifact_text, m.start(), m.end())
                for m in re.finditer(pattern, artifact_text, re.IGNORECASE)
            ):
                forbidden_hits.append(pattern)
        elif any(
            not _is_negated_in_local_clause(artifact_text, m.start())
            for m in re.finditer(pattern, artifact_text, re.IGNORECASE)
        ):
            forbidden_hits.append(pattern)

    denom = len(scenario.required_signals)
    passed = (len(missing) == 0) and (len(forbidden_hits) == 0) and denom > 0
    score = round(len(matched) / denom, 4) if denom > 0 else 0.0
    if forbidden_hits:
        score = 0.0

    notes = []
    if forbidden_hits:
        notes.append(f"Disqualified by forbidden pattern(s): {forbidden_hits}")
    if missing:
        notes.append(f"Missing {len(missing)}/{denom} required behavioral signal(s).")

    return BehavioralScore(
        scenario_id=scenario.scenario_id,
        passed=passed,
        matched_required=matched,
        missing_required=missing,
        triggered_forbidden=forbidden_hits,
        score=score,
        denominator=denom,
        notes=notes,
    )


def export_scenarios_json(out_path: Path) -> None:
    payload = {
        "schema": "oase.hillclimb-behavioral-scenarios.v1",
        "count": len(BEHAVIORAL_SCENARIOS),
        "scenarios": [s.to_dict() for s in BEHAVIORAL_SCENARIOS],
    }
    atomic_write_text(out_path, json.dumps(payload, indent=2) + "\n")
