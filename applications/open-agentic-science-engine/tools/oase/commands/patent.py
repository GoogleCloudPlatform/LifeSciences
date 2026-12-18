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

"""oase patent -- patent landscape and FTO assessment.

Supports two search backends:

  google-patents  (default) Undocumented Google Patents XHR endpoint.
                  Requires no authentication, returns JSON, and is
                  aggressively rate-limited (~5 rapid requests before
                  HTTP 503), so queries are paced at 0.5 QPS.  Treat
                  results from this source as preliminary.
  epo-ops         Official EPO Open Patent Services (OPS) v3.2 API.
                  Requires ``EPO_OPS_CONSUMER_KEY`` and
                  ``EPO_OPS_CONSUMER_SECRET`` from developers.epo.org,
                  supports CPC and publication-date filters, records the
                  canonical CQL query and SHA-256 hash, paces dynamically
                  from ``X-Throttling-Control``, and canonicalizes
                  assignee names (``canonical-v1``).

Two phases:

  search          one query -> patent results written verbatim to Layer 0
                  with a structured artifact and provenance sidecar.
  analyze         reads stored search results and classifies the patent
                  landscape for freedom-to-operate assessment. No network.
"""

from __future__ import annotations

import datetime
import json
import os
import shlex
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import click

from ..common import (
    AppState,
    emitter,
    from_option,
    out_option,
    output_options,
    pass_state,
)
from ..core import http, provenance
from ..core.context import PROJECT_MARKER, ProjectContext, resolve_artifact_subdir
from ..core.epo_ops import (
    ASSIGNEE_KEY_VERSION,
    CREDENTIAL_SOURCE,
    EPO_OPS_MAX_RESULTS,
    EPO_OPS_SEARCH_API,
    VALID_FIELDS,
    build_declared_query,
    fetch_epo_ops,
)
from ..core.errors import (
    ArtifactError,
    Refusal,
    SchemaError,
    UsageError,
)
from ..core.paths import confine_path, is_safe_to_open, sanitize_slug
from ..core.qps import qps_for_host

GOOGLE_PATENTS_API = "https://patents.google.com/xhr/query"
DEFAULT_SOURCE = "google-patents"
EPO_OPS_SOURCE = "epo-ops"
PATENT_SOURCES = (DEFAULT_SOURCE, EPO_OPS_SOURCE)
TOOL = "oase.patent"
ARTIFACT_CLASS = "ip"

_GOOGLE_SOURCE_STATUS = "preliminary"
_OPS_SOURCE_STATUS = "official"
_RAW_ASSIGNEE_KEY = "raw"

# Maximum pages to fetch (conservative given rate limits).
_MAX_PAGES = 3
# Maximum patents to retain across all pages.
_MAX_PATENTS = 300
# Results per page.  Without ``num`` the endpoint returns 10 per page, so
# three pages held at most 30 results and the _MAX_PATENTS cap could never
# be reached.  ``num=100`` returns 100 per page with consecutive pages
# disjoint (measured 2026-10-10), which makes _MAX_PAGES * _PAGE_SIZE the
# cap it was meant to be.
_PAGE_SIZE = 100


def patent_source_option(help_text: str) -> Callable[[Any], Any]:
    """Shared ``--source`` Click option for patent and differentiation commands."""
    return click.option(
        "--source",
        type=click.Choice(PATENT_SOURCES),
        default=DEFAULT_SOURCE,
        help=help_text,
    )


def source_cli_flag(source: str) -> str:
    """Return ``""`` for the default source or ``" --source <source>"`` otherwise."""
    return "" if source == DEFAULT_SOURCE else f" --source {source}"


def safe_cli_query(text: str) -> str:
    """Quote *text* safely for a shell hint, prefixing ``--`` if it starts with ``-``."""
    cleaned = http.strip_control_chars(text)
    quoted = shlex.quote(cleaned)
    return f"-- {quoted}" if cleaned.startswith("-") else quoted


