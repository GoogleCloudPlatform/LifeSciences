---
name: alphagenome-avi-interpretation
description: Structured workflow for importing AlphaGenome outputs from Google Cloud Storage (gs://) buckets or chat uploads, interpreting AlphaGenome Variant Impact (AVI) Phred scores, 18 biological modality attributions, and AlphaGenome Atlas visualizations.
---

# AlphaGenome Variant Impact (AVI) & GCS Import Workflow

## Overview
Use this workflow whenever a user imports AlphaGenome output files from a **Google Cloud Storage (`gs://`) bucket**, uploads/pastes AlphaGenome output files (JSON, CSV/TSV, VCF/VCF.GZ, or raw modality reference vs. alternate deltas), or requests functional interpretation of coding and non-coding genomic variants.

## Step 1: Import from Google Cloud Storage (`gs://`) or Parse Inline Outputs
1. **Google Cloud Storage (`gs://`) Bucket Import**:
   - If the user provides a bucket name or asks to browse available AlphaGenome outputs in GCS, call `list_alphagenome_bucket_files`.
   - If the user provides a `gs://bucket/path/to/output` URI (or relative blob path in `ALPHAGENOME_GCS_BUCKET`), call `import_alphagenome_from_gcs` to download, decompress (if `.gz` / `.vcf.gz`), parse, and score the variants.
2. **Inline / Uploaded Output Parsing**:
   - Pass inline JSON, CSV/TSV, VCF, or coordinate strings to `parse_and_score_alphagenome_output`.
3. Ensure all coordinates are normalized to 1-based GRCh38 `chr:pos:ref>alt` format and paired with their `gnomad_variant_id` (`chrom-pos-ref-alt`) and Ensembl-resolved `rsID` and `gene_symbols`.

## Step 2: Interpret AVI Phred & Empirical Quantiles
The **AlphaGenome Variant Impact (AVI)** score combines 18 biological feature channels into an empirical genome-wide quantile and Phred-scaled score:
$$\text{AVI Phred} = -10 \log_{10}(1 - \text{quantile})$$

| AVI Phred Threshold | Top Genome-Wide Percentile | Functional Priority Tier |
|---|---|---|
| **$\ge 30$** | Top **0.1%** ($\ge 99.9\text{th}$ percentile) | **Extreme Functional Impact**: High-priority regulatory, splicing, or coding disruption |
| **$\ge 20$** | Top **1.0%** ($\ge 99.0\text{th}$ percentile) | **High Functional Impact**: Strong candidate for causal variant fine-mapping |
| **$\ge 15$** | Top **3.16%** ($\ge 96.8\text{th}$ percentile) | **Moderate-to-High Impact**: Notable regulatory or transcriptional effect |
| **$\ge 10$** | Top **10.0%** ($\ge 90.0\text{th}$ percentile) | **Moderate Impact**: Context-dependent regulatory signal |
| **$< 10$** | $> 10\%$ ($< 90.0\text{th}$ percentile) | **Baseline / Low Impact** |

## Step 3: Decompose the 18 Biological Feature Attributions
Group the 18 AVI features into mechanistic classes when explaining *why* a variant scored high:
- **RNA Splicing**: `MERGED_SPLICING` (cryptic donor/acceptor creation, exon skipping, branchpoint disruption).
- **Transcription & Initiation**: `MAX_ABS_RNA_SEQ`, `MAX_ABS_CAGE`, `MAX_ABS_PROCAP`, `MAX_ABS_POLYADENYLATION`.
- **Chromatin Accessibility**: `MAX_ABS_ATAC`, `MAX_ABS_DNASE`.
- **Epigenetic & Transcription Factor Binding**: `MAX_ABS_CHIP_TF`, `MAX_ABS_CHIP_HISTONE`.
- **3D Genome Architecture**: `MAX_ABS_CONTACT_MAPS` (insulator/CTCF loop disruption).
- **Coding & Sequence Consequence**: `ALPHAMISSENSE`, `PROTEIN_TERMINATION`, `START_LOST`, `STOP_LOST`, `IS_INSERTION`, `IS_DELETION`.
- **Evolutionary Conservation**: `CACTUS_241_WAY`, `PHASTCONS_470_WAY`.

## Step 4: Link to the Interactive AlphaGenome Atlas
Always call `build_alphagenome_atlas_links` so the user receives clickable URLs to inspect the reference vs. alternate chromatin, RNA-seq, and splicing tracks in the **AlphaGenome Atlas** (`https://deepmind.google.com/science/alphagenome/atlas`).
