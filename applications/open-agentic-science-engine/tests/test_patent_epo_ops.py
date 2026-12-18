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

"""Offline unit and CLI tests for the EPO OPS v3.2 patent source (#199)."""

from __future__ import annotations

import base64
import contextlib
import datetime
import json
import os
import sys
import tempfile
import time
import unittest.mock as mock
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from oase.cli import cli
from oase.commands import differentiation, patent
from oase.commands.differentiation import EPO_OPS_DEFAULT_COVERAGE_LIMITS
from oase.commands.doctor import CAPABILITY, OK, WARN, Report, _check_credentials
from oase.core import epo_ops, http
from oase.core.errors import (
    CredentialError,
    EndpointError,
    EndpointUnavailable,
    SchemaError,
    UsageError,
)


@pytest.fixture(autouse=True)
def _reset_network_latch():
    """Keep phase-2 offline latches from leaking across tests in one process."""
    prev = http._network_forbidden
    http._network_forbidden = None
    try:
        yield
    finally:
        http._network_forbidden = prev


TEST_KEY = "test-epo-consumer-key-sentinel"
TEST_SECRET = "test-epo-consumer-secret-sentinel"
TEST_TOKEN = "test-epo-bearer-token-sentinel"
TEST_ENV = {
    epo_ops.CONSUMER_KEY_ENV: TEST_KEY,
    epo_ops.CONSUMER_SECRET_ENV: TEST_SECRET,
}


class _Response:
    """Fake response supporting both direct ``http.request`` and streaming ``requests``."""

    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any] | bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        if isinstance(payload, bytes):
            self._raw = payload
        elif isinstance(payload, str):
            self._raw = payload.encode("utf-8")
        else:
            self._raw = json.dumps(payload or {}).encode("utf-8")
        self._content = self._raw

    @property
    def content(self) -> bytes:
        return self._content

    @content.setter
    def content(self, value: bytes) -> None:
        self._content = value

    @property
    def text(self) -> str:
        return self._content.decode("utf-8", errors="replace")

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        for i in range(0, len(self._raw), chunk_size):
            yield self._raw[i : i + chunk_size]

    def close(self) -> None:
        pass


def _make_project(base: Path) -> Path:
    project = base / "proj"
    (project / ".oase").mkdir(parents=True, exist_ok=True)
    return project


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return _make_project(tmp_path)


@contextlib.contextmanager
def _mock_ops_http(side_effect: Any) -> Iterator[None]:
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=side_effect),
    ):
        yield


@contextlib.contextmanager
def _mock_real_http(side_effect: Any) -> Iterator[None]:
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch.object(http, "requests") as mock_lib,
        mock.patch("oase.core.http.time.sleep"),
        mock.patch("oase.core.http._pace"),
    ):
        mock_lib.request.side_effect = side_effect
        yield


def _token_response(token: str = TEST_TOKEN, expires_in: int = 1200) -> _Response:
    return _Response(200, {"access_token": token, "expires_in": str(expires_in)})


def _exchange_doc(
    idx: int,
    *,
    assignee: str = "PFIZER INC [US]",
    priority_date: str = "20230510",
    title: str | None = None,
    country: str = "WO",
) -> dict[str, Any]:
    return {
        "@lang": "en",
        "@country": country,
        "@doc-number": f"{2023000000 + idx}",
        "@kind": "A1",
        "bibliographic-data": {
            "publication-reference": {
                "document-id": [
                    {
                        "@document-id-type": "docdb",
                        "country": {"$": country},
                        "doc-number": {"$": f"{2023000000 + idx}"},
                        "kind": {"$": "A1"},
                        "date": {"$": "20240115"},
                    }
                ]
            },
            "application-reference": {
                "document-id": {
                    "@document-id-type": "docdb",
                    "date": {"$": "20230510"},
                }
            },
            "priority-claims": {
                "priority-claim": {
                    "document-id": {
                        "@document-id-type": "epodoc",
                        "date": {"$": priority_date},
                    }
                }
            },
            "invention-title": [
                {"@lang": "fr", "$": f"Inhibiteur {idx}"},
                {"@lang": "en", "$": title or f"CDK4 inhibitor compound {idx}"},
            ],
            "parties": {
                "applicants": {
                    "applicant": {
                        "@data-format": "epodoc",
                        "applicant-name": {"name": {"$": assignee}},
                    }
                }
            },
        },
        "abstract": {
            "@lang": "en",
            "p": {"$": "Small molecule treatment for solid tumors."},
        },
    }


def _ops_page(
    start: int,
    count: int,
    total: int,
    *,
    docs: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> _Response:
    items = (
        docs if docs is not None else [_exchange_doc(start + i) for i in range(count)]
    )
    doc_field: Any = items[0] if len(items) == 1 else items
    payload = {
        "ops:world-patent-data": {
            "ops:biblio-search": {
                "@total-result-count": str(total),
                "ops:search-result": {
                    "exchange-documents": {"exchange-document": doc_field}
                },
            }
        }
    }
    return _Response(200, payload, headers=headers)


def _read_one(project: Path, suffix: str) -> dict[str, Any]:
    paths = list((project / "raw" / "ip").glob(f"*{suffix}"))
    assert len(paths) == 1, f"expected one *{suffix}, found {paths}"
    return json.loads(paths[0].read_text(encoding="utf-8"))


def _codes(record: dict[str, Any]) -> set[str]:
    return {r["code"] for r in record.get("mandatory_relays", [])}


def _assert_no_secrets(project: Path, output: str) -> None:
    for secret in (TEST_KEY, TEST_SECRET, TEST_TOKEN):
        assert secret not in output
    ip_dir = project / "raw" / "ip"
    if ip_dir.is_dir():
        for path in ip_dir.iterdir():
            text = path.read_text(encoding="utf-8", errors="replace")
            for secret in (TEST_KEY, TEST_SECRET, TEST_TOKEN):
                assert secret not in text, f"secret leaked into {path.name}"


# ---------------------------------------------------------------------------
# Credentials & OAuth2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected_missing"),
    [
        ({}, [epo_ops.CONSUMER_KEY_ENV, epo_ops.CONSUMER_SECRET_ENV]),
        ({epo_ops.CONSUMER_KEY_ENV: TEST_KEY}, [epo_ops.CONSUMER_SECRET_ENV]),
        ({epo_ops.CONSUMER_SECRET_ENV: TEST_SECRET}, [epo_ops.CONSUMER_KEY_ENV]),
    ],
)
def test_missing_or_partial_credentials(
    env: dict[str, str], expected_missing: list[str]
) -> None:
    with mock.patch.dict(os.environ, env, clear=True):
        with pytest.raises(CredentialError) as exc_info:
            epo_ops.require_credentials()
    rendered = exc_info.value.render()
    for name in expected_missing:
        assert name in rendered
    assert TEST_KEY not in rendered
    assert TEST_SECRET not in rendered


def test_token_reused_across_pages_and_refreshed_once() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    search_responses = [
        _Response(
            401,
            {"fault": {"code": "CLIENT.InvalidAccessToken", "message": "expired"}},
        ),
        _ops_page(1, 100, 120),
        _ops_page(101, 20, 120),
    ]
    token_count = 0

    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        nonlocal token_count
        calls.append((method, url, kwargs))
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            assert kwargs["auth"] == (TEST_KEY, TEST_SECRET)
            assert kwargs["data"] == {"grant_type": "client_credentials"}
            token_count += 1
            return _token_response(f"{TEST_TOKEN}-{token_count}")
        return search_responses.pop(0)

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
    ):
        res = epo_ops.fetch_epo_ops(dq)

    assert token_count == 2
    assert len(res.patents) == 120
    assert res.complete is True
    search_calls = [c for c in calls if c[1] == epo_ops.EPO_OPS_SEARCH_API]
    assert search_calls[1][2]["headers"]["Authorization"] == f"Bearer {TEST_TOKEN}-2"
    assert search_calls[2][2]["headers"]["Authorization"] == f"Bearer {TEST_TOKEN}-2"


def test_token_endpoint_401_raises_credential_error_without_secret() -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        return _Response(
            401,
            {"error": "invalid_client", "error_description": f"bad {TEST_SECRET}"},
        )

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        pytest.raises(CredentialError) as exc_info,
    ):
        epo_ops.fetch_epo_ops(dq)
    assert TEST_SECRET not in exc_info.value.render()
    assert TEST_KEY not in exc_info.value.render()