_MAX_ASSIGNEE_CHARS = 200
_MAX_FAULT_ITEMS = 25
_MAX_FAULT_LABEL_CHARS = 80


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def assignee_label(patent: dict[str, Any], default: str = "Unknown") -> str:
    """Return the sanitized aggregation label for *patent*'s assignee."""
    for raw in (patent.get("assignee_canonical"), patent.get("assignee")):
        if isinstance(raw, str):
            cleaned = http.strip_control_chars(raw).strip()
            if cleaned:
                return _truncate(cleaned, _MAX_ASSIGNEE_CHARS)
    return default


def slug(text: str) -> str:
    """Slugify a query label safely for artifact filenames."""
    lowered = text.lower()
    if not any(ch.isascii() and (ch.isalnum() or ch in "._") for ch in lowered):
        return "query"
    try:
        return sanitize_slug(lowered)
    except ValueError as exc:
        raise UsageError(
            f"query {text!r} resolves to a reserved filename",
            remedy="pass a non-dot search term",
        ) from exc


def check_confined_path(project_root: Path, path: Path) -> Path:
    """Refuse paths outside *project_root* or traversing symlinks beneath it."""
    candidate = path if path.is_absolute() else project_root / path
    confined = confine_path(project_root, candidate)
    if confined is None:
        raise Refusal(
            f"refusing path outside project root: {str(path)!r}",
            detail="path confinement guard",
        )
    root_resolved = project_root.resolve()
    for target in {candidate, Path(os.path.normpath(candidate))}:
        cur = target
        while cur != project_root and cur != root_resolved and cur != cur.parent:
            if not is_safe_to_open(cur):
                try:
                    is_above_root = not cur.parent.resolve().is_relative_to(
                        root_resolved
                    ) and root_resolved.is_relative_to(cur.resolve())
                except (OSError, ValueError, RuntimeError):
                    is_above_root = False
                if not is_above_root:
                    raise Refusal(
                        f"refusing path through symlink: {str(cur)!r}",
                        detail="symlink exploitation guard",
                    )
            cur = cur.parent
    return confined


def resolve_artifact_dir(project: ProjectContext, override: str | None) -> Path:
    """Resolve and validate an IP artifact directory without creating it."""
    if override is not None:
        raw_out = Path(override)
        candidate = raw_out if raw_out.is_absolute() else project.root / raw_out
    else:
        candidate = project.root / resolve_artifact_subdir(ARTIFACT_CLASS)
    resolved = check_confined_path(project.root, candidate)
    rel_parts = resolved.relative_to(project.root.resolve()).parts
    if rel_parts and rel_parts[0].casefold() == PROJECT_MARKER.casefold():
        raise Refusal(
            f"refusing to use project metadata directory: {str(candidate)!r}",
            detail="path confinement guard",
        )
    return resolved


def load_typed_artifact(
    path: Path,
    label: str,
    expected_schema: str,
    *,
    project_root: Path,
    missing_message: str,
    missing_remedy: str,
) -> dict[str, Any]:
    """Load a confined JSON object artifact via ``provenance.read_json``."""
    check_confined_path(project_root, path)
    if not path.is_file():
        raise ArtifactError(missing_message, remedy=missing_remedy)
    data = provenance.read_json(path, label)
    if not isinstance(data, dict):
        raise ArtifactError(
            f"{label} must be a JSON object: {str(path)!r}",
            detail=f"got {type(data).__name__}",
        )
    if data.get("schema") != expected_schema:
        raise SchemaError(
            f"unexpected schema in {path.name}",
            detail=f"expected {expected_schema}, got {data.get('schema')!r}",
        )
    return data


def write_json_bytes(path: Path, data: Any) -> bytes:
    """Serialize *data* as pretty UTF-8 JSON with a trailing newline, write, and return bytes."""
    encoded = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    path.write_bytes(encoded)
    return encoded


