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

"""Live integration tests for Ensembl VEP, AlphaGenome Atlas deep-links, live scoring API, and catalog.

Run manually with:
  uv run pytest tests/integration/test_live_apis.py -v
"""

import os
from urllib.parse import parse_qs, urlparse

import pytest

from app.tools.alphagenome_scoring import (
    DEFAULT_ALPHAGENOME_ATLAS_API_BASE,
    build_alphagenome_atlas_links,
    get_alphagenome_atlas_api_base,
    query_alphagenome_variant_score,
    resolve_variant_identifiers,
)
from app.tools.parabricks_pipeline import list_parabricks_datasets


@pytest.mark.asyncio
async def test_live_ensembl_vep_atlas_links_and_parabricks_catalog() -> None:
    """Verify real Ensembl GRCh38 VEP annotations, canonical Atlas query params, and dataset catalog."""
    resolved = await resolve_variant_identifiers("chr11:5227002:T>A")
    assert resolved["canonical_variant_id"] == "chr11:5227002:T>A"
    assert "HBB" in resolved["gene_symbols"]
    assert "rs334" in resolved["rsids"]
    assert resolved.get("most_severe_consequence")

    links = await build_alphagenome_atlas_links(
        variant_id="chr10:94781859:G>A",
        gene_symbol="CYP2C19",
    )
    primary = links["links"]["primary_atlas_url"]
    assert primary.startswith("https://deepmind.google.com/science/alphagenome/atlas?")
    qs = parse_qs(urlparse(primary).query)
    assert qs["q"] == ["chr10:94781859:G>A"]
    assert qs["m"] == ["variant"]
    assert "i" in qs
    assert "lItems" in qs

    catalog = await list_parabricks_datasets(include_custom=True)
    assert catalog["total_built_in_samples"] == 4


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("ALPHAGENOME_API_KEY", "").strip()
    and get_alphagenome_atlas_api_base() == DEFAULT_ALPHAGENOME_ATLAS_API_BASE,
    reason=(
        "Live AlphaGenome scoring endpoint test requires ALPHAGENOME_API_KEY or a "
        "custom configured ALPHAGENOME_ATLAS_API_BASE endpoint."
    ),
)
async def test_live_alphagenome_scoring_endpoint_returns_real_score() -> None:
    """Fail loudly if the configured AlphaGenome scoring endpoint does not return a live AVI score."""
    score = await query_alphagenome_variant_score(
        variant_id="chr10:94781859:G>A",
        include_features=True,
    )
    assert score["variant_id"] == "chr10:94781859:G>A"
    assert score["score_source"] == "alphagenome_atlas_api"
    assert score["avi_phred"] is not None
    assert isinstance(score["avi_phred"], (int, float))