def test_repeated_expired_token_after_refresh_raises_credential_error() -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(400, {"fault": {"code": "CLIENT.InvalidAccessToken"}})

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        pytest.raises(CredentialError),
    ):
        epo_ops.fetch_epo_ops(dq)


# ---------------------------------------------------------------------------
# CQL builder & flag validation
# ---------------------------------------------------------------------------


def test_declared_query_canonicalization_and_hash_stability() -> None:
    dq1 = epo_ops.build_declared_query(
        "CDK4",
        cpc=("A61P35,A61K31", "a61k39", "C07K16", "A61P35"),
        from_date="2020-01-01",
        to_date="20260630",
    )
    dq2 = epo_ops.build_declared_query(
        "CDK4",
        cpc=("C07K16", "A61K39,A61K31,A61P35"),
        from_date="20200101",
        to_date="2026-06-30",
    )
    assert dq1.cql == (
        'ti="CDK4" AND (cpc="A61K31" OR cpc="A61K39" OR cpc="A61P35" '
        'OR cpc="C07K16") AND pd within "20200101 20260630"'
    )
    assert dq1.query_hash == dq2.query_hash
    assert dq1.query_hash.startswith("sha256:")


def test_declared_query_search_term_override_and_from_without_to() -> None:
    dq = epo_ops.build_declared_query(
        "KIT",
        field="ta",
        search_terms=("CD117", "c-KIT", "CD117"),
        from_date="2021-01-01",
    )
    today = datetime.datetime.now(datetime.timezone.utc).date()
    assert dq.term == "KIT"
    assert dq.search_terms == ("CD117", "c-KIT")
    assert (
        dq.cql == f'(ta="CD117" OR ta="c-KIT") AND pd within "20210101 {today:%Y%m%d}"'
    )
    assert dq.to_date == today.isoformat()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"term": 'CDK4" OR ti="X'},
        {"term": "CDK4\\bad"},
        {"term": "CDK4\nbad"},
        {"term": "   "},
        {"term": "CDK4", "cpc": ("NOT_A_CPC",)},
        {"term": "CDK4", "cpc": ("A61P35,",)},
        {"term": "CDK4", "to_date": "2025-01-01"},
        {"term": "CDK4", "from_date": "2025-02-30"},
        {"term": "CDK4", "from_date": "2025-06-01", "to_date": "2025-01-01"},
        {"term": "CDK4", "field": "abstract"},
        {"term": "KRAS\x9bG12D"},
        {"term": "KRAS\x1bG12D", "search_terms": ("KRAS",)},
        {"term": "KRAS\x9bG12D", "search_terms": ("KRAS",)},
        {"term": "\tKRAS"},
        {"term": "KRAS\n"},
        {"term": "\rKRAS"},
        {"term": "\x85KRAS"},
        {"term": "KRAS", "search_terms": ("\tKRAS",)},
        {"term": "KRAS", "search_terms": ("KRAS\n",)},
    ],
)
def test_declared_query_rejects_invalid_inputs(kwargs: dict[str, Any]) -> None:
    with pytest.raises(UsageError):
        epo_ops.build_declared_query(**kwargs)


def test_google_patents_rejects_epo_ops_only_flags() -> None:
    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        runner = CliRunner()
        for extra in (
            ["--cpc", "A61P35"],
            ["--from", "2020-01-01"],
            ["--to", "2025-01-01"],
            ["--field", "ti"],
            ["--search-term", "CD117"],
        ):
            res = runner.invoke(
                cli, ["--project", str(project), "patent", "search", "KRAS", *extra]
            )
            assert res.exit_code == 2, (extra, res.exit_code, res.output)
            assert "--source epo-ops" in res.output


def test_reserved_dot_query_rejected() -> None:
    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        res = CliRunner().invoke(
            cli, ["--project", str(project), "patent", "search", ".."]
        )
        assert res.exit_code == 2


# ---------------------------------------------------------------------------
# Throttling, fault parsing, extraction, canonicalization
# ---------------------------------------------------------------------------


def test_parse_throttling_control_and_bucket_qps() -> None:
    hdr = "busy (images=green:200, retrieval=green:120, search=yellow:20, inpadoc=red:30, other=black:0)"
    state, buckets = epo_ops.parse_throttling_control(hdr)
    assert state == "busy"
    assert buckets["search"] == ("yellow", 20)
    assert buckets["retrieval"] == ("green", 120)

    qps_search, black_s = epo_ops.bucket_qps(hdr, "search", base_qps=0.5)
    assert not black_s
    assert qps_search == pytest.approx(10.0 / 60.0)

    qps_retr, black_r = epo_ops.bucket_qps(hdr, "retrieval", base_qps=0.5)
    assert not black_r
    assert qps_retr == 0.5  # never exceeds registry base_qps

    qps_red, black_red = epo_ops.bucket_qps(hdr, "inpadoc", base_qps=0.5)
    assert not black_red
    assert qps_red == pytest.approx(1.0 / 60.0)

    _, black_other = epo_ops.bucket_qps(hdr, "other", base_qps=0.5)
    assert black_other is True

    assert epo_ops.bucket_qps("malformed", "search", 0.5) == (0.5, False)
    assert epo_ops.bucket_qps(None, "search", 0.5) == (0.5, False)


def test_parse_fault_rejects_xxe_doctype() -> None:
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE fault [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<fault><code>SERVER.EntityNotFound</code><message>&xxe;</message></fault>"
    )
    assert epo_ops.parse_fault(xxe) == ("", "")


def test_canonicalize_assignee() -> None:
    assert epo_ops.canonicalize_assignee("PFIZER INC [US]") == "PFIZER"
    assert epo_ops.canonicalize_assignee("Pfizer, Inc.") == "PFIZER"
    assert epo_ops.canonicalize_assignee("PFIZER INCORPORATED") == "PFIZER"
    assert (
        epo_ops.canonicalize_assignee("F. HOFFMANN-LA ROCHE AG [CH]")
        == epo_ops.canonicalize_assignee("F. Hoffmann-La Roche Ltd.")
        == "F HOFFMANN LA ROCHE"
    )
    assert (
        epo_ops.canonicalize_assignee("Böhringer Ingelheim Pharma GmbH & Co. KG")
        == "BOHRINGER INGELHEIM PHARMA"
    )
    assert epo_ops.canonicalize_assignee("Merck & Co., Inc.") == "MERCK"
    assert (
        epo_ops.canonicalize_assignee("Johnson & Johnson Inc.") == "JOHNSON AND JOHNSON"
    )
    assert epo_ops.canonicalize_assignee("INC") == "INC"
    assert epo_ops.canonicalize_assignee("SANOFI S.A.") == "SANOFI"
    assert (
        epo_ops.canonicalize_assignee("JANSSEN PHARMACEUTICA N.V.")
        == "JANSSEN PHARMACEUTICA"
    )
    assert epo_ops.canonicalize_assignee("NOVO NORDISK A/S") == "NOVO NORDISK"
    assert (
        epo_ops.canonicalize_assignee("CHIESI FARMACEUTICI S.P.A.")
        == "CHIESI FARMACEUTICI"
    )
    assert epo_ops.canonicalize_assignee("PFIZER L.L.C.") == "PFIZER"
    assert epo_ops.canonicalize_assignee("S.A.") == "SA"
    assert epo_ops.canonicalize_assignee("TAKEDA KABUSHIKI KAISHA [JP]") == "TAKEDA"
    assert epo_ops.canonicalize_assignee("KABUSHIKI KAISHA") == "KABUSHIKI KAISHA"
    assert epo_ops.canonicalize_assignee("   ") == ""


def test_extract_exchange_document_earliest_priority_and_single_vs_list() -> None:
    doc = {
        "@country": "EP",
        "@doc-number": "1234567",
        "@kind": "B1",
        "bibliographic-data": {
            "publication-reference": {
                "document-id": [
                    {"@document-id-type": "epodoc", "doc-number": {"$": "EP1234567"}},
                    {
                        "@document-id-type": "docdb",
                        "country": {"$": "EP"},
                        "doc-number": {"$": "1234567"},
                        "kind": {"$": "B1"},
                        "date": {"$": "20240220"},
                    },
                ]
            },
            "priority-claims": {
                "priority-claim": [
                    {"document-id": {"date": {"$": "20220601"}}},
                    {"document-id": {"date": {"$": "20210315"}}},
                ]
            },
            "invention-title": {"@lang": "de", "$": "Verbindung"},
            "parties": {
                "applicants": {
                    "applicant": [
                        {
                            "@data-format": "original",
                            "applicant-name": {"name": {"$": "Original Name"}},
                        },
                        {
                            "@data-format": "epodoc",
                            "applicant-name": {"name": {"$": "ROCHE AG [CH]"}},
                        },
                    ]
                }
            },
        },
    }
    rec = epo_ops.extract_exchange_document(doc)
    assert rec["publication_number"] == "EP1234567B1"
    assert rec["priority_date"] == "2021-03-15"
    assert rec["publication_date"] == "2024-02-20"
    assert rec["title"] == "Verbindung"
    assert rec["assignee"] == "ROCHE AG [CH]"
    assert rec["assignee_canonical"] == "ROCHE"
    assert rec["snippet"] == ""


