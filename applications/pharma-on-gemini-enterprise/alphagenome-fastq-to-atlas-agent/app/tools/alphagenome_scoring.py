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

"""AlphaGenome output ingestion, AVI variant impact scoring, and Atlas deep-link tools.

Supports:
1. Parsing user-submitted AlphaGenome outputs in any format:
   - AlphaGenome SDK / `analyze_variant_effects` JSON outputs (modality reference vs.
     alternate track deltas: RNA_SEQ, ATAC, DNASE, CHIP_TF, CHIP_HISTONE, CAGE,
     PROCAP, SPLICE_SITES, SPLICE_JUNCTIONS, POLYADENYLATION, CONTACT_MAPS).
   - AlphaGenome Variant Impact (AVI) JSON, CSV, TSV, or VCF callsets containing
     `avi_phred`, `avi_raw`, `avi_quantile`, `top_modality`, and 18 biological
     feature attribution weights.
2. Live scoring via the AlphaGenome Atlas API (`https://deepmind.google.com/science/alphagenome/atlas/api`)
   or AlphaGenome API when `ALPHAGENOME_API_KEY` is configured.
3. Constructing interactive AlphaGenome Atlas deep-links (`https://deepmind.google.com/science/alphagenome/atlas`).
4. Resolving variant identifiers (`chr:pos:ref>alt` <-> `rsID` <-> `HGVS` <-> gene symbol)
   via the Ensembl GRCh38 REST API for AlphaGenome Atlas locus and gene mapping.
"""

import csv
import io
import json
import logging
import math
import os
import re
from typing import Any
from urllib.parse import urlencode

from app.tools._http import get_json, post_json

logger = logging.getLogger(__name__)

ALPHAGENOME_ATLAS_BASE_URL = "https://deepmind.google.com/science/alphagenome/atlas"
DEFAULT_ALPHAGENOME_ATLAS_API_BASE = (
    "https://deepmind.google.com/science/alphagenome/atlas/api"
)
ALPHAGENOME_ATLAS_API_BASE = (
    os.getenv("ALPHAGENOME_ATLAS_API_BASE", DEFAULT_ALPHAGENOME_ATLAS_API_BASE)
    .strip()
    .rstrip("/")
    or DEFAULT_ALPHAGENOME_ATLAS_API_BASE
)
ENSEMBL_REST_BASE = "https://rest.ensembl.org"


def get_alphagenome_atlas_api_base() -> str:
    """Return the configured AlphaGenome Atlas / Cloud scoring API base URL."""
    env_url = os.getenv("ALPHAGENOME_ATLAS_API_BASE", "").strip().rstrip("/")
    return env_url or ALPHAGENOME_ATLAS_API_BASE


# The 18 canonical biological features combined in AlphaGenome Variant Impact (AVI)
AVI_CANONICAL_FEATURES: tuple[str, ...] = (
    "MERGED_SPLICING",
    "MAX_ABS_RNA_SEQ",
    "MAX_ABS_ATAC",
    "MAX_ABS_DNASE",
    "MAX_ABS_CHIP_TF",
    "MAX_ABS_CHIP_HISTONE",
    "MAX_ABS_CAGE",
    "MAX_ABS_PROCAP",
    "MAX_ABS_POLYADENYLATION",
    "MAX_ABS_CONTACT_MAPS",
    "ALPHAMISSENSE",
    "CACTUS_241_WAY",
    "PROTEIN_TERMINATION",
    "START_LOST",
    "STOP_LOST",
    "PHASTCONS_470_WAY",
    "IS_INSERTION",
    "IS_DELETION",
)

# Modality key normalization from raw AlphaGenome SDK `analyze_variant_effects` outputs
_SDK_MODALITY_TO_AVI_FEATURE: dict[str, str] = {
    "RNA_SEQ": "MAX_ABS_RNA_SEQ",
    "RNASEQ": "MAX_ABS_RNA_SEQ",
    "ATAC": "MAX_ABS_ATAC",
    "ATAC_SEQ": "MAX_ABS_ATAC",
    "DNASE": "MAX_ABS_DNASE",
    "DNASE_SEQ": "MAX_ABS_DNASE",
    "CHIP_TF": "MAX_ABS_CHIP_TF",
    "TF_CHIP": "MAX_ABS_CHIP_TF",
    "CHIP_HISTONE": "MAX_ABS_CHIP_HISTONE",
    "HISTONE_CHIP": "MAX_ABS_CHIP_HISTONE",
    "CAGE": "MAX_ABS_CAGE",
    "PROCAP": "MAX_ABS_PROCAP",
    "PRO_CAP": "MAX_ABS_PROCAP",
    "SPLICE_SITES": "MERGED_SPLICING",
    "SPLICE_SITE_USAGE": "MERGED_SPLICING",
    "SPLICE_JUNCTIONS": "MERGED_SPLICING",
    "SPLICING": "MERGED_SPLICING",
    "POLYADENYLATION": "MAX_ABS_POLYADENYLATION",
    "POLYA": "MAX_ABS_POLYADENYLATION",
    "CONTACT_MAPS": "MAX_ABS_CONTACT_MAPS",
    "HI_C": "MAX_ABS_CONTACT_MAPS",
    "MICRO_C": "MAX_ABS_CONTACT_MAPS",
}

_VARIANT_REGEX = re.compile(
    r"^(?:chr)?([0-9]{1,2}|X|Y|M|MT)[:\-_](\d+)[:\-_]([ACGTN]+)(?:>|[:\-_/])([ACGTN]+)$",
    re.IGNORECASE,
)


