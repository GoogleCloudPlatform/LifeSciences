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
"""Comprehensive offline test suite for SciArchitect bundles, seed validation, Hub tokens, and WebDAV staging."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import stat
import subprocess
import threading
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from scicore import (
    figure_waiver,
    hub_transport,
    oase_client,
    sciarchitect_bundle,
    seed_validation,
    transient,
    webdav_staging,
)
from scicore.provenance import CapabilityUnavailable

HUB_URL = "https://hub.example.org"
ALT_HUB_URL = "https://scion.example.com"


# ---------------------------------------------------------------------------
# Environment isolation & shared helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test from reading or mutating live user directories or env tokens."""
    fake_home = tmp_path / "isolated_home"
    fake_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("SCICORE_STATE_ROOT", str(tmp_path / "scicore_state"))
    for key in (
        "SCION_BEARER_TOKEN",
        "OASE_SURFACE",
        "GEMINI_AGENT_SESSION_ID",
        "OASE_HUB_MAX_RESPONSE_BYTES",
    ):
        monkeypatch.delenv(key, raising=False)


def _make_hypothesis(
    idx: int = 1,
    *,
    target_gene: str = "TYK2",
    cited_pmids: list[Any] | None = None,
    use_legacy_verified: bool = False,
    verification_status: str = "UNVERIFIED",
    verification_justification: str | None = None,
    falsifiable_predictions: list[str] | None = None,
    verification_gate: dict[str, Any] | None = None,
    include_elo: bool = True,
    include_scores: bool = False,
) -> dict[str, Any]:
    pmids = (
        ["31000001", "31000002", "31000003"]
        if cited_pmids is None
        else list(cited_pmids)
    )
    cites: dict[str, Any] = (
        {"verified_pmids": pmids} if use_legacy_verified else {"cited_pmids": pmids}
    )
    hyp: dict[str, Any] = {
        "id": f"H-{idx:03d}",
        "rank": idx,
        "title": f"{target_gene} modulation hypothesis {idx}",
        "statement": f"Selective inhibition of {target_gene} attenuates inflammatory signaling ({idx}).",
        "mechanism_of_action": {
            "target_gene": target_gene,
            "pathway": "JAK-STAT",
            "proposed_modality": "small_molecule_inhibitor",
        },
        "falsifiable_predictions": (
            [f"Pred A-{idx}", f"Pred B-{idx}"]
            if falsifiable_predictions is None
            else list(falsifiable_predictions)
        ),
        "citations": cites,
        "verification_status": verification_status,
    }
    if include_elo:
        hyp["elo"] = 1520.0 - idx * 10
    if include_scores:
        hyp["scores"] = {"composite_score": {"value": 0.8}}
    if verification_justification is not None:
        hyp["verification_justification"] = verification_justification
    if verification_gate is not None:
        hyp["verification_gate"] = verification_gate
    return hyp