# ---------------------------------------------------------------------------
# Pagination & OPS error pathologies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"fault": {"code": "SERVER.EntityNotFound", "message": "No results found"}},
        {
            "fault": {
                "code": {"$": "SERVER.EntityNotFound"},
                "message": {"$": "No results found"},
            }
        },
        b"<fault><code>SERVER.EntityNotFound</code><message>No results</message></fault>",
    ],
)
def test_404_entity_not_found_is_clean_empty_set(body: Any) -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(404, body)

    dq = epo_ops.build_declared_query("ZZZZ_NONE")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert res.total_results == 0
    assert res.patents == []
    assert res.exhaustible is True
    assert res.complete is True
    assert (
        json.loads(res.raw.decode("utf-8"))["fault"]["code"] == "SERVER.EntityNotFound"
    )


def test_404_other_fault_raises_endpoint_error() -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(404, {"fault": {"code": "OTHER.NotFound"}})

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        pytest.raises(EndpointError),
    ):
        epo_ops.fetch_epo_ops(dq)


def test_over_2000_stops_at_1901_2000_and_marks_not_exhaustible() -> None:
    ranges: list[str] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        rng = kwargs["params"]["Range"]
        ranges.append(rng)
        start = int(rng.split("-")[0])
        return _ops_page(start, 100, 2500)

    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        with (
            mock.patch.dict(os.environ, TEST_ENV, clear=True),
            mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        ):
            res = CliRunner().invoke(
                cli,
                [
                    "--project",
                    str(project),
                    "patent",
                    "search",
                    "KRAS",
                    "--source",
                    "epo-ops",
                ],
                catch_exceptions=False,
            )
        assert res.exit_code == 0, res.output
        meta = _read_one(project, ".patent-epo-ops.meta.json")
        artifact = _read_one(project, ".patent-epo-ops.artifact.json")

    assert len(ranges) == 20
    assert ranges[-1] == "1901-2000"
    assert "2001-2100" not in ranges
    assert artifact["summary"]["n_patents"] == 2000
    assert artifact["summary"]["exhaustible"] is False
    assert artifact["summary"]["complete"] is False
    assert meta["exhaustible"] is False
    assert meta["complete"] is False
    assert _codes(meta) == {"patent.result_set_capped"}
    assert "2000" in meta["mandatory_relays"][0]["message"]


def test_cdk4_page2_500_fault_and_downstream_pipeline() -> None:
    """Measured CDK4 case: 156 total, page 2 fails 500 -> complete=False + relays."""
    seen_qps: list[float] = []
    recent_year = datetime.date.today().year - 1
    current_year = datetime.date.today().year
    docs_page1 = [
        _exchange_doc(
            1, assignee="PFIZER INC [US]", priority_date=f"{recent_year}0510"
        ),
        _exchange_doc(2, assignee="Pfizer, Inc.", priority_date=f"{current_year}0101"),
        *[
            _exchange_doc(i, assignee="ROCHE AG [CH]", priority_date="20100101")
            for i in range(3, 101)
        ],
    ]

    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        seen_qps.append(kwargs["qps"])
        if kwargs["params"]["Range"] == "1-100":
            return _ops_page(
                1,
                100,
                156,
                docs=docs_page1,
                headers={
                    "X-Throttling-Control": "busy (search=yellow:12, retrieval=green:200)"
                },
            )
        raise EndpointUnavailable(
            "still returning 500", detail="HTTP 500", status_code=500
        )

    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        runner = CliRunner()
        with (
            mock.patch.dict(
                os.environ, {**TEST_ENV, "OASE_NO_DIRTY_WARNING": "1"}, clear=True
            ),
            mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        ):
            s_res = runner.invoke(
                cli,
                [
                    "--project",
                    str(project),
                    "patent",
                    "search",
                    "CDK4",
                    "--source",
                    "epo-ops",
                    "--cpc",
                    "A61P35,A61K31",
                    "--from",
                    "2020-01-01",
                    "--to",
                    "2026-06-30",
                    "--json",
                ],
                catch_exceptions=False,
            )
        assert s_res.exit_code == 0, s_res.output
        _assert_no_secrets(project, s_res.output)
        assert "credential_source" not in s_res.output
        parsed_out = json.loads(s_res.output)
        assert parsed_out["source"] == "epo-ops"
        assert parsed_out["complete"] is False
        assert seen_qps[0] == 0.5
        assert seen_qps[1] == pytest.approx(6.0 / 60.0)

        meta = _read_one(project, ".patent-epo-ops.meta.json")
        artifact = _read_one(project, ".patent-epo-ops.artifact.json")
        assert meta["source"] == "epo-ops"
        assert meta["source_db"] == "epo-ops"
        assert meta["source_status"] == "official"
        assert meta["credential_source"] == "env"
        assert meta["total_results"] == 156
        assert meta["retained"] == 100
        assert meta["exhaustible"] is True
        assert meta["complete"] is False
        assert meta["assignee_key"] == "canonical-v1"
        assert meta["fetch_faults"] == [
            {"range": "101-156", "status": 500, "retried": True}
        ]
        assert meta["declared_query"] == artifact["query"]["declared_query"]
        assert meta["query_hash"] == artifact["query"]["query_hash"]
        assert not any("Google Patents XHR" in w for w in meta["warnings"])
        assert artifact["summary"]["by_assignee"]["PFIZER"] == 2
        assert _codes(meta) == {"patent.result_set_capped", "patent.fetch_fault"}
        assert "101-156" in json.dumps(meta["mandatory_relays"])
        assert "None" not in json.dumps(meta["mandatory_relays"])

        # Offline phase 2: patent analyze --source epo-ops (no creds, no network).
        a_res = runner.invoke(
            cli,
            [
                "--project",
                str(project),
                "patent",
                "analyze",
                "CDK4",
                "--source",
                "epo-ops",
            ],
            catch_exceptions=False,
        )
        assert a_res.exit_code == 0, a_res.output
        p_analysis = _read_one(project, ".patent-epo-ops.analysis.json")
        assert p_analysis["threshold_set"] == "patent-epo-ops"
        assert p_analysis["metrics"]["by_assignee"]["PFIZER"] == 2
        assert {"patent.result_set_capped", "patent.fetch_fault"} <= _codes(p_analysis)

        # Offline phase 2: differentiation assess --source epo-ops + report.
        d_res = runner.invoke(
            cli,
            [
                "--project",
                str(project),
                "differentiation",
                "assess",
                "CDK4",
                "--source",
                "epo-ops",
                "--modality",
                "small_molecule",
                "--indication",
                "solid_tumors",
            ],
            catch_exceptions=False,
        )
        assert d_res.exit_code == 0, d_res.output
        r_res = runner.invoke(
            cli,
            [
                "--project",
                str(project),
                "differentiation",
                "report",
                "CDK4",
                "--source",
                "epo-ops",
                "--concept",
                "IC-001",
            ],
            catch_exceptions=False,
        )
        assert r_res.exit_code == 0, r_res.output

        diff_doc = _read_one(project, ".differentiation-epo-ops.json")
        diff_analysis = _read_one(project, ".differentiation-epo-ops.analysis.json")
        records = _read_one(project, ".differentiation-epo-ops-assessments.json")

        assert diff_doc["sources_used"] == ["patent-epo-ops"]
        assert diff_doc["search_metadata"]["source"] == "epo-ops"
        assert (
            EPO_OPS_DEFAULT_COVERAGE_LIMITS
            in diff_doc["search_metadata"]["coverage_limits"]
        )
        assert (
            "search range(s) 101-156 failed"
            in diff_doc["search_metadata"]["coverage_limits"]
        )
        assert "Google Patents" not in diff_doc["search_metadata"]["coverage_limits"]
        assert diff_doc["dimensions"]["competitor_activity"]["unique_assignees"] == 2
        assert diff_doc["dimensions"]["freedom_to_operate"]["recent_assignees"] == [
            "PFIZER"
        ]
        assert all(
            rec["evidence"]["artifact_path"]
            == "raw/ip/cdk4.differentiation-epo-ops.json"
            for rec in records
        )
        assert {"patent.result_set_capped", "patent.fetch_fault"} <= _codes(
            diff_analysis
        )
        assert all(rec["evidence"]["method"] == "epo_ops_v32" for rec in records)
        assert "search range(s) 101-156 failed" in json.dumps(records)