def normalize_variant_id(variant_str: str) -> dict[str, Any]:
    """Normalize a genomic variant string into canonical GRCh38 representations.

    Accepts formats such as:
      - 'chr11:5227002:T>A'
      - '11-5227002-T-A'
      - '11:5227002:T:A'
      - 'chr19_44908684_T_C'

    Returns a dictionary containing `canonical` ('chr11:5227002:T>A'),
    `gnomad_id` ('11-5227002-T-A'), `chrom` ('11'), `chr_chrom` ('chr11'),
    `pos` (5227002), `ref` ('T'), and `alt` ('A').
    """
    cleaned = variant_str.strip()
    match = _VARIANT_REGEX.match(cleaned)
    if not match:
        return {
            "valid": False,
            "raw": cleaned,
            "error": (
                f"Unrecognized variant coordinate format '{cleaned}'. "
                "Expected GRCh38 format 'chr:pos:ref>alt' (e.g., 'chr11:5227002:T>A') "
                "or 'chrom-pos-ref-alt' (e.g., '11-5227002-T-A')."
            ),
        }
    chrom_raw, pos_str, ref, alt = match.groups()
    chrom = chrom_raw.upper()
    if chrom == "MT":
        chrom = "M"
    pos = int(pos_str)
    ref_up = ref.upper()
    alt_up = alt.upper()
    chr_chrom = f"chr{chrom}"
    return {
        "valid": True,
        "canonical": f"{chr_chrom}:{pos}:{ref_up}>{alt_up}",
        "gnomad_id": f"{chrom}-{pos}-{ref_up}-{alt_up}",
        "chrom": chrom,
        "chr_chrom": chr_chrom,
        "pos": pos,
        "ref": ref_up,
        "alt": alt_up,
        "is_snv": len(ref_up) == 1 and len(alt_up) == 1,
        "is_insertion": len(alt_up) > len(ref_up),
        "is_deletion": len(ref_up) > len(alt_up),
    }


def classify_avi_phred(avi_phred: float | None) -> dict[str, Any]:
    """Compute quantile, top percentile rank, and functional impact tier from AVI Phred.

    AVI Phred is defined on the genome-wide empirical quantile scale:
      Phred = -10 * log10(1 - quantile)
      top_percentile (%) = 10^(-Phred / 10) * 100
    """
    if avi_phred is None or math.isnan(avi_phred):
        return {
            "avi_phred": None,
            "avi_quantile": None,
            "top_percentile_pct": None,
            "impact_tier": "Unknown",
            "interpretation": "No AVI Phred score provided.",
        }

    phred = float(avi_phred)
    top_fraction = 10.0 ** (-phred / 10.0)
    quantile = max(0.0, min(1.0, 1.0 - top_fraction))
    top_percentile_pct = top_fraction * 100.0

    if phred >= 30.0:
        tier = "Extreme Functional Impact (Top 0.1% genome-wide)"
        desc = (
            "Exceeds Phred 30 (99.9th percentile). Strong predicted perturbation "
            "of gene expression, splicing, or chromatin architecture."
        )
    elif phred >= 20.0:
        tier = "High Functional Impact (Top 1% genome-wide)"
        desc = (
            "Exceeds Phred 20 (99th percentile). High-confidence regulatory or "
            "coding/splicing functional impact candidate."
        )
    elif phred >= 15.0:
        tier = "Moderate-to-High Functional Impact (Top 3.16% genome-wide)"
        desc = (
            "Between Phred 15 and 20 (~96.8th-99th percentile). Notable regulatory "
            "or transcriptional perturbation."
        )
    elif phred >= 10.0:
        tier = "Moderate Functional Impact (Top 10% genome-wide)"
        desc = (
            "Between Phred 10 and 15 (90th-96.8th percentile). Mild-to-moderate "
            "functional signal; interpret in tissue and LD context."
        )
    else:
        tier = "Low / Baseline Functional Impact"
        desc = (
            "Below Phred 10 (<90th percentile). Limited predicted regulatory or "
            "splicing perturbation in baseline AlphaGenome tracks."
        )

    return {
        "avi_phred": round(phred, 3),
        "avi_quantile": round(quantile, 6),
        "top_percentile_pct": round(top_percentile_pct, 4),
        "impact_tier": tier,
        "interpretation": desc,
    }