def _make_sciarchitect_seed(
    *,
    schema: str = seed_validation.OASE_CAMPAIGN_SEED_SCHEMA,
    version: int = 1,
    stage_entry_point: str = "stage0_verification",
    hypotheses: list[dict[str, Any]] | None = None,
    concept_mapping: list[dict[str, Any]] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    hyps = (
        [
            _make_hypothesis(1, target_gene="TYK2"),
            _make_hypothesis(2, target_gene="IRAK4"),
        ]
        if hypotheses is None
        else hypotheses
    )
    concepts = (
        [
            {
                "concept_id": "IC-001",
                "target_gene": "TYK2",
                "modality": "small_molecule_inhibitor",
                "source_hypotheses": ["H-001"],
            },
            {
                "concept_id": "IC-002",
                "target_gene": "IRAK4",
                "modality": "small_molecule_inhibitor",
                "source_hypotheses": ["H-002"],
            },
        ]
        if concept_mapping is None
        else concept_mapping
    )
    prov = (
        {"source_system": "sciarchitect", "source_run_id": "run-test-001"}
        if provenance is None
        else provenance
    )
    return {
        "schema": schema,
        "version": version,
        "seed_mode": "sciarchitect",
        "program_context": {
            "indication": "Psoriasis",
            "scientific_objective": "Identify selective oral kinase inhibitors for plaque psoriasis",
        },
        "stage_entry_point": stage_entry_point,
        "ranked_hypotheses": hyps,
        "concept_mapping": concepts,
        "provenance": prov,
    }


def _make_byo_seed(
    *,
    stage_entry_point: str = "stage0_verification",
    verification_status: str = "UNVERIFIED",
    verification_justification: str | None = None,
) -> dict[str, Any]:
    return seed_validation.build_campaign_seed_from_byo(
        indication="Idiopathic pulmonary fibrosis",
        scientific_objective="Develop selective myofibroblast differentiation inhibitors",
        target_gene="LOXL2",
        hypothesis_statement="Inhibiting extracellular LOXL2 reduces collagen crosslinking.",
        falsifiable_predictions=[
            "LOXL2 inhibition lowers hydroxyproline by >=30% in PCLS"
        ],
        verified_pmids=["31000010"],
        stage_entry_point=stage_entry_point,
        verification_status=verification_status,
        verification_justification=verification_justification,
    )


class _FakeWebDavServer:
    """Thread-safe in-memory WebDAV simulator supporting MKCOL/PUT/GET and fault injection."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.dirs: set[str] = set()
        self.files: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, str], str | None]] = []
        self.mkcol_status_override: dict[str, int | None] = {}
        self.put_status_override: dict[str, int | None] = {}
        self.get_override: dict[str, tuple[int | None, str]] = {}
        self.default_put_status: int = 201

    def __call__(
        self,
        method: str,
        url: str,
        extra_headers: dict[str, str],
        body: str | None,
    ) -> tuple[int | None, str]:
        with self.lock:
            self.calls.append((method, url, dict(extra_headers), body))
            if method == "MKCOL":
                for suffix, status in self.mkcol_status_override.items():
                    if url.endswith(suffix):
                        return status, f"forced mkcol {status}"
                if url in self.dirs:
                    return 405, "Method Not Allowed (exists)"
                self.dirs.add(url)
                return 201, "Created"
            if method == "PUT":
                for suffix, status in self.put_status_override.items():
                    if url.endswith(suffix):
                        return status, f"forced put {status}"
                self.files[url] = body or ""
                return self.default_put_status, ""
            if method == "GET":
                for suffix, resp in self.get_override.items():
                    if url.endswith(suffix):
                        return resp
                if url not in self.files:
                    return 404, "Not Found"
                return 200, self.files[url]
            return 405, "Unsupported"


def _make_rich_sciarchitect_run_dir(tmp_path: Path) -> Path:
    """Build a synthetic SciArchitect run directory exercising all bundle features."""
    run_dir = tmp_path / "run_rich_001"
    (run_dir / "evidence").mkdir(parents=True)

    upfront_manifest = {
        "schema": "upfront.v1",
        "sources": ["opentargets", "uniprot", "chembl"],
    }
    (run_dir / "upfront_evidence_manifest.json").write_text(
        json.dumps(upfront_manifest), encoding="utf-8"
    )

    post_manifest = {
        "corpus_seed_literature": {
            "status": "CONFIRMED",
            "value": [
                {
                    "pmid": "99000001",
                    "title": "Disease background review",
                    "journal": "Nat Rev",
                    "pub_date": "2024",
                    "doi": "10.1000/seed1",
                }
            ],
        },
        "targets": {
            "TYK2": {
                "hgnc": {"status": "CONFIRMED"},
                "uniprot": {"status": "CONFIRMED"},
                "opentargets": {"status": "CONFIRMED"},
                "chembl": {"status": "CONFIRMED"},
                "literature": {
                    "value": [
                        {
                            "pmid": "31000001",
                            "title": "TYK2 genetics in psoriasis",
                            "journal": "NEJM",
                            "pubdate": "2023",
                            "doi": "10.1000/tyk2a",
                        },
                        {
                            "pmid": "31000002",
                            "title": "TYK2 JH2 allosteric binding",
                            "journal": "JMedChem",
                            "pubdate": "2024",
                            "doi": "10.1000/tyk2b",
                        },
                        {
                            "pmid": "31000003",
                            "title": "TYK2 clinical biomarker reduction",
                            "journal": "Lancet",
                            "pubdate": "2024",
                            "doi": "10.1000/tyk2c",
                        },
                        {
                            "pmid": "99000002",
                            "title": "Seed corpus comparator paper",
                            "seeded_by": "--seed-pmids",
                        },
                        "not-a-dict-entry",
                        {"pmid": ""},
                    ]
                },
            },
            "IRAK4": {
                "hgnc": {"status": "CONFIRMED"},
                "uniprot": {"status": "UNVERIFIED"},
                "literature": [
                    {
                        "pmid": "32000001",
                        "title": "IRAK4 signaling in skin",
                    }
                ],
            },
            "BAD_LIT": {
                "hgnc": {"status": "UNVERIFIED"},
                "literature": {"value": "not-a-list"},
            },
            "NON_DICT_TARGET": "ignored",
        },
    }
    (run_dir / "evidence" / "post_ideation_evidence_manifest.json").write_text(
        json.dumps(post_manifest), encoding="utf-8"
    )
    (run_dir / "args.json").write_text(
        json.dumps(
            {
                "goal": "Args fallback objective",
                "citation_lock_disease": "Args fallback indication",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "state.json").write_text(
        json.dumps({"stage": "completed", "iteration": 4}), encoding="utf-8"
    )
    (run_dir / "report.md").write_text(
        "# Final Synthesis\n\nKey support in PMIDs 31000001, 31000002.\n",
        encoding="utf-8",
    )
    (run_dir / "debates.md").write_text(
        "## Match M-1\n\nDebate references PMIDs 31000001, 31000003.\n",
        encoding="utf-8",
    )

    idea_1 = {
        "id": "IDEA-001",
        "title": "Allosteric TYK2 JH2 pseudokinase inhibitor",
        "target_gene": "TYK2",
        "modality": "small_molecule_inhibitor",
        "summary": "Selective JH2 stabilization blocks IL-23/Type I IFN without JAK1/2 toxicity.",
        "description": {
            "01_mechanism": {
                "text": "Binds the JH2 domain of TYK2.",
                "refs": ["PMID:31000002"],
            },
            "02_rationale": "Spares JAK2 hematopoiesis.",
            "03_empty": {"text": "   "},
        },
        "differentiation_claim": "Improved kinome selectivity over orthosteric JAK inhibitors.",
        "citations": [
            {"pmid": "31000001", "title": "TYK2 genetics"},
            {"pmid": "99000002", "seeded_by": "--seed-pmids"},
            {"pmid": "99000001", "title": "Unscoped corpus review"},
        ],
        "claims": [
            {
                "statement": "TYK2 loss-of-function variants protect against psoriasis.",
                "epistemic_tag": "ESTABLISHED",
                "refs": ["31000001"],
                "support": [{"ref": "31000003"}, "99000001"],
            }
        ],
        "entity_support": {"primary_gene": "TYK2", "details": {"hgnc": "HGNC:12440"}},
        "measured_scores": {
            "evidence": {
                "score": 0.91,
                "partial": False,
                "components_missing": [],
                "components": {
                    "ot_association": {
                        "value": 0.88,
                        "status": "CONFIRMED",
                        "link": "https://example.org/ot/TYK2",
                        "raw": {"score": 0.88, "nested": {"skip": True}},
                    },
                    "bad_comp": "ignored",
                },
            },
            "novelty": {
                "score": 0.72,
                "partial": False,
                "components_missing": [],
                "components": {
                    "chembl": {
                        "value": 0.72,
                        "status": "CONFIRMED",
                        "url": "https://example.org/chembl/TYK2",
                        "raw": {"only_nested": [1, 2, 3]},
                    }
                },
            },
            "feasibility": {"score": 0.85, "components": {}},
            "safety": {"score": 0.80, "components": {}},
        },
        "rating": {
            "formula": "0.35*ev+0.25*feas+0.2*saf+0.2*nov",
            "weights": {"ev": 0.35},
        },
        "novelty_score": 0.72,
        "feasibility_score": 0.85,
        "evidence_score": 0.91,
        "safety_score": 0.80,
        "composite_score": 0.84,
        "composite_elo": 1610.5,
        "tournament_elo": 1625.0,
        "debate_ranking": {"elo": 1625.0, "wins": 5, "losses": 1},
        "clinical_development_screen": {
            "status": "ACTIVE_COMPETITORS",
            "flag": "CROWDED",
            "development_nct_ids": ["NCT00000001"],
            "active_nct_ids": ["NCT00000001"],
            "stopped_nct_ids": [],
            "stopped_trials": [],
            "efficacy_failure_flag": False,
            "efficacy_failed_trials": [],
            "cross_indication_safety_signals": [],
        },
        "test": "Measure STAT3 phosphorylation IC50 in human PBMCs",
        "falsifiable_predictions": ["JH2 Kd < 5 nM with >100x selectivity over JAK2"],
        "experimental_plan": {
            "go_no_go_gates": [
                "Cell IC50 < 50 nM",
                "JH2 Kd < 5 nM with >100x selectivity over JAK2",
            ]
        },
        "experimental_validation": {
            "go_no_go_cutoff": "IL-23 pSTAT3 inhibition >= 80%",
            "primary_readout": "pSTAT3 flow cytometry",
        },
        "recommendations": ["Profile CYP3A4 liability early"],
        "canonical_citations": ["PMID:31000001"],
        "verified_dois": ["10.1000/tyk2a"],
    }

    # Same target_gene + modality as idea_1 to test concept_mapping deduplication,
    # plus verification_gate contradiction and sparse citations.
    idea_2 = {
        "id": "IDEA-002",
        "title": "Deuterated TYK2 JH2 inhibitor",
        "target_gene": "tyk2",
        "modality": "SMALL_MOLECULE_INHIBITOR",
        "description": "Deuteration slows hepatic clearance of TYK2 JH2 ligands.",
        "citations": [31000001, "99000001", "", True],
        "measured_scores": {
            "measured": {
                "evidence": {"score": 0.65, "components": {}},
                "novelty": {"score": 0.50, "components": {}},
                "feasibility": {"score": 0.70, "components": {}},
                "safety": {"score": 0.60, "components": {}},
            }
        },
        "novelty": "0.50",
        "testability": "0.70",
        "impact": "bad-float",
        "elo_rating": 1540,
        "verification_gate": {
            "gate_status": "CONTRADICTED",
            "decision": "GATE_REJECTED",
            "verdict": {
                "objections": [
                    {
                        "kind": "contradicts",
                        "dimension": "selectivity",
                        "ref": "PMID:31000001",
                        "text": "Locked passage reports metabolic switching.",
                    }
                ]
            },
        },
    }

    # Unsupported verification_gate objection + 0 target-specific citations
    idea_3 = {
        "id": "IDEA-003",
        "title": "IRAK4 scaffold degrader",
        "target_gene": "IRAK4",
        "modality": "protac_degrader",
        "rationale": "Eliminates scaffolding function beyond kinase inhibition.",
        "entity_support": "raw-string-support",
        "citations": [],
        "elo_rating": 1490.0,
        "verification_gate": {
            "gate_status": "UNSUPPORTED_CLAIMS",
            "objections": [
                {
                    "kind": "unsupported",
                    "dimension": "mechanism",
                    "ref": "PMID:32000001",
                    "text": "Citation does not establish PROTAC advantage.",
                }
            ],
        },
    }

    # Fourth idea: unverified, used to test cutoff_rejected_ideas when max_hypotheses=3
    idea_4 = {
        "id": "IDEA-004",
        "title": "RIPK1 backup candidate",
        "target_gene": "RIPK1",
        "modality": "small_molecule_inhibitor",
        "mechanism": "Blocks necroptosis in keratinocytes.",
        "citations": [],
        "tournament_elo": 1410.0,
        "composite_score": 0.42,
    }

    # Fifth idea: cutoff-excluded with no elo/composite to hit "unrated"/"unmeasured" formatting
    idea_5 = {
        "id": "IDEA-005",
        "title": "Unrated exploratory target",
        "target": "NLRP3",
        "citations": [],
    }

    result_json = {
        "job_id": "job-rich-001",
        "metadata": {
            "indication_resolution": {"term": "Plaque Psoriasis"},
            "research_goal": "Discover oral selective targets for moderate-to-severe psoriasis",
            "ranking_model": "test-ranker-v1",
            "recommendation_outcome": "ADVANCE_STAGE0",
            "recommendation_summary": "Advance TYK2 JH2 lead into Stage 0 verification.",
            "entity_support_summary": {"duplicate": True},
            "clinical_development_screen": {"duplicate": True},
        },
        "references": {
            "31000001": {"pmid": "31000001", "title": "RefMap TYK2 genetics"},
            "31000003": {"id": "PMID:31000003", "title": "RefMap TYK2 biomarker"},
        },
        "ranked_ideas": [idea_1, idea_2, idea_3, idea_4, idea_5],
        "rejected_hypotheses": [
            {
                "id": "GATE-REJ-1",
                "title": "Contradicted JAK2 pan-inhibitor",
                "target_gene": "JAK2",
                "decision": "GATE_REJECTED",
                "exclusion_reason": "Severe hematologic toxicity liability.",
            },
            "non-dict-ignored",
        ],
        "debate_logs": [
            {
                "match_id": "M-001",
                "match_kind": "swiss",
                "round": 1,
                "candidate_a": "IDEA-001",
                "candidate_b": "IDEA-002",
                "score_a": 1.0,
                "score_b": 0.0,
                "winner": "IDEA-001",
                "elo_a_before": 1500,
                "elo_b_before": 1500,
                "elo_a_after": 1516,
                "elo_b_after": 1484,
                "k_factor": 32,
                "debate_dialogue": "Detailed scientific debate transcript.",
            },
            "non-dict-match-skipped",
        ],
        "not_scored_matches": [{"match_id": "NS-1", "reason": "bye"}],
        "debate_ranking": {"k_factor": 32, "initial_elo": 1500},
        "model_calls": {
            "total_calls": 2,
            "model_choices": [
                {"step": "ideate", "model": "medium", "tokens": 1200},
                {"step": "debate", "model": "large", "tokens": 2400},
            ],
        },
        "evolution_summary": {
            "generations": 3,
            "model_calls": [{"huge": "removed"}],
        },
        "top_pareto_exemplars": [
            {
                "id": "IDEA-001",
                "title": "Allosteric TYK2 JH2 pseudokinase inhibitor",
                "target_gene": "TYK2",
                "pareto_champion_role": "evidence_leader",
                "pareto_rank": 1,
                "composite_score": 0.84,
                "tournament_elo": 1625.0,
            },
            "non-dict-exemplar",
        ],
        "hypotheses_100": [{"id": "CAND-1"}],
    }
    (run_dir / "result.json").write_text(json.dumps(result_json), encoding="utf-8")
    return run_dir


# ===========================================================================
# 1. Tests for scicore.sciarchitect_bundle
# ===========================================================================


class TestSciArchitectHelpersAndSharding:
    def test_opt_float_handling(self) -> None:
        assert (
            sciarchitect_bundle._opt_float(None, True, False, "bad", "3.25", 9) == 3.25
        )
        assert sciarchitect_bundle._opt_float(4) == 4.0
        assert sciarchitect_bundle._opt_float(None, True, "nope", object()) is None

    def test_format_idea_description_text_all_shapes(self) -> None:
        assert (
            sciarchitect_bundle._format_idea_description_text(
                {"description": "  Clean text  "}
            )
            == "Clean text"
        )
        formatted = sciarchitect_bundle._format_idea_description_text(
            {
                "description": {
                    "b_sec": {"text": "Second"},
                    "a_sec": "First",
                    "c_empty": {"text": "   "},
                    "d_empty_str": "  ",
                }
            }
        )
        assert formatted == "[a_sec] First\n\n[b_sec] Second"
        assert (
            sciarchitect_bundle._format_idea_description_text(
                {"description": {}, "summary": "Sum"}
            )
            == "Sum"
        )
        assert (
            sciarchitect_bundle._format_idea_description_text({"rationale": "Rat"})
            == "Rat"
        )
        assert (
            sciarchitect_bundle._format_idea_description_text({"mechanism": "Mech"})
            == "Mech"
        )
        assert (
            sciarchitect_bundle._format_idea_description_text({"title": "Tit"}) == "Tit"
        )
        assert sciarchitect_bundle._format_idea_description_text({}) == ""

    def test_summarize_measured_dimension_for_seed(self) -> None:
        assert (
            sciarchitect_bundle._summarize_measured_dimension_for_seed("not-a-map")
            is None
        )
        summary = sciarchitect_bundle._summarize_measured_dimension_for_seed(
            {
                "score": 0.77,
                "partial": True,
                "components_missing": ["pdb"],
                "components": {
                    "ot": {
                        "value": 0.9,
                        "status": "CONFIRMED",
                        "link": "https://example.org/ot",
                        "raw": {
                            "s": 0.9,
                            "flag": True,
                            "none_val": None,
                            "drop": [1, 2],
                        },
                    },
                    "ch": {
                        "value": 0.5,
                        "status": "PARTIAL",
                        "url": "https://example.org/ch",
                        "raw": {"drop_only": {"a": 1}},
                    },
                    "invalid": 123,
                },
            }
        )
        assert summary is not None
        assert summary["score"] == 0.77
        assert summary["components"]["ot"]["link"] == "https://example.org/ot"
        assert summary["components"]["ot"]["raw_summary"] == {
            "s": 0.9,
            "flag": True,
            "none_val": None,
        }
        assert summary["components"]["ch"]["link"] == "https://example.org/ch"
        assert "raw_summary" not in summary["components"]["ch"]
        assert "invalid" not in summary["components"]

    def test_split_oversized_text_boundaries_and_utf8(self) -> None:
        assert sciarchitect_bundle._split_oversized_text("short", 100) == ["short"]

        # Natural markdown section boundaries
        md = (
            ("Alpha section " * 8)
            + "\n## Heading Two\n"
            + ("Beta content " * 8)
            + "\n### Sub\n"
            + ("Gamma " * 8)
        )
        chunks = sciarchitect_bundle._split_oversized_text(md, 140)
        assert len(chunks) >= 2
        assert "".join(chunks) == md
        assert all(len(c.encode("utf-8")) <= 140 for c in chunks)

        # Continuous unbreakable text -> hard cut at max_bytes
        solid = "X" * 250
        hard_chunks = sciarchitect_bundle._split_oversized_text(solid, 100)
        assert "".join(hard_chunks) == solid
        assert [len(c) for c in hard_chunks] == [100, 100, 50]

        # Multi-byte UTF-8 boundary with max_bytes=2 (< 4-byte emoji) hits empty prefix_str guard
        emoji_text = "\U0001f9ec\U0001f9ec\U0001f9ec"
        e_chunks = sciarchitect_bundle._split_oversized_text(emoji_text, 2)
        assert "".join(e_chunks) == emoji_text
        assert len(e_chunks) == 3

        # Standard multi-byte UTF-8 splitting respects byte budget
        cjk = "\u75be\u75c5" * 30  # 180 UTF-8 bytes
        cjk_chunks = sciarchitect_bundle._split_oversized_text(cjk, 50)
        assert "".join(cjk_chunks) == cjk
        assert all(len(c.encode("utf-8")) <= 50 for c in cjk_chunks)

    def test_split_oversized_single_record_all_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        small = {"id": "1", "text": "tiny"}
        assert sciarchitect_bundle._split_oversized_single_record(small, 5000) == [
            small
        ]
        assert sciarchitect_bundle._split_oversized_single_record(["a"] * 100, 10) == [
            ["a"] * 100
        ]

        # Oversized mapping without any >64KB string field stays unsplit
        many_small = {f"k{i}": "v" * 200 for i in range(400)}
        assert sciarchitect_bundle._split_oversized_single_record(
            many_small, 10_000
        ) == [many_small]

        # Oversized mapping with a >64KB string field gets chunked cleanly
        huge_dialogue = "\n".join(
            f"Turn {i}: scientific argument paragraph." for i in range(4000)
        )
        assert len(huge_dialogue.encode("utf-8")) > 150_000
        big_rec = {
            "match_id": "M-99",
            "winner": "H-001",
            "debate_dialogue": huge_dialogue,
        }
        split = sciarchitect_bundle._split_oversized_single_record(big_rec, 90_000)
        assert len(split) >= 2
        assert all(r["_chunked_field"] == "debate_dialogue" for r in split)
        assert [r["_chunk_part"] for r in split] == list(range(1, len(split) + 1))
        assert all(r["_chunk_total"] == len(split) for r in split)
        assert "".join(r["debate_dialogue"] for r in split) == huge_dialogue

        # Defensive path where _split_oversized_text returns a single chunk
        monkeypatch.setattr(
            sciarchitect_bundle, "_split_oversized_text", lambda txt, _m: [txt]
        )
        assert sciarchitect_bundle._split_oversized_single_record(big_rec, 90_000) == [
            big_rec
        ]

    def test_shard_json_records_empty_multi_and_exact_halving(self) -> None:
        shards, idx = sciarchitect_bundle._shard_json_records(
            [],
            prefix="t/empty",
            schema="test.v1",
            source_run_id="r1",
            records_key="items",
        )
        assert shards == {}
        assert idx == []

        # Multi-shard packing
        records = [{"id": i, "payload": "A" * 400} for i in range(12)]
        shards, idx = sciarchitect_bundle._shard_json_records(
            records,
            prefix="t/logs",
            schema="test.v1",
            source_run_id="r1",
            records_key="items",
            max_shard_bytes=2_000,
        )
        assert len(shards) >= 3
        assert len(idx) == len(shards)
        reconstructed = [rec for p in sorted(shards) for rec in shards[p]["items"]]
        assert reconstructed == records
        for payload in shards.values():
            raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
            assert len(raw) <= 2_000

        # Exact verification pass halving: long source_run_id pushes envelope > 512 heuristic
        tiny_recs = [{"k": 1}, {"k": 2}, {"k": 3}, {"k": 4}]
        h_shards, h_idx = sciarchitect_bundle._shard_json_records(
            tiny_recs,
            prefix="t/halve",
            schema="test.v1",
            source_run_id="R" * 580,
            records_key="items",
            max_shard_bytes=750,
        )
        assert len(h_shards) >= 2
        assert sum(entry["record_count"] for entry in h_idx) == 4

    def test_shard_markdown_text_paths(self) -> None:
        assert sciarchitect_bundle._shard_markdown_text("   \n\t ", prefix="t/deb") == (
            {},
            [],
        )

        s1, i1 = sciarchitect_bundle._shard_markdown_text(
            "Single short doc", prefix="t/deb", max_shard_bytes=500
        )
        assert list(s1.keys()) == ["t/deb-part-01.md"]
        assert s1["t/deb-part-01.md"] == "Single short doc\n"
        assert i1[0]["total_parts"] == 1

        big_md = "\n\n".join(f"## Section {i}\n" + ("Word " * 25) for i in range(12))
        s2, i2 = sciarchitect_bundle._shard_markdown_text(
            big_md, prefix="t/deb", max_shard_bytes=400
        )
        assert len(s2) >= 3
        assert len(i2) == len(s2)
        for p, txt in s2.items():
            assert p.startswith("t/deb-part-")
            assert txt.endswith("\n")
            assert len(txt.encode("utf-8")) <= 400

    def test_auto_shard_oversized_companion_files(self) -> None:
        # Use max_bytes=300_000 -> shard_budget=250_000 (fast in memory)
        big_md = "\n\n".join(
            f"## Part {i}\n" + ("Scientific text " * 200) for i in range(110)
        )
        big_txt = "Plain line of data.\n" * 18_000
        big_list_dict = {
            "schema": "test.list.v1",
            "records": [{"idx": i, "txt": "Z" * 1500} for i in range(240)],
        }
        big_map_dict = {
            "format": "test.map.v1",
            "entries": {f"k{i:04d}": "M" * 1500 for i in range(240)},
        }
        two_big_fields = {
            "schema": "test.two.v1",
            "first_list": [{"i": i, "v": "A" * 1600} for i in range(220)],
            "second_list": [{"i": i, "v": "B" * 1600} for i in range(220)],
        }
        unshardable_dict = {"only_one_string": "S" * 310_000}

        companions: dict[str, Any] = {
            "small.md": "ok\n",
            "small.json": {"ok": True},
            "/leading/big.md": big_md,
            "notes/big.txt": big_txt,
            "data/list.json": big_list_dict,
            "data/map.json": big_map_dict,
            "data/two.json": two_big_fields,
            "data/unshardable.json": unshardable_dict,
            "raw/bytes.bin": b"hello",
        }
        out = sciarchitect_bundle._auto_shard_oversized_companion_files(
            companions, source_run_id="run-shard-1", max_bytes=300_000
        )

        assert out["small.md"] == "ok\n"
        assert out["small.json"] == {"ok": True}
        assert "leading/big.md" in out
        assert "Sharded Document Index" in out["leading/big.md"]
        assert "leading/big-part-01.md" in out
        assert "notes/big.txt" in out
        assert "notes/big.txt-part-01.md" in out

        # List-sharded JSON
        assert out["data/list.json"]["sharded_field"] == "records"
        assert out["data/list.json"]["total_records"] == 240
        assert len(out["data/list.json"]["shards"]) >= 2
        assert "data/list-part-01.json" in out

        # Dict-sharded JSON (kv entries)
        assert out["data/map.json"]["sharded_field"] == "entries"
        assert out["data/map.json"]["total_records"] == 240
        first_map_shard = out["data/map-part-01.json"]
        assert "entries_entries" in first_map_shard

        # Recursive sharding of a dict with two oversized collection fields
        assert "first_list" not in out["data/two.json"]
        assert "second_list" not in out["data/two.json"]

        # Unshardable dict and raw bytes pass through untouched
        assert out["data/unshardable.json"] == unshardable_dict
        assert out["raw/bytes.bin"] == b"hello"

    def test_enforce_seed_size_budget_compaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Shrink budget so tiny payloads trigger both stages of compaction
        monkeypatch.setattr(sciarchitect_bundle, "WEBDAV_MAX_PUT_BYTES", 50_600)
        long_reason = "R" * 320
        short_reason = "Short reason."
        rejected = [
            {
                "id": "REJ-1",
                "hypothesis_id": "REJ-1",
                "rank": 5,
                "title": "Rejected One",
                "target_gene": "JAK2",
                "modality": "sm",
                "elo_rating": 1200.0,
                "composite_score": 0.2,
                "decision": "GATE_REJECTED",
                "exclusion_reason": long_reason,
                "extra_huge_blob": "B" * 2000,
            },
            {
                "id": "REJ-2",
                "reason": short_reason,
            },
            {
                "id": "REJ-3",
            },
        ]
        seed_payload: dict[str, Any] = {
            "ranked_hypotheses": [
                {
                    "id": "H-001",
                    "description": "D" * 600,
                    "rationale": "A" * 600,
                    "summary": "S" * 600,
                },
                "non-dict-entry",
            ],
            "rejected_hypotheses": list(rejected),
        }
        sciarchitect_bundle._enforce_seed_size_budget(seed_payload, rejected)

        compacted_rej = seed_payload["rejected_hypotheses"]
        assert len(compacted_rej) == 3
        assert (
            compacted_rej[0]["bundle_ref"]
            == "exclusions/rejected-hypotheses-complete.json"
        )
        assert "extra_huge_blob" not in compacted_rej[0]
        assert compacted_rej[0]["exclusion_reason"].endswith(
            "[full text in exclusions/rejected-hypotheses-complete.json]"
        )
        assert compacted_rej[1]["exclusion_reason"] == short_reason
        assert "exclusion_reason" not in compacted_rej[2]

        h0 = seed_payload["ranked_hypotheses"][0]
        for key in ("description", "rationale", "summary"):
            assert h0[key].endswith(
                "[complete text in ideas/all-ranked-ideas-complete.json]"
            )
            assert len(h0[key]) < 500


class TestBuildSeedBundleFromSciArchitectRun:
    def test_error_cases(self, tmp_path: Path) -> None:
        empty_dir = tmp_path / "empty_run"
        empty_dir.mkdir()
        with pytest.raises(FileNotFoundError, match=r"no result\.json"):
            sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(empty_dir)

        with pytest.raises(TypeError, match="path or a result dict"):
            sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(12345)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="indication"):
            sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
                {"ranked_ideas": [{"title": "x"}]},
                scientific_objective="Goal",
            )

        with pytest.raises(ValueError, match="scientific_objective"):
            sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
                {"ranked_ideas": [{"title": "x"}]},
                indication="Psoriasis",
            )

        with pytest.raises(ValueError, match="no ranked_ideas"):
            sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
                {"ranked_ideas": []},
                indication="Psoriasis",
                scientific_objective="Goal",
            )

    def test_rich_run_dir_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run_dir = _make_rich_sciarchitect_run_dir(tmp_path)
        monkeypatch.setattr(
            sciarchitect_bundle,
            "_installed_distribution_version",
            lambda dist: "2.4.0" if dist == "sciarchitect" else None,
        )

        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            run_dir,
            max_hypotheses=3,
        )
        assert bundle["source_run_id"] == "job-rich-001"
        seed = bundle["campaign_seed"]
        companions = bundle["companion_files"]

        assert seed["schema"] == seed_validation.OASE_CAMPAIGN_SEED_V2_SCHEMA
        assert seed["program_context"]["indication"] == "Plaque Psoriasis"
        assert seed["provenance"]["source_version"] == "sciarchitect 2.4.0"
        assert seed["provenance"]["checksum"].startswith("sha256:")

        # 3 selected hypotheses, 2 deduplicated concepts (TYK2+sm merged H-001 & H-002; IRAK4+protac = H-003)
        hyps = seed["ranked_hypotheses"]
        assert len(hyps) == 3
        assert len(seed["concept_mapping"]) == 2
        assert seed["concept_mapping"][0]["source_hypotheses"] == ["H-001", "H-002"]
        assert seed["concept_mapping"][1]["source_hypotheses"] == ["H-003"]

        # H-001: confirmed target + 3 target-specific PMIDs (corpus PMIDs quarantined)
        h1 = hyps[0]
        assert h1["verification_status"] == "PARTIALLY_VERIFIED"
        assert h1["citations"]["evidence_sufficiency"] == "ADEQUATE"
        assert {c["pmid"] for c in h1["citations"]["cited_pmids"]} == {
            "31000001",
            "31000002",
            "31000003",
        }
        assert set(h1["citations"]["excluded_seed_pmids"]) == {"99000001", "99000002"}
        assert h1["clinical_development_screen"]["status"] == "ACTIVE_COMPETITORS"
        assert (
            "Measure STAT3 phosphorylation IC50 in human PBMCs"
            in h1["falsifiable_predictions"]
        )
        assert "IL-23 pSTAT3 inhibition >= 80%" in h1["falsifiable_predictions"]
        assert "Profile CYP3A4 liability early" in h1["falsifiable_predictions"]
        assert h1["scores"]["evidence"]["measured_components"]["score"] == 0.91

        # H-002: contradicted gate + sparse citations
        h2 = hyps[1]
        assert h2["verification_status"] == "CONTRADICTED_BY_LOCKED_PASSAGE"
        assert h2["citations"]["evidence_sufficiency"] == "SPARSE"
        assert h2["citations"]["excluded_seed_pmids"] == ["99000001"]
        assert any("Verification Gate Objection" in x for x in h2["not_checked"])

        # H-003: unsupported gate + 0 target-specific citations
        h3 = hyps[2]
        assert h3["verification_status"] == "UNSUPPORTED_CITATION_FLAGGED"
        assert h3["citations"]["evidence_sufficiency"] == "NONE"

        # Rejected hypotheses: 1 gate-rejected + 2 cutoff-excluded (IDEA-004 rated, IDEA-005 unrated)
        rejected = seed["rejected_hypotheses"]
        assert len(rejected) == 3
        assert rejected[0]["id"] == "GATE-REJ-1"
        assert rejected[1]["decision"] == "EXCLUDED_BY_CUTOFF"
        assert "Elo=1410.0, composite=0.420" in rejected[1]["exclusion_reason"]
        assert "Elo=unrated, composite=unmeasured" in rejected[2]["exclusion_reason"]

        # Quarantined corpus references
        assert [c["pmid"] for c in seed["corpus_references"]] == [
            "99000001",
            "99000002",
        ]

        # Verify all 6 companion sections & normalization
        expected_paths = {
            "README-SEED-PACKAGE.md",
            "coscientist-export.json",
            "ATTESTATION.json",
            "ideas/all-ranked-ideas-complete.json",
            "ideas/candidate-population-100.json",
            "exclusions/rejected-hypotheses-complete.json",
            "exclusions/rejected.json",
            "citations/references-and-lookup-map.json",
            "citations/corpus-references.json",
            "citations/claim-ledger-complete.json",
            "citations/claim-map.json",
            "summary/report.md",
            "tournament/recommendation.md",
            "summary/recommendations-and-pareto.json",
            "verification/novelty-and-veracity-assessments.json",
            "verification/entity-support.json",
            "verification/clinical-development-screen.json",
            "verification/data-connectors-audit.json",
            "tournament/match-ledger-index.json",
            "tournament/match-ledger.json",
            "tournament/evolution-and-bracket-summary.json",
            "submission/submitted-summary-and-hardened-prompt.json",
            "tournament/debate-logs-part-01.json",
            "tournament/debates-part-01.md",
            "submission/model-calls-part-01.json",
        }
        assert expected_paths.issubset(set(companions.keys()))
        assert "PMID:31000001, PMID:31000002" in companions["summary/report.md"]
        assert (
            "PMID:31000001, PMID:31000003"
            in companions["tournament/debates-part-01.md"]
        )

        # entity_support stripped from all-ranked-ideas-complete and replaced with ref
        ideas_complete = companions["ideas/all-ranked-ideas-complete.json"][
            "ranked_ideas"
        ]
        assert len(ideas_complete) == 5
        assert "entity_support" not in ideas_complete[0]
        assert ideas_complete[0]["entity_support_ref"]["primary_gene"] == "TYK2"
        assert ideas_complete[2]["entity_support_ref"]["primary_gene"] == "IRAK4"

        # Deduplicated metadata & evolution_summary references
        sub_json = companions["submission/submitted-summary-and-hardened-prompt.json"]
        assert (
            sub_json["metadata"]["entity_support_summary_ref"]
            == "verification/entity-support.json"
        )
        assert (
            sub_json["metadata"]["clinical_development_screen_ref"]
            == "verification/clinical-development-screen.json"
        )
        evol_json = companions["tournament/evolution-and-bracket-summary.json"][
            "evolution_summary"
        ]
        assert "model_calls" not in evol_json
        assert evol_json["model_calls_summary"]["model_choices_count"] == 2

    def test_file_path_args_fallback_and_effective_source_manifest(
        self, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run_file_input"
        (run_dir / "evidence").mkdir(parents=True)
        (run_dir / "evidence" / "upfront_evidence_manifest.json").write_text(
            json.dumps({"upfront": True}), encoding="utf-8"
        )
        ext_manifest = run_dir / "external_lock.json"
        ext_manifest.write_text(
            json.dumps(
                {
                    "corpus_seed_literature": [
                        {"pmid": "88000001", "title": "List seed ref"}
                    ],
                    "targets": {
                        "STAT3": {
                            "hgnc": {"status": "UNVERIFIED"},
                            "uniprot": {"status": "UNVERIFIED"},
                            "literature": [
                                {"pmid": "33000001", "title": "STAT3 paper"}
                            ],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (run_dir / "args.json").write_text(
            json.dumps(
                {
                    "citation_lock_disease": "Atopic Dermatitis",
                    "goal": "Block IL-13 axis",
                }
            ),
            encoding="utf-8",
        )
        result_file = run_dir / "result.json"
        result_file.write_text(
            json.dumps(
                {
                    "metadata": {
                        "citation_lock": {"effective_source": str(ext_manifest)},
                        "recommendation_summary": {
                            "lead": "H-001",
                            "confidence": "moderate",
                        },
                    },
                    "references": [
                        {"pmid": "33000001", "title": "STAT3 list ref"},
                        "ignored-non-dict",
                    ],
                    "phase1_ideation": {
                        "tournament_id": "tourn-file-1",
                        "top_ideas": [
                            {
                                "id": "I1",
                                "title": "STAT3 degrader",
                                "target_gene": "STAT3",
                                "elo_rating": 1510,
                            },
                            {
                                "id": "I2",
                                "title": "IL13R blocker",
                                "target_gene": "IL13RA1",
                                "elo_rating": 1490,
                            },
                        ],
                    },
                    "model_calls": [{"step": "only-list", "model": "small"}],
                }
            ),
            encoding="utf-8",
        )

        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            result_file
        )
        seed = bundle["campaign_seed"]
        assert seed["program_context"]["indication"] == "Atopic Dermatitis"
        assert seed["program_context"]["scientific_objective"] == "Block IL-13 axis"
        assert seed["provenance"]["tournament_id"] == "tourn-file-1"
        assert seed["ranked_hypotheses"][0]["verification_status"] == "UNVERIFIED"
        assert [c["pmid"] for c in seed["corpus_references"]] == ["88000001"]
        # Fallback report.md and recommendation.md generated when no report.md on disk
        assert (
            "SciArchitect Tournament Report"
            in bundle["companion_files"]["summary/report.md"]
        )
        assert (
            "SciArchitect Tournament Recommendation"
            in bundle["companion_files"]["tournament/recommendation.md"]
        )
        assert (
            bundle["companion_files"][
                "submission/submitted-summary-and-hardened-prompt.json"
            ]["model_calls_summary"]["model_choices_count"]
            == 1
        )

    def test_minimal_dict_target_manifest_fallbacks_and_budget_compaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) entity_support_summary.verified_genes fallback
        dict_run_a = {
            "indication": "Lupus",
            "research_goal": "Modulate B-cell activation",
            "entity_support_summary": {
                "verified_genes": {
                    "BTK": {
                        "hgnc": {"status": "CONFIRMED"},
                        "uniprot": {"status": "CONFIRMED"},
                    }
                }
            },
            "phase1_ideation": {
                "hypotheses": [
                    {
                        "title": "BTK reversible inhibitor",
                        "target_gene": "BTK",
                        "elo_rating": 1520,
                        "description": "D" * 900,
                    },
                    {
                        "title": "SYK inhibitor",
                        "target_gene": "SYK",
                        "elo_rating": 1480,
                        "description": "E" * 900,
                    },
                ]
            },
        }
        monkeypatch.setattr(sciarchitect_bundle, "WEBDAV_MAX_PUT_BYTES", 51_000)
        bundle_a = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            dict_run_a
        )
        assert bundle_a["campaign_seed"]["ranked_hypotheses"][0][
            "description"
        ].endswith("[complete text in ideas/all-ranked-ideas-complete.json]")
        # Complete companion retains full untruncated description
        complete_a = bundle_a["companion_files"][
            "ideas/all-ranked-ideas-complete.json"
        ]["ranked_ideas"]
        assert complete_a[0]["description"] == "D" * 900

        # 2) top_ideas[0].entity_support.verified_genes fallback + entity_support_summary.targets
        monkeypatch.setattr(sciarchitect_bundle, "WEBDAV_MAX_PUT_BYTES", 2_000_000)
        dict_run_b = {
            "indication": "Asthma",
            "research_goal": "Target TSLP",
            "ranked_ideas": [
                {
                    "title": "TSLP neutralizer",
                    "target_gene": "TSLP",
                    "elo_rating": 1500,
                    "entity_support": {
                        "verified_genes": {
                            "TSLP": {
                                "hgnc": {"status": "CONFIRMED"},
                                "uniprot": {"status": "CONFIRMED"},
                            }
                        }
                    },
                },
                {"title": "IL33 trap", "target_gene": "IL33", "elo_rating": 1490},
            ],
        }
        bundle_b = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            dict_run_b
        )
        assert (
            "HGNC=CONFIRMED"
            in bundle_b["campaign_seed"]["ranked_hypotheses"][0][
                "verification_justification"
            ]
        )

        # 3) entity_support_summary.targets fallback + corpus_seed_literature status != CONFIRMED
        refs = sciarchitect_bundle._collect_targets_and_references(
            {
                "entity_support_summary": {
                    "targets": {"JAK1": {"hgnc": {"status": "CONFIRMED"}}}
                }
            },
            {},
            {
                "corpus_seed_literature": {
                    "status": "UNAVAILABLE",
                    "value": [{"pmid": "11111"}],
                }
            },
            [],
            "Asthma",
        )
        assert "JAK1" in refs["targets_manifest"]
        assert refs["corpus_by_pmid"] == {}


# ===========================================================================
# 2. Tests for scicore.seed_validation
# ===========================================================================


class TestSeedValidationHelpers:
    def test_unavailable_and_distribution_version(self) -> None:
        err = seed_validation._unavailable("blocked", "remedy")
        assert isinstance(err, CapabilityUnavailable)
        assert seed_validation._installed_distribution_version("pytest") is not None
        assert (
            seed_validation._installed_distribution_version("nonexistent-pkg-xyz-999")
            is None
        )

    def test_labels_to_map(self) -> None:
        assert seed_validation.labels_to_map(None) == {}
        assert seed_validation.labels_to_map([]) == {}
        assert seed_validation.labels_to_map({"env": "dev", "n": 3}) == {
            "env": "dev",
            "n": "3",
        }
        assert seed_validation.labels_to_map(["a=1", " b = 2=3 "]) == {
            "a": "1",
            "b": "2=3",
        }
        with pytest.raises(ValueError, match="not 'key=value'"):
            seed_validation.labels_to_map(["missing_sep"])
        with pytest.raises(ValueError, match="not 'key=value'"):
            seed_validation.labels_to_map(["  =value"])

    def test_compute_checksum_and_pmid_extraction(self) -> None:
        s1 = {
            "b": 2,
            "a": 1,
            "provenance": {
                "source_run_id": "r1",
                "checksum": "sha256:old",
                "checksum_algorithm": "old",
            },
        }
        s2 = {"a": 1, "b": 2, "provenance": {"source_run_id": "r1"}}
        assert seed_validation.compute_campaign_seed_checksum(
            s1
        ) == seed_validation.compute_campaign_seed_checksum(s2)

        assert seed_validation._extract_pmid_str({"pmid": "PMID: 12345"}) == "12345"
        assert seed_validation._extract_pmid_str({"id": "pmid 67890"}) == "67890"
        assert seed_validation._extract_pmid_str(98765) == "98765"
        assert seed_validation._extract_pmid_str(None) == ""

        pmids = seed_validation._seed_pmids(
            {
                "ranked_hypotheses": [
                    "non-dict",
                    {"citations": "non-dict"},
                    {
                        "citations": {
                            "cited_pmids": ["PMID:11111", {"pmid": "22222"}, "11111"]
                        }
                    },
                    {"citations": {"verified_pmids": ["33333", "22222"]}},
                ]
            }
        )
        assert pmids == ["11111", "22222", "33333"]

    def test_normalize_pmid_lists_in_markdown(self) -> None:
        assert seed_validation.normalize_pmid_lists_in_markdown("") == ""
        src = (
            "Supported by PMIDs 12345, 67890 and 12345.\n"
            "Also PMID: 55555; 66666 / PMID 77777.\n"
            "```markdown\n"
            "Do not touch PMIDs 12345, 67890 inside code fence.\n"
            "```\n"
            "After fence PMIDs 88888, 99999.\n"
        )
        out = seed_validation.normalize_pmid_lists_in_markdown(src)
        assert "Supported by PMID:12345, PMID:67890.\n" in out
        assert "Also PMID:55555, PMID:66666, PMID:77777.\n" in out
        assert "Do not touch PMIDs 12345, 67890 inside code fence.\n" in out
        assert "After fence PMID:88888, PMID:99999.\n" in out

    def test_lookup_pmid_ncbi_and_check_seed_pmids_exist(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert seed_validation._lookup_pmid_ncbi("doi", "12345") == (
            "UNVERIFIED",
            "invalid pmid",
        )
        assert seed_validation._lookup_pmid_ncbi("pmid", "abc") == (
            "UNVERIFIED",
            "invalid pmid",
        )

        class _FakeResp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def read(self) -> bytes:
                return self._raw

        monkeypatch.setattr(
            seed_validation._ht,
            "_default_https_urlopen",
            lambda _req, timeout=None: _FakeResp(
                {"result": {"31000001": {"title": "TYK2 Study"}}}
            ),
        )
        assert seed_validation._lookup_pmid_ncbi("pmid", "31000001") == (
            "EXISTS",
            "TYK2 Study",
        )

        monkeypatch.setattr(
            seed_validation._ht,
            "_default_https_urlopen",
            lambda _req, timeout=None: _FakeResp(
                {"result": {"31000001": {"error": "not found"}}}
            ),
        )
        assert seed_validation._lookup_pmid_ncbi("pmid", "31000001") == (
            "NOT_FOUND",
            None,
        )

        def _boom(_req: Any, timeout: float | None = None) -> Any:
            raise OSError("network unreachable")

        monkeypatch.setattr(seed_validation._ht, "_default_https_urlopen", _boom)
        status, detail = seed_validation._lookup_pmid_ncbi("pmid", "31000001")
        assert status == "UNVERIFIED"
        assert "network unreachable" in (detail or "")

        # check_seed_pmids_exist with default lookup (uses monkeypatched _lookup_pmid_ncbi)
        seed = {
            "ranked_hypotheses": [
                {
                    "citations": {
                        "cited_pmids": ["31000001", "notdigits", "31000002", "31000003"]
                    }
                }
            ]
        }
        default_res = seed_validation.check_seed_pmids_exist(seed)
        assert default_res["notdigits"] == "UNVERIFIED"
        assert default_res["31000001"] == "UNVERIFIED"

        # Custom lookup returning EXISTS, NOT_FOUND, and unexpected value -> UNVERIFIED
        table = {
            "31000001": ("EXISTS", "ok"),
            "31000002": ("NOT_FOUND", None),
            "31000003": ("WEIRD", None),
        }
        custom_res = seed_validation.check_seed_pmids_exist(
            seed, lookup=lambda _k, p: table[p]
        )
        assert custom_res == {
            "31000001": "EXISTS",
            "notdigits": "UNVERIFIED",
            "31000002": "NOT_FOUND",
            "31000003": "UNVERIFIED",
        }


class TestValidateCampaignSeedContract:
    def test_top_level_and_stage_entry_validation(self) -> None:
        with pytest.raises(ValueError, match="JSON object"):
            seed_validation.validate_campaign_seed([])  # type: ignore[arg-type]

        bad_schema = _make_sciarchitect_seed(schema="unknown.v1")
        with pytest.raises(ValueError, match="schema"):
            seed_validation.validate_campaign_seed(bad_schema)

        # Version checks: bool rejected, v1 rejects 2, v2 accepts 2
        with pytest.raises(ValueError, match="version"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(version=True)
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="version"):
            seed_validation.validate_campaign_seed(_make_sciarchitect_seed(version=2))
        v2_ok = seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(
                schema=seed_validation.OASE_CAMPAIGN_SEED_V2_SCHEMA, version=2
            )
        )
        assert v2_ok["version"] == 2

        # Seed mode & expected_seed_mode
        bad_mode = _make_sciarchitect_seed()
        bad_mode["seed_mode"] = "hypex"
        with pytest.raises(ValueError, match="seed_mode"):
            seed_validation.validate_campaign_seed(bad_mode)

        with pytest.raises(ValueError, match="does not match expected"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(), expected_seed_mode="bring_your_own"
            )

        # program_context
        for mut, match in (
            (
                lambda s: s.__setitem__("program_context", "bad"),
                "program_context must be",
            ),
            (
                lambda s: s["program_context"].__setitem__("indication", " "),
                "indication is required",
            ),
            (
                lambda s: s["program_context"].__setitem__("scientific_objective", ""),
                "scientific_objective is required",
            ),
        ):
            s = _make_sciarchitect_seed()
            mut(s)
            with pytest.raises(ValueError, match=match):
                seed_validation.validate_campaign_seed(s)

        # stage_entry_point rejects stage0_ideation and stage0_hypex
        for bad_stage in ("stage0_ideation", "stage0_hypex", ""):
            with pytest.raises(ValueError, match="stage_entry_point"):
                seed_validation.validate_campaign_seed(
                    _make_sciarchitect_seed(stage_entry_point=bad_stage)
                )

        # ranked_hypotheses count & type
        s_nonlist = _make_sciarchitect_seed()
        s_nonlist["ranked_hypotheses"] = "bad"
        with pytest.raises(ValueError, match="must be a list"):
            seed_validation.validate_campaign_seed(s_nonlist)

        with pytest.raises(ValueError, match="at least 2"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[_make_hypothesis(1)])
            )

    def test_hypothesis_predictions_citations_and_stage1_direct_rules(self) -> None:
        # Non-dict hypothesis, empty statement, missing target_gene
        with pytest.raises(ValueError, match="must be an object"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=["bad", _make_hypothesis(2)])
            )  # type: ignore[list-item]

        h_no_stmt = _make_hypothesis(1)
        h_no_stmt["statement"] = "   "
        with pytest.raises(ValueError, match="non-empty 'statement'"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_no_stmt, _make_hypothesis(2)])
            )

        h_no_gene = _make_hypothesis(1)
        h_no_gene["mechanism_of_action"] = {"target_gene": ""}
        with pytest.raises(ValueError, match="target_gene"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_no_gene, _make_hypothesis(2)])
            )

        # falsifiable_predictions: v1 sciarchitect requires >=2; v2 sciarchitect allows 0; BYO requires >=1
        with pytest.raises(ValueError, match="at least 2"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(
                    schema=seed_validation.OASE_CAMPAIGN_SEED_SCHEMA,
                    hypotheses=[
                        _make_hypothesis(1, falsifiable_predictions=["only-one"]),
                        _make_hypothesis(2),
                    ],
                )
            )
        v2_zero_preds = seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(
                schema=seed_validation.OASE_CAMPAIGN_SEED_V2_SCHEMA,
                hypotheses=[
                    _make_hypothesis(1, falsifiable_predictions=[]),
                    _make_hypothesis(2, falsifiable_predictions=[]),
                ],
            )
        )
        assert v2_zero_preds["ranked_hypotheses"][0]["falsifiable_predictions"] == []

        byo_no_preds = _make_byo_seed()
        byo_no_preds["provenance"].pop("checksum", None)
        byo_no_preds["ranked_hypotheses"][0]["falsifiable_predictions"] = ["  "]
        with pytest.raises(ValueError, match="at least 1"):
            seed_validation.validate_campaign_seed(byo_no_preds)

        # Citations structure, corpus contamination, count rules, elo/scores
        h_bad_cites = _make_hypothesis(1)
        h_bad_cites["citations"] = "not-a-dict"
        with pytest.raises(ValueError, match="requires a 'citations' object"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_bad_cites, _make_hypothesis(2)])
            )

        h_bad_list = _make_hypothesis(1)
        h_bad_list["citations"] = {"cited_pmids": "not-a-list"}
        with pytest.raises(ValueError, match="to be a list"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_bad_list, _make_hypothesis(2)])
            )

        h_contam = _make_hypothesis(
            1, cited_pmids=[{"pmid": "11111", "seeded_by": "--seed-pmids"}]
        )
        with pytest.raises(ValueError, match="corpus-seeded reference"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_contam, _make_hypothesis(2)])
            )

        # Legacy verified_pmids requires >=3 even in stage0_verification
        h_legacy_few = _make_hypothesis(
            1, cited_pmids=["31000001"], use_legacy_verified=True
        )
        with pytest.raises(ValueError, match="at least 3"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(
                    stage_entry_point="stage0_verification",
                    hypotheses=[h_legacy_few, _make_hypothesis(2)],
                )
            )

        # cited_pmids with <3 is allowed in stage0_verification, refused in stage1_direct
        h_sparse_ok = _make_hypothesis(
            1,
            cited_pmids=["31000001"],
            verification_status="SUPPORTED",
            verification_justification="Checked",
        )
        h2_sup = _make_hypothesis(
            2,
            target_gene="IRAK4",
            verification_status="SUPPORTED",
            verification_justification="Checked",
        )
        assert seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(
                stage_entry_point="stage0_verification",
                hypotheses=[h_sparse_ok, h2_sup],
            )
        )
        with pytest.raises(ValueError, match="at least 3"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(
                    stage_entry_point="stage1_direct", hypotheses=[h_sparse_ok, h2_sup]
                )
            )

        # Missing both elo and scores
        h_no_elo = _make_hypothesis(1, include_elo=False, include_scores=False)
        with pytest.raises(ValueError, match="'elo' or 'scores'"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(hypotheses=[h_no_elo, _make_hypothesis(2)])
            )
        # scores alone suffices
        h_scores_only = _make_hypothesis(1, include_elo=False, include_scores=True)
        assert seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(hypotheses=[h_scores_only, _make_hypothesis(2)])
        )

        # stage1_direct requires SUPPORTED/PARTIALLY_SUPPORTED + non-empty justification
        with pytest.raises(ValueError, match="verification_status"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(
                    stage_entry_point="stage1_direct",
                    hypotheses=[
                        _make_hypothesis(
                            1,
                            verification_status="UNVERIFIED",
                            verification_justification="why",
                        ),
                        h2_sup,
                    ],
                )
            )
        with pytest.raises(ValueError, match="verification_justification"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(
                    stage_entry_point="stage1_direct",
                    hypotheses=[
                        _make_hypothesis(
                            1,
                            verification_status="SUPPORTED",
                            verification_justification="",
                        ),
                        h2_sup,
                    ],
                )
            )
        valid_stage1 = seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(
                stage_entry_point="stage1_direct",
                hypotheses=[
                    _make_hypothesis(
                        1,
                        verification_status="PARTIALLY_SUPPORTED",
                        verification_justification="Checked.",
                    ),
                    h2_sup,
                ],
            )
        )
        assert valid_stage1["stage_entry_point"] == "stage1_direct"

    def test_verification_gate_objections_concept_mapping_provenance_and_checksum(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Sustained objection blocks SUPPORTED / PARTIALLY_SUPPORTED
        for vgate in (
            {"verdict": {"objections": [{"kind": "contradicts", "sustained": True}]}},
            {"objections": [{"kind": "unsupported"}]},
            {"gate_status": "OBJECTIONS_SUSTAINED"},
            {"decision": "GATE_REJECTED"},
        ):
            h_bad = _make_hypothesis(
                1,
                verification_status="SUPPORTED",
                verification_justification="Claims supported",
                verification_gate=vgate,
            )
            with pytest.raises(
                ValueError, match="sustained verification_gate objections"
            ):
                seed_validation.validate_campaign_seed(
                    _make_sciarchitect_seed(hypotheses=[h_bad, _make_hypothesis(2)])
                )

        # Non-sustained objection (sustained=False) does NOT block SUPPORTED
        h_overruled = _make_hypothesis(
            1,
            verification_status="SUPPORTED",
            verification_justification="Objection overruled",
            verification_gate={
                "verdict": {"objections": [{"kind": "contradicts", "sustained": False}]}
            },
        )
        assert seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(hypotheses=[h_overruled, _make_hypothesis(2)])
        )

        # concept_mapping errors
        with pytest.raises(ValueError, match="concept_mapping requires at least 1"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(concept_mapping=[])
            )
        for bad_cm, match in (
            (["not-dict"], "must be an object"),
            (
                [
                    {
                        "concept_id": "BAD-1",
                        "target_gene": "TYK2",
                        "source_hypotheses": ["H-001"],
                    }
                ],
                "must start with 'IC-'",
            ),
            (
                [
                    {
                        "concept_id": "IC-001",
                        "target_gene": "",
                        "source_hypotheses": ["H-001"],
                    }
                ],
                "requires 'target_gene'",
            ),
            (
                [
                    {
                        "concept_id": "IC-001",
                        "target_gene": "TYK2",
                        "source_hypotheses": [],
                    }
                ],
                "non-empty 'source_hypotheses'",
            ),
        ):
            with pytest.raises(ValueError, match=match):
                seed_validation.validate_campaign_seed(
                    _make_sciarchitect_seed(concept_mapping=bad_cm)
                )  # type: ignore[arg-type]

        # Missing source_run_id for sciarchitect
        with pytest.raises(ValueError, match="source_run_id"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(provenance={})
            )

        # Live PMID verification pass & refusal
        ok_live = seed_validation.validate_campaign_seed(
            _make_sciarchitect_seed(),
            verify_pmids_live=True,
            pmid_lookup=lambda _k, p: ("EXISTS", f"Title {p}"),
        )
        assert ok_live["provenance"]["checksum"].startswith("sha256:")

        with pytest.raises(ValueError, match="NCBI esummary did not confirm"):
            seed_validation.validate_campaign_seed(
                _make_sciarchitect_seed(),
                verify_pmids_live=True,
                pmid_lookup=lambda _k, p: (
                    ("NOT_FOUND", None) if p == "31000001" else ("EXISTS", "ok")
                ),
            )

        # Incoming valid checksum returned unchanged; tampered checksum refused
        roundtrip = seed_validation.validate_campaign_seed(ok_live)
        assert roundtrip == ok_live
        tampered = json.loads(json.dumps(ok_live))
        tampered["program_context"]["indication"] = "Altered"
        with pytest.raises(ValueError, match="checksum"):
            seed_validation.validate_campaign_seed(tampered)

        # Normalization of created_by across env vars & missing provenance in BYO mode
        byo_raw = _make_byo_seed()
        byo_raw.pop("created_at")
        byo_raw.pop("created_by")
        byo_raw.pop("provenance")

        monkeypatch.setenv("OASE_SURFACE", "workbench")
        norm_wb = seed_validation.validate_campaign_seed(byo_raw)
        assert norm_wb["created_by"] == "surface:workbench"
        assert norm_wb["provenance"]["source_system"] == "user_authored"

        monkeypatch.delenv("OASE_SURFACE")
        monkeypatch.setenv("GEMINI_AGENT_SESSION_ID", "sess-123")
        norm_ga = seed_validation.validate_campaign_seed(byo_raw)
        assert norm_ga["created_by"] == "surface:gemini_agent"

        monkeypatch.delenv("GEMINI_AGENT_SESSION_ID")
        norm_def = seed_validation.validate_campaign_seed(byo_raw)
        assert norm_def["created_by"] == "surface:antigravity"


class TestSeedBuildersAndPathSecurity:
    def test_derive_sciarchitect_verification_status_all_branches(self) -> None:
        derive = seed_validation._derive_sciarchitect_verification_status
        assert (
            derive({"verification_gate": {"gate_status": "CONTRADICTED"}})
            == "CONTRADICTED_BY_LOCKED_PASSAGE"
        )
        assert (
            derive(
                {
                    "verification_gate": {
                        "verdict": {"objections": [{"kind": "contradicts"}]}
                    }
                }
            )
            == "CONTRADICTED_BY_LOCKED_PASSAGE"
        )
        assert (
            derive({"verification_gate": {"objections": [{"kind": "unsupported"}]}})
            == "UNSUPPORTED_CITATION_FLAGGED"
        )
        assert (
            derive({"verification_gate": {"decision": "GATE_REJECTED"}})
            == "UNSUPPORTED_CITATION_FLAGGED"
        )
        assert derive({"verification_status": "CUSTOM_PENDING"}) == "CUSTOM_PENDING"
        assert (
            derive(
                {
                    "verification_status": "SUPPORTED",
                    "verification_gate": {"gate_status": "VERIFIED"},
                }
            )
            == "SUPPORTED"
        )
        assert (
            derive(
                {
                    "verification_status": "PARTIALLY_SUPPORTED",
                    "verification_justification": "Audited.",
                }
            )
            == "PARTIALLY_SUPPORTED"
        )
        # Claimed SUPPORTED without passing gate or justification downgrades honestly
        assert (
            derive(
                {
                    "verification_status": "SUPPORTED",
                    "citations": {"cited_pmids": ["31000001"]},
                }
            )
            == "PARTIALLY_VERIFIED"
        )
        assert (
            derive(
                {
                    "verification_status": "SUPPORTED",
                    "citations": {"verified_pmids": []},
                }
            )
            == "UNVERIFIED"
        )

    def test_build_campaign_seed_from_sciarchitect_and_byo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            seed_validation, "_installed_distribution_version", lambda _d: "3.1.0"
        )
        seed = seed_validation.build_campaign_seed_from_sciarchitect(
            indication="Psoriasis",
            scientific_objective="Find oral inhibitors",
            ranked_hypotheses=[
                _make_hypothesis(
                    1,
                    verification_status="SUPPORTED",
                    verification_gate={"gate_status": "PASSED"},
                ),
                _make_hypothesis(
                    2, target_gene="IRAK4", verification_status="SUPPORTED"
                ),
            ],
            concept_mapping=[
                {
                    "concept_id": "IC-001",
                    "target_gene": "TYK2",
                    "source_hypotheses": ["H-001"],
                },
                {
                    "concept_id": "IC-002",
                    "target_gene": "IRAK4",
                    "source_hypotheses": ["H-002"],
                },
            ],
            source_run_id="run-builder-1",
        )
        assert seed["provenance"]["source_version"] == "sciarchitect 3.1.0"
        assert seed["ranked_hypotheses"][0]["verification_status"] == "SUPPORTED"
        assert (
            seed["ranked_hypotheses"][1]["verification_status"] == "PARTIALLY_VERIFIED"
        )

        # Non-dict item in ranked_hypotheses propagates cleanly to ValueError
        with pytest.raises(ValueError, match="must be an object"):
            seed_validation.build_campaign_seed_from_sciarchitect(
                indication="Psoriasis",
                scientific_objective="Goal",
                ranked_hypotheses=["not-a-dict", _make_hypothesis(2)],  # type: ignore[list-item]
                concept_mapping=[
                    {
                        "concept_id": "IC-001",
                        "target_gene": "TYK2",
                        "source_hypotheses": ["H-001"],
                    }
                ],
                source_run_id="run-builder-2",
            )

        byo_s1 = _make_byo_seed(
            stage_entry_point="stage1_direct",
            verification_status="SUPPORTED",
            verification_justification="Backed by human IPF explant assays.",
        )
        assert byo_s1["stage_entry_point"] == "stage1_direct"
        assert (
            byo_s1["ranked_hypotheses"][0]["verification_justification"]
            == "Backed by human IPF explant assays."
        )

    @pytest.mark.parametrize(
        "bad_slug",
        [
            "",
            "   ",
            "../evil",
            "a/b",
            "a\\b",
            "a%20b",
            "a\x00b",
            ".",
            "..",
            "foo..bar",
            "-leading",
            "x" * 129,
        ],
    )
    def test_validate_safe_slug_rejects_unsafe(self, bad_slug: str) -> None:
        with pytest.raises(ValueError):
            seed_validation._validate_safe_slug(bad_slug)

    def test_validate_safe_slug_accepts_valid(self) -> None:
        assert (
            seed_validation._validate_safe_slug("psoriasis_prog-01.v2")
            == "psoriasis_prog-01.v2"
        )

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "   ",
            "a\x00b.json",
            "/abs/path.json",
            "dir\\file.json",
            "C:file.json",
            "%2fleading.json",
            "sub/%5cback.json",
            "dir/",
            ".",
            "..",
            "../escape.json",
            "sub/../../escape.json",
            "sub/%2e%2e/escape.json",
            "sub/file%20name.json",
            "sub/bad name.json",
        ],
    )
    def test_validate_safe_rel_path_rejects_traversal_and_unsafe(
        self, bad_path: str
    ) -> None:
        with pytest.raises(ValueError):
            seed_validation._validate_safe_rel_path(bad_path)

    def test_normalize_companion_files_and_checksums_manifest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(TypeError, match="mapping"):
            seed_validation._normalize_companion_files(["bad"], "{}")  # type: ignore[arg-type]

        norm = seed_validation._normalize_companion_files(
            {
                "campaign-seed.json": {"ignored": True},
                "CHECKSUMS.json": {"ignored": True},
                "meta/info.json": {"k": 1},
                "meta/list.json": [1, 2],
                "notes/raw.md": b"bytes payload\n",
                "notes/text.md": "str payload\n",
            },
            '{"seed": true}\n',
            source_run_id="run-chk-1",
        )
        assert "campaign-seed.json" not in norm
        assert "CHECKSUMS.json" in norm
        chk = json.loads(norm["CHECKSUMS.json"])
        assert chk["schema"] == seed_validation.SEED_CHECKSUMS_SCHEMA
        assert chk["written_last"] is True
        assert chk["source_run_id"] == "run-chk-1"
        assert chk["file_count"] == 5
        assert set(chk["files"].keys()) == {
            "campaign-seed.json",
            "meta/info.json",
            "meta/list.json",
            "notes/raw.md",
            "notes/text.md",
        }

        # Oversized companion refused
        monkeypatch.setattr(seed_validation, "WEBDAV_HARD_CEILING_BYTES", 50)
        with pytest.raises(ValueError, match="exceeds 50-byte ceiling"):
            seed_validation._normalize_companion_files({"big.txt": "A" * 60}, "{}")

        # build_seed_checksums_manifest skips empty & CHECKSUMS.json and strips leading slash
        manifest = seed_validation.build_seed_checksums_manifest(
            {
                "": "skip",
                "CHECKSUMS.json": "skip",
                "/a.txt": "hello",
                "b.bin": b"world",
            },
            generated_at="2026-10-20T00:00:00Z",
        )
        assert manifest["generated_at"] == "2026-10-20T00:00:00Z"
        assert manifest["file_count"] == 2
        assert (
            manifest["files"]["a.txt"]["sha256"] == hashlib.sha256(b"hello").hexdigest()
        )
        assert (
            manifest["files"]["b.bin"]["sha256"] == hashlib.sha256(b"world").hexdigest()
        )
        assert "source_run_id" not in manifest


# ===========================================================================
# 3. Tests for scicore.oase_client
# ===========================================================================


class TestOaseClientAndHubToken:
    def test_default_scion_bin_and_runner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(oase_client.shutil, "which", lambda _name: "/usr/bin/scion")
        assert oase_client._default_scion_bin() == "/usr/bin/scion"

        monkeypatch.setattr(oase_client.shutil, "which", lambda _name: None)
        local_bin = tmp_path / "isolated_home" / ".local" / "bin" / "scion"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        assert oase_client._default_scion_bin() == str(local_bin)

        local_bin.unlink()
        assert oase_client._default_scion_bin() == "scion"

        recorded: list[list[str]] = []

        def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            recorded.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr(oase_client.subprocess, "run", _fake_run)
        monkeypatch.setattr(oase_client, "_default_scion_bin", lambda: "/opt/bin/scion")
        oase_client._default_runner(["scion", "hub", "status"])
        oase_client._default_runner(["other-tool", "--version"])
        assert recorded == [
            ["/opt/bin/scion", "hub", "status"],
            ["other-tool", "--version"],
        ]

    def test_env_bearer_token_and_read_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        creds = tmp_path / "credentials.json"
        tok = oase_client.HubToken(HUB_URL, path=str(creds))

        monkeypatch.setenv("SCION_BEARER_TOKEN", "  env-tok  ")
        assert tok.get() == "env-tok"
        monkeypatch.delenv("SCION_BEARER_TOKEN")

        # Missing file -> CapabilityUnavailable
        with pytest.raises(CapabilityUnavailable, match="cannot read Hub credentials"):
            tok.get()

        # Malformed JSON -> CapabilityUnavailable
        creds.write_text("{not-json", encoding="utf-8")
        with pytest.raises(CapabilityUnavailable, match="cannot read Hub credentials"):
            tok.get()

        # Missing hub entry or accessToken -> CapabilityUnavailable
        creds.write_text(
            json.dumps({"hubs": {ALT_HUB_URL: {"accessToken": "other-tok"}}}),
            encoding="utf-8",
        )
        with pytest.raises(CapabilityUnavailable, match="no Hub credentials"):
            tok.get()

    def test_expiry_variants_valid_naive_malformed(self, tmp_path: Path) -> None:
        fixed_now = dt.datetime(2026, 11, 1, 12, 0, 0, tzinfo=dt.UTC)
        creds = tmp_path / "credentials.json"
        tok = oase_client.HubToken(
            f"{HUB_URL}/", path=str(creds), now=lambda: fixed_now
        )

        # Valid Z-suffixed future timestamp (> 2 min buffer)
        creds.write_text(
            json.dumps(
                {
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "aaa-tok",
                            "expiresAt": "2026-11-01T12:15:00Z",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        assert tok.get() == "aaa-tok"

        # Naive ISO timestamp treated as UTC
        creds.write_text(
            json.dumps(
                {
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "naive-tok",
                            "expiresAt": "2026-11-01T12:10:00",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        assert tok.get() == "naive-tok"

        # Malformed expiresAt -> treated as unknown/non-expiring
        creds.write_text(
            json.dumps(
                {
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "malformed-exp-tok",
                            "expiresAt": "not-a-date",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        assert tok.get() == "malformed-exp-tok"

    def test_refresh_via_injected_refresh_http_and_0600_permissions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixed_now = dt.datetime(2026, 11, 1, 12, 0, 0, tzinfo=dt.UTC)
        creds = tmp_path / "sub" / "credentials.json"
        creds.parent.mkdir()
        creds.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hubs": {
                        ALT_HUB_URL: {"accessToken": "keep-other"},
                        HUB_URL: {
                            "accessToken": "old-tok",
                            "refreshToken": "bbb-ref",
                            "expiresAt": "2026-11-01T11:55:00Z",
                            "user": {"email": "scientist@example.org"},
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        seen_calls: list[tuple[str, str]] = []

        def _refresh_http(url: str, payload: str) -> dict[str, Any]:
            seen_calls.append((url, payload))
            return {
                "accessToken": "ccc-new-tok",
                "refreshToken": "ddd-new-ref",
                "expiresIn": 1200,
            }

        tok = oase_client.HubToken(
            HUB_URL,
            path=str(creds),
            now=lambda: fixed_now,
            refresh_http=_refresh_http,
        )
        assert tok.get() == "ccc-new-tok"
        assert seen_calls == [
            (f"{HUB_URL}/api/v1/auth/refresh", json.dumps({"refreshToken": "bbb-ref"}))
        ]

        # Saved file has 0600 permissions, preserves sibling hub and cached user
        mode = stat.S_IMODE(creds.stat().st_mode)
        assert mode == 0o600
        saved = json.loads(creds.read_text(encoding="utf-8"))
        assert saved["hubs"][ALT_HUB_URL]["accessToken"] == "keep-other"
        assert saved["hubs"][HUB_URL]["accessToken"] == "ccc-new-tok"
        assert saved["hubs"][HUB_URL]["refreshToken"] == "ddd-new-ref"
        assert saved["hubs"][HUB_URL]["user"] == {"email": "scientist@example.org"}
        assert saved["hubs"][HUB_URL]["expiresAt"] == "2026-11-01T12:20:00Z"

        # If saving fails with OSError, rotated token is still returned
        monkeypatch.setattr(
            figure_waiver,
            "write_private_json",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
        )
        creds.write_text(
            json.dumps(
                {
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "old-tok",
                            "refreshToken": "bbb-ref",
                            "expiresAt": "2026-11-01T11:50:00Z",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        assert tok.get() == "ccc-new-tok"

        # If existing file becomes corrupt before write_private_json, fallback dict is used
        tok_corrupt = oase_client.HubToken(
            HUB_URL,
            path=str(tmp_path / "missing_later.json"),
            now=lambda: fixed_now,
            refresh_http=lambda _u, _p: {
                "accessToken": "eee-tok",
                "user": {"id": "u1"},
            },
        )
        monkeypatch.undo()
        assert tok_corrupt._try_http_refresh("bbb-ref", {}) == "eee-tok"
        assert stat.S_IMODE((tmp_path / "missing_later.json").stat().st_mode) == 0o600

    def test_refresh_via_direct_https_and_fallback_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixed_now = dt.datetime(2026, 11, 1, 12, 0, 0, tzinfo=dt.UTC)
        creds = tmp_path / "credentials.json"

        def _write_expired(expires_at: str, refresh_tok: str = "bbb-ref") -> None:
            creds.write_text(
                json.dumps(
                    {
                        "hubs": {
                            HUB_URL: {
                                "accessToken": "aaa-old",
                                "refreshToken": refresh_tok,
                                "expiresAt": expires_at,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

        # 1) direct_https 200 OK
        _write_expired("2026-11-01T11:55:00Z")
        monkeypatch.setattr(
            oase_client._ht,
            "direct_https",
            lambda method, url, headers, payload, timeout=None: (
                hub_transport.HttpAnswer(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps({"accessToken": "https-new-tok", "expiresIn": 900}),
                )
            ),
        )
        tok = oase_client.HubToken(HUB_URL, path=str(creds), now=lambda: fixed_now)
        assert tok.get() == "https-new-tok"

        # 2) direct_https 401 -> falls back to CLI runner which updates file
        _write_expired("2026-11-01T11:55:00Z")
        monkeypatch.setattr(
            oase_client._ht,
            "direct_https",
            lambda *_a, **_kw: hub_transport.HttpAnswer(
                status=401, headers={}, body="Unauthorized"
            ),
        )

        def _runner_refreshes(
            _argv: Any, *, input: str | None = None
        ) -> subprocess.CompletedProcess[str]:
            creds.write_text(
                json.dumps(
                    {
                        "hubs": {
                            HUB_URL: {
                                "accessToken": "cli-refreshed-tok",
                                "expiresAt": "2026-11-01T12:30:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(["scion"], 0, stdout="", stderr="")

        tok_cli = oase_client.HubToken(
            HUB_URL, path=str(creds), now=lambda: fixed_now, runner=_runner_refreshes
        )
        assert tok_cli.get() == "cli-refreshed-tok"

        # 3) direct_https raises exception & refresh_http returns non-dict/empty -> CLI fallback still expired -> refused
        _write_expired("2026-11-01T11:55:00Z")
        monkeypatch.setattr(
            oase_client._ht,
            "direct_https",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("conn reset")),
        )
        tok_still_exp = oase_client.HubToken(
            HUB_URL,
            path=str(creds),
            now=lambda: fixed_now,
            runner=lambda _a, *, input=None: subprocess.CompletedProcess(
                ["scion"], 0, "", ""
            ),
        )
        with pytest.raises(CapabilityUnavailable, match="still expired"):
            tok_still_exp.get()

        # Non-dict / empty accessToken from refresh_http
        assert (
            oase_client.HubToken(
                HUB_URL, path=str(creds), refresh_http=lambda _u, _p: None
            )._try_http_refresh("r", {})
            is None
        )
        assert (
            oase_client.HubToken(
                HUB_URL,
                path=str(creds),
                refresh_http=lambda _u, _p: {"accessToken": ""},
            )._try_http_refresh("r", {})
            is None
        )
        assert (
            oase_client.HubToken(HUB_URL, path=str(creds))._try_http_refresh("", {})
            is None
        )

        # 4) Token inside REFRESH_BUFFER (expires in 60s > now) and runner raises OSError -> returns existing token!
        _write_expired("2026-11-01T12:01:00Z", refresh_tok="")

        def _runner_missing(
            _argv: Any, *, input: str | None = None
        ) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError("scion not found")

        tok_grace = oase_client.HubToken(
            HUB_URL, path=str(creds), now=lambda: fixed_now, runner=_runner_missing
        )
        assert tok_grace.get() == "aaa-old"

        # 5) Truly expired token (exp <= now) and runner raises OSError -> raises CapabilityUnavailable
        _write_expired("2026-11-01T11:59:00Z", refresh_tok="")
        with pytest.raises(CapabilityUnavailable, match="could not run"):
            tok_grace.get()

    def test_oase_client_exports_complete(self) -> None:
        for name in oase_client.__all__:
            assert hasattr(oase_client, name)


# ===========================================================================
# 4. Tests for scicore.webdav_staging
# ===========================================================================


class TestWebDavStaging:
    def test_stage_seed_over_webdav_validation_and_happy_path(self) -> None:
        dav = _FakeWebDavServer()
        seed = _make_byo_seed()

        with pytest.raises(ValueError, match="project_id and a program_slug"):
            webdav_staging.stage_seed_over_webdav(
                dav,
                hub_url=HUB_URL,
                project_id="",
                program_slug="prog1",
                validated_seed=seed,
            )
        with pytest.raises(ValueError, match="project_id and a program_slug"):
            webdav_staging.stage_seed_over_webdav(
                dav,
                hub_url=HUB_URL,
                project_id="proj-1",
                program_slug="",
                validated_seed=seed,
            )
        with pytest.raises(ValueError, match="Invalid program_slug"):
            webdav_staging.stage_seed_over_webdav(
                dav,
                hub_url=HUB_URL,
                project_id="proj-1",
                program_slug="../escape",
                validated_seed=seed,
            )

        no_chk = json.loads(json.dumps(seed))
        no_chk["provenance"].pop("checksum", None)
        with pytest.raises(ValueError, match="no checksum"):
            webdav_staging.stage_seed_over_webdav(
                dav,
                hub_url=HUB_URL,
                project_id="proj-1",
                program_slug="prog1",
                validated_seed=no_chk,
            )

        # Pre-seed .seed/ to exercise 405 Method Not Allowed (already exists) alongside 201
        dav.dirs.add(f"{HUB_URL}/api/v1/projects/proj-1/dav/.seed/")
        res = webdav_staging.stage_seed_over_webdav(
            dav,
            hub_url=f"{HUB_URL}/",
            project_id="proj-1",
            program_slug="prog-1",
            validated_seed=seed,
        )
        assert res["transport"] == "webdav"
        assert res["container_path"] == "/workspace/.seed/prog-1/campaign-seed.json"
        assert res["checksum"] == seed["provenance"]["checksum"]
        assert res["readback_checksum"] == seed["provenance"]["checksum"]
        assert res["put_http_status"] == 201

    def test_stage_seed_over_webdav_error_paths(self) -> None:
        seed = _make_byo_seed()

        # MKCOL failure (403 and None status)
        for bad_status in (403, None):
            dav = _FakeWebDavServer()
            dav.mkcol_status_override[".seed/"] = bad_status
            with pytest.raises(CapabilityUnavailable, match="MKCOL"):
                webdav_staging.stage_seed_over_webdav(
                    dav,
                    hub_url=HUB_URL,
                    project_id="p1",
                    program_slug="s1",
                    validated_seed=seed,
                )

        # PUT failure (500)
        dav_put = _FakeWebDavServer()
        dav_put.put_status_override["campaign-seed.json"] = 500
        with pytest.raises(CapabilityUnavailable, match="PUT"):
            webdav_staging.stage_seed_over_webdav(
                dav_put,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        # Read-back GET non-2xx
        dav_get = _FakeWebDavServer()
        dav_get.get_override["campaign-seed.json"] = (404, "Not Found")
        with pytest.raises(CapabilityUnavailable, match="read-back GET"):
            webdav_staging.stage_seed_over_webdav(
                dav_get,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        # Read-back GET non-JSON (HTML login challenge)
        dav_html = _FakeWebDavServer()
        dav_html.get_override["campaign-seed.json"] = (
            200,
            "<html><title>Sign in</title></html>",
        )
        with pytest.raises(CapabilityUnavailable, match="not JSON"):
            webdav_staging.stage_seed_over_webdav(
                dav_html,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        # Read-back GET JSON list or tampered checksum
        dav_list = _FakeWebDavServer()
        dav_list.get_override["campaign-seed.json"] = (200, "[]")
        with pytest.raises(CapabilityUnavailable, match="has checksum"):
            webdav_staging.stage_seed_over_webdav(
                dav_list,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        tampered = json.loads(json.dumps(seed))
        tampered["program_context"]["indication"] = "Tampered"
        dav_tamp = _FakeWebDavServer()
        dav_tamp.get_override["campaign-seed.json"] = (200, json.dumps(tampered))
        with pytest.raises(CapabilityUnavailable, match="has checksum"):
            webdav_staging.stage_seed_over_webdav(
                dav_tamp,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

    def test_stage_seed_bundle_empty_single_nested_and_checksums_last(self) -> None:
        seed = _make_byo_seed()

        # Empty bundle (companion_files=None)
        dav_empty = _FakeWebDavServer()
        res_empty = webdav_staging.stage_seed_bundle_over_webdav(
            dav_empty,
            hub_url=HUB_URL,
            project_id="proj-1",
            program_slug="empty-prog",
            validated_seed=seed,
            companion_files=None,
        )
        assert res_empty["file_count"] == 1
        assert list(res_empty["files"].keys()) == ["campaign-seed.json"]

        # Single companion file (exercises sequential branch len <= 1 + bytes content)
        dav_one = _FakeWebDavServer()
        res_one = webdav_staging.stage_seed_bundle_over_webdav(
            dav_one,
            hub_url=HUB_URL,
            project_id="proj-1",
            program_slug="one-prog",
            validated_seed=seed,
            companion_files={"notes/readme.md": b"# Single companion\n"},
        )
        assert res_one["file_count"] == 2
        assert "notes/readme.md" in res_one["files"]

        # Multi-companion nested bundle (exercises ThreadPoolExecutor, MKCOL dedup, all types, CHECKSUMS last)
        dav_multi = _FakeWebDavServer()
        res_multi = webdav_staging.stage_seed_bundle_over_webdav(
            dav_multi,
            hub_url=HUB_URL,
            project_id="proj-1",
            program_slug="multi-prog",
            validated_seed=seed,
            source_run_id="run-multi-1",
            companion_files={
                "": "skipped-empty",
                "campaign-seed.json": {"skipped": True},
                "CHECKSUMS.json": {"skipped": True},
                "a/b/c/nested.json": {"hello": "world"},
                "a/b/items.json": [1, 2, 3],
                "a/b/raw.json": b'{"from": "bytes"}\n',
                "a/b/report.md": "# Report\n",
                "flat.json": '{"str": true}\n',
            },
        )
        assert res_multi["file_count"] == 6
        assert res_multi["bundle_dir"] == "/workspace/.seed/multi-prog/"
        assert (
            res_multi["checksums_container_path"]
            == "/workspace/.seed/multi-prog/CHECKSUMS.json"
        )

        # Verify nested MKCOL created a/, a/b/, a/b/c/ each ONCE (no duplicates)
        mkcol_urls = [u for m, u, _h, _b in dav_multi.calls if m == "MKCOL"]
        assert (
            mkcol_urls.count(
                f"{HUB_URL}/api/v1/projects/proj-1/dav/.seed/multi-prog/a/"
            )
            == 1
        )
        assert (
            mkcol_urls.count(
                f"{HUB_URL}/api/v1/projects/proj-1/dav/.seed/multi-prog/a/b/"
            )
            == 1
        )
        assert (
            mkcol_urls.count(
                f"{HUB_URL}/api/v1/projects/proj-1/dav/.seed/multi-prog/a/b/c/"
            )
            == 1
        )

        # Verify CHECKSUMS.json PUT happened strictly LAST among all PUTs
        put_urls = [u for m, u, _h, _b in dav_multi.calls if m == "PUT"]
        assert put_urls[-1].endswith("/CHECKSUMS.json")

        # Verify Content-Type headers
        put_ctypes = {
            u.rsplit("/", 1)[-1]: h.get("Content-Type")
            for m, u, h, _b in dav_multi.calls
            if m == "PUT"
        }
        assert put_ctypes["nested.json"] == "application/json"
        assert put_ctypes["raw.json"] == "application/json"
        assert put_ctypes["flat.json"] == "application/json"
        assert put_ctypes["report.md"] == "text/markdown; charset=utf-8"

        # Verify CHECKSUMS.json on server matches every stored file
        chk_url = res_multi["checksums_dav_url"]
        chk_doc = json.loads(dav_multi.files[chk_url])
        assert chk_doc["source_run_id"] == "run-multi-1"
        for rel, meta in chk_doc["files"].items():
            file_url = f"{HUB_URL}/api/v1/projects/proj-1/dav/.seed/multi-prog/{rel}"
            raw_bytes = dav_multi.files[file_url].encode("utf-8")
            assert len(raw_bytes) == meta["bytes"]
            assert hashlib.sha256(raw_bytes).hexdigest() == meta["sha256"]

    def test_stage_seed_bundle_traversal_ceiling_and_error_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed = _make_byo_seed()

        # Path traversal in companion filenames rejected
        for bad_rel in (
            "../escape.json",
            "a/../../escape.md",
            "a\\b.json",
            "a/%2e%2e/b.json",
            "dir/",
        ):
            dav = _FakeWebDavServer()
            with pytest.raises(ValueError, match="Invalid companion path"):
                webdav_staging.stage_seed_bundle_over_webdav(
                    dav,
                    hub_url=HUB_URL,
                    project_id="p1",
                    program_slug="s1",
                    validated_seed=seed,
                    companion_files={bad_rel: "nope"},
                )

        # Nested MKCOL failure
        dav_mk = _FakeWebDavServer()
        dav_mk.mkcol_status_override["sub/"] = 500
        with pytest.raises(CapabilityUnavailable, match="MKCOL"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_mk,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
                companion_files={"sub/file.md": "ok"},
            )

        # Companion PUT failure (sequential & parallel) -> CHECKSUMS.json never written
        for companions in ({"a.md": "1"}, {"a.md": "1", "b.md": "2"}):
            dav_put = _FakeWebDavServer()
            dav_put.put_status_override["a.md"] = 503
            with pytest.raises(CapabilityUnavailable, match="PUT"):
                webdav_staging.stage_seed_bundle_over_webdav(
                    dav_put,
                    hub_url=HUB_URL,
                    project_id="p1",
                    program_slug="s1",
                    validated_seed=seed,
                    companion_files=companions,
                )
            assert not any(u.endswith("CHECKSUMS.json") for u in dav_put.files)

        # Companion GET non-2xx failure
        dav_cget = _FakeWebDavServer()
        dav_cget.get_override["a.md"] = (502, "Bad Gateway")
        with pytest.raises(CapabilityUnavailable, match="read-back GET"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_cget,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
                companion_files={"a.md": "hello"},
            )

        # Companion GET SHA-256 mismatch
        dav_csha = _FakeWebDavServer()
        dav_csha.get_override["a.md"] = (200, "corrupted")
        with pytest.raises(CapabilityUnavailable, match="has sha256"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_csha,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
                companion_files={"a.md": "hello"},
            )

        # CHECKSUMS.json PUT failure, GET failure, and GET SHA mismatch
        dav_kput = _FakeWebDavServer()
        dav_kput.put_status_override["CHECKSUMS.json"] = 500
        with pytest.raises(CapabilityUnavailable, match=r"PUT CHECKSUMS\.json"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_kput,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        dav_kget = _FakeWebDavServer()
        dav_kget.get_override["CHECKSUMS.json"] = (None, "timeout")
        with pytest.raises(
            CapabilityUnavailable, match=r"read-back GET CHECKSUMS\.json"
        ):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_kget,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        dav_ksha = _FakeWebDavServer()
        dav_ksha.get_override["CHECKSUMS.json"] = (200, '{"tampered": true}')
        with pytest.raises(CapabilityUnavailable, match="has sha256"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_ksha,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )

        # Oversized unshardable companion exceeds hard ceiling
        monkeypatch.setattr(webdav_staging, "WEBDAV_HARD_CEILING_BYTES", 5_000)
        dav_big_comp = _FakeWebDavServer()
        with pytest.raises(
            CapabilityUnavailable, match="exceeds 5000-byte WebDAV proxy ceiling"
        ):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_big_comp,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
                companion_files={"huge.bin": b"X" * 6_000},
            )

        # Oversized campaign-seed.json exceeds hard ceiling (fails BEFORE any WebDAV upload)
        monkeypatch.setattr(webdav_staging, "WEBDAV_HARD_CEILING_BYTES", 100)
        dav_big_seed = _FakeWebDavServer()
        with pytest.raises(CapabilityUnavailable, match=r"campaign-seed\.json is"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_big_seed,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
            )
        assert dav_big_seed.calls == []

        # Leading-slash companion key fails closed before sharding or WebDAV staging
        monkeypatch.setattr(webdav_staging, "WEBDAV_HARD_CEILING_BYTES", 2_000_000)
        dav_abs = _FakeWebDavServer()
        with pytest.raises(ValueError, match="Invalid companion path"):
            webdav_staging.stage_seed_bundle_over_webdav(
                dav_abs,
                hub_url=HUB_URL,
                project_id="p1",
                program_slug="s1",
                validated_seed=seed,
                companion_files={"/abs/path.txt": "nope"},
            )
        assert dav_abs.calls == []

    def test_webdav_staging_retry_on_transient_503_and_429_via_direct_https(
        self,
    ) -> None:
        """Exercise idempotent PUT/GET retries on transient HTTP 503 and 429 through hub_transport.direct_https."""
        seed = _make_byo_seed()
        store: dict[str, bytes] = {}
        attempt_counts: dict[tuple[str, str], int] = {}

        class _FakeHTTPResp:
            def __init__(self, status: int, data: bytes) -> None:
                self.status = status
                self.headers = {"Content-Length": str(len(data))}
                self._buf = io.BytesIO(data)

            def __enter__(self) -> _FakeHTTPResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

        def _fake_urlopen(
            req: urllib.request.Request, timeout: float | None = None
        ) -> _FakeHTTPResp:
            method = req.get_method()
            url = req.full_url
            key = (method, url)
            attempt_counts[key] = attempt_counts.get(key, 0) + 1
            count = attempt_counts[key]

            # Inject transient 503 then 429 on companion PUT, and 503 on companion GET
            if method == "PUT" and url.endswith("/notes.md") and count == 1:
                raise urllib.error.HTTPError(
                    url, 503, "Service Unavailable", Message(), io.BytesIO(b"busy")
                )
            if method == "PUT" and url.endswith("/notes.md") and count == 2:
                hdrs = Message()
                hdrs["Retry-After"] = "0"
                raise urllib.error.HTTPError(
                    url, 429, "Too Many Requests", hdrs, io.BytesIO(b"slow down")
                )
            if method == "GET" and url.endswith("/notes.md") and count == 1:
                raise urllib.error.HTTPError(
                    url, 503, "Service Unavailable", Message(), io.BytesIO(b"retry")
                )

            if method == "MKCOL":
                return _FakeHTTPResp(201, b"")
            if method == "PUT":
                store[url] = req.data if isinstance(req.data, bytes) else b""
                return _FakeHTTPResp(204, b"")
            if method == "GET":
                return _FakeHTTPResp(200, store[url])
            return _FakeHTTPResp(405, b"")

        policy = transient.RetryPolicy(
            base_s=0.0, backoff_cap_s=0.0, attempts_per_model=4
        )

        def _retrying_request(
            method: str, url: str, extra_headers: dict[str, str], body: str | None
        ) -> tuple[int | None, str]:
            ans = hub_transport.direct_https(
                method,
                url,
                headers=extra_headers,
                data=body,
                policy=policy,
                sleep=lambda _s: None,
                urlopen=_fake_urlopen,
            )
            return ans.status, ans.body

        res = webdav_staging.stage_seed_bundle_over_webdav(
            _retrying_request,
            hub_url=HUB_URL,
            project_id="proj-retry",
            program_slug="retry-prog",
            validated_seed=seed,
            companion_files={"notes.md": "# Transient retry succeeded\n"},
        )
        assert res["file_count"] == 2
        notes_url = (
            f"{HUB_URL}/api/v1/projects/proj-retry/dav/.seed/retry-prog/notes.md"
        )
        assert attempt_counts[("PUT", notes_url)] == 3
        assert attempt_counts[("GET", notes_url)] == 2

    def test_end_to_end_sciarchitect_bundle_to_webdav_staging(
        self, tmp_path: Path
    ) -> None:
        run_dir = _make_rich_sciarchitect_run_dir(tmp_path)
        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            run_dir, max_hypotheses=3
        )
        dav = _FakeWebDavServer()

        staged = webdav_staging.stage_seed_bundle_over_webdav(
            dav,
            hub_url=HUB_URL,
            project_id="proj-e2e",
            program_slug="psoriasis-e2e",
            validated_seed=bundle["campaign_seed"],
            companion_files=bundle["companion_files"],
            source_run_id=bundle["source_run_id"],
        )
        assert staged["file_count"] == len(bundle["companion_files"]) + 1
        assert staged["checksums_dav_url"] in dav.files
        assert (
            staged["manifest_digest"]
            == json.loads(dav.files[staged["checksums_dav_url"]])["manifest_digest"]
        )

    def test_oase_client_refresh_malformed_expires_in_and_v2_version_error(
        self, tmp_path: Path
    ) -> None:
        # 1. Malformed expiresIn values fall back cleanly to 900s instead of raising
        base_now = dt.datetime(2026, 6, 1, 12, 0, 0, tzinfo=dt.UTC)
        for bad_exp in (None, "not-an-int", True, 0, -30):
            cred_path = tmp_path / f"creds_{bad_exp!r}.json"
            cred_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "hubs": {
                            HUB_URL: {
                                "accessToken": "old-tok",
                                "refreshToken": "aaa-ref",
                                "expiresAt": "2026-06-01T11:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ht = oase_client.HubToken(
                hub_url=HUB_URL,
                path=cred_path,
                now=lambda: base_now,
                refresh_http=lambda _u, _p, _bad=bad_exp: {
                    "accessToken": "new-tok",
                    "expiresIn": _bad,
                },
            )
            assert ht.get() == "new-tok"
            saved = json.loads(cred_path.read_text(encoding="utf-8"))
            assert saved["hubs"][HUB_URL]["expiresAt"] == "2026-06-01T12:15:00Z"

        # 2. v2 schema invalid-version error cites "integer 1 or 2"
        bad_v2 = _make_byo_seed()
        bad_v2["schema"] = seed_validation.OASE_CAMPAIGN_SEED_V2_SCHEMA
        bad_v2["version"] = 99
        with pytest.raises(ValueError, match="must be integer 1 or 2"):
            seed_validation.validate_campaign_seed(bad_v2)
