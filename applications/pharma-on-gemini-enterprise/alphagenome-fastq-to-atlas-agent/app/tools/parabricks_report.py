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

"""VCF QC extraction, AlphaGenome AVI + Ensembl VEP enrichment, and HTML/Markdown report generation."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import UTC, datetime
from typing import Any

from app.tools.alphagenome_scoring import (
    build_alphagenome_atlas_links,
    query_alphagenome_variant_score,
    resolve_variant_identifiers,
)
from app.tools.parabricks_config import MAX_ATLAS_LIVE_QUERIES, MAX_VEP_ENRICH_VARIANTS

logger = logging.getLogger(__name__)


def _extract_vcf_record_dp(cols: list[str]) -> float | None:
    """Extract read depth (DP) from INFO (col 8), falling back to FORMAT/sample cols."""
    if len(cols) >= 8:
        for item in cols[7].split(";"):
            if item.startswith("DP="):
                raw_dp = item[3:].strip()
                if raw_dp and raw_dp != ".":
                    try:
                        return float(raw_dp)
                    except ValueError:
                        pass
    if len(cols) >= 10:
        fmt_keys = [k.strip() for k in cols[8].split(":")]
        if "DP" in fmt_keys:
            dp_idx = fmt_keys.index("DP")
            sample_dps: list[float] = []
            for sample_col in cols[9:]:
                fields = sample_col.split(":")
                if dp_idx < len(fields):
                    raw_val = fields[dp_idx].strip()
                    if raw_val and raw_val != ".":
                        try:
                            sample_dps.append(float(raw_val))
                        except ValueError:
                            pass
            if sample_dps:
                return sum(sample_dps) / len(sample_dps)
    return None


def _compute_real_vcf_qc_metrics(
    raw_vcf_text: str,
    runtime_qc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute observed variant QC metrics directly from a real Parabricks VCF (no fabricated stats)."""
    transitions = {("A", "G"), ("G", "A"), ("C", "T"), ("T", "C")}
    ti_count = 0
    tv_count = 0
    snp_count = 0
    indel_count = 0
    pass_count = 0
    total_records = 0
    dp_values: list[float] = []

    for line in (raw_vcf_text or "").splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 5:
            continue
        total_records += 1
        flt = cols[6].strip().upper() if len(cols) >= 7 else "PASS"
        if flt not in ("PASS", "."):
            continue
        ref = cols[3].strip().upper()
        alt = next(
            (
                cand
                for raw_alt in cols[4].split(",")
                for cand in (raw_alt.strip().upper(),)
                if cand
                and cand not in (".", "*")
                and not cand.startswith("<")
                and "[" not in cand
                and "]" not in cand
            ),
            "",
        )
        if not ref or ref == "." or not alt:
            continue
        pass_count += 1
        if len(ref) == 1 and len(alt) == 1:
            snp_count += 1
            if (ref, alt) in transitions:
                ti_count += 1
            else:
                tv_count += 1
        else:
            indel_count += 1
        rec_dp = _extract_vcf_record_dp(cols)
        if rec_dp is not None:
            dp_values.append(rec_dp)

    metrics: dict[str, Any] = {
        "total_vcf_records": total_records,
        "total_pass_variants": pass_count,
        "snp_count": snp_count,
        "indel_count": indel_count,
        "ti_tv_ratio": round(ti_count / tv_count, 3) if tv_count > 0 else None,
        "mean_vcf_dp": round(sum(dp_values) / len(dp_values), 2) if dp_values else None,
        "qc_source": "computed_directly_from_real_parabricks_vcf",
    }
    if runtime_qc and isinstance(runtime_qc, dict):
        for k, v in runtime_qc.items():
            if v is not None:
                metrics[k] = v
    return metrics


