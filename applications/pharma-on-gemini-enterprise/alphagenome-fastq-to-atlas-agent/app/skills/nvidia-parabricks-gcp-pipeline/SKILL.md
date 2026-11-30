---
name: nvidia-parabricks-gcp-pipeline
description: >-
  Bioinformatics methodology and Google Cloud Batch GPU sizing guide for NVIDIA
  Clara Parabricks variant calling (deepvariant, haplotypecaller, germline,
  mutectcaller, deepsomatic), WGS/WES QC interpretation, and Cloud Batch
  Instance Flexibility with Hyperdisk Balanced.
metadata:
  publisher: google
---

# NVIDIA Clara Parabricks Bioinformatics & Cloud Batch Sizing Methodology

Use this domain methodology playbook when advising users on variant caller choice, interpreting observed sequencing/VCF quality-control metrics, or sizing private Google Cloud Batch GPU and storage configurations.

---

## 1. Variant Caller Selection Guide

| Caller (`caller`) | Pipeline Stages | Recommended Use Case | Key Scientific Trade-offs |
| :--- | :--- | :--- | :--- |
| **`deepvariant`** *(Default Germline)* | `fq2bam` → `deepvariant` | Whole-genome (WGS) and whole-exome (WES) germline SNP/Indel discovery | Deep convolutional neural network caller with highest benchmark SNP & Indel F1 accuracy; compatible with downstream gVCF workflows (e.g., external GLnexus) when cohort joint genotyping is needed. |
| **`haplotypecaller`** | `fq2bam` → `haplotypecaller` | Germline cohorts requiring strict GATK4 concordance or legacy clinical-research benchmarking | Local de-novo haplotype assembly; matches CPU GATK4 HaplotypeCaller semantics when comparing against historical GATK callsets. |
| **`germline`** | Single-command `pbrun germline` | End-to-end GATK-equivalent germline workflow (BWA-MEM → Sort → MarkDup → BQSR → HaplotypeCaller) | Reduces multi-stage disk handoffs when a single integrated GATK-compatible pipeline is desired. |
| **`mutectcaller`** | `fq2bam` → `mutectcaller` | Somatic cancer research (matched Tumor–Normal preferred; Tumor-Only with Panel of Normals & germline resource) | GATK4 Mutect2 somatic likelihood model; detects low-VAF subclonal SNVs and short indels in heterogeneous tumor samples. |
| **`deepsomatic`** | `fq2bam` → `deepsomatic` | High-sensitivity deep-learning somatic variant discovery (matched Tumor–Normal or Tumor-Only) | Trained neural network model robust to sequencing artifacts, FFPE damage, and complex indels; complements Mutect2 for orthogonal somatic confirmation. |

---

## 2. Interpreting Observed Sequencing & Variant QC Metrics

Evaluate observed VCF and alignment metrics against expected human GRCh38 baselines before prioritizing variants for regulatory impact analysis:

| Metric | Expected GRCh38 WGS Baseline | Expected GRCh38 WES Baseline | Diagnostic Interpretation When Out of Range |
| :--- | :--- | :--- | :--- |
| **Ti/Tv Ratio (PASS SNPs)** | **~2.00 – 2.15** | **~2.80 – 3.30** | Values `< 1.8` in WGS or `< 2.5` in WES often indicate excess false-positive calls, low-quality base calls, or unremoved sequencing artifacts. |
| **Mean Coverage Depth (`DP`)** | **>= 30x** germline | **>= 80x – 100x** germline; **>= 60x – 100x** tumor somatic | Lower depth reduces heterozygous sensitivity (`DP < 15`) and misses low-VAF somatic subclones (`VAF < 10%`). |
| **Mapped Reads (%)** | **>= 95% – 99%** | **>= 95% – 99%** | Drops below `90%` suggest adapter contamination, reference build mismatch (e.g., GRCh37 vs. GRCh38), or microbial/cross-species DNA. |
| **Duplicate Rate (%)** | **< 10%** (PCR-free); **< 15%** (PCR) | **< 20% – 30%** | Elevated duplicates lower effective unique coverage; verify library complexity before increasing sequencing depth. |
| **SNP / Indel Balance & Filtering** | ~4–5M raw variants/genome; keep `FILTER=PASS` (exclude `RefCall`, `LowQual`, symbolic `<NON_REF>`/`*` alleles) | ~20–50K coding/splice variants | Non-PASS records inflate downstream annotation counts; always filter to called `PASS` alleles before Ensembl VEP and AlphaGenome AVI interpretation. |

---

## 3. Google Cloud Batch GPU, Hyperdisk & Instance Flexibility Sizing

Both single-sample (`taskCount=1`) and cohort (`taskCount=N`) runs execute on unified, zero-public-IP **Google Cloud Batch** workers that automatically delete worker VMs and ephemeral boot disks upon completion:

* **Modern Hyperdisk GPU Tiers (Recommended — G4 & A3 Series):**
  * **G4 (`nvidia-rtx-pro-6000`, whole-GPU `g4-standard-48/96/192/384`)** and **A3 (`nvidia-h100-80gb`, `a3-highgpu-{1,2,4}g` on `SPOT` or `a3-highgpu-8g` on `STANDARD`/`SPOT`)** pair natively with **`hyperdisk-balanced`** boot disks for high-throughput FASTQ staging, BAM sorting, and Parabricks GPU utilization.
  * Each Cloud Batch job explicitly declares `allocationPolicy.instances[0].policy.accelerators` matching its same-family `instanceFlexibilityPolicy` (`G4`, `A3`, or `G2`) across regional multi-zone placement (`regions/<region>`) with `taskCountPerNode: 1`; cross-family fallback (`G4 -> A3 -> G2`) happens during pre-flight quota auto-selection (`gpu_type="auto"`).
* **G2 L4 GPU Pool (`nvidia-l4`):**
  * Uses **`pd-balanced`** boot disks (`g2-standard-12`, `g2-standard-16`, fallback `g2-standard-32`; excludes `32 GiB` `g2-standard-8` to prevent GRCh38 DeepVariant host OOM) with explicit `accelerators: [{"type": "nvidia-l4", "count": N}]` because Compute Engine does not support `hyperdisk-balanced` boot disks on G2 series and requires `instanceFlexibilityPolicy` machine types to match the job's declared accelerator type. For full 30x+ human WGS datasets, recommend `g2-standard-16` (`64 GiB` RAM, `300–500 GB` disk), `g2-standard-32`, or G4/A3 tiers.
* **Spot vs. Standard Provisioning:**
  * Use **Spot (`use_spot_gpus=True`, `maxRetryCount=3`)** for large multi-sample cohorts to reduce compute spend by ~60–65% while Cloud Batch automatically retries preempted tasks.
  * Use **Standard (`use_spot_gpus=False`)** for time-sensitive single-sample WGS runs where deterministic wall-clock turnaround is preferred.
* **Unannotated Parabricks VCF Enrichment:**
  * Raw Parabricks VCF outputs contain standard caller `INFO` tags (`DP`, `AF`, `GQ`) without pre-computed `AVI_PHRED` annotations. During status ingestion, the agent queries the configured AlphaGenome scoring endpoint (`ALPHAGENOME_ATLAS_API_BASE`) and automatically enriches top called `PASS` variants via **Ensembl GRCh38 VEP** (`gene_symbol`, `rsid`, `most_severe_consequence`) alongside full, untruncated AlphaGenome Atlas deep-links.