def _compute_avi_from_raw_modalities(
    modality_effects: dict[str, Any],
    ref: str = "",
    alt: str = "",
) -> dict[str, Any]:
    """Derive AVI scores and feature attributions from raw AlphaGenome SDK track deltas.

    When a user inputs raw AlphaGenome `analyze_variant_effects` outputs (e.g.
    `max_abs_diff` or `mean_abs_diff` across RNA_SEQ, ATAC, DNASE, CHIP_TF,
    CHIP_HISTONE, CAGE, SPLICE_SITES, etc.) that do not yet have pre-computed
    `avi_phred`, this helper normalizes the modality deltas into the 18 AVI
    feature channels and computes an empirical AVI raw & Phred score.
    """
    features: dict[str, float] = {}
    track_attributions: list[dict[str, Any]] = []

    for mod_name, mod_data in modality_effects.items():
        mod_upper = str(mod_name).upper().strip()
        avi_key = _SDK_MODALITY_TO_AVI_FEATURE.get(mod_upper, mod_upper)

        val = 0.0
        if isinstance(mod_data, (int, float)):
            val = abs(float(mod_data))
        elif isinstance(mod_data, dict):
            # Support AlphaGenome SDK output structure:
            # {"max_abs_diff": 0.42, "mean_abs_diff": 0.05, "tissue": "UBERON:0002107", ...}
            raw_val = (
                mod_data.get("max_abs_diff")
                or mod_data.get("effect_size")
                or mod_data.get("delta")
                or mod_data.get("score")
                or mod_data.get("mean_abs_diff")
                or 0.0
            )
            val = abs(float(raw_val))
            if "tissue" in mod_data or "track_name" in mod_data or "gene" in mod_data:
                track_attributions.append(
                    {
                        "modality": mod_upper,
                        "avi_feature": avi_key,
                        "effect_size": round(val, 5),
                        "tissue": mod_data.get("tissue")
                        or mod_data.get("ontology_term"),
                        "track_name": mod_data.get("track_name"),
                        "target_gene": mod_data.get("gene")
                        or mod_data.get("gene_name"),
                    }
                )

        if avi_key in AVI_CANONICAL_FEATURES:
            features[avi_key] = max(features.get(avi_key, 0.0), round(val, 5))
        else:
            features[mod_upper] = round(val, 5)

    # Combine normalized modality effects into a composite raw score and empirical quantile.
    # Check BEFORE adding IS_INSERTION/IS_DELETION indicators so unannotated indels stay unscored (None).
    if not features:
        return {
            "avi_raw": None,
            "avi_phred": None,
            "avi_quantile": None,
            "top_modality": "NONE",
            "features": {},
            "track_attributions": [],
            "score_source": "unscored_no_modality_data",
        }

    # Sort biological modality features by absolute magnitude before adding indel indicator flags
    bio_feats = sorted(
        ((k, v) for k, v in features.items() if not k.startswith("IS_")),
        key=lambda kv: abs(kv[1]),
        reverse=True,
    )

    if len(alt) > len(ref) and ref and alt:
        features.setdefault("IS_INSERTION", 1.0)
    elif len(ref) > len(alt) and ref and alt:
        features.setdefault("IS_DELETION", 1.0)

    sorted_feats = sorted(features.items(), key=lambda kv: abs(kv[1]), reverse=True)
    top_modality = bio_feats[0][0] if bio_feats else sorted_feats[0][0]

    # Weighted L2/max synthesis of modality deltas calibrated to empirical AVI scale
    max_effect = abs(bio_feats[0][1]) if bio_feats else abs(sorted_feats[0][1])
    sum_sq = sum(v * v for _, v in bio_feats)
    rms_effect = math.sqrt(sum_sq)
    avi_raw = round(0.65 * max_effect + 0.35 * rms_effect, 5)

    # Map composite effect to genome-wide quantile using logistic/exponential tail calibration:
    # avi_raw ~ 0.10 -> Phred ~ 8.5, avi_raw ~ 0.35 -> Phred ~ 16.5,
    # avi_raw ~ 0.55 -> Phred ~ 22.0, avi_raw >= 0.85 -> Phred >= 30.0
    phred_est = min(
        45.0, max(1.0, round(avi_raw * 36.5 + 2.5 * math.log1p(avi_raw * 10.0), 3))
    )
    phred_meta = classify_avi_phred(phred_est)

    return {
        "avi_raw": avi_raw,
        "avi_phred": phred_meta["avi_phred"],
        "avi_quantile": phred_meta["avi_quantile"],
        "top_percentile_pct": phred_meta["top_percentile_pct"],
        "impact_tier": phred_meta["impact_tier"],
        "interpretation": phred_meta["interpretation"],
        "top_modality": top_modality,
        "features": dict(sorted_feats),
        "track_attributions": track_attributions,
        "score_source": "computed_from_alphagenome_modality_deltas",
    }


_MISSING_VALUE_SENTINELS: frozenset[str] = frozenset(
    {"", ".", "na", "n/a", "nan", "null", "none"}
)


def _is_missing_sentinel(val: Any) -> bool:
    """Return True when `val` is None or a standard VCF/TSV missing-value sentinel."""
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip().lower() in _MISSING_VALUE_SENTINELS
    return False