async def _enrich_scored_variants_with_atlas_links(
    variants: list[dict[str, Any]],
    target_biosample: str | None = None,
) -> list[dict[str, Any]]:
    """Attach canonical AlphaGenome Atlas exploration & track-prediction links to every variant."""
    enriched: list[dict[str, Any]] = []
    for var in variants:
        vid = var.get("variant_id")
        gene = var.get("gene_symbol") or var.get("gene")
        top_mod = var.get("top_modality")
        modalities = ["RNA_SEQ", "SPLICE_SITES", "ATAC"]
        if top_mod and "RNA_SEQ" in str(top_mod):
            modalities = ["RNA_SEQ", "CAGE", "SPLICE_SITES"]
        elif top_mod and "ATAC" in str(top_mod):
            modalities = ["ATAC", "DNASE", "CHIP_TF", "RNA_SEQ"]
        elif top_mod and "CHIP" in str(top_mod):
            modalities = ["CHIP_TF", "CHIP_HISTONE", "ATAC", "RNA_SEQ"]

        atlas_info = await build_alphagenome_atlas_links(
            variant_id=vid,
            gene_symbol=gene,
            tissue_ontology_curie=target_biosample,
            modalities=modalities,
        )
        var_copy = dict(var)
        var_copy["atlas_url"] = atlas_info["links"].get("primary_atlas_url")
        var_copy["atlas_track_predictions_url"] = atlas_info["links"].get(
            "track_predictions_view"
        )
        var_copy["atlas_locus_url"] = atlas_info["links"].get("locus_browser_view")
        var_copy["atlas_markdown_link"] = atlas_info.get("markdown_link")
        enriched.append(var_copy)
    return enriched


async def _score_unannotated_variants_via_atlas(
    variants: list[dict[str, Any]],
    max_queries: int = MAX_ATLAS_LIVE_QUERIES,
) -> list[dict[str, Any]]:
    """Score unannotated Parabricks PASS variants via AlphaGenome Atlas API and Ensembl VEP.

    Uses bounded concurrency (`asyncio.Semaphore(5)` + `asyncio.gather`) to keep status
    polling responsive while respecting Ensembl REST API rate limits:
    1. Attempts live scoring via `query_alphagenome_variant_score` (using configurable
       `ALPHAGENOME_ATLAS_API_BASE`).
    2. For top called variants still missing gene/rsID/consequence annotations, queries
       `resolve_variant_identifiers` (Ensembl GRCh38 VEP) so real FASTQ runs receive
       biological context (`gene_symbol`, `rsid`, `most_severe_consequence`) alongside
       their full AlphaGenome Atlas deep-links.
    """
    sem = asyncio.Semaphore(5)
    work_items: list[tuple[dict[str, Any], bool, bool]] = []
    live_queries = 0
    vep_queries = 0

    for var in variants:
        rec = dict(var)
        vid = rec.get("variant_id")
        do_atlas = False
        if rec.get("avi_phred") is None and vid and live_queries < max_queries:
            live_queries += 1
            do_atlas = True
        needs_vep = (
            not rec.get("gene_symbol")
            or not rec.get("rsid")
            or not rec.get("most_severe_consequence")
        )
        do_vep = False
        if needs_vep and vid and vep_queries < MAX_VEP_ENRICH_VARIANTS:
            vep_queries += 1
            do_vep = True
        work_items.append((rec, do_atlas, do_vep))

    async def _enrich_one(
        rec: dict[str, Any],
        do_atlas: bool,
        do_vep: bool,
    ) -> dict[str, Any]:
        vid = str(rec.get("variant_id") or "")
        if do_atlas and vid:
            try:
                async with sem:
                    live_score = await query_alphagenome_variant_score(
                        variant_id=vid,
                        include_features=True,
                    )
                if (
                    isinstance(live_score, dict)
                    and live_score.get("avi_phred") is not None
                ):
                    for key in (
                        "avi_phred",
                        "avi_raw",
                        "avi_quantile",
                        "top_percentile_pct",
                        "impact_tier",
                        "top_modality",
                        "features",
                        "score_source",
                    ):
                        if live_score.get(key) is not None:
                            rec[key] = live_score[key]
            except Exception as exc:
                logger.debug("Live AlphaGenome scoring skipped for %s: %s", vid, exc)

        if do_vep and vid:
            try:
                async with sem:
                    vep = await resolve_variant_identifiers(vid)
                if isinstance(vep, dict) and not vep.get("error"):
                    gene_symbols = vep.get("gene_symbols") or []
                    rsids = vep.get("rsids") or []
                    if not rec.get("gene_symbol") and gene_symbols:
                        rec["gene_symbol"] = str(gene_symbols[0])
                    if not rec.get("rsid") and (vep.get("rsid") or rsids):
                        rec["rsid"] = str(vep.get("rsid") or rsids[0])
                    if not rec.get("most_severe_consequence") and vep.get(
                        "most_severe_consequence"
                    ):
                        rec["most_severe_consequence"] = str(
                            vep["most_severe_consequence"]
                        )
                    if gene_symbols or rsids or vep.get("most_severe_consequence"):
                        rec["vep_annotation_source"] = "ensembl_vep_grch38"
            except Exception as exc:
                logger.debug("Ensembl VEP enrichment skipped for %s: %s", vid, exc)

        return rec

    updated = list(
        await asyncio.gather(
            *(
                _enrich_one(rec, do_atlas, do_vep)
                for rec, do_atlas, do_vep in work_items
            )
        )
    )

    updated.sort(
        key=lambda r: (
            r.get("avi_phred") is not None,
            float(r["avi_phred"]) if r.get("avi_phred") is not None else -1.0,
            bool(r.get("gene_symbol")),
        ),
        reverse=True,
    )
    return updated