@pytest.mark.parametrize(
    ("status", "code", "expected_exit"),
    [
        (413, "CLIENT.FuzzyDateRanges", 9),
        (400, "CLIENT.InvalidQuery", 9),
    ],
)
def test_page1_413_and_400_refuse(status: int, code: str, expected_exit: int) -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(status, {"fault": {"code": code, "message": "bad query"}})

    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        with (
            mock.patch.dict(os.environ, TEST_ENV, clear=True),
            mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        ):
            res = CliRunner().invoke(
                cli,
                [
                    "--project",
                    str(project),
                    "patent",
                    "search",
                    "KRAS",
                    "--source",
                    "epo-ops",
                ],
            )
        assert res.exit_code == expected_exit, res.output
        assert not (project / "raw" / "ip").exists() or not list(
            (project / "raw" / "ip").iterdir()
        )


def test_403_quota_page1_and_page2() -> None:
    quota_headers = {
        "X-Rejection-Reason": "RegisteredQuotaPerWeek",
        "X-RegisteredQuotaPerWeek-Used": "4000000000",
    }

    def fail_page1(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(
            403, {"fault": {"code": "CLIENT.QuotaExceeded"}}, headers=quota_headers
        )

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fail_page1),
        pytest.raises(EndpointUnavailable) as exc_info,
    ):
        epo_ops.fetch_epo_ops(dq)
    assert exc_info.value.status_code == 403
    assert "RegisteredQuotaPerWeek" in (exc_info.value.detail or "")

    def fail_page2(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        if kwargs["params"]["Range"] == "1-100":
            return _ops_page(1, 100, 200)
        return _Response(
            403, {"fault": {"code": "CLIENT.QuotaExceeded"}}, headers=quota_headers
        )

    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fail_page2),
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert res.complete is False
    assert len(res.patents) == 100
    assert res.fetch_faults == [
        {
            "range": "101-200",
            "status": 403,
            "retried": False,
            "reason": "RegisteredQuotaPerWeek",
        }
    ]


def test_clean_epo_ops_run_emits_no_coverage_relays_and_keeps_label_slug() -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _ops_page(1, 1, 1)

    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        with (
            mock.patch.dict(os.environ, TEST_ENV, clear=True),
            mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        ):
            res = CliRunner().invoke(
                cli,
                [
                    "--project",
                    str(project),
                    "patent",
                    "search",
                    "KIT",
                    "--source",
                    "epo-ops",
                    "--search-term",
                    "CD117",
                    "--search-term",
                    "c-KIT",
                ],
                catch_exceptions=False,
            )
        assert res.exit_code == 0, res.output
        assert (project / "raw" / "ip" / "kit.patent-epo-ops.artifact.json").is_file()
        meta = _read_one(project, ".patent-epo-ops.meta.json")
        assert meta["complete"] is True
        assert meta["mandatory_relays"] == []


def test_google_patents_standing_sidecar_fields() -> None:
    resp = _Response(
        200,
        {
            "results": {
                "total_num_results": 1,
                "cluster": [
                    {
                        "result": [
                            {
                                "patent": {
                                    "publication_number": "US1A1",
                                    "title": "Test",
                                    "assignee": "Pfizer Inc.",
                                    "priority_date": "2020-01-01",
                                }
                            }
                        ]
                    }
                ],
            }
        },
    )
    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        with mock.patch("oase.commands.patent.http.request", return_value=resp):
            res = CliRunner().invoke(
                cli,
                ["--project", str(project), "patent", "search", "KRAS"],
                catch_exceptions=False,
            )
        assert res.exit_code == 0, res.output
        meta = _read_one(project, ".patent-google-patents.meta.json")
        artifact = _read_one(project, ".patent-google-patents.artifact.json")
    assert meta["source"] == "google-patents"
    assert meta["source_status"] == "preliminary"
    assert meta["assignee_key"] == "raw"
    assert artifact["summary"]["source_status"] == "preliminary"
    assert artifact["summary"]["assignee_key"] == "raw"


def test_fetch_alias_exposes_epo_ops_options() -> None:
    res = CliRunner().invoke(cli, ["patent", "fetch", "--help"])
    assert res.exit_code == 0
    for token in ("epo-ops", "--cpc", "--from", "--to", "--field", "--search-term"):
        assert token in res.output


@pytest.mark.parametrize(
    ("env", "expected_status", "must_contain"),
    [
        ({}, WARN, "not set"),
        ({epo_ops.CONSUMER_KEY_ENV: TEST_KEY}, WARN, epo_ops.CONSUMER_SECRET_ENV),
        ({epo_ops.CONSUMER_SECRET_ENV: TEST_SECRET}, WARN, epo_ops.CONSUMER_KEY_ENV),
        (TEST_ENV, OK, "present"),
    ],
)
def test_doctor_epo_ops_credential_check(
    env: dict[str, str], expected_status: str, must_contain: str
) -> None:
    report = Report()
    with mock.patch.dict(os.environ, env, clear=True):
        _check_credentials(report)
    matches = [c for c in report.checks if c.name == "credential EPO_OPS"]
    assert len(matches) == 1
    check = matches[0]
    assert check.status == expected_status
    assert must_contain in check.detail
    if expected_status == WARN:
        assert check.kind == CAPABILITY
    for secret in (TEST_KEY, TEST_SECRET):
        assert secret not in check.detail
        assert secret not in check.remedy


# ---------------------------------------------------------------------------
# Fault parsing, throttling & credential scrubbing
# ---------------------------------------------------------------------------


def test_direct_filing_without_priority_claims_uses_filing_date() -> None:
    doc = _exchange_doc(1)
    del doc["bibliographic-data"]["priority-claims"]
    rec = epo_ops.extract_exchange_document(doc)
    assert rec["filing_date"] == "2023-05-10"
    assert rec["priority_date"] == "2023-05-10"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            401,
            {
                "fault": {
                    "faultstring": "Access Token expired",
                    "detail": {
                        "errorcode": "keymanagement.service.access_token_expired"
                    },
                }
            },
        ),
        (
            400,
            {
                "fault": {
                    "faultstring": "Invalid Access Token",
                    "detail": {"errorcode": "oauth.v2.InvalidAccessToken"},
                }
            },
        ),
        (
            401,
            b"<fault><faultstring>Invalid Access Token</faultstring>"
            b"<detail><errorcode>keymanagement.service.invalid_access_token"
            b"</errorcode></detail></fault>",
        ),
        (
            401,
            {
                "fault": {
                    "code": "401",
                    "message": "Invalid token: invalid_access_token",
                }
            },
        ),
    ],
)
def test_apigee_and_pre_scrub_expired_token_faults_trigger_refresh(
    status: int, body: Any
) -> None:
    token_calls = 0
    responses = [_Response(status, body), _ops_page(1, 1, 1)]

    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        nonlocal token_calls
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            token_calls += 1
            return _token_response(f"{TEST_TOKEN}-{token_calls}")
        return responses.pop(0)

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert token_calls == 2
    assert len(res.patents) == 1


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (
            b"<fault><code>403</code><message>violation of Fair Use policy</message></fault>",
            {},
        ),
        (
            b"<fault><code>403</code><message>busy</message></fault>",
            {"X-Rejection-Reason": "Overload"},
        ),
    ],
)
def test_403_fair_use_and_overload_are_unavailable_not_credential_error(
    body: bytes, headers: dict[str, str]
) -> None:
    def fail_p1(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(403, body, headers=headers)

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fail_p1),
        pytest.raises(EndpointUnavailable),
    ):
        epo_ops.fetch_epo_ops(dq)

    def fail_token(method: str, url: str, **kwargs: Any) -> _Response:
        return _Response(403, body, headers=headers)

    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fail_token),
        pytest.raises(EndpointUnavailable),
    ):
        epo_ops.fetch_epo_ops(dq)