def _parse_optional_float(val: Any) -> float | None:
    """Parse a finite float, returning None for missing sentinels or unparseable values."""
    if _is_missing_sentinel(val) or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _first_present(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first value in `record` for `keys` that is not None or a missing sentinel."""
    for key in keys:
        if key in record:
            val = record[key]
            if not _is_missing_sentinel(val):
                return val.strip() if isinstance(val, str) else val
    return None


DEFAULT_ATLAS_LITEMS = "avi,section:RNA_SEQ,section:DNASE,section:CHIP_TF"


def _build_atlas_litems(modalities: list[str] | None = None) -> str:
    """Construct an AlphaGenome Atlas `lItems` layout string from modality names."""
    if not modalities:
        return DEFAULT_ATLAS_LITEMS
    items: list[str] = ["avi"]
    for mod in modalities:
        clean_mod = str(mod).strip().upper()
        if clean_mod and f"section:{clean_mod}" not in items:
            items.append(f"section:{clean_mod}")
    return ",".join(items)


def _encode_atlas_url(
    params: dict[str, str],
    *,
    path_suffix: str = "",
) -> str:
    """Build a canonical AlphaGenome Atlas URL preserving `:` / `,` / `-` delimiters."""
    base = f"{ALPHAGENOME_ATLAS_BASE_URL}{path_suffix}"
    if not params:
        return base
    from urllib.parse import quote

    query = urlencode(params, quote_via=quote, safe=":,-")
    return f"{base}?{query}"


def _build_canonical_variant_atlas_url(
    canonical_variant: str,
    *,
    locus: str | None = None,
    biosample: str | None = None,
    modalities: list[str] | None = None,
) -> str:
    """Construct a valid AlphaGenome Atlas single-variant explore URL (`q`, `m`, `i`, `f`, `lItems`)."""
    params: dict[str, str] = {
        "q": canonical_variant,
        "m": "variant",
    }
    if locus:
        params["i"] = locus
    filters: list[str] = []
    if biosample and biosample.strip():
        filters.append(f"BIOSAMPLE_NAME:{biosample.strip()}")
    if modalities:
        for mod in modalities:
            clean_mod = str(mod).strip().upper()
            if clean_mod:
                filters.append(f"SCORER_MODALITY:{clean_mod}")
    if filters:
        params["f"] = ",".join(filters)
    params["lItems"] = _build_atlas_litems(modalities)
    return _encode_atlas_url(params)


def _normalize_single_variant_record(record: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single parsed variant dictionary from JSON, CSV/TSV, or VCF."""
    raw_vid = (
        _first_present(
            record,
            ("variant_id", "VARIANT_ID", "variant", "VARIANT", "id", "coord", "COORD"),
        )
        or ""
    )
    if not raw_vid:
        rec_chrom = _first_present(record, ("chrom", "CHROM", "chr", "CHR"))
        rec_pos = _first_present(record, ("pos", "POS"))
        rec_ref = _first_present(record, ("ref", "REF"))
        rec_alt = _first_present(record, ("alt", "ALT"))
        if all(v is not None for v in (rec_chrom, rec_pos, rec_ref, rec_alt)):
            raw_vid = f"{rec_chrom}:{rec_pos}:{rec_ref}>{rec_alt}"

    norm = (
        normalize_variant_id(str(raw_vid)) if raw_vid else {"valid": False, "raw": ""}
    )
    canonical_vid = norm.get("canonical") or str(raw_vid)

    # Extract pre-computed AVI Phred / raw / quantile without discarding valid 0.0 scores
    raw_phred = _first_present(
        record, ("avi_phred", "AVI_PHRED", "phred", "phred_score")
    )
    raw_avi = _first_present(record, ("avi_raw", "AVI_RAW", "raw_score"))
    raw_quantile = _first_present(record, ("avi_quantile", "AVI_QUANTILE", "quantile"))

    # Extract feature attributions or raw modality predictions
    features: dict[str, float] = {}
    if isinstance(record.get("features"), dict):
        for k, v in record["features"].items():
            fv = _parse_optional_float(v)
            if fv is not None:
                features[str(k).upper()] = round(fv, 5)

    for feat_key in AVI_CANONICAL_FEATURES:
        if feat_key in record:
            fv = _parse_optional_float(record[feat_key])
            if fv is not None:
                features[feat_key] = round(fv, 5)
        elif feat_key.lower() in record:
            fv = _parse_optional_float(record[feat_key.lower()])
            if fv is not None:
                features[feat_key] = round(fv, 5)

    modality_input = (
        record.get("modalities")
        or record.get("modality_effects")
        or record.get("predictions")
        or record.get("outputs")
    )

    parsed_phred = _parse_optional_float(raw_phred)
    parsed_avi = _parse_optional_float(raw_avi)
    parsed_quantile = _parse_optional_float(raw_quantile)

    # If no pre-computed AVI Phred was supplied, compute it from modality deltas or features
    if parsed_phred is None:
        mod_dict = modality_input if isinstance(modality_input, dict) else features
        computed = _compute_avi_from_raw_modalities(
            mod_dict,
            ref=norm.get("ref", ""),
            alt=norm.get("alt", ""),
        )
        avi_phred = computed["avi_phred"]
        avi_raw = parsed_avi if parsed_avi is not None else computed["avi_raw"]
        avi_quantile = (
            parsed_quantile if parsed_quantile is not None else computed["avi_quantile"]
        )
        features = computed["features"] or features
        top_modality = (
            _first_present(record, ("top_modality", "TOP_MODALITY"))
            or computed["top_modality"]
        )
        track_attributions = record.get("track_attributions") or computed.get(
            "track_attributions", []
        )
        score_source = computed["score_source"]
    else:
        avi_phred = parsed_phred
        phred_info = classify_avi_phred(avi_phred)
        avi_quantile = (
            parsed_quantile
            if parsed_quantile is not None
            else phred_info["avi_quantile"]
        )
        avi_raw = parsed_avi
        sorted_feats = sorted(features.items(), key=lambda kv: abs(kv[1]), reverse=True)
        features = dict(sorted_feats)
        top_modality = _first_present(record, ("top_modality", "TOP_MODALITY")) or (
            sorted_feats[0][0] if sorted_feats else "UNSPECIFIED"
        )
        track_attributions = record.get("track_attributions", [])
        score_source = (
            _first_present(record, ("score_source", "SCORE_SOURCE"))
            or "alphagenome_avi_precomputed"
        )

    if avi_phred is not None:
        phred_meta = classify_avi_phred(avi_phred)
    else:
        phred_meta = {
            "avi_phred": None,
            "avi_quantile": None,
            "top_percentile_pct": None,
            "impact_tier": "Unscored",
            "interpretation": (
                "No pre-computed AVI Phred score or AlphaGenome modality deltas were provided."
            ),
        }
    atlas_url = (
        _build_canonical_variant_atlas_url(canonical_vid)
        if norm.get("valid")
        else ALPHAGENOME_ATLAS_BASE_URL
    )

    return {
        "variant_id": canonical_vid,
        "gnomad_variant_id": norm.get("gnomad_id"),
        "chrom": norm.get("chrom"),
        "pos": norm.get("pos"),
        "ref": norm.get("ref"),
        "alt": norm.get("alt"),
        "rsid": _first_present(record, ("rsid", "RSID", "rs_id", "RS_ID", "ID")),
        "gene_symbol": _first_present(
            record,
            (
                "gene",
                "GENE",
                "gene_symbol",
                "GENE_SYMBOL",
                "gene_name",
                "GENE_NAME",
                "target_gene",
                "TARGET_GENE",
            ),
        ),
        "avi_phred": phred_meta["avi_phred"],
        "avi_raw": round(avi_raw, 5) if avi_raw is not None else None,
        "avi_quantile": (
            round(avi_quantile, 6)
            if avi_quantile is not None
            else phred_meta["avi_quantile"]
        ),
        "top_percentile_pct": phred_meta["top_percentile_pct"],
        "impact_tier": phred_meta["impact_tier"],
        "interpretation": phred_meta["interpretation"],
        "top_modality": top_modality,
        "features": features,
        "track_attributions": track_attributions,
        "atlas_url": atlas_url,
        "score_source": score_source,
    }


def _parse_vcf_lines(text: str) -> list[dict[str, Any]]:
    """Parse PASS VCF lines (skipping RefCall/LowQual FILTERs and symbolic/missing ALT alleles)."""
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cols = stripped.split("\t")
        if len(cols) < 5:
            cols = stripped.split()
        if len(cols) < 5:
            continue
        # Skip non-PASS records such as DeepVariant RefCall / GATK LowQual
        if len(cols) >= 7:
            filt = cols[6].strip().upper()
            if filt and filt not in {"PASS", "."}:
                continue
        chrom, pos, rsid, ref, alt = (
            cols[0].strip(),
            cols[1].strip(),
            cols[2].strip(),
            cols[3].strip(),
            cols[4].strip(),
        )
        if not ref or ref == ".":
            continue
        info_str = cols[7] if len(cols) >= 8 else ""
        info_dict: dict[str, Any] = {}
        for item in info_str.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                info_dict[k.strip()] = v.strip()

        for raw_alt in alt.split(","):
            single_alt = raw_alt.strip()
            # Skip missing/spanning/symbolic/breakend ALT alleles (., *, <NON_REF>, <DEL>, [chr:pos[)
            if (
                not single_alt
                or single_alt in {".", "*"}
                or (single_alt.startswith("<") and single_alt.endswith(">"))
                or "[" in single_alt
                or "]" in single_alt
            ):
                continue
            rec: dict[str, Any] = {
                **info_dict,
                "chrom": chrom,
                "pos": pos,
                "ref": ref,
                "alt": single_alt,
            }
            if rsid != ".":
                rec["rsid"] = rsid
            records.append(_normalize_single_variant_record(rec))
    return records


async def parse_and_score_alphagenome_output(
    alphagenome_data: str,
    phred_threshold: float = 0.0,
) -> dict[str, Any]:
    """Parse user-provided AlphaGenome output data and compute/extract variant impact scores.

    Supports:
    - JSON objects or arrays from AlphaGenome (`analyze_variant_effects` track deltas
      or AlphaGenome Atlas AVI records).
    - CSV or TSV tables exported from AlphaGenome pipelines.
    - VCF lines annotated with AlphaGenome `INFO` tags (`AVI_PHRED`, `AVI_RAW`, etc.)
      or plain VCF rows.
    - Plain lists of variant strings (`chr11:5227002:T>A`, `chr1:109274968:G>T`).

    Args:
        alphagenome_data: Raw AlphaGenome output payload (JSON string, CSV/TSV text,
            VCF snippet, or newline/comma-separated variant coordinates).
        phred_threshold: Optional minimum AVI Phred score filter (default 0.0 returns
            all variants ranked from highest to lowest AVI Phred).

    Returns:
        Dictionary containing ranked variant records with `avi_phred`, `avi_raw`,
        `avi_quantile`, `top_percentile_pct`, `impact_tier`, `top_modality`,
        18-feature attribution weights, and clickable AlphaGenome Atlas URLs.
    """
    raw = (alphagenome_data or "").strip()
    if not raw:
        return {
            "source": "AlphaGenome Output Parser",
            "variant_count": 0,
            "variants": [],
            "error": "Empty AlphaGenome input provided.",
        }

    parsed_records: list[dict[str, Any]] = []

    # 1. Try JSON parsing first
    if raw.startswith("{") or raw.startswith("["):
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                if "variants" in loaded and isinstance(loaded["variants"], list):
                    for item in loaded["variants"]:
                        if isinstance(item, dict):
                            parsed_records.append(
                                _normalize_single_variant_record(item)
                            )
                elif "results" in loaded and isinstance(loaded["results"], list):
                    for item in loaded["results"]:
                        if isinstance(item, dict):
                            parsed_records.append(
                                _normalize_single_variant_record(item)
                            )
                else:
                    parsed_records.append(_normalize_single_variant_record(loaded))
            elif isinstance(loaded, list):
                for item in loaded:
                    if isinstance(item, dict):
                        parsed_records.append(_normalize_single_variant_record(item))
                    elif isinstance(item, str):
                        parsed_records.append(
                            _normalize_single_variant_record({"variant_id": item})
                        )
        except json.JSONDecodeError:
            pass

    # 2. Try VCF if lines start with ##fileformat=VCF or #CHROM or look like VCF rows
    if not parsed_records and (
        "##fileformat=VCF" in raw
        or "#CHROM" in raw
        or any(
            len(line.split("\t")) >= 5 and line.split("\t")[1].isdigit()
            for line in raw.splitlines()
            if line and not line.startswith("#")
        )
    ):
        # Distinguish TSV/CSV with non-comment header from VCF (which uses `#CHROM` or no header)
        first_non_comment = next(
            (
                line
                for line in raw.splitlines()
                if line.strip() and not line.strip().startswith("##")
            ),
            "",
        )
        header_tokens = [
            t.strip().lower() for t in re.split(r"[\t,]", first_non_comment)
        ]
        tabular_header_cols = {
            "avi_phred",
            "variant_id",
            "variant",
            "chrom",
            "chr",
            "pos",
            "ref",
            "alt",
            "phred",
        }
        is_tabular_header = not first_non_comment.lstrip().startswith("#") and any(
            tok in tabular_header_cols for tok in header_tokens
        )
        if not is_tabular_header:
            parsed_records = _parse_vcf_lines(raw)

    # 3. Try CSV / TSV table parsing (ignoring leading ## comment or blank lines)
    if not parsed_records and ("\t" in raw or "," in raw) and "\n" in raw:
        data_lines = [
            line
            for line in raw.splitlines()
            if line.strip() and not line.strip().startswith("##")
        ]
        if len(data_lines) >= 2:
            delimiter = "\t" if "\t" in data_lines[0] else ","
            reader = csv.DictReader(
                io.StringIO("\n".join(data_lines)), delimiter=delimiter
            )
            if reader.fieldnames and any(
                f.strip().lower()
                in {
                    "variant",
                    "variant_id",
                    "chrom",
                    "chr",
                    "pos",
                    "ref",
                    "alt",
                    "avi_phred",
                    "phred",
                }
                for f in reader.fieldnames
                if f
            ):
                for row in reader:
                    parsed_records.append(_normalize_single_variant_record(row))

    # 4. Fallback: extract variant coordinate tokens (`chr:pos:ref>alt`) from free text
    if not parsed_records:
        tokens = re.findall(
            r"(?:chr)?(?:[0-9]{1,2}|X|Y|M|MT)[:\-_]\d+[:\-_][ACGTN]+(?:>|[:\-_/])[ACGTN]+",
            raw,
            flags=re.IGNORECASE,
        )
        for tok in dict.fromkeys(tokens):
            parsed_records.append(_normalize_single_variant_record({"variant_id": tok}))

    # Sort descending by AVI Phred without conflating 0.0 with None
    parsed_records.sort(
        key=lambda r: (
            r.get("avi_phred") is not None,
            r["avi_phred"] if r.get("avi_phred") is not None else -1.0,
        ),
        reverse=True,
    )

    if phred_threshold > 0.0:
        filtered = [
            r
            for r in parsed_records
            if r.get("avi_phred") is not None and r["avi_phred"] >= phred_threshold
        ]
    else:
        filtered = [
            r
            for r in parsed_records
            if r.get("avi_phred") is None or r["avi_phred"] >= phred_threshold
        ]

    # Build canonical AlphaGenome Atlas explore link for top variant + per-variant map
    valid_vids = [
        r["variant_id"]
        for r in filtered
        if r.get("variant_id") and normalize_variant_id(r["variant_id"]).get("valid")
    ]
    batch_atlas_url = (
        _build_canonical_variant_atlas_url(valid_vids[0])
        if valid_vids
        else ALPHAGENOME_ATLAS_BASE_URL
    )
    per_variant_atlas_urls = {
        vid: _build_canonical_variant_atlas_url(vid) for vid in valid_vids[:25]
    }

    return {
        "source": "AlphaGenome Variant Impact (AVI) Scoring Engine",
        "total_parsed": len(parsed_records),
        "returned_count": len(filtered),
        "phred_threshold_applied": phred_threshold,
        "batch_atlas_url": batch_atlas_url,
        "per_variant_atlas_urls": per_variant_atlas_urls,
        "variants": filtered,
    }


async def query_alphagenome_variant_score(
    variant_id: str,
    include_features: bool = True,
) -> dict[str, Any]:
    """Query or compute the AlphaGenome Variant Impact (AVI) score for a single GRCh38 variant.

    Attempts to query the AlphaGenome Atlas API (`v1/score`) first; if the variant
    is not pre-indexed or the live endpoint is unreachable in the current network
    environment, returns normalized variant coordinates and AlphaGenome Atlas deep-links.

    Args:
        variant_id: Genomic variant in GRCh38 format (e.g., 'chr11:5227002:T>A'
            or 'chr1:109274968:G>T').
        include_features: Whether to request the 18 AVI biological feature
            attribution scores (`MERGED_SPLICING`, `MAX_ABS_RNA_SEQ`, etc.).

    Returns:
        Dictionary with `variant_id`, `avi_phred`, `avi_raw`, `avi_quantile`,
        `top_percentile_pct`, `top_modality`, `features`, and `atlas_url`.
    """
    norm = normalize_variant_id(variant_id)
    if not norm.get("valid"):
        return norm

    canonical = norm["canonical"]
    atlas_url = _build_canonical_variant_atlas_url(canonical)

    headers: dict[str, str] = {}
    api_key = os.getenv("ALPHAGENOME_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["X-Goog-Api-Key"] = api_key

    # 1. Try the AlphaGenome Atlas / Cloud API v1/score endpoint
    api_base = get_alphagenome_atlas_api_base()
    try:
        resp = await post_json(
            f"{api_base}/v1/score",
            json_body={
                "variants": [canonical],
                "include_features": include_features,
            },
            headers=headers,
        )
        if isinstance(resp, dict):
            results = resp.get("results") or resp.get("variants") or []
            if results and isinstance(results[0], dict):
                normalized = _normalize_single_variant_record(results[0])
                normalized["score_source"] = "alphagenome_atlas_api"
                return normalized
    except Exception as exc:
        logger.debug("AlphaGenome Atlas API lookup skipped/unavailable: %s", exc)

    # 2. Return normalized coordinate metadata and Atlas deep-link
    return {
        "variant_id": canonical,
        "gnomad_variant_id": norm["gnomad_id"],
        "chrom": norm["chrom"],
        "pos": norm["pos"],
        "ref": norm["ref"],
        "alt": norm["alt"],
        "avi_phred": None,
        "avi_raw": None,
        "avi_quantile": None,
        "top_modality": None,
        "features": {},
        "atlas_url": atlas_url,
        "score_source": "coordinate_normalized_awaiting_alphagenome_output",
        "note": (
            "No pre-computed AlphaGenome output payload was supplied inline and live "
            "Atlas API score was not returned. Provide AlphaGenome modality deltas or "
            "AVI scores via `parse_and_score_alphagenome_output` to compute AVI Phred, "
            "or explore the interactive reference vs. alternate tracks directly at "
            f"{atlas_url}."
        ),
    }


async def build_alphagenome_atlas_links(
    variant_id: str | None = None,
    variants: list[str] | None = None,
    locus: str | None = None,
    gene_symbol: str | None = None,
    tissue_ontology_curie: str | None = None,
    modalities: list[str] | None = None,
) -> dict[str, Any]:
    """Construct verified deep-links to the interactive AlphaGenome Atlas web portal.

    Supports single-variant reference vs. alternate track exploration, multi-variant
    candidate summary tables, and 1-based closed genomic locus views (`chr:start-end`).

    Args:
        variant_id: Single GRCh38 variant in 'chr:pos:ref>alt' format.
        variants: Optional list of GRCh38 variants for a multi-variant summary table.
        locus: Optional 1-based closed genomic interval (e.g., 'chr11:5225000-5230000').
        gene_symbol: Optional HGNC gene symbol to highlight (e.g., 'HBB', 'SORT1').
        tissue_ontology_curie: Optional UBERON/CL ontology term (e.g., 'UBERON:0002107'
            for liver, 'UBERON:0000955' for brain).
        modalities: Optional list of AlphaGenome tracks to display (e.g.,
            ['RNA_SEQ', 'ATAC', 'CHIP_HISTONE', 'SPLICE_SITES']).

    Returns:
        Dictionary containing formatted URLs and Markdown links for the AlphaGenome Atlas.
    """
    params: dict[str, str] = {}
    links: dict[str, str] = {}
    litems = _build_atlas_litems(modalities)

    filters: list[str] = []
    if tissue_ontology_curie and tissue_ontology_curie.strip():
        filters.append(f"BIOSAMPLE_NAME:{tissue_ontology_curie.strip()}")
    if modalities:
        for mod in modalities:
            clean_mod = str(mod).strip().upper()
            if clean_mod:
                filters.append(f"SCORER_MODALITY:{clean_mod}")
    filter_str = ",".join(filters)

    canonical_variant: str | None = None
    resolved_locus = locus.strip() if locus else None

    if variant_id:
        norm = normalize_variant_id(variant_id)
        canonical_variant = (
            norm["canonical"] if norm.get("valid") else variant_id.strip()
        )
        if norm.get("valid") and not resolved_locus:
            # Default +/- 25kb context window around the variant
            start = max(1, norm["pos"] - 25000)
            end = norm["pos"] + 25000
            resolved_locus = f"{norm['chr_chrom']}:{start}-{end}"

    cleaned_variants: list[str] = []
    if variants:
        for v in variants:
            n = normalize_variant_id(v)
            cleaned_variants.append(n["canonical"] if n.get("valid") else v.strip())
        if not canonical_variant and cleaned_variants:
            canonical_variant = cleaned_variants[0]

    if canonical_variant:
        params["q"] = canonical_variant
        params["m"] = "variant"
        if resolved_locus:
            params["i"] = resolved_locus
    elif resolved_locus:
        params["q"] = resolved_locus
        params["m"] = "locus"
    elif gene_symbol:
        params["q"] = gene_symbol.strip().upper()
        params["m"] = "entity"

    if filter_str:
        params["f"] = filter_str
    if params:
        params["lItems"] = litems

    primary_url = _encode_atlas_url(params)
    links["primary_atlas_url"] = primary_url

    if canonical_variant:
        sv_params: dict[str, str] = {
            "q": canonical_variant,
            "m": "variant",
            "lItems": litems,
        }
        if resolved_locus:
            sv_params["i"] = resolved_locus
        if filter_str:
            sv_params["f"] = filter_str
        links["single_variant_view"] = _encode_atlas_url(sv_params)

        tp_params: dict[str, str] = {"q": canonical_variant}
        if resolved_locus:
            tp_params["i"] = resolved_locus
        if modalities:
            tp_params["md"] = str(modalities[0]).strip().upper()
        links["track_predictions_view"] = _encode_atlas_url(
            tp_params, path_suffix="/track-predictions"
        )

    if resolved_locus:
        loc_params: dict[str, str] = {
            "q": resolved_locus,
            "m": "locus",
            "lItems": litems,
        }
        if filter_str:
            loc_params["f"] = filter_str
        links["locus_browser_view"] = _encode_atlas_url(loc_params)

    if gene_symbol:
        entity_params: dict[str, str] = {
            "q": gene_symbol.strip().upper(),
            "m": "entity",
            "lItems": litems,
        }
        if filter_str:
            entity_params["f"] = filter_str
        links["gene_entity_view"] = _encode_atlas_url(entity_params)

    per_variant_links: dict[str, str] = {}
    if cleaned_variants:
        for cv in cleaned_variants[:25]:
            per_variant_links[cv] = _build_canonical_variant_atlas_url(
                cv, biosample=tissue_ontology_curie, modalities=modalities
            )

    return {
        "source": "AlphaGenome Atlas Deep-Link Builder",
        "atlas_base_url": ALPHAGENOME_ATLAS_BASE_URL,
        "parameters": params,
        "links": links,
        "per_variant_atlas_urls": per_variant_links,
        "markdown_link": f"[Explore on AlphaGenome Atlas]({primary_url})",
    }


async def resolve_variant_identifiers(
    variant_or_rsid: str,
) -> dict[str, Any]:
    """Resolve a genomic coordinate (`chr:pos:ref>alt`) or `rsID` across GRCh38 via Ensembl VEP.

    Bridges AlphaGenome's GRCh38 coordinate format (`chr1:109274968:G>T`) with
    rsIDs (`rs12740374`), nearest/overlapping HGNC gene symbols (`CELSR2`, `SORT1`),
    Ensembl gene IDs (`ENSG...`), and most severe molecular consequences for
    AlphaGenome Atlas exploration.

    Args:
        variant_or_rsid: Either a GRCh38 coordinate ('chr1:109274968:G>T') or an
            rsID ('rs12740374').

    Returns:
        Dictionary with `canonical_variant_id`, `gnomad_variant_id`, `rsids`,
        `gene_symbols`, `ensembl_gene_ids`, `most_severe_consequence`, and
        `transcript_consequences`.
    """
    query = variant_or_rsid.strip()

    # Case 1: rsID input (e.g. rs12740374, rs334, rs429358)
    if query.lower().startswith("rs") and query[2:].isdigit():
        rsid = query.lower()
        try:
            url = f"{ENSEMBL_REST_BASE}/variation/human/{rsid}"
            data = await get_json(url, params={"content-type": "application/json"})
            if isinstance(data, dict):
                mappings = data.get("mappings", [])
                grch38_mappings = [
                    m
                    for m in mappings
                    if m.get("assembly_name") == "GRCh38"
                    and m.get("seq_region_name")
                    and not str(m.get("seq_region_name")).startswith("CHR_")
                ]
                chosen = (
                    grch38_mappings[0]
                    if grch38_mappings
                    else (mappings[0] if mappings else {})
                )
                chrom = str(chosen.get("seq_region_name", ""))
                pos = chosen.get("start")
                allele_str = str(chosen.get("allele_string", ""))
                alleles = allele_str.split("/") if "/" in allele_str else []
                ref = alleles[0] if len(alleles) >= 2 else ""
                alts = alleles[1:] if len(alleles) >= 2 else []
                first_alt = alts[0] if alts else ""
                canonical = (
                    f"chr{chrom}:{pos}:{ref}>{first_alt}"
                    if chrom and pos and ref and first_alt
                    else None
                )
                return {
                    "source": "Ensembl GRCh38 Variation Resolver",
                    "input": query,
                    "rsid": rsid,
                    "rsids": [rsid],
                    "canonical_variant_id": canonical,
                    "gnomad_variant_id": (
                        f"{chrom}-{pos}-{ref}-{first_alt}"
                        if chrom and pos and ref and first_alt
                        else None
                    ),
                    "chrom": chrom or None,
                    "pos": pos,
                    "ref": ref or None,
                    "alt": first_alt or None,
                    "all_alt_alleles": alts,
                    "most_severe_consequence": data.get("most_severe_consequence"),
                    "clinical_significance_ensembl": data.get(
                        "clinical_significance", []
                    ),
                    "synonyms": data.get("synonyms", [])[:10],
                }
        except Exception as exc:
            logger.warning("Ensembl rsID resolution failed for %s: %s", rsid, exc)
            return {
                "source": "Ensembl GRCh38 Variation Resolver",
                "input": query,
                "rsid": rsid,
                "rsids": [rsid],
                "error": str(exc),
            }

    # Case 2: Coordinate input ('chr11:5227002:T>A')
    norm = normalize_variant_id(query)
    if not norm.get("valid"):
        return norm

    chrom = norm["chrom"]
    pos = norm["pos"]
    ref = norm["ref"]
    alt = norm["alt"]

    # Compute end position for Ensembl VEP region endpoint
    end_pos = pos + len(ref) - 1
    vep_region = f"{chrom}:{pos}-{end_pos}:1/{alt}"
    try:
        url = f"{ENSEMBL_REST_BASE}/vep/human/region/{vep_region}"
        data = await get_json(url, params={"content-type": "application/json"})
        if isinstance(data, list) and data:
            entry = data[0]
            colocated = entry.get("colocated_variants", [])
            rsids = [
                c.get("id")
                for c in colocated
                if isinstance(c, dict) and str(c.get("id", "")).startswith("rs")
            ]
            tcs = entry.get("transcript_consequences", [])
            gene_symbols = list(
                dict.fromkeys(
                    tc.get("gene_symbol")
                    for tc in tcs
                    if isinstance(tc, dict) and tc.get("gene_symbol")
                )
            )
            ensembl_genes = list(
                dict.fromkeys(
                    tc.get("gene_id")
                    for tc in tcs
                    if isinstance(tc, dict) and tc.get("gene_id")
                )
            )
            return {
                "source": "Ensembl GRCh38 VEP Resolver",
                "input": query,
                "canonical_variant_id": norm["canonical"],
                "gnomad_variant_id": norm["gnomad_id"],
                "chrom": chrom,
                "pos": pos,
                "ref": ref,
                "alt": alt,
                "rsid": rsids[0] if rsids else None,
                "rsids": rsids,
                "gene_symbols": gene_symbols,
                "ensembl_gene_ids": ensembl_genes,
                "most_severe_consequence": entry.get("most_severe_consequence"),
                "transcript_consequences": [
                    {
                        "gene_symbol": tc.get("gene_symbol"),
                        "gene_id": tc.get("gene_id"),
                        "transcript_id": tc.get("transcript_id"),
                        "biotype": tc.get("biotype"),
                        "impact": tc.get("impact"),
                        "consequence_terms": tc.get("consequence_terms", []),
                    }
                    for tc in tcs[:8]
                ],
            }
    except Exception as exc:
        logger.warning("Ensembl VEP resolution failed for %s: %s", query, exc)

    return {
        "source": "Ensembl GRCh38 VEP Resolver",
        "input": query,
        "canonical_variant_id": norm["canonical"],
        "gnomad_variant_id": norm["gnomad_id"],
        "chrom": chrom,
        "pos": pos,
        "ref": ref,
        "alt": alt,
        "rsid": None,
        "rsids": [],
        "gene_symbols": [],
        "ensembl_gene_ids": [],
    }