def _format_score(value: Any, fmt: str = ".2f", fallback: str = "Unscored") -> str:
    """Safely format nullable numeric scores without raising TypeError."""
    if value is None:
        return fallback
    try:
        return format(float(value), fmt)
    except (TypeError, ValueError):
        return fallback


def generate_parabricks_alphagenome_markdown_report(
    run_id: str,
    project_id: str,
    region: str,
    batch_job_id: str,
    job_status: str,
    compute_summary: str,
    gpu_config: str,
    boot_disk_type: str,
    caller_meta: dict[str, Any],
    qc_metrics: dict[str, Any],
    dataset_name: str,
    scored_variants: list[dict[str, Any]],
    run_gcs_uri: str,
    instance_flexibility_summary: str = "",
    live_scoring_warning: str | None = None,
) -> str:
    """Generate a complete Markdown report with full untruncated AlphaGenome Atlas links."""
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# FASTQ to AlphaGenome Atlas Analysis Report",
        "",
        f"> **Generated:** {now_str} | **Platform:** Google Cloud ADK & Gemini Enterprise | **Notice:** Research Use Only (RUO)",
        "",
        "## 1. Execution & Private Cloud Batch Summary",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| **Run ID** | `{run_id}` |",
        f"| **Dataset** | {dataset_name} |",
        f"| **GCP Project / Region** | `{project_id}` / `{region}` (Regional multi-zone placement) |",
        f"| **Cloud Batch Job** | `{batch_job_id}` ({job_status}) |",
        f"| **GPU / Flexibility Pool** | `{gpu_config}`{f' ({instance_flexibility_summary})' if instance_flexibility_summary else ''} |",
        f"| **Boot Disk & Network** | `{boot_disk_type}` &bull; Zero Public IPs (`noExternalIpAddress=True`), Dedicated Worker SA |",
        f"| **Compute Lifecycle** | {compute_summary} |",
        f"| **Private GCS Output Root** | `{run_gcs_uri}` |",
        "",
        "## 2. Parabricks Variant Caller & Observed VCF QC",
        "",
        f"- **Variant Caller:** {caller_meta.get('display_name', 'NVIDIA Clara Parabricks')} (`{caller_meta.get('caller_option', 'deepvariant')}`)",
        f"- **Command:** `{caller_meta.get('cli_command', 'pbrun fq2bam && pbrun deepvariant')}`",
        f"- **Observed QC Metrics:** PASS Variants: `{qc_metrics.get('total_pass_variants', len(scored_variants))}` | "
        f"SNPs: `{qc_metrics.get('snp_count', 'N/A')}` | Indels: `{qc_metrics.get('indel_count', 'N/A')}` | "
        f"Ti/Tv: `{qc_metrics.get('ti_tv_ratio', 'N/A')}` | Mean VCF DP: `{qc_metrics.get('mean_vcf_dp', 'N/A')}`",
        "",
        f"## 3. Ranked GRCh38 Variants ({len(scored_variants)} Variants Included)",
        "",
    ]
    if live_scoring_warning:
        lines.extend([f"> **Note (Live Scoring Cap):** {live_scoring_warning}", ""])
    lines.extend(
        [
            "| # | Variant (GRCh38) | Gene | rsID | Consequence | AVI Phred | Quantile | Top Modality | Impact Tier | AlphaGenome Atlas |",
            "| ---: | :--- | :--- | :--- | :--- | ---: | ---: | :--- | :--- | :--- |",
        ]
    )

    for idx, v in enumerate(scored_variants, 1):
        vid = str(v.get("variant_id", "N/A"))
        gene = str(v.get("gene_symbol") or v.get("gene") or "-")
        rsid = str(v.get("rsid") or "-")
        conseq = str(v.get("most_severe_consequence") or "-")
        phred = _format_score(v.get("avi_phred"), ".2f", "Unscored")
        quant = _format_score(v.get("avi_quantile"), ".4f", "-")
        mod = str(v.get("top_modality") or "-")
        tier = str(v.get("impact_tier") or "Unscored")
        atlas_url = str(v.get("atlas_url") or "")
        track_url = str(v.get("atlas_track_predictions_url") or "")
        link_parts: list[str] = []
        if atlas_url:
            link_parts.append(f"[Explore Variant]({atlas_url})")
        if track_url:
            link_parts.append(f"[Ref vs. Alt Tracks]({track_url})")
        links_cell = " / ".join(link_parts) if link_parts else "-"
        lines.append(
            f"| {idx} | `{vid}` | {gene} | {rsid} | {conseq} | {phred} | {quant} | `{mod}` | {tier} | {links_cell} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "**Research Use Only (RUO):** This report and all AlphaGenome Variant Impact (AVI) predictions are strictly for research use and must not be used for clinical diagnosis or medical treatment decisions.",
            "",
        ]
    )
    return "\n".join(lines)