def build_patent_summary(
    patents: list[dict[str, Any]],
    total_results: int,
    fetch_faults: list[dict[str, Any]],
    *,
    source: str,
    source_status: str,
    assignee_key: str,
    exhaustible: bool | None = None,
    complete: bool | None = None,
) -> dict[str, Any]:
    """Build the ``summary`` block for an ``oase.patent.v1`` artifact."""
    assignee_counts: Counter[str] = Counter()
    year_counts: Counter[str] = Counter()
    earliest: str | None = None
    latest: str | None = None
    for p in patents:
        assignee_counts[assignee_label(p)] += 1
        priority_date = p.get("priority_date", "")
        if priority_date and len(priority_date) >= 4:
            year_counts[priority_date[:4]] += 1
        for date_field in ("priority_date", "filing_date", "publication_date"):
            d = p.get(date_field, "")
            if d:
                earliest = d if earliest is None else min(earliest, d)
                latest = d if latest is None else max(latest, d)

    summary: dict[str, Any] = {
        "n_patents": len(patents),
        "total_results": total_results,
        "by_assignee": dict(assignee_counts.most_common(10)),
        "by_year": dict(sorted(year_counts.items())),
        "date_range": {"earliest": earliest, "latest": latest},
        "fetch_faults": fetch_faults,
        "source_status": source_status,
        "assignee_key": assignee_key,
    }
    if source != DEFAULT_SOURCE:
        summary["source"] = source
        summary["retained"] = len(patents)
    if exhaustible is not None:
        summary["exhaustible"] = exhaustible
    if complete is not None:
        summary["complete"] = complete
    return summary


def _fetch_google_patents(query: str) -> tuple[bytes, dict[str, Any]]:
    """Fetch patent results from the Google Patents XHR endpoint.

    NOTE: This uses an undocumented XHR endpoint that powers the Google
    Patents web UI.  It is not an official API — it may change or become
    unavailable without notice.  Rate limiting is aggressive (~5 requests
    before HTTP 503).

    Handles pagination up to ``_MAX_PAGES`` pages of ``_PAGE_SIZE``
    results, capped at ``_MAX_PATENTS`` total patents.  A 503 on a later
    page keeps the pages already fetched and is recorded in
    ``summary.fetch_faults``: a set cut short by a refused page has not
    reached the end of the results, and must not read as if it had.

    Returns (verbatim response bytes, structured artifact dict).
    """
    all_patents: list[dict[str, Any]] = []
    raw_pages: list[bytes] = []
    total_results: int = 0
    fetch_faults: list[dict[str, Any]] = []

    for page in range(_MAX_PAGES):
        # Build the URL — num and page are embedded in the url= value.
        encoded_query = quote(query, safe="")
        url = f"{GOOGLE_PATENTS_API}?url=q%3D{encoded_query}%26num%3D{_PAGE_SIZE}"
        if page > 0:
            url += f"%26page%3D{page}"
        url += "&exp="

        response = http.request(
            "GET",
            url,
            qps=qps_for_host("patents.google.com"),
            timeout=60.0,
            tolerate_status=(503,),
        )

        if response.status_code == 503:
            if not all_patents:
                raise Refusal(
                    "Google Patents rate limit exceeded",
                    detail="HTTP 503 on first request",
                    remedy=(
                        "wait and retry (cooldowns may last 30-60+ minutes); "
                        "the Google Patents XHR endpoint is undocumented and "
                        "aggressively rate-limited (~5 requests before 503)"
                    ),
                )
            # Got some results before hitting the limit — keep them, and
            # record the refused page so the shortfall is not read as the
            # end of the result set.
            fetch_faults.append({"page": page, "status": 503})
            break

        raw_pages.append(response.content)

        try:
            payload = json.loads(response.content.decode("utf-8"))
        except Exception as exc:
            raise SchemaError(
                "Google Patents did not return JSON", detail=str(exc)
            ) from exc

        # Extract patents from the response structure.
        results = payload.get("results") or {}
        clusters = results.get("cluster") or []

        # Capture total result count from the first page.
        if page == 0:
            try:
                total_results = int(results.get("total_num_results") or 0)
            except (TypeError, ValueError):
                total_results = 0

        page_patents: list[dict[str, Any]] = []
        n_page_results = 0
        for cluster in clusters:
            for result in cluster.get("result", []):
                n_page_results += 1
                patent_data = result.get("patent")
                if not patent_data:
                    continue
                page_patents.append(_extract_patent(patent_data))

        if not page_patents:
            break

        for p in page_patents:
            if len(all_patents) >= _MAX_PATENTS:
                break
            all_patents.append(p)

        # Stop once the results are exhausted, not only at the cap. Another
        # request past the end spends the endpoint's small rate budget, and a
        # 503 on it would be recorded as a fault in a set that was complete.
        # The short-page test counts every result the page returned, so a
        # result without a patent payload does not end paging early.
        if (
            len(all_patents) >= _MAX_PATENTS
            or n_page_results < _PAGE_SIZE
            or (total_results > 0 and len(all_patents) >= total_results)
        ):
            break

    # Build verbatim bytes — combine pages if paginated.
    if len(raw_pages) == 1:
        raw = raw_pages[0]
    elif raw_pages:
        combined = {
            "pages": [json.loads(p.decode("utf-8")) for p in raw_pages],
            "total_pages": len(raw_pages),
        }
        raw = json.dumps(combined, indent=2).encode("utf-8")
    else:
        raw = b"{}"

    artifact: dict[str, Any] = {
        "schema": "oase.patent.v1",
        "query": {"term": query, "source": DEFAULT_SOURCE},
        "summary": build_patent_summary(
            all_patents,
            total_results,
            fetch_faults,
            source=DEFAULT_SOURCE,
            source_status=_GOOGLE_SOURCE_STATUS,
            assignee_key=_RAW_ASSIGNEE_KEY,
        ),
        "patents": all_patents,
    }

    return raw, artifact