def test_mid_run_token_refresh_failure_and_later_404_preserve_page1() -> None:
    token_calls = 0

    def fail_refresh(method: str, url: str, **kwargs: Any) -> _Response:
        nonlocal token_calls
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            token_calls += 1
            if token_calls == 1:
                return _token_response(expires_in=1)  # immediately past margin
            raise EndpointUnavailable("token 503", status_code=503)
        return _ops_page(1, 100, 120)

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fail_refresh),
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert len(res.patents) == 100
    assert res.complete is False
    assert res.fetch_faults == [{"range": "101-120", "status": 503, "retried": True}]

    def later_404(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        if kwargs["params"]["Range"] == "1-100":
            return _ops_page(1, 100, 120)
        assert kwargs["params"]["Range"] == "101-120"
        return _Response(404, {"fault": {"code": "SERVER.EntityNotFound"}})

    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=later_404),
    ):
        res2 = epo_ops.fetch_epo_ops(dq)
    assert len(res2.patents) == 100
    assert res2.complete is False
    assert res2.fetch_faults == [
        {
            "range": "101-120",
            "status": 404,
            "retried": False,
            "code": "SERVER.EntityNotFound",
        }
    ]


def test_throttling_preserves_qps_on_missing_header_and_stops_on_black() -> None:
    seen_qps: list[float] = []
    responses = [
        _ops_page(
            1, 100, 250, headers={"X-Throttling-Control": "busy (search=yellow:12)"}
        ),
        _ops_page(101, 100, 250, headers={}),  # missing header must keep 6/60 QPS
        _ops_page(
            201,
            50,
            250,
            headers={"X-Throttling-Control": "idle (search=green:60)"},
        ),
    ]

    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        seen_qps.append(kwargs["qps"])
        return responses.pop(0)

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert len(res.patents) == 250
    assert seen_qps[0] == 0.5
    assert seen_qps[1] == pytest.approx(6.0 / 60.0)
    assert seen_qps[2] == pytest.approx(6.0 / 60.0)
    assert json.loads(res.raw.decode("utf-8"))["total_pages"] == 3

    calls = 0

    def black_page1(method: str, url: str, **kwargs: Any) -> _Response:
        nonlocal calls
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        calls += 1
        return _ops_page(
            1,
            100,
            250,
            headers={"X-Throttling-Control": "overloaded (search=black:0)"},
        )

    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=black_page1),
    ):
        res_black = epo_ops.fetch_epo_ops(dq)
    assert calls == 1
    assert res_black.complete is False
    assert res_black.fetch_faults == [
        {
            "range": "101-200",
            "status": None,
            "retried": False,
            "reason": "throttling_black",
        }
    ]


def test_invalid_access_token_and_non_latin1_credentials_rejected() -> None:
    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(
            os.environ,
            {epo_ops.CONSUMER_KEY_ENV: "key", epo_ops.CONSUMER_SECRET_ENV: "s\u2603"},
            clear=True,
        ),
        pytest.raises(CredentialError),
    ):
        epo_ops.fetch_epo_ops(dq)

    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch(
            "oase.core.epo_ops.http.request",
            return_value=_Response(200, {"access_token": "bad\r\nX-Inject: 1"}),
        ),
        pytest.raises(SchemaError),
    ):
        epo_ops.fetch_epo_ops(dq)


def test_scrubs_base64_basic_and_rejection_header_on_errors() -> None:
    basic_b64 = base64.b64encode(f"{TEST_KEY}:{TEST_SECRET}".encode("latin1")).decode()
    dq = epo_ops.build_declared_query("KRAS")

    def fail_500_token(method: str, url: str, **kwargs: Any) -> _Response:
        return _Response(
            500, f"Invalid Basic header: {basic_b64} {TEST_SECRET}".encode()
        )

    with (
        _mock_real_http(fail_500_token),
        pytest.raises(EndpointUnavailable) as exc_info,
    ):
        epo_ops.fetch_epo_ops(dq)
    rendered = exc_info.value.render()
    assert basic_b64 not in rendered
    assert TEST_SECRET not in rendered

    def fail_p2_reason(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        if kwargs["params"]["Range"] == "1-100":
            return _ops_page(1, 100, 150)
        return _Response(
            403,
            b"",
            headers={"X-Rejection-Reason": f"OverQuota {TEST_TOKEN}"},
        )

    with _mock_ops_http(fail_p2_reason):
        res = epo_ops.fetch_epo_ops(dq)
    assert TEST_TOKEN not in res.fetch_faults[0]["reason"]


def test_regexes_are_linear_time_on_adversarial_inputs() -> None:
    t0 = time.monotonic()
    assert (
        epo_ops.canonicalize_assignee("A" + " " * 20_000 + "[US]" + " " * 20_000 + "!")
        == "A US"
    )
    assert epo_ops.parse_throttling_control("a(" + "a" * 20_000 + ")") == (None, {})
    assert time.monotonic() - t0 < 0.5


def test_dual_source_differentiation_coexists_and_tracks_artifact_path() -> None:
    with tempfile.TemporaryDirectory() as td:
        project = _make_project(Path(td))
        ip_dir = project / "raw" / "ip"
        ip_dir.mkdir(parents=True)
        gp_art = {
            "schema": "oase.patent.v1",
            "query": {"term": "CDK4", "source": "google-patents"},
            "summary": {"n_patents": 0, "total_results": 0, "fetch_faults": []},
            "patents": [],
        }
        ops_art = {
            "schema": "oase.patent.v1",
            "query": {
                "term": "CDK4",
                "source": "epo-ops",
                "declared_query": 'ti="CDK4"',
            },
            "summary": {
                "n_patents": 0,
                "total_results": 0,
                "fetch_faults": [],
                "source": "epo-ops",
                "exhaustible": True,
                "complete": True,
            },
            "patents": [],
        }
        (ip_dir / "cdk4.patent-google-patents.artifact.json").write_text(
            json.dumps(gp_art), encoding="utf-8"
        )
        (ip_dir / "cdk4.patent-epo-ops.artifact.json").write_text(
            json.dumps(ops_art), encoding="utf-8"
        )

        runner = CliRunner()
        for args in (
            ["differentiation", "assess", "CDK4"],
            ["differentiation", "assess", "CDK4", "--source", "epo-ops"],
            ["differentiation", "report", "CDK4", "--concept", "IC-001"],
            [
                "differentiation",
                "report",
                "CDK4",
                "--source",
                "epo-ops",
                "--concept",
                "IC-001",
            ],
        ):
            r = runner.invoke(
                cli, ["--project", str(project), *args], catch_exceptions=False
            )
            assert r.exit_code == 0, (args, r.exit_code, r.output)

        gp_recs = json.loads(
            (ip_dir / "cdk4.differentiation-assessments.json").read_text()
        )
        ops_recs = json.loads(
            (ip_dir / "cdk4.differentiation-epo-ops-assessments.json").read_text()
        )
        assert all(
            r["evidence"]["artifact_path"] == "raw/ip/cdk4.differentiation.json"
            for r in gp_recs
        )
        assert all(
            r["evidence"]["artifact_path"] == "raw/ip/cdk4.differentiation-epo-ops.json"
            for r in ops_recs
        )


def test_search_refuses_symlink_target_before_network(
    tmp_path: Path, project: Path
) -> None:
    ip_dir = project / "raw" / "ip"
    ip_dir.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    (ip_dir / "sym.patent-epo-ops.artifact.json").symlink_to(outside)

    with _mock_ops_http(AssertionError("network must not be called")):
        r = CliRunner().invoke(
            cli,
            [
                "--project",
                str(project),
                "patent",
                "search",
                "sym",
                "--source",
                "epo-ops",
            ],
        )
    assert r.exit_code == 9
    assert outside.read_text(encoding="utf-8") == "keep"


def test_search_refuses_escape_nul_and_ancestor_symlink_without_mkdir(
    tmp_path: Path, project: Path
) -> None:
    outside_dir = tmp_path / "outside_new"
    with _mock_ops_http(AssertionError("network must not be called")):
        r_esc = CliRunner().invoke(
            cli,
            [
                "--project",
                str(project),
                "patent",
                "search",
                "esc",
                "--source",
                "epo-ops",
                "--out",
                "../outside_new",
            ],
        )
    assert r_esc.exit_code == 9
    assert not outside_dir.exists()

    with _mock_ops_http(AssertionError("network must not be called")):
        r_nul = CliRunner().invoke(
            cli,
            [
                "--project",
                str(project),
                "patent",
                "search",
                "nul",
                "--source",
                "epo-ops",
                "--out",
                "raw/bad\x00dir",
            ],
        )
    assert r_nul.exit_code == 9
    assert "\x00" not in (r_nul.output or "")

    control_dir = project / ".oase" / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = project / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "ip").symlink_to(control_dir)
    with _mock_ops_http(AssertionError("network must not be called")):
        r_anc = CliRunner().invoke(
            cli,
            [
                "--project",
                str(project),
                "patent",
                "search",
                "anc",
                "--source",
                "epo-ops",
            ],
        )
    assert r_anc.exit_code == 9
    assert list(control_dir.iterdir()) == []

    for reserved in (".oase/control/work-orders", ".OASE/control"):
        with _mock_ops_http(AssertionError("network must not be called")):
            r_ctrl = CliRunner().invoke(
                cli,
                [
                    "--project",
                    str(project),
                    "patent",
                    "search",
                    "ctrl",
                    "--source",
                    "epo-ops",
                    "--out",
                    reserved,
                ],
            )
        assert r_ctrl.exit_code == 9
    assert not (control_dir / "work-orders").exists()

    real_parent = tmp_path / "real_work"
    real_proj = real_parent / "proj"
    (real_proj / ".oase").mkdir(parents=True)
    alias_parent = tmp_path / "alias_work"
    alias_parent.symlink_to(real_parent)
    alias_out = alias_parent / "proj" / "raw" / "custom"
    with _mock_ops_http([_token_response(), _ops_page(1, 1, 1)]):
        r_alias = CliRunner().invoke(
            cli,
            [
                "--project",
                str(alias_parent / "proj"),
                "patent",
                "search",
                "ok",
                "--source",
                "epo-ops",
                "--out",
                str(alias_out),
            ],
        )
    assert r_alias.exit_code == 0, r_alias.output
    assert (real_proj / "raw" / "custom" / "ok.patent-epo-ops.artifact.json").is_file()

    (real_proj / "raw" / "inner_link").symlink_to(real_proj / ".oase")
    with _mock_ops_http(AssertionError("network must not be called")):
        r_inner = CliRunner().invoke(
            cli,
            [
                "--project",
                str(alias_parent / "proj"),
                "patent",
                "search",
                "bad",
                "--source",
                "epo-ops",
                "--out",
                str(alias_parent / "proj" / "raw" / "inner_link"),
            ],
        )
    assert r_inner.exit_code == 9

    r_hint = CliRunner().invoke(
        cli,
        ["--project", str(real_proj), "patent", "analyze", "a\x1b$(id)"],
    )
    assert r_hint.exit_code != 0
    assert "\x1b" not in (r_hint.output or "")
    assert "'a $(id)'" in (r_hint.output or "")

    assert patent.safe_cli_query("--out=raw/x") == "-- --out=raw/x"
    assert patent.safe_cli_query("a'$(id)") == "'a'\"'\"'$(id)'"
    for cmd in (
        [
            "--project",
            str(real_proj),
            "differentiation",
            "assess",
            "--source",
            "epo-ops",
            "--",
            "--out=x",
        ],
        [
            "--project",
            str(real_proj),
            "differentiation",
            "report",
            "--concept",
            "IC-1",
            "--source",
            "epo-ops",
            "--",
            "a'$(id)",
        ],
    ):
        r_diff_hint = CliRunner().invoke(cli, cmd)
        assert r_diff_hint.exit_code != 0
        remedy_line = next(
            ln for ln in (r_diff_hint.output or "").splitlines() if "remedy:" in ln
        )
        assert '"a\'$(id)"' not in remedy_line
        if "--out=x" in cmd:
            assert "--source epo-ops -- --out=x" in remedy_line
        else:
            assert "--source epo-ops 'a'\"'\"'$(id)'" in remedy_line