def generate_parabricks_alphagenome_html_report(
    run_id: str,
    project_id: str,
    region: str,
    batch_job_id: str,
    job_status: str,
    compute_summary: str,
    gpu_config: str,
    boot_disk_type: str,
    caller_meta: dict[str, Any],
    qc_metrics: dict[str, Any],
    dataset_name: str,
    scored_variants: list[dict[str, Any]],
    run_gcs_uri: str,
    instance_flexibility_summary: str = "",
    live_scoring_warning: str | None = None,
) -> str:
    """Generate a self-contained HTML report with full untruncated clickable Atlas URLs."""
    esc = html.escape
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    rows_html: list[str] = []
    for idx, v in enumerate(scored_variants, 1):
        vid = esc(str(v.get("variant_id", "N/A")))
        gene = esc(str(v.get("gene_symbol") or v.get("gene") or "-"))
        rsid = esc(str(v.get("rsid") or "-"))
        conseq = esc(str(v.get("most_severe_consequence") or "-"))
        phred = esc(_format_score(v.get("avi_phred"), ".2f", "Unscored"))
        quant = esc(_format_score(v.get("avi_quantile"), ".4f", "-"))
        mod = esc(str(v.get("top_modality") or "-"))
        tier = esc(str(v.get("impact_tier") or "Unscored"))
        atlas_url = str(v.get("atlas_url") or "")
        track_url = str(v.get("atlas_track_predictions_url") or "")
        link_bits: list[str] = []
        if atlas_url.startswith("https://"):
            link_bits.append(
                f'<a href="{esc(atlas_url, quote=True)}" target="_blank" rel="noopener noreferrer">Explore Variant</a>'
            )
        if track_url.startswith("https://"):
            link_bits.append(
                f'<a href="{esc(track_url, quote=True)}" target="_blank" rel="noopener noreferrer">Ref vs. Alt Tracks</a>'
            )
        links_td = " &middot; ".join(link_bits) if link_bits else "-"
        rows_html.append(
            f"<tr><td>{idx}</td><td><code>{vid}</code></td><td>{gene}</td><td>{rsid}</td>"
            f"<td>{conseq}</td><td>{phred}</td><td>{quant}</td><td><code>{mod}</code></td>"
            f"<td>{tier}</td><td>{links_td}</td></tr>"
        )

    flex_note = (
        f" ({esc(instance_flexibility_summary)})"
        if instance_flexibility_summary
        else ""
    )
    scoring_cap_html = (
        f'  <div class="ruo"><strong>Live Scoring Cap:</strong> {esc(live_scoring_warning)}</div>\n'
        if live_scoring_warning
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>FASTQ to AlphaGenome Atlas Report — {esc(run_id)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; color: #1f2937; background: #f8fafc; }}
  .container {{ max-width: 1280px; margin: 0 auto; background: #ffffff; padding: 28px 32px; border-radius: 12px; box-shadow: 0 2px 10px rgba(0,0,0,0.06); }}
  h1 {{ margin-top: 0; color: #0f172a; border-bottom: 2px solid #2563eb; padding-bottom: 10px; }}
  h2 {{ color: #1e3a8a; margin-top: 24px; }}
  .meta {{ color: #475569; font-size: 0.92rem; margin-bottom: 18px; }}
  .ruo {{ background: #fef3c7; border-left: 4px solid #d97706; padding: 10px 14px; border-radius: 6px; font-size: 0.9rem; margin: 16px 0; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 0.9rem; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; vertical-align: top; }}
  th {{ background: #f1f5f9; font-weight: 600; }}
  tr:nth-child(even) {{ background: #f8fafc; }}
  code {{ background: #f1f5f9; padding: 2px 5px; border-radius: 4px; font-size: 0.85em; }}
  a {{ color: #1d4ed8; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<div class="container">
  <h1>FASTQ to AlphaGenome Atlas Analysis Report</h1>
  <div class="meta">Generated: {esc(now_str)} &bull; Platform: Google Cloud ADK &amp; Gemini Enterprise &bull; Run ID: <code>{esc(run_id)}</code></div>
  <div class="ruo"><strong>Research Use Only (RUO):</strong> Predictions and variant annotations are strictly for basic and translational research and must not be used for clinical diagnosis or medical treatment decisions.</div>
  <h2>1. Execution &amp; Private Cloud Batch Summary</h2>
  <table>
    <tr><th>Dataset</th><td>{esc(dataset_name)}</td><th>GCP Project / Region</th><td><code>{esc(project_id)}</code> / <code>{esc(region)}</code></td></tr>
    <tr><th>Cloud Batch Job</th><td><code>{esc(batch_job_id)}</code> ({esc(job_status)})</td><th>GPU / Flexibility Pool</th><td><code>{esc(gpu_config)}</code>{flex_note}</td></tr>
    <tr><th>Boot Disk &amp; Network</th><td><code>{esc(boot_disk_type)}</code> &bull; Zero Public IPs</td><th>Compute Lifecycle</th><td>{esc(compute_summary)}</td></tr>
    <tr><th>Private GCS Output Root</th><td colspan="3"><code>{esc(run_gcs_uri)}</code></td></tr>
  </table>
  <h2>2. Parabricks Variant Caller &amp; Observed VCF QC</h2>
  <p><strong>Caller:</strong> {esc(str(caller_meta.get("display_name", "NVIDIA Clara Parabricks")))} (<code>{esc(str(caller_meta.get("caller_option", "deepvariant")))}</code>)<br />
  <strong>Command:</strong> <code>{esc(str(caller_meta.get("cli_command", "")))}</code><br />
  <strong>Observed QC:</strong> PASS Variants: <code>{esc(str(qc_metrics.get("total_pass_variants", len(scored_variants))))}</code> &bull; SNPs: <code>{esc(str(qc_metrics.get("snp_count", "N/A")))}</code> &bull; Indels: <code>{esc(str(qc_metrics.get("indel_count", "N/A")))}</code> &bull; Ti/Tv: <code>{esc(str(qc_metrics.get("ti_tv_ratio", "N/A")))}</code> &bull; Mean VCF DP: <code>{esc(str(qc_metrics.get("mean_vcf_dp", "N/A")))}</code></p>
  <h2>3. Ranked GRCh38 Variants ({len(scored_variants)} Variants Included)</h2>
{scoring_cap_html}  <table>
    <thead>
      <tr><th>#</th><th>Variant (GRCh38)</th><th>Gene</th><th>rsID</th><th>Consequence</th><th>AVI Phred</th><th>Quantile</th><th>Top Modality</th><th>Impact Tier</th><th>AlphaGenome Atlas</th></tr>
    </thead>
    <tbody>
      {"".join(rows_html)}
    </tbody>
  </table>
</div>
</body>
</html>
"""
