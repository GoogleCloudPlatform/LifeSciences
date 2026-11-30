# Agent Skills Directory

This directory contains the **2 custom secondary genomics and variant impact workflow skills** authored specifically for the FASTQ to AlphaGenome Atlas Agent:

1. `nvidia-parabricks-gcp-pipeline` — Bioinformatics methodology and unified Google Cloud Batch sizing guide for NVIDIA Clara Parabricks (`deepvariant`, `haplotypecaller`, `germline`, `mutectcaller`, `deepsomatic`), WGS/WES QC interpretation, and Instance Flexibility with Hyperdisk Balanced.
2. `alphagenome-avi-interpretation` — AlphaGenome Variant Impact (AVI) Phred tiering, 18-modality biological feature decomposition, and interactive AlphaGenome Atlas deep-link generation.

## Google Cloud Agent Registry Science Skills (`ScopedGCPSkillRegistry`)

Upstream [Google DeepMind Science Skills](https://github.com/google-deepmind/science-skills) (`alphagenome-single-variant-analysis`, `alphagenome-variant-impact-score`, `alphagenome-atlas-website-links`, and `ensembl-database`) are registered in Google Cloud Agent Registry using the shared script (`../shared/scripts/sync_skills_to_registry.py`) and dynamically queried at runtime via ADK's `GCPSkillRegistry` (`ScopedGCPSkillRegistry` in `app/app_utils/skills_loader.py`).