def test_phase2_commands_confine_paths_under_project_and_skip_from_mkdir(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside_cwd = tmp_path / "elsewhere"
    outside_cwd.mkdir()
    monkeypatch.chdir(outside_cwd)
    missing_from = project / "raw" / "does_not_exist"
    r_miss = CliRunner().invoke(
        cli,
        [
            "--project",
            str(project),
            "patent",
            "analyze",
            "kras",
            "--from",
            "raw/does_not_exist",
        ],
    )
    assert r_miss.exit_code != 0
    assert not missing_from.exists()

    ip_dir = project / "raw" / "ip"
    ip_dir.mkdir(parents=True)
    outside_file = tmp_path / "secret.json"
    outside_file.write_text(
        '{"schema": "oase.patent.v1", "patents": []}', encoding="utf-8"
    )
    (ip_dir / "kras.patent-google-patents.artifact.json").symlink_to(outside_file)
    r_sym_in = CliRunner().invoke(
        cli, ["--project", str(project), "patent", "analyze", "kras"]
    )
    assert r_sym_in.exit_code == 9

    (ip_dir / "kras.patent-google-patents.artifact.json").unlink()
    (ip_dir / "kras.patent-google-patents.artifact.json").write_text(
        json.dumps({"schema": "oase.patent.v1", "patents": [], "summary": {}}),
        encoding="utf-8",
    )
    (ip_dir / "kras.differentiation.json").symlink_to(tmp_path / "out_diff.json")
    r_sym_out = CliRunner().invoke(
        cli, ["--project", str(project), "differentiation", "assess", "kras"]
    )
    assert r_sym_out.exit_code == 9
    assert not (tmp_path / "out_diff.json").exists()

    (ip_dir / "kras.differentiation.json").unlink()
    (ip_dir / "kras.differentiation.json").write_text(
        json.dumps(
            {
                "schema": "oase.competitive-differentiation.v1",
                "query_term": "kras",
                "dimensions": {
                    "competitor_activity": {
                        "density": "low_activity",
                        "total_patents": 0,
                        "recent_patents": 0,
                    },
                    "patentability": {"novelty_assessment": "uncrowded"},
                    "freedom_to_operate": {"risk_level": "low_risk"},
                },
            }
        ),
        encoding="utf-8",
    )
    (ip_dir / "kras.differentiation-assessments.json").symlink_to(
        tmp_path / "out_batch.json"
    )
    r_sym_rep = CliRunner().invoke(
        cli,
        [
            "--project",
            str(project),
            "differentiation",
            "report",
            "kras",
            "--concept",
            "IC-1",
        ],
    )
    assert r_sym_rep.exit_code == 9
    assert not (tmp_path / "out_batch.json").exists()

    outside_out = tmp_path / "ext_out"
    r_ext_out = CliRunner().invoke(
        cli,
        [
            "--project",
            str(project),
            "patent",
            "analyze",
            "kras",
            "--out",
            str(outside_out),
        ],
    )
    assert r_ext_out.exit_code == 9
    assert not outside_out.exists()


def test_differentiation_assess_validates_and_sanitizes_declared_query(
    project: Path,
) -> None:
    ip_dir = project / "raw" / "ip"
    ip_dir.mkdir(parents=True)
    art = ip_dir / "cdk4.patent-epo-ops.artifact.json"
    for bad_query in ("not-a-dict", {"declared_query": 123}):
        art.write_text(
            json.dumps(
                {
                    "schema": "oase.patent.v1",
                    "patents": [],
                    "summary": {},
                    "query": bad_query,
                }
            ),
            encoding="utf-8",
        )
        r_bad = CliRunner().invoke(
            cli,
            [
                "--project",
                str(project),
                "differentiation",
                "assess",
                "cdk4",
                "--source",
                "epo-ops",
            ],
        )
        assert r_bad.exit_code == SchemaError.exit_code

    art.write_text(
        json.dumps(
            {
                "schema": "oase.patent.v1",
                "patents": [],
                "summary": {},
                "query": {"declared_query": 'ti="CDK4"\x1b[2J\r\n'},
            }
        ),
        encoding="utf-8",
    )
    r_ok = CliRunner().invoke(
        cli,
        [
            "--project",
            str(project),
            "differentiation",
            "assess",
            "cdk4",
            "--source",
            "epo-ops",
        ],
    )
    assert r_ok.exit_code == 0, r_ok.output
    saved = json.loads(
        (ip_dir / "cdk4.differentiation-epo-ops.json").read_text("utf-8")
    )
    scope = saved["search_metadata"]["search_scope"]
    assert 'ti="CDK4"' in scope and "\x1b" not in scope and "\r" not in scope


def test_real_http_request_integration() -> None:
    page1_bytes = _ops_page(1, 100, 120).content
    tok_bytes = _token_response().content

    def fake_requests(method: str, url: str, **kwargs: Any) -> _Response:
        assert kwargs["allow_redirects"] is False
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            assert kwargs["auth"] == (TEST_KEY, TEST_SECRET)
            return _Response(200, tok_bytes)
        if kwargs["params"]["Range"] == "1-100":
            return _Response(200, page1_bytes)
        raise ConnectionError(f"boom Bearer {TEST_TOKEN}")

    dq = epo_ops.build_declared_query("KRAS")
    with _mock_real_http(fake_requests):
        res = epo_ops.fetch_epo_ops(dq)
    assert len(res.patents) == 100
    assert res.fetch_faults == [{"range": "101-120", "status": None, "retried": True}]


def test_missing_total_result_count_and_no_raw_cause_chain() -> None:
    missing_total = {
        "ops:world-patent-data": {
            "ops:biblio-search": {
                "ops:search-result": {
                    "exchange-documents": {"exchange-document": _exchange_doc(1)}
                }
            }
        }
    }
    with pytest.raises(SchemaError, match="missing @total-result-count"):
        epo_ops._extract_page_documents(missing_total)

    bad_total = {
        "ops:world-patent-data": {
            "ops:biblio-search": {"@total-result-count": f"bad-{TEST_SECRET}"}
        }
    }
    with pytest.raises(SchemaError) as exc_bad:
        epo_ops._extract_page_documents(bad_total)
    assert exc_bad.value.__cause__ is None
    assert exc_bad.value.detail == "str"
    assert TEST_SECRET not in exc_bad.value.render()

    def bad_json_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(200, f"{{not-json {TEST_TOKEN}")

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=bad_json_request),
        pytest.raises(SchemaError) as exc_json,
    ):
        epo_ops.fetch_epo_ops(dq)
    assert exc_json.value.__cause__ is None
    assert TEST_TOKEN not in exc_json.value.render()