def capped_counts(summary: dict[str, Any]) -> tuple[int, int] | None:
    """``(retained, total)`` when fewer results were kept than matched, else None."""
    try:
        n_patents = int(summary.get("n_patents") or 0)
        total = int(summary.get("total_results") or 0)
    except (TypeError, ValueError):
        return None
    return (n_patents, total) if total > n_patents else None


def _fault_descriptor(summary: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(noun, labels)`` for failed pages/ranges, or None."""
    raw_faults = summary.get("fetch_faults")
    if not isinstance(raw_faults, list):
        return None
    faults = [f for f in raw_faults if isinstance(f, dict)]
    if not faults:
        return None

    def _fmt(val: Any) -> str:
        if isinstance(val, bool) or not isinstance(val, (str, int)):
            return "?"
        cleaned = http.strip_control_chars(str(val)).strip()
        return _truncate(cleaned, _MAX_FAULT_LABEL_CHARS) if cleaned else "?"

    shown = faults[:_MAX_FAULT_ITEMS]
    if any("range" in f for f in faults):
        noun = "range(s)"
        items = [_fmt(f.get("range", f.get("page"))) for f in shown]
    else:
        noun = "page(s)"
        items = [_fmt(f.get("page")) for f in shown]
    if len(faults) > _MAX_FAULT_ITEMS:
        items.append(f"... (+{len(faults) - _MAX_FAULT_ITEMS} more)")
    return (noun, ", ".join(items))


def coverage_limit_clauses(summary: dict[str, Any]) -> list[str]:
    """Coverage-limit sentences for what the search did not retain.

    The prose counterpart of :func:`coverage_relays`, for consumers that
    read a coverage statement rather than relays (``differentiation
    report`` reads ``coverage_limits`` from ``.differentiation.json``).
    Empty for a set that reached the end of the results.
    """
    clauses: list[str] = []
    source = summary.get("source") or DEFAULT_SOURCE
    capped = capped_counts(summary)
    if capped:
        n_retained, total = capped
        if source == EPO_OPS_SOURCE:
            ceiling = (
                f" (EPO OPS pagination stops at {EPO_OPS_MAX_RESULTS} results)"
                if summary.get("exhaustible") is False
                else ""
            )
            clauses.append(
                f"only {n_retained} of {total} EPO OPS results were "
                f"retained and assessed{ceiling}"
            )
        else:
            clauses.append(
                f"only the first {n_retained} of {total} results, in relevance "
                "order, were retained and assessed"
            )
    fault = _fault_descriptor(summary)
    if fault:
        noun, labels = fault
        clauses.append(
            f"search {noun} {labels} failed after earlier pages succeeded, so "
            "the retained set ends at the failure, not at the end of the results"
        )
    return clauses


def coverage_relays(summary: dict[str, Any]) -> list[dict[str, str]]:
    """Relays for a retained set that is not the whole of what the query matched.

    Derived from the artifact's own summary rather than the sidecar, so
    ``search``, ``analyze`` and ``differentiation assess`` reach the same
    answer, offline, and so an artifact written before these codes existed
    still gets the cap relay (it carries no ``fetch_faults``, so it cannot
    get the fault relay).

    Both are defect-triggered qualifiers: they fire on a fault in what was
    retained and are silent on a set that reached the end of the results.
    """
    relays: list[dict[str, str]] = []
    source = summary.get("source") or DEFAULT_SOURCE

    capped = capped_counts(summary)
    if capped:
        n_patents, total = capped
        if source == EPO_OPS_SOURCE:
            ceiling = (
                f" EPO OPS Range pagination stops at {EPO_OPS_MAX_RESULTS} "
                "results, so this query is not exhaustible without narrowing."
                if summary.get("exhaustible") is False
                else ""
            )
            msg = (
                f"Retained {n_patents} of {total} EPO OPS results.{ceiling} "
                "Counts derived from this set (recent filings, density, top "
                f"assignees) describe only the {n_patents} retained results, "
                "not the full query: report them as at least N among the "
                f"{n_patents} retained, and do not read a quiet or empty "
                "retained set as an absence of filings."
            )
        else:
            msg = (
                f"Retained {n_patents} of {total} results, in the source's "
                "relevance order. Counts derived from this set (recent "
                "filings, density, top assignees) describe the first "
                f"{n_patents} results, not the query: report them as at "
                f"least N among the top {n_patents}, and do not read a quiet "
                "or empty retained set as an absence of filings."
            )
        relays.append(provenance.relay("patent.result_set_capped", msg))

    fault = _fault_descriptor(summary)
    if fault:
        noun, labels = fault
        raw_n = summary.get("n_patents")
        safe_n = (
            str(raw_n)
            if isinstance(raw_n, int)
            and not isinstance(raw_n, bool)
            and raw_n.bit_length() <= 64
            else "?"
        )
        relays.append(
            provenance.relay(
                "patent.fetch_fault",
                f"Search {noun} {labels} failed after earlier pages "
                f"succeeded; the {safe_n} retained results "
                "end where the failure happened, not where the results did. "
                "State that the set is incomplete because a request failed.",
            )
        )

    return relays


def _extract_patent(patent_data: dict[str, Any]) -> dict[str, Any]:
    """Extract structured fields from a single Google Patents result."""
    return {
        "publication_number": patent_data.get("publication_number", ""),
        "title": patent_data.get("title", ""),
        "snippet": patent_data.get("snippet", ""),
        "assignee": patent_data.get("assignee", ""),
        "priority_date": patent_data.get("priority_date", ""),
        "filing_date": patent_data.get("filing_date", ""),
        "publication_date": patent_data.get("publication_date", ""),
        "language": patent_data.get("language", ""),
    }


@click.group()
def patent() -> None:
    """Patent landscape search and FTO assessment."""


# Verb aliases — see docs/tool-design-guidance.md and issue #92.
#
#   fetch  = retrieve the record for a known identifier (gene, CID, …)
#   search = query and get back a result set
#
# Both verbs are accepted as aliases for discoverability.  The primary
# verb for this group is ``search`` (Google Patents returns a result set
# for a text query); ``fetch`` is the alias.


def _validate_search_flags(
    source: str,
    cpc: tuple[str, ...],
    from_date: str | None,
    to_date: str | None,
    field: str | None,
    search_terms: tuple[str, ...],
) -> None:
    if source != DEFAULT_SOURCE:
        return
    ops_only = [
        flag
        for flag, present in (
            ("--cpc", bool(cpc)),
            ("--from", from_date is not None),
            ("--to", to_date is not None),
            ("--field", field is not None),
            ("--search-term", bool(search_terms)),
        )
        if present
    ]
    if ops_only:
        raise UsageError(
            f"{', '.join(ops_only)} can only be used with --source epo-ops",
            remedy="pass --source epo-ops or remove the unsupported filter flag(s)",
        )


def _fetch_epo_ops_artifact(
    query: str,
    *,
    field: str | None,
    cpc: tuple[str, ...],
    from_date: str | None,
    to_date: str | None,
    search_terms: tuple[str, ...],
) -> tuple[bytes, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Fetch EPO OPS results and return ``(raw, artifact, sidecar_params, extra_notes)``."""
    dq = build_declared_query(
        query,
        field=field or "ti",
        cpc=cpc,
        from_date=from_date,
        to_date=to_date,
        search_terms=search_terms,
    )
    ops_res = fetch_epo_ops(dq)
    artifact: dict[str, Any] = {
        "schema": "oase.patent.v1",
        "query": {
            "term": dq.term,
            "source": EPO_OPS_SOURCE,
            "field": dq.field,
            "search_terms": list(dq.search_terms),
            "cpc": list(dq.cpc),
            "from_date": dq.from_date,
            "to_date": dq.to_date,
            "declared_query": dq.cql,
            "query_hash": dq.query_hash,
        },
        "summary": build_patent_summary(
            ops_res.patents,
            ops_res.total_results,
            ops_res.fetch_faults,
            source=EPO_OPS_SOURCE,
            source_status=_OPS_SOURCE_STATUS,
            assignee_key=ASSIGNEE_KEY_VERSION,
            exhaustible=ops_res.exhaustible,
            complete=ops_res.complete,
        ),
        "patents": ops_res.patents,
    }
    params: dict[str, Any] = {
        "query_term": dq.term,
        "source": EPO_OPS_SOURCE,
        "field": dq.field,
        "cpc": list(dq.cpc),
        "from_date": dq.from_date,
        "to_date": dq.to_date,
        "search_terms": list(dq.search_terms),
    }
    extra_notes: dict[str, Any] = {
        "credential_source": CREDENTIAL_SOURCE,
        "declared_query": dq.cql,
        "query_hash": dq.query_hash,
        "retained": artifact["summary"]["n_patents"],
        "exhaustible": ops_res.exhaustible,
        "complete": ops_res.complete,
    }
    return ops_res.raw, artifact, params, extra_notes


@patent.command("search")
@click.argument("query")
@patent_source_option("Which patent database to query (default: google-patents).")
@click.option(
    "--cpc",
    multiple=True,
    help="CPC classification code filter, repeatable or comma-separated (epo-ops only).",
)
@click.option(
    "--from",
    "from_date",
    default=None,
    help="Publication start date, YYYY-MM-DD or YYYYMMDD (epo-ops only).",
)
@click.option(
    "--to",
    "to_date",
    default=None,
    help="Publication end date, YYYY-MM-DD or YYYYMMDD (epo-ops only).",
)
@click.option(
    "--field",
    type=click.Choice(VALID_FIELDS),
    default=None,
    help="CQL field for query terms: ti, ta, or txt (default: ti; epo-ops only).",
)
@click.option(
    "--search-term",
    "search_terms",
    multiple=True,
    help=(
        "Override term(s) sent in the CQL query while keeping QUERY as the "
        "artifact label, e.g. for ambiguous gene symbols (repeatable; epo-ops only)."
    ),
)
@out_option
@output_options
@pass_state
def search_cmd(
    state: AppState,
    query: str,
    source: str,
    cpc: tuple[str, ...],
    from_date: str | None,
    to_date: str | None,
    field: str | None,
    search_terms: tuple[str, ...],
    out: str | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Search patent databases for QUERY.

    Uses the undocumented Google Patents XHR endpoint by default (no auth,
    preliminary, ~5 rapid requests before HTTP 503).  Pass
    ``--source epo-ops`` for official EPO Open Patent Services (OPS) v3.2
    bibliographic search (requires ``EPO_OPS_CONSUMER_KEY`` and
    ``EPO_OPS_CONSUMER_SECRET``).
    """
    _validate_search_flags(source, cpc, from_date, to_date, field, search_terms)
    emit = emitter(as_json, quiet)
    term_slug = slug(query)
    project = state.project()
    target_dir = resolve_artifact_dir(project, out)
    verbatim_path = target_dir / f"{term_slug}.patent-{source}.json"
    artifact_path = target_dir / f"{term_slug}.patent-{source}.artifact.json"
    meta_target = target_dir / f"{term_slug}.patent-{source}.meta.json"
    for out_path in (verbatim_path, artifact_path, meta_target):
        check_confined_path(project.root, out_path)

    if source == EPO_OPS_SOURCE:
        raw, artifact, params, extra_notes = _fetch_epo_ops_artifact(
            query,
            field=field,
            cpc=cpc,
            from_date=from_date,
            to_date=to_date,
            search_terms=search_terms,
        )
        endpoint = EPO_OPS_SEARCH_API
    else:
        raw, artifact = _fetch_google_patents(query)
        params = {"query_term": query, "source": source}
        extra_notes = {}
        endpoint = GOOGLE_PATENTS_API

    summary = artifact["summary"]
    sidecar = provenance.Sidecar(
        tool=TOOL, subcommand="search", endpoint=endpoint, parameters=params
    )
    for key in (
        "source_status",
        "n_patents",
        "total_results",
        "fetch_faults",
        "assignee_key",
    ):
        sidecar.note(key, summary[key])
    sidecar.note("source", source)
    sidecar.note("source_db", source)
    for key, val in extra_notes.items():
        sidecar.note(key, val)

    for record in coverage_relays(summary):
        sidecar.warn(record["message"], code=record["code"])

    if source == DEFAULT_SOURCE:
        sidecar.warn(
            "Google Patents XHR is an undocumented endpoint. Results should "
            "be treated as preliminary. For authoritative patent data, use "
            "the EPO Open Patent Services API (developers.epo.org)."
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    verbatim_path.write_bytes(raw)
    sidecar.add_output_bytes(verbatim_path.name, raw)
    artifact_bytes = write_json_bytes(artifact_path, artifact)
    sidecar.add_output_bytes(artifact_path.name, artifact_bytes)
    meta_path = sidecar.write(meta_target)

    emit.data("query", params["query_term"])
    emit.data("source", source)
    if source == EPO_OPS_SOURCE:
        emit.data("declared_query", artifact["query"]["declared_query"])
        emit.data("query_hash", artifact["query"]["query_hash"])
        emit.data("exhaustible", summary["exhaustible"])
        emit.data("complete", summary["complete"])
        emit.data("fetch_faults", summary["fetch_faults"])
    emit.data("n_patents", summary["n_patents"])
    emit.data("total_results", summary["total_results"])
    emit.data("by_assignee", summary["by_assignee"])
    emit.data("by_year", summary["by_year"])
    emit.path(verbatim_path, role="verbatim")
    emit.path(artifact_path, role="artifact")
    emit.path(meta_path, role="sidecar")
    emit.flush()


@patent.command("analyze")
@click.argument("query_term")
@patent_source_option("Which source to analyze (must match a prior search).")
@from_option
@out_option
@output_options
@pass_state
def analyze_cmd(
    state: AppState,
    query_term: str,
    source: str,
    from_dir: str | None,
    out: str | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Assess patent landscape from stored search results. No network."""
    emit = emitter(as_json, quiet)
    project = state.project()
    source_dir = resolve_artifact_dir(project, from_dir)
    target_dir = source_dir if out == from_dir else resolve_artifact_dir(project, out)

    term_slug = slug(query_term)
    artifact_path = source_dir / f"{term_slug}.patent-{source}.artifact.json"
    artifact = load_typed_artifact(
        artifact_path,
        "patent artifact",
        "oase.patent.v1",
        project_root=project.root,
        missing_message=f"no patent search artifact for {query_term!r}",
        missing_remedy=(
            f"run `oase patent search{source_cli_flag(source)} "
            f"{safe_cli_query(query_term)}` first"
        ),
    )

    patents = artifact.get("patents", [])

    # Carried forward from what the search retained: every count below is
    # taken over that set, so a capped or faulted set qualifies all of them.
    relays: list[dict[str, str]] = coverage_relays(artifact.get("summary") or {})

    def add_relay(code: str, message: str) -> None:
        if not any(r["code"] == code for r in relays):
            relays.append(provenance.relay(code, message))

    metrics, assessment = _analyze_patents(query_term, patents, add_relay)

    analysis_target = target_dir / f"{term_slug}.patent-{source}.analysis.json"
    check_confined_path(project.root, analysis_target)
    target_dir.mkdir(parents=True, exist_ok=True)
    analysis_path = provenance.write_analysis(
        analysis_target,
        source=project.relative(artifact_path),
        threshold_set=f"patent-{source}",
        thresholds_applied={
            "recent_years": 5,
            "high_risk_threshold": 10,
        },
        metrics=metrics,
        assessment=assessment,
        mandatory_relays=relays,
        suppress_warnings=as_json,
        project_root=project.root,
    )

    emit.data("assessment", assessment)
    emit.data("metrics", metrics)
    emit.data("relays", relays)

    verdict = assessment["verdict"]
    emit.line(
        f"{query_term!r} -> {verdict.upper()} "
        f"({metrics['total_patents']} patents, "
        f"{metrics['recent_patents']} recent)"
    )
    top_assignees = assessment.get("top_assignees", [])
    if top_assignees:
        emit.line(f"top assignees: {', '.join(top_assignees[:5])}")
    for record in relays:
        emit.line(f"relay {record['code']}: {record['message']}")
    emit.path(analysis_path, role="analysis")
    emit.flush()


def _analyze_patents(
    query_term: str,
    patents: list[dict[str, Any]],
    add_relay: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Analyze patent landscape for FTO assessment.

    Heuristic:
      - >10 patents with priority_date in the last 5 years -> fto_risk_high
      - 1-10 patents in the last 5 years -> fto_risk_moderate
      - 0 patents in the last 5 years but older patents exist -> fto_risk_low
      - 0 patents total -> no_patents

    Returns (metrics, assessment).
    """
    current_year = datetime.date.today().year
    cutoff_year = current_year - 5

    assignee_counts: dict[str, int] = {}
    year_counts: dict[str, int] = {}
    recent_patents: list[dict[str, Any]] = []

    for p in patents:
        assignee = assignee_label(p)
        assignee_counts[assignee] = assignee_counts.get(assignee, 0) + 1

        priority_date = p.get("priority_date", "")
        year: int | None = None
        if priority_date and len(priority_date) >= 4:
            try:
                year = int(priority_date[:4])
            except ValueError:
                pass

        if year is not None:
            year_str = str(year)
            year_counts[year_str] = year_counts.get(year_str, 0) + 1
            if year >= cutoff_year:
                recent_patents.append(p)

    # Top assignees by count.
    top_assignees = [
        name
        for name, _ in sorted(
            assignee_counts.items(), key=lambda x: x[1], reverse=True
        )[:10]
    ]

    # Determine verdict.
    n_recent = len(recent_patents)
    if not patents:
        verdict = "no_patents"
    elif n_recent > 10:
        verdict = "fto_risk_high"
    elif n_recent >= 1:
        verdict = "fto_risk_moderate"
    else:
        verdict = "fto_risk_low"

    # Relay for high or moderate FTO risk.
    if verdict == "fto_risk_high" or verdict == "fto_risk_moderate":
        recent_assignees = set()
        for p in recent_patents:
            a = assignee_label(p, default="")
            if a:
                recent_assignees.add(a)
        add_relay(
            "patent.fto_risk_identified",
            f"{n_recent} patent(s) with priority dates in the last 5 years "
            f"found for {query_term!r}; assignees include "
            f"{', '.join(sorted(recent_assignees)[:5])}. This indicates a "
            "crowded patent landscape that may constrain freedom to operate. "
            "A formal FTO analysis by patent counsel is recommended before "
            "advancing this target.",
        )

    # Date range.
    dates: list[str] = []
    for p in patents:
        for df in ("priority_date", "filing_date", "publication_date"):
            d = p.get(df, "")
            if d:
                dates.append(d)
    sorted_dates = sorted(d for d in dates if d)
    date_range = {
        "earliest": sorted_dates[0] if sorted_dates else None,
        "latest": sorted_dates[-1] if sorted_dates else None,
    }

    metrics: dict[str, Any] = {
        "total_patents": len(patents),
        "recent_patents": n_recent,
        "recent_cutoff_year": cutoff_year,
        "by_assignee": dict(
            sorted(assignee_counts.items(), key=lambda x: x[1], reverse=True)[:10]
        ),
        "by_year": dict(sorted(year_counts.items())),
        "top_assignees": top_assignees,
        "date_range": date_range,
    }
    assessment: dict[str, Any] = {
        "verdict": verdict,
        "query_term": query_term,
        "total_patents": len(patents),
        "recent_patents": n_recent,
        "recent_cutoff_year": cutoff_year,
        "top_assignees": top_assignees,
    }

    return metrics, assessment


# Register ``fetch`` as an alias for ``search`` (issue #92).
patent.add_command(search_cmd, "fetch")