@pytest.mark.parametrize(
    "msg",
    [
        "token deprecated",
        "cannot generate access",
        "corporate policy denied",
        "federated login required",
        "account migrated",
    ],
)
def test_403_unrelated_rate_substring_stays_credential_error(msg: str) -> None:
    def fake_request(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _token_response()
        return _Response(403, {"fault": {"code": "403", "message": msg}})

    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.dict(os.environ, TEST_ENV, clear=True),
        mock.patch("oase.core.epo_ops.http.request", side_effect=fake_request),
        pytest.raises(CredentialError),
    ):
        epo_ops.fetch_epo_ops(dq)


def test_bare_secret_straddling_500_cutoff_is_scrubbed_via_real_http() -> None:
    tok_bytes = _token_response().content
    body = (("x" * 490) + TEST_TOKEN + " end").encode("utf-8")

    def fake_requests(method: str, url: str, **kwargs: Any) -> _Response:
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            return _Response(200, tok_bytes)
        return _Response(500, body)

    dq = epo_ops.build_declared_query("KRAS")
    with _mock_real_http(fake_requests), pytest.raises(EndpointUnavailable) as exc_info:
        epo_ops.fetch_epo_ops(dq)
    assert TEST_TOKEN[:12] not in exc_info.value.render()


# ---------------------------------------------------------------------------
# Edge cases: bounds, JSON strictness, throttling, sanitization & pagination
# ---------------------------------------------------------------------------


def test_bucket_qps_overflow_unicode_and_yellow_floor() -> None:
    qps_big, is_black = epo_ops.bucket_qps(
        f"idle (search=green:{'9' * 400})", "search", 0.5
    )
    assert qps_big == 0.5 and not is_black
    assert epo_ops.bucket_qps("idle (search=green:\u0669\u0669)", "search", 0.5) == (
        0.5,
        False,
    )
    qps_y, is_black_y = epo_ops.bucket_qps("idle (search=yellow:1)", "search", 1.0)
    assert qps_y == pytest.approx(epo_ops._MIN_RED_QPS)
    assert not is_black_y


def test_parse_fault_prefers_errorcode_over_numeric_code_and_handles_deep_json() -> (
    None
):
    deep_n = max(sys.getrecursionlimit() + 500, 20_000)
    deep = (b'{"a":' * deep_n) + b"1" + (b"}" * deep_n)
    assert epo_ops.parse_fault(deep) == ("", "")

    assert epo_ops.parse_fault(
        json.dumps(
            {
                "fault": {
                    "code": "401",
                    "detail": {"errorcode": "oauth.v2.InvalidAccessToken"},
                    "message": "Unauthorized",
                }
            }
        ).encode()
    ) == ("oauth.v2.InvalidAccessToken", "Unauthorized")
    assert epo_ops.parse_fault(
        b"<fault><code>403</code><detail>"
        b"<errorcode>policies.ratelimit.QuotaViolation</errorcode>"
        b"</detail><message>Forbidden</message></fault>"
    ) == ("policies.ratelimit.QuotaViolation", "Forbidden")
    assert epo_ops.parse_fault(
        json.dumps(
            {
                "fault": {
                    "code": "SERVER.EntityNotFound",
                    "detail": {"errorcode": "ignored"},
                }
            }
        ).encode()
    ) == ("SERVER.EntityNotFound", "")


def test_rejects_non_rfc8259_json_constants_and_float_totals() -> None:
    for bad_total in (1.9, float("inf")):
        with pytest.raises(SchemaError):
            epo_ops._extract_page_documents(
                {
                    "ops:world-patent-data": {
                        "ops:biblio-search": {"@total-result-count": bad_total}
                    }
                }
            )
    dq = epo_ops.build_declared_query("KRAS")
    with (
        _mock_ops_http(
            [
                _token_response(),
                _Response(
                    200,
                    b'{"ops:world-patent-data":{"ops:biblio-search":{"@total-result-count":Infinity}}}',
                ),
            ]
        ),
        pytest.raises(SchemaError),
    ):
        epo_ops.fetch_epo_ops(dq)


def test_token_length_cap_huge_ttl_and_single_refresh_on_short_ttl() -> None:
    dq = epo_ops.build_declared_query("KRAS")
    with (
        _mock_ops_http([_token_response(token="a" * 8193)]),
        pytest.raises(SchemaError),
    ):
        epo_ops.fetch_epo_ops(dq)

    huge_ttl_resp = _Response(
        200,
        b'{"access_token":"'
        + TEST_TOKEN.encode()
        + b'","expires_in":'
        + (b"9" * 400)
        + b"}",
    )
    with _mock_ops_http([huge_ttl_resp, _ops_page(1, 1, 1)]):
        assert epo_ops.fetch_epo_ops(dq).total_results == 1

    tok_calls = 0
    search_calls = 0

    def short_ttl_retry(method: str, url: str, **kwargs: Any) -> _Response:
        nonlocal tok_calls, search_calls
        if url == epo_ops.EPO_OPS_TOKEN_URL:
            tok_calls += 1
            return _token_response(token=f"{TEST_TOKEN}-{tok_calls}", expires_in=1)
        search_calls += 1
        if search_calls == 1:
            return _Response(400, {"fault": {"code": "invalid_access_token"}})
        return _ops_page(1, 1, 1)

    with _mock_ops_http(short_ttl_retry):
        assert epo_ops.fetch_epo_ops(dq).total_results == 1
    assert tok_calls == 2 and search_calls == 2


def test_mid_run_token_refresh_403_and_blank_rejection_reason() -> None:
    dq = epo_ops.build_declared_query("KRAS")
    with _mock_ops_http(
        [
            _token_response(expires_in=1),
            _ops_page(1, 100, 120),
            _Response(
                403,
                {"fault": {"code": "CLIENT.QuotaExceeded"}},
                headers={"X-Rejection-Reason": "Overload"},
            ),
        ]
    ):
        res = epo_ops.fetch_epo_ops(dq)
    assert res.fetch_faults == [
        {"range": "101-120", "status": 403, "retried": False, "reason": "Overload"}
    ]

    assert "reason=" not in epo_ops._quota_detail(
        {
            "X-Rejection-Reason": " \x1b\t ",
            "X-IndividualQuotaPerHour-Used": "\x1b\r\n",
        },
        "CLIENT.Quota",
        "limit",
    )
    assert "X-IndividualQuotaPerHour-Used=" not in epo_ops._quota_detail(
        {"X-IndividualQuotaPerHour-Used": "\x1b\r\n"}, "CLIENT.Quota", "limit"
    )
    assert not epo_ops._is_quota_or_throttle("", "", "\x1b\r\n  ", False)
    for bad_total in ("\u0669" * 4000, "1_000", "9" * 40, -1, 1 << 65, -(1 << 500)):
        with pytest.raises(SchemaError) as exc_info:
            epo_ops._extract_page_documents(
                {
                    "ops:world-patent-data": {
                        "ops:biblio-search": {"@total-result-count": bad_total}
                    }
                }
            )
        assert len(exc_info.value.detail or "") <= 64
    with _mock_ops_http(
        [
            _token_response(),
            _ops_page(1, 100, 120),
            _Response(
                403,
                {"fault": {"code": "CLIENT.QuotaExceeded"}},
                headers={"X-Rejection-Reason": "\x1b\r\n  "},
            ),
        ]
    ):
        res_blank = epo_ops.fetch_epo_ops(dq)
    assert res_blank.fetch_faults == [
        {
            "range": "101-120",
            "status": 403,
            "retried": False,
            "reason": "CLIENT.QuotaExceeded",
        }
    ]


def test_list_shaped_exchange_documents_and_raw_page_assembly() -> None:
    list_payload = {
        "ops:world-patent-data": {
            "ops:biblio-search": {
                "@total-result-count": "2",
                "ops:search-result": {
                    "exchange-documents": [
                        {"exchange-document": _exchange_doc(1)},
                        {"exchange-document": _exchange_doc(2)},
                    ]
                },
            }
        }
    }
    total, docs = epo_ops._extract_page_documents(list_payload)
    assert total == 2 and len(docs) == 2

    pages = [b'{"a":1}', b'{"b":2}']
    combined = epo_ops._combine_raw_pages(pages)
    assert combined == b'{"pages":[{"a":1},{"b":2}],"total_pages":2}'
    assert pages == []


def test_total_raw_bytes_cap_page2_faults_and_empty_page2() -> None:
    dq = epo_ops.build_declared_query("KRAS")
    with (
        mock.patch.object(epo_ops, "_MAX_TOTAL_RAW_BYTES", 10),
        _mock_ops_http([_token_response(), _ops_page(1, 1, 1)]),
        pytest.raises(EndpointError),
    ):
        epo_ops.fetch_epo_ops(dq)

    page1 = _ops_page(1, 100, 120)
    with (
        mock.patch.object(epo_ops, "_MAX_TOTAL_RAW_BYTES", len(page1.content.strip())),
        _mock_ops_http([_token_response(), page1, _ops_page(101, 20, 120)]),
    ):
        res_cap = epo_ops.fetch_epo_ops(dq)
    assert res_cap.fetch_faults == [
        {
            "range": "101-120",
            "status": None,
            "retried": False,
            "reason": "response_size_limit_exceeded",
        }
    ]
    assert res_cap.complete is False

    for status_code, fault_code in ((400, "CLIENT.BadRange"), (413, "CLIENT.TooLarge")):
        with _mock_ops_http(
            [
                _token_response(),
                _ops_page(1, 100, 120),
                _Response(status_code, {"fault": {"code": fault_code}}),
            ]
        ):
            res_err = epo_ops.fetch_epo_ops(dq)
        assert res_err.fetch_faults == [
            {
                "range": "101-120",
                "status": status_code,
                "retried": False,
                "code": fault_code,
            }
        ]
        assert res_err.complete is False

    empty_page2 = _Response(
        200,
        {
            "ops:world-patent-data": {
                "ops:biblio-search": {
                    "@total-result-count": "120",
                    "ops:search-result": {},
                }
            }
        },
    )
    with _mock_ops_http([_token_response(), _ops_page(1, 100, 120), empty_page2]):
        res_empty = epo_ops.fetch_epo_ops(dq)
    assert len(res_empty.patents) == 100 and res_empty.complete is False


def test_control_chars_stripped_in_extracted_doc_and_fault_descriptor() -> None:
    dirty_doc: dict[str, Any] = {
        "@lang": "\x1b\x07",
        "@country": "WO\x1b",
        "@doc-number": "123",
        "@kind": "A1",
        "bibliographic-data": {
            "publication-reference": {
                "document-id": {
                    "@document-id-type": "epodoc",
                    "doc-number": {"$": "WO\x1b[31m2024\r\nA1"},
                    "date": {"$": "2024\x0001"},
                }
            },
            "application-reference": {"document-id": {"date": {"$": "2023\x9b02"}}},
            "priority-claims": {
                "priority-claim": [
                    {"document-id": {"date": {"$": "\x012025"}}},
                    {"document-id": {"date": {"$": "2022\x1b"}}},
                ]
            },
            "invention-title": [{"@lang": "en\x07", "$": "Bad\x1b[2JTitle\x9d"}],
            "parties": {
                "applicants": {
                    "applicant": [
                        {
                            "@data-format": "epodoc",
                            "applicant-name": {"name": {"$": "\x1b\x00\x9f"}},
                        },
                        {
                            "@data-format": "original",
                            "applicant-name": {"name": {"$": "\x1b]\u682a\x07"}},
                        },
                    ]
                }
            },
        },
        "abstract": {"p": {"$": "Line1\x1bLine2"}},
    }
    extracted = epo_ops.extract_exchange_document(dirty_doc)
    for val in extracted.values():
        assert isinstance(val, str) and not http.CONTROL_RE.search(val)
    assert extracted["priority_date"] == "2022"
    assert extracted["assignee"] == "]\u682a"
    assert extracted["language"] == "en"
    assert patent.assignee_label({"assignee": "\x1b]\u682a\x07"}) == "]\u682a"
    assert patent.assignee_label({"assignee": "\x1b\x00"}) == "Unknown"
    assert (
        patent.assignee_label({"assignee_canonical": "\x1b", "assignee": "Pfizer"})
        == "Pfizer"
    )
    assert patent.assignee_label({"assignee": 12345}) == "Unknown"
    long_label = patent.assignee_label({"assignee": "A" * 500})
    assert len(long_label) == patent._MAX_ASSIGNEE_CHARS and long_label.endswith("...")

    assert patent._fault_descriptor({"fetch_faults": "not-a-list"}) is None
    assert patent._fault_descriptor({"fetch_faults": ["bad", 1]}) is None
    noun, labels = patent._fault_descriptor(
        {"fetch_faults": ["bad", {"range": "101\x1b[31m-200\x9b"}]}
    ) or ("", "")
    assert noun == "range(s)" and "\x1b" not in labels and "\x9b" not in labels
    _, many_labels = patent._fault_descriptor(
        {"fetch_faults": [{"page": i} for i in range(40)]}
    ) or ("", "")
    assert "(+15 more)" in many_labels
    _, long_fault = patent._fault_descriptor(
        {"fetch_faults": [{"range": "9" * 200}]}
    ) or ("", "")
    assert len(long_fault) == patent._MAX_FAULT_LABEL_CHARS and long_fault.endswith(
        "..."
    )
    _, bool_fault = patent._fault_descriptor({"fetch_faults": [{"page": True}]}) or (
        "",
        "",
    )
    assert bool_fault == "?"
    relays = patent.coverage_relays(
        {"n_patents": "5\x1b[2J", "fetch_faults": [{"page": "2\x07"}]}
    )
    assert (
        relays
        and "\x1b" not in relays[0]["message"]
        and "\x07" not in relays[0]["message"]
        and "the ? retained" in relays[0]["message"]
    )
    relays_bool = patent.coverage_relays(
        {"n_patents": True, "fetch_faults": [{"page": 2}]}
    )
    assert "the ? retained" in relays_bool[0]["message"]


def test_query_label_trims_spaces_and_differentiation_validates_source() -> None:
    assert epo_ops.build_declared_query("  KRAS  ").term == "KRAS"
    with mock.patch.dict(os.environ, {}, clear=True):
        assert epo_ops.missing_credentials() == [
            epo_ops.CONSUMER_KEY_ENV,
            epo_ops.CONSUMER_SECRET_ENV,
        ]
    with pytest.raises(SchemaError):
        differentiation.build_assessment_records(
            {"query_term": "KRAS", "search_metadata": {"source": "../../etc/passwd"}},
            "IC-001",
        )
    with pytest.raises(SchemaError):
        differentiation.build_assessment_records(
            {"query_term": "KRAS", "search_metadata": ["bad"]}, "IC-001"
        )
    with pytest.raises(SchemaError):
        differentiation.assess_competitive_differentiation([], "KRAS", source="unknown")
