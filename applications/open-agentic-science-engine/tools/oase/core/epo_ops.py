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

"""EPO Open Patent Services (OPS) v3.2 client and query helpers.

Production pathologies encoded here (measured and reported in issue #199;
credit: @sourabhnk):

- ``Range`` stops at 2,000 results.  ``Range=1901-2000`` returns 200 and
  ``Range=2001-2100`` returns 400 ``CLIENT.InvalidQuery``.  Queries with
  ``total_results > 2000`` cannot be paged to completion, so callers record
  both ``exhaustible`` (total <= 2,000) and ``complete`` (this run reached
  the end without faults).
- Some queries deterministically return HTTP 500 on page 2 (e.g.
  ``ti="CDK4"`` / ``ti="CTLA4"`` under an oncology CPC filter).  Later-page
  5xx/429/transport failures are recorded in ``fetch_faults`` rather than
  returning a smaller result set that looks complete.
- Date windows must use ``pd within "YYYYMMDD YYYYMMDD"``; ``pd>=...``
  returns 413 ``CLIENT.FuzzyDateRanges``.  413/400 on page 1 raises
  :class:`Refusal` and never becomes "no patents".
- Zero-hit searches return HTTP 404 with fault code
  ``SERVER.EntityNotFound``.  Other 404 responses are errors, not empty
  results.
- ``X-Throttling-Control`` publishes per-bucket allowances (``search``,
  ``retrieval``, etc.) in requests per minute.  Exceeded hourly/weekly
  quotas return HTTP 403 and must never produce a result set that looks
  complete.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from xml.parsers import expat as xml_expat

from . import http
from .errors import (
    CredentialError,
    EndpointError,
    EndpointUnavailable,
    Refusal,
    SchemaError,
    UsageError,
)
from .qps import qps_for_host

EPO_OPS_HOST = "ops.epo.org"
EPO_OPS_TOKEN_URL = "https://ops.epo.org/3.2/auth/accesstoken"
EPO_OPS_SEARCH_API = (
    "https://ops.epo.org/3.2/rest-services/published-data/search/biblio"
)
EPO_OPS_PAGE_SIZE = 100
EPO_OPS_MAX_RESULTS = 2000

CONSUMER_KEY_ENV = "EPO_OPS_CONSUMER_KEY"
CONSUMER_SECRET_ENV = "EPO_OPS_CONSUMER_SECRET"
CREDENTIAL_SOURCE = "env"
ASSIGNEE_KEY_VERSION = "canonical-v1"
VALID_FIELDS = ("ti", "ta", "txt")

_CREDENTIAL_REMEDY = (
    f"verify {CONSUMER_KEY_ENV} and {CONSUMER_SECRET_ENV} at "
    "https://developers.epo.org/"
)
_QUOTA_REMEDY = (
    "wait for the EPO OPS hourly/weekly quota to reset "
    "and retry, or omit `--source epo-ops` to use Google Patents"
)

_TOKEN_REFRESH_MARGIN_SECONDS = 30.0
_DEFAULT_TOKEN_TTL_SECONDS = 1200.0
_MAX_FAULT_XML_BYTES = 16_384
_MAX_FAULT_XML_ELEMENTS = 200
_MAX_THROTTLE_HEADER_LEN = 4096
_MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
_MAX_PAGE_RESPONSE_BYTES = 15 * 1024 * 1024
_MAX_TOTAL_RAW_BYTES = 100 * 1024 * 1024
_MIN_RED_QPS = 1.0 / 60.0

_ACCESS_TOKEN_RE = re.compile(r"\A[A-Za-z0-9._~+/=-]{1,8192}\Z")
_CPC_RE = re.compile(r"\A[A-HY][0-9]{2}[A-Z](?:[0-9]{1,4}(?:/[0-9]{2,6})?)?\Z")
_DATE_RE = re.compile(r"\A(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})\Z")
_DISALLOWED_CQL_RE = re.compile(r'["\\\x00-\x1f\x7f-\x9f]')
_TRAILING_COUNTRY_RE = re.compile(r"\[[A-Z]{2}\]\Z")
_INITIALISM_RE = re.compile(r"(?<![A-Z0-9])[A-Z](?:[./][A-Z])+[./]?(?![A-Z0-9])")
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")
_NON_ALNUM_LOWER_RE = re.compile(r"[^a-z0-9]+")
_THROTTLE_HEADER_RE = re.compile(r"\A\s*([a-zA-Z]+)\s*\(([^)]*)\)\s*\Z")
_THROTTLE_BUCKET_RE = re.compile(
    r"\A([a-zA-Z0-9_-]+)\s*=\s*([a-zA-Z]+)\s*:\s*([0-9]{1,9})\Z"
)

_QUOTA_NEEDLES = ("quota", "throttl", "black", "fairuse", "overload", "ratelimit")
_APPLICANT_FORMAT_RANK = {"epodoc": 0, "original": 1}
_LEGAL_SUFFIXES = frozenset(
    {
        "INC",
        "INCORPORATED",
        "CORP",
        "CORPORATION",
        "LTD",
        "LIMITED",
        "LLC",
        "LLP",
        "LP",
        "PLC",
        "CO",
        "COMPANY",
        "AG",
        "GMBH",
        "KG",
        "KGAA",
        "SE",
        "SA",
        "SAS",
        "SARL",
        "NV",
        "BV",
        "AB",
        "AS",
        "APS",
        "OY",
        "SRL",
        "SPA",
        "KK",
        "PTE",
        "PTY",
        "HOLDINGS",
        "HOLDING",
    }
)
_MULTI_WORD_SUFFIXES: tuple[tuple[str, ...], ...] = (("KABUSHIKI", "KAISHA"),)


@dataclass(frozen=True)
class DeclaredQuery:
    """Validated, canonicalized EPO OPS query specification."""

    term: str
    field: str
    search_terms: tuple[str, ...]
    cpc: tuple[str, ...]
    from_date: str | None
    to_date: str | None
    cql: str
    query_hash: str


@dataclass(frozen=True)
class EpoOpsResult:
    """Raw and normalized output from :func:`fetch_epo_ops`."""

    raw: bytes
    patents: list[dict[str, Any]]
    total_results: int
    exhaustible: bool
    complete: bool
    fetch_faults: list[dict[str, Any]]
    declared_query: DeclaredQuery


@dataclass(frozen=True)
class _PageOutcome:
    qps: float
    is_black: bool
    response: Any = None
    fault: dict[str, Any] | None = None
    empty_result: EpoOpsResult | None = None


class _UnsafeXML(Exception):
    """Raised internally when a fault XML payload contains DTD/entities."""


def _reject_json_constant(token: str) -> Any:
    """Reject non-RFC-8259 JSON constants (``NaN``, ``Infinity``, ``-Infinity``)."""
    raise ValueError(f"unsupported JSON constant: {token}")


def _decode_strict_json(content: bytes, error_message: str) -> Any:
    """Decode UTF-8 JSON strictly (no ``NaN``/``Infinity``), raising ``SchemaError``."""
    try:
        return json.loads(content.decode("utf-8"), parse_constant=_reject_json_constant)
    except Exception as exc:
        raise SchemaError(error_message, detail=type(exc).__name__) from None


def _clean_text(value: str) -> str:
    return http.strip_control_chars(value).strip()


def _header(headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup compatible with plain dicts and requests."""
    if not headers:
        return None
    if name in headers:
        val = headers[name]
        return str(val) if val is not None else None
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v) if v is not None else None
    return None


def _as_list(value: Any) -> list[Any]:
    """Normalize EPO OPS BadgerFish JSON fields (dict or list) into a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _text(node: Any) -> str:
    """Extract trimmed text from a BadgerFish JSON scalar or ``{'$': ...}``."""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return str(node)
    if isinstance(node, dict):
        val = node.get("$")
        if isinstance(val, (str, int, float)) and not isinstance(val, bool):
            return str(val).strip()
    return ""


def _fmt_ops_date(raw: str) -> str:
    """Format an EPO OPS ``YYYYMMDD`` date as ``YYYY-MM-DD`` when valid."""
    s = raw.strip()
    if len(s) == 8 and s.isascii() and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _read_credential_pair() -> tuple[str, str]:
    return (
        (os.environ.get(CONSUMER_KEY_ENV) or "").strip(),
        (os.environ.get(CONSUMER_SECRET_ENV) or "").strip(),
    )


def missing_credentials() -> list[str]:
    """Return the names of unset EPO OPS credential environment variables."""
    key, secret = _read_credential_pair()
    return [
        name
        for name, val in ((CONSUMER_KEY_ENV, key), (CONSUMER_SECRET_ENV, secret))
        if not val
    ]


def require_credentials() -> tuple[str, str]:
    """Read EPO OPS consumer key and secret from environment variables.

    Never includes credential values in raised exceptions.
    """
    missing = missing_credentials()
    if missing:
        joined = " and ".join(missing)
        raise CredentialError(
            f"{joined} not set; the EPO OPS backend is unavailable",
            detail=f"checked {CONSUMER_KEY_ENV} and {CONSUMER_SECRET_ENV}",
            remedy=(
                "register an app at https://developers.epo.org/ and export "
                f"{CONSUMER_KEY_ENV} and {CONSUMER_SECRET_ENV}, or omit "
                "`--source epo-ops` to use Google Patents"
            ),
        )
    return _read_credential_pair()


def _parse_date(value: str, flag: str) -> datetime.date:
    """Parse ``YYYY-MM-DD`` or ``YYYYMMDD`` strictly into a date."""
    s = value.strip()
    if not _DATE_RE.match(s):
        raise UsageError(
            f"invalid date for {flag}: {value!r}",
            remedy="use YYYY-MM-DD or YYYYMMDD",
        )
    try:
        return datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise UsageError(
            f"invalid date for {flag}: {value!r}",
            detail=str(exc),
            remedy="use a valid calendar date in YYYY-MM-DD or YYYYMMDD format",
        ) from exc


def _parse_search_terms(
    label: str, search_terms: tuple[str, ...] | list[str]
) -> tuple[str, ...]:
    cleaned_terms: list[str] = []
    for raw_t in search_terms or (label,):
        if _DISALLOWED_CQL_RE.search(raw_t):
            raise UsageError(
                f"disallowed character in EPO OPS search term: {raw_t!r}",
                remedy="remove quotes, backslashes, and control characters",
            )
        cleaned = raw_t.strip()
        if not cleaned:
            raise UsageError("search term must not be empty")
        cleaned_terms.append(cleaned)
    return tuple(dict.fromkeys(cleaned_terms))


def _parse_cpc(cpc: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    cpc_set: set[str] = set()
    for entry in cpc:
        for part in entry.split(","):
            code = part.strip().upper()
            if not code:
                raise UsageError(
                    f"empty CPC code in --cpc option: {entry!r}",
                    remedy="pass valid CPC codes such as A61P35 or A61K31/00",
                )
            if not _CPC_RE.match(code):
                raise UsageError(
                    f"invalid CPC code: {part.strip()!r}",
                    remedy="pass valid CPC codes such as A61P35 or A61K31/00",
                )
            cpc_set.add(code)
    return tuple(sorted(cpc_set))


def _parse_date_window(
    from_date: str | None, to_date: str | None
) -> tuple[datetime.date | None, datetime.date | None]:
    if to_date is not None and from_date is None:
        raise UsageError(
            "--to requires --from for EPO OPS searches",
            remedy=(
                'EPO OPS requires a bounded `pd within "YYYYMMDD YYYYMMDD"` '
                "window; pass both --from and --to"
            ),
        )
    if from_date is None:
        return None, None
    start_d = _parse_date(from_date, "--from")
    end_d = (
        _parse_date(to_date, "--to")
        if to_date is not None
        else datetime.datetime.now(datetime.timezone.utc).date()
    )
    if start_d > end_d:
        raise UsageError(
            f"--from ({start_d.isoformat()}) must be on or before "
            f"--to ({end_d.isoformat()})"
        )
    return start_d, end_d


def _or_group(field: str, values: tuple[str, ...]) -> str:
    clauses = [f'{field}="{v}"' for v in values]
    return clauses[0] if len(clauses) == 1 else "(" + " OR ".join(clauses) + ")"


def build_declared_query(
    term: str,
    *,
    field: str = "ti",
    cpc: tuple[str, ...] | list[str] = (),
    from_date: str | None = None,
    to_date: str | None = None,
    search_terms: tuple[str, ...] | list[str] = (),
) -> DeclaredQuery:
    """Validate inputs and produce a canonical EPO OPS CQL query and SHA-256."""
    if http.CONTROL_RE.search(term):
        raise UsageError(
            f"disallowed control character in EPO OPS query label: {term!r}",
            remedy="remove control characters from QUERY",
        )
    label = term.strip()
    if not label:
        raise UsageError("QUERY must not be empty")
    if field not in VALID_FIELDS:
        raise UsageError(
            f"invalid CQL field: {field!r}",
            remedy=f"choose one of: {', '.join(VALID_FIELDS)}",
        )

    effective_terms = _parse_search_terms(label, search_terms)
    cpc_sorted = _parse_cpc(cpc)
    start_d, end_d = _parse_date_window(from_date, to_date)

    clauses = [_or_group(field, effective_terms)]
    if cpc_sorted:
        clauses.append(_or_group("cpc", cpc_sorted))
    if start_d is not None and end_d is not None:
        clauses.append(f'pd within "{start_d:%Y%m%d} {end_d:%Y%m%d}"')

    cql = " AND ".join(clauses)
    digest = hashlib.sha256(cql.encode("utf-8")).hexdigest()
    return DeclaredQuery(
        term=label,
        field=field,
        search_terms=effective_terms,
        cpc=cpc_sorted,
        from_date=start_d.isoformat() if start_d else None,
        to_date=end_d.isoformat() if end_d else None,
        cql=cql,
        query_hash=f"sha256:{digest}",
    )


def parse_throttling_control(
    header: str | None,
) -> tuple[str | None, dict[str, tuple[str, int]]]:
    """Parse ``X-Throttling-Control`` into ``(state, {bucket: (color, rpm)})``."""
    if not header or len(header) > _MAX_THROTTLE_HEADER_LEN:
        return None, {}
    match = _THROTTLE_HEADER_RE.match(header)
    if not match:
        return None, {}
    state = match.group(1).lower()
    buckets: dict[str, tuple[str, int]] = {}
    for item in match.group(2).split(","):
        b_match = _THROTTLE_BUCKET_RE.match(item.strip())
        if b_match:
            buckets[b_match.group(1).lower()] = (
                b_match.group(2).lower(),
                int(b_match.group(3)),
            )
    return state, buckets


def bucket_qps(
    header: str | None,
    bucket: str,
    base_qps: float,
    *,
    current_qps: float | None = None,
) -> tuple[float, bool]:
    """Return ``(qps, is_black)`` for *bucket*, never exceeding *base_qps*.

    When *header* is absent or omits *bucket*, preserves *current_qps* (or
    *base_qps* when omitted) so a missing header does not reset active
    backpressure.  EPO OPS reports allowances in requests per minute.
    ``yellow`` scales to half the advertised allowance (floored at 1 req/min);
    ``red`` or ``0`` drops to a 1 req/min floor.
    """
    fallback = base_qps if current_qps is None else min(base_qps, current_qps)
    _, buckets = parse_throttling_control(header)
    entry = buckets.get(bucket.lower())
    if entry is None:
        return fallback, False
    color, rpm = entry
    if color == "black":
        return min(base_qps, _MIN_RED_QPS), True
    if color == "red" or rpm <= 0:
        return min(base_qps, _MIN_RED_QPS), False
    per_sec = rpm / 60.0
    if color == "yellow":
        per_sec = max(_MIN_RED_QPS, per_sec * 0.5)
    return min(base_qps, per_sec), False


def _strip_multi_word_suffix(tokens: list[str]) -> bool:
    for suffix in _MULTI_WORD_SUFFIXES:
        n = len(suffix)
        if len(tokens) > n and tuple(tokens[-n:]) == suffix:
            del tokens[-n:]
            return True
    return False


def canonicalize_assignee(name: str) -> str:
    """Normalize an assignee name under the ``canonical-v1`` scheme.

    Folds diacritics (NFKD), uppercases, removes trailing EPO ``[CC]``
    country tags, replaces ``&`` with ``AND``, collapses punctuation to
    spaces, and iteratively strips trailing corporate-entity suffixes (while
    never emptying a name).
    """
    raw = name.strip()
    if not raw:
        return ""
    folded = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", raw)
        if unicodedata.category(ch) != "Mn"
    ).upper()
    folded = _TRAILING_COUNTRY_RE.sub("", folded.rstrip()).rstrip()
    folded = folded.replace("&", " AND ")
    folded = _INITIALISM_RE.sub(
        lambda m: m.group(0).replace(".", "").replace("/", ""), folded
    )
    normalized = _NON_ALNUM_RE.sub(" ", folded).strip()
    if not normalized:
        return ""

    tokens = normalized.split()
    stripped_any = False
    while len(tokens) > 1:
        if _strip_multi_word_suffix(tokens):
            stripped_any = True
            continue
        if tokens[-1] in _LEGAL_SUFFIXES or (stripped_any and tokens[-1] == "AND"):
            tokens.pop()
            stripped_any = True
            continue
        break
    return " ".join(tokens)


def _pick_fault_code(code: str, errcode: str) -> str:
    """Prefer a specific *errcode* over an empty or purely numeric *code*."""
    if errcode and (not code or (code.isascii() and code.isdigit())):
        return errcode
    return code


def _parse_fault_raw(raw: bytes) -> tuple[str, str]:
    """Extract raw ``(code, message)`` from a JSON or XML OPS/Apigee fault.

    Callers should classify on raw strings and scrub before attaching to
    exceptions, logs, or persisted artifacts.
    """
    stripped = raw[:_MAX_FAULT_XML_BYTES].strip()
    if stripped.startswith(b"{"):
        try:
            data = json.loads(
                stripped.decode("utf-8", errors="replace"),
                parse_constant=_reject_json_constant,
            )
        except (ValueError, RecursionError):
            return "", ""
        fault = data.get("fault") if isinstance(data.get("fault"), dict) else data
        detail = fault.get("detail") if isinstance(fault.get("detail"), dict) else {}
        errcode = _text(detail.get("errorcode")) or _text(fault.get("ErrorCode"))
        code = _pick_fault_code(_text(fault.get("code")), errcode) or _text(
            fault.get("error")
        )
        message = (
            _text(fault.get("message"))
            or _text(fault.get("faultstring"))
            or _text(fault.get("Error"))
            or _text(fault.get("error_description"))
            or _text(fault.get("description"))
            or _text(fault.get("details"))
        )
        return code, message
    if stripped.startswith(b"<"):
        return _parse_fault_xml_raw(stripped)
    return "", ""


def _parse_fault_pair(
    raw: bytes, secrets: tuple[str, ...]
) -> tuple[str, str, str, str]:
    """Return ``(raw_code, raw_message, scrubbed_code, scrubbed_message)``."""
    raw_code, raw_msg = _parse_fault_raw(raw)
    return (
        raw_code,
        raw_msg,
        http.scrub_bounded(raw_code, secrets=secrets, limit=120),
        http.scrub_bounded(raw_msg, secrets=secrets, limit=300),
    )


def parse_fault(raw: bytes, secrets: tuple[str, ...] = ()) -> tuple[str, str]:
    """Extract sanitized ``(code, message)`` from a JSON or XML OPS fault."""
    _, _, code, message = _parse_fault_pair(raw, secrets)
    return code, message


def _parse_fault_xml_raw(raw: bytes) -> tuple[str, str]:
    """Parse an EPO OPS XML ``<fault>`` with DTD/entity expansion disabled."""
    code_parts: list[str] = []
    errcode_parts: list[str] = []
    msg_parts: list[str] = []
    detail_parts: list[str] = []
    stack: list[str] = []
    elements = 0

    def _forbid(*_args: Any) -> Any:
        raise _UnsafeXML()

    def _start(name: str, _attrs: dict[str, str]) -> None:
        nonlocal elements
        elements += 1
        if elements > _MAX_FAULT_XML_ELEMENTS:
            raise _UnsafeXML()
        stack.append(name.rsplit(" ", 1)[-1].lower())

    def _end(_name: str) -> None:
        if stack:
            stack.pop()

    def _chars(data: str) -> None:
        if not stack:
            return
        tag = stack[-1]
        if tag == "code":
            code_parts.append(data)
        elif tag == "errorcode":
            errcode_parts.append(data)
        elif tag in ("message", "faultstring"):
            msg_parts.append(data)
        elif tag in ("details", "description"):
            detail_parts.append(data)

    parser = xml_expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    parser.SetParamEntityParsing(xml_expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _forbid
    parser.AttlistDeclHandler = _forbid
    parser.ElementDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid
    parser.NotationDeclHandler = _forbid
    parser.StartElementHandler = _start
    parser.EndElementHandler = _end
    parser.CharacterDataHandler = _chars
    try:
        parser.Parse(raw, True)
    except (_UnsafeXML, xml_expat.ExpatError):
        return "", ""

    code = _pick_fault_code("".join(code_parts).strip(), "".join(errcode_parts).strip())
    message = "".join(msg_parts).strip() or "".join(detail_parts).strip()
    return code, message


def _format_fault_detail(code: str, message: str) -> str | None:
    return f"{code}: {message}".strip(": ") or None


def _fault_entry(
    range_str: str,
    status: int | None,
    *,
    retried: bool = False,
    code: str = "",
    reason: str = "",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "range": range_str,
        "status": status,
        "retried": retried,
    }
    if code:
        entry["code"] = code
    if reason:
        entry["reason"] = reason
    return entry


def _quota_exceeded_error(
    headers: Any, code: str, message: str, secrets: tuple[str, ...]
) -> EndpointUnavailable:
    return EndpointUnavailable(
        "EPO OPS quota or throttling limit exceeded",
        detail=_quota_detail(headers, code, message, secrets),
        remedy=_QUOTA_REMEDY,
        status_code=403,
    )


class _TokenProvider:
    """In-memory OAuth2 client-credentials token cache for one invocation."""

    def __init__(self, key: str, secret: str) -> None:
        try:
            raw_pair = f"{key}:{secret}".encode("latin1")
        except UnicodeEncodeError:
            raise CredentialError(
                "EPO OPS credentials must contain only Latin-1 characters",
                remedy=(
                    f"check {CONSUMER_KEY_ENV} and {CONSUMER_SECRET_ENV} for "
                    "non-ASCII or stray characters"
                ),
            ) from None
        self._key = key
        self._secret = secret
        self._basic_b64 = base64.b64encode(raw_pair).decode("ascii")
        self._token: str | None = None
        self._expires_at: float = 0.0

    @property
    def secrets(self) -> tuple[str, ...]:
        items = [self._key, self._secret, self._basic_b64]
        if self._token:
            items.append(self._token)
        return tuple(items)

    def get(self, qps: float) -> str:
        if self._token and time.monotonic() < self._expires_at:
            return self._token
        return self.refresh(qps)

    def _handle_error(self, response: Any) -> None:
        raw_code, raw_msg, code, msg = _parse_fault_pair(response.content, self.secrets)
        headers = getattr(response, "headers", None)
        if response.status_code == 403:
            raw_rejection = _header(headers, "X-Rejection-Reason")
            t_state, buckets = parse_throttling_control(
                _header(headers, "X-Throttling-Control")
            )
            # Token responses can report any bucket (not only "search") as black.
            is_black = any(c == "black" for c, _ in buckets.values())
            if _is_quota_or_throttle(
                raw_code, raw_msg, raw_rejection, is_black, t_state
            ):
                raise _quota_exceeded_error(headers, code, msg, self.secrets)
        detail = f"HTTP {response.status_code}"
        if code:
            detail += f" ({code})"
        if msg:
            detail += f": {msg}"
        raise CredentialError(
            "EPO OPS rejected OAuth2 credentials",
            detail=detail,
            remedy=_CREDENTIAL_REMEDY,
        )

    def refresh(self, qps: float) -> str:
        response = http.request(
            "POST",
            EPO_OPS_TOKEN_URL,
            auth=(self._key, self._secret),
            data={"grant_type": "client_credentials"},
            headers={"Accept": "application/json"},
            qps=qps,
            timeout=30.0,
            max_attempts=3,
            max_response_bytes=_MAX_TOKEN_RESPONSE_BYTES,
            allow_redirects=False,
            tolerate_status=(400, 401, 403),
            secrets=self.secrets,
        )
        if response.status_code in (400, 401, 403):
            self._handle_error(response)
        payload = _decode_strict_json(
            response.content, "EPO OPS token endpoint did not return valid JSON"
        )
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not _ACCESS_TOKEN_RE.match(token.strip()):
            raise SchemaError(
                "EPO OPS token response did not include a valid access_token"
            )
        try:
            ttl = float(payload.get("expires_in", _DEFAULT_TOKEN_TTL_SECONDS))
        except (TypeError, ValueError, OverflowError):
            ttl = _DEFAULT_TOKEN_TTL_SECONDS
        if not math.isfinite(ttl) or ttl < 0:
            ttl = _DEFAULT_TOKEN_TTL_SECONDS
        self._token = token.strip()
        self._expires_at = time.monotonic() + max(
            0.0, ttl - _TOKEN_REFRESH_MARGIN_SECONDS
        )
        return self._token


def _is_expired_token(status: int, code: str, message: str) -> bool:
    if status not in (400, 401, 403):
        return False
    compact = _NON_ALNUM_LOWER_RE.sub("", f"{code} {message}".lower())
    return any(
        needle in compact for needle in ("invalidaccesstoken", "accesstokenexpired")
    )


def _is_quota_or_throttle(
    code: str,
    message: str,
    rejection_reason: str | None,
    is_black: bool,
    throttle_state: str | None = None,
) -> bool:
    if is_black or throttle_state in ("overloaded", "black"):
        return True
    if rejection_reason and _clean_text(rejection_reason):
        return True
    compact = _NON_ALNUM_LOWER_RE.sub("", f"{code} {message}".lower())
    return any(needle in compact for needle in _QUOTA_NEEDLES)


def _quota_detail(
    headers: Any, code: str, message: str, secrets: tuple[str, ...] = ()
) -> str:
    parts: list[str] = []
    reason = _header(headers, "X-Rejection-Reason")
    if reason:
        safe_reason = http.scrub_bounded(reason, secrets=secrets, limit=120).strip()
        if safe_reason:
            parts.append(f"reason={safe_reason}")
    if code:
        parts.append(f"code={code}")
    for hdr in ("X-IndividualQuotaPerHour-Used", "X-RegisteredQuotaPerWeek-Used"):
        val = _header(headers, hdr)
        if val:
            safe_val = http.scrub_bounded(val, secrets=secrets, limit=64).strip()
            if safe_val:
                parts.append(f"{hdr}={safe_val}")
    if message:
        parts.append(message)
    return "; ".join(parts) or "HTTP 403"


def _pick_preferred(
    items: list[Any], attr: str, preferred: str
) -> dict[str, Any] | None:
    dicts = [item for item in items if isinstance(item, dict)]
    for item in dicts:
        if str(item.get(attr) or "").lower() == preferred:
            return item
    return dicts[0] if dicts else None


def _pick_first_date(doc_ids: list[Any]) -> str:
    dicts = [d for d in doc_ids if isinstance(d, dict)]
    ordered = sorted(
        dicts,
        key=lambda d: (
            0 if str(d.get("@document-id-type") or "").lower() == "docdb" else 1
        ),
    )
    for d in ordered:
        raw = _text(d.get("date"))
        if raw:
            return _fmt_ops_date(raw)
    return ""


def _extract_pub_number(doc: dict[str, Any], pub_ids: list[Any]) -> str:
    pub_id = _pick_preferred(pub_ids, "@document-id-type", "docdb")
    if pub_id is not None:
        if str(pub_id.get("@document-id-type") or "").lower() == "epodoc":
            raw = _text(pub_id.get("doc-number"))
        else:
            raw = (
                f"{_text(pub_id.get('country'))}"
                f"{_text(pub_id.get('doc-number'))}"
                f"{_text(pub_id.get('kind'))}"
            )
        cleaned = _clean_text(raw)
        if cleaned:
            return cleaned
    return _clean_text(
        f"{str(doc.get('@country') or '').strip()}"
        f"{str(doc.get('@doc-number') or '').strip()}"
        f"{str(doc.get('@kind') or '').strip()}"
    )


def _extract_priority_date(biblio: dict[str, Any], filing_date: str) -> str:
    prio_claims = biblio.get("priority-claims")
    if not isinstance(prio_claims, dict):
        return filing_date
    prio_dates = [
        d
        for claim in _as_list(prio_claims.get("priority-claim"))
        if isinstance(claim, dict)
        and (d := _clean_text(_pick_first_date(_as_list(claim.get("document-id")))))
    ]
    # Direct/first filings omit <priority-claims>; their effective priority
    # date is their filing date (matching Google Patents and downstream recency).
    return min(prio_dates) if prio_dates else filing_date


def _extract_assignee(biblio: dict[str, Any]) -> str:
    parties = biblio.get("parties")
    applicants_wrap = parties.get("applicants") if isinstance(parties, dict) else None
    if not isinstance(applicants_wrap, dict):
        return ""
    applicants = [
        a for a in _as_list(applicants_wrap.get("applicant")) if isinstance(a, dict)
    ]
    applicants.sort(
        key=lambda a: _APPLICANT_FORMAT_RANK.get(
            str(a.get("@data-format") or "").lower(), 2
        )
    )
    for app in applicants:
        name_wrap = app.get("applicant-name")
        raw_name = _clean_text(
            _text(name_wrap.get("name"))
            if isinstance(name_wrap, dict)
            else _text(name_wrap)
        )
        if raw_name:
            return raw_name
    return ""


def extract_exchange_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract one ``oase.patent.v1`` record from an OPS ``exchange-document``."""
    biblio = doc.get("bibliographic-data")
    if not isinstance(biblio, dict):
        biblio = {}

    pub_ref = biblio.get("publication-reference")
    pub_ids = _as_list(pub_ref.get("document-id")) if isinstance(pub_ref, dict) else []
    app_ref = biblio.get("application-reference")
    app_ids = _as_list(app_ref.get("document-id")) if isinstance(app_ref, dict) else []

    filing_date = _clean_text(_pick_first_date(app_ids))
    title_node = _pick_preferred(_as_list(biblio.get("invention-title")), "@lang", "en")
    title = _clean_text(_text(title_node)) if title_node is not None else ""
    title_lang = _clean_text(str(title_node.get("@lang") or "")) if title_node else ""

    ab_node = _pick_preferred(_as_list(doc.get("abstract")), "@lang", "en")
    snippet = ""
    if ab_node is not None:
        paragraphs = [_clean_text(_text(p)) for p in _as_list(ab_node.get("p"))]
        snippet = " ".join(p for p in paragraphs if p) or _clean_text(_text(ab_node))

    assignee = _extract_assignee(biblio)
    return {
        "publication_number": _extract_pub_number(doc, pub_ids),
        "title": title,
        "snippet": snippet,
        "assignee": assignee,
        "assignee_canonical": canonicalize_assignee(assignee),
        "priority_date": _extract_priority_date(biblio, filing_date),
        "filing_date": filing_date,
        "publication_date": _clean_text(_pick_first_date(pub_ids)),
        "language": _clean_text(str(doc.get("@lang") or "")) or title_lang,
    }


def _unavailable_fault(
    range_str: str, exc: EndpointUnavailable, secrets: tuple[str, ...]
) -> dict[str, Any]:
    """Build a ``fetch_faults`` entry from an :class:`EndpointUnavailable` error."""
    retried = exc.status_code is None or exc.status_code in http.RETRY_STATUS
    reason = ""
    if exc.status_code == 403:
        reason = http.scrub_bounded(exc.detail or "", secrets=secrets, limit=120)
        if reason.startswith("reason="):
            reason = reason[len("reason=") :].split(";", 1)[0].strip()
        reason = reason or "quota_exceeded"
    return _fault_entry(range_str, exc.status_code, retried=retried, reason=reason)


def _extract_page_documents(payload: Any) -> tuple[int, list[dict[str, Any]]]:
    """Return ``(total_results, exchange_documents)`` from an OPS search payload."""
    if not isinstance(payload, dict):
        raise SchemaError("EPO OPS search response is not a JSON object")
    world = payload.get("ops:world-patent-data")
    if not isinstance(world, dict):
        raise SchemaError("EPO OPS search response missing ops:world-patent-data")
    biblio_search = world.get("ops:biblio-search")
    if not isinstance(biblio_search, dict):
        raise SchemaError("EPO OPS search response missing ops:biblio-search")

    raw_total = biblio_search.get("@total-result-count")
    if raw_total is None:
        raise SchemaError("EPO OPS search response missing @total-result-count")
    if isinstance(raw_total, int) and not isinstance(raw_total, bool):
        total_results = raw_total
    elif isinstance(raw_total, str):
        stripped = raw_total.strip()
        digits = stripped[1:] if stripped.startswith("-") else stripped
        if (
            not (digits.isascii() and digits.isdigit())
            or len(digits.lstrip("0") or "0") > 20
        ):
            raise SchemaError(
                "EPO OPS search response has invalid @total-result-count",
                detail=type(raw_total).__name__,
            )
        total_results = int(stripped)
    else:
        raise SchemaError(
            "EPO OPS search response has invalid @total-result-count",
            detail=type(raw_total).__name__,
        )
    if total_results < 0:
        raise SchemaError(
            "EPO OPS search response has negative @total-result-count",
            detail="negative integer",
        )
    if total_results.bit_length() > 64:
        raise SchemaError(
            "EPO OPS search response has invalid @total-result-count",
            detail="exceeds 64-bit unsigned range",
        )

    search_result = biblio_search.get("ops:search-result")
    docs: list[dict[str, Any]] = []
    if isinstance(search_result, dict):
        for container in _as_list(search_result.get("exchange-documents")):
            if isinstance(container, dict):
                docs.extend(
                    d
                    for d in _as_list(container.get("exchange-document"))
                    if isinstance(d, dict)
                )
    return total_results, docs


def _fetch_search_page(
    dq: DeclaredQuery,
    range_str: str,
    tokens: _TokenProvider,
    qps: float,
    base_qps: float,
    *,
    is_first_page: bool,
) -> _PageOutcome:
    """Fetch one search page with at most one expired-token refresh retry."""
    refreshed = False
    is_black = False
    token: str | None = None

    while True:
        try:
            if token is None:
                token = tokens.get(qps)
            response = http.request(
                "GET",
                EPO_OPS_SEARCH_API,
                params={"q": dq.cql, "Range": range_str},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                qps=qps,
                timeout=60.0,
                max_attempts=3,
                max_response_bytes=_MAX_PAGE_RESPONSE_BYTES,
                allow_redirects=False,
                tolerate_status=(400, 401, 403, 404, 413),
                secrets=tokens.secrets,
            )
            headers = getattr(response, "headers", None)
            throttle_hdr = _header(headers, "X-Throttling-Control")
            qps, is_black = bucket_qps(
                throttle_hdr, "search", base_qps, current_qps=qps
            )

            status = response.status_code
            if status == 200:
                return _PageOutcome(qps=qps, is_black=is_black, response=response)

            secrets = tokens.secrets
            raw_code, raw_msg, code, message = _parse_fault_pair(
                response.content, secrets
            )
            if _is_expired_token(status, raw_code, raw_msg):
                if not refreshed:
                    token = tokens.refresh(qps)
                    refreshed = True
                    continue
                raise CredentialError(
                    f"EPO OPS rejected refreshed access token (HTTP {status})",
                    detail=_format_fault_detail(code, message),
                    remedy=_CREDENTIAL_REMEDY,
                )
        except EndpointUnavailable as exc:
            if is_first_page:
                raise
            return _PageOutcome(
                qps=qps,
                is_black=is_black,
                fault=_unavailable_fault(range_str, exc, tokens.secrets),
            )

        if status == 404 and is_first_page and raw_code == "SERVER.EntityNotFound":
            empty_raw = json.dumps(
                {
                    "pages": [],
                    "total_pages": 0,
                    "fault": {"status": 404, "code": code, "message": message},
                },
                indent=2,
            ).encode("utf-8")
            return _PageOutcome(
                qps=qps,
                is_black=is_black,
                empty_result=EpoOpsResult(
                    raw=empty_raw,
                    patents=[],
                    total_results=0,
                    exhaustible=True,
                    complete=True,
                    fetch_faults=[],
                    declared_query=dq,
                ),
            )

        if status == 404:
            if is_first_page:
                raise EndpointError(
                    f"EPO OPS returned HTTP 404 for range {range_str}",
                    detail=_format_fault_detail(code, message),
                    remedy=(
                        "check the endpoint and query; only "
                        "SERVER.EntityNotFound means zero hits"
                    ),
                )
            return _PageOutcome(
                qps=qps,
                is_black=is_black,
                fault=_fault_entry(range_str, 404, code=code),
            )

        if status in (401, 403):
            raw_rejection = _header(headers, "X-Rejection-Reason")
            throttle_state = (
                parse_throttling_control(throttle_hdr)[0] if status == 403 else None
            )
            if status == 403 and _is_quota_or_throttle(
                raw_code, raw_msg, raw_rejection, is_black, throttle_state
            ):
                if is_first_page:
                    raise _quota_exceeded_error(headers, code, message, secrets)
                scrubbed_reason = (
                    http.scrub_bounded(
                        raw_rejection, secrets=secrets, limit=120
                    ).strip()
                    if raw_rejection
                    else ""
                )
                return _PageOutcome(
                    qps=qps,
                    is_black=is_black,
                    fault=_fault_entry(
                        range_str,
                        403,
                        reason=scrubbed_reason or code or "quota_exceeded",
                    ),
                )
            raise CredentialError(
                f"EPO OPS rejected authentication (HTTP {status})",
                detail=_format_fault_detail(code, message),
                remedy=_CREDENTIAL_REMEDY,
            )

        # 400 (e.g. CLIENT.InvalidQuery) or 413 (e.g. CLIENT.FuzzyDateRanges).
        if is_first_page:
            raise Refusal(
                f"EPO OPS rejected query (HTTP {status}: {code or 'invalid query'})",
                detail=message or None,
                remedy=(
                    "narrow the query, adjust --cpc, or bound the date window "
                    "with --from and --to"
                ),
            )
        return _PageOutcome(
            qps=qps,
            is_black=is_black,
            fault=_fault_entry(range_str, status, code=code),
        )


def _combine_raw_pages(raw_pages: list[bytes]) -> bytes:
    """Join validated UTF-8 JSON pages directly with a single output allocation."""
    if len(raw_pages) == 1:
        return raw_pages[0]
    parts: list[bytes] = [b'{"pages":[']
    for idx, page in enumerate(raw_pages):
        if idx:
            parts.append(b",")
        parts.append(page)
    parts.append(f'],"total_pages":{len(raw_pages)}}}'.encode("ascii"))
    raw = b"".join(parts)
    raw_pages.clear()
    return raw


def fetch_epo_ops(dq: DeclaredQuery) -> EpoOpsResult:
    """Execute *dq* against EPO OPS v3.2, paging up to ``EPO_OPS_MAX_RESULTS``."""
    key, secret = require_credentials()
    base_qps = qps_for_host(EPO_OPS_HOST)
    qps = base_qps
    tokens = _TokenProvider(key, secret)

    all_patents: list[dict[str, Any]] = []
    raw_pages: list[bytes] = []
    total_raw_bytes = 0
    fetch_faults: list[dict[str, Any]] = []
    total_results = 0

    for start in range(1, EPO_OPS_MAX_RESULTS + 1, EPO_OPS_PAGE_SIZE):
        is_first_page = start == 1
        end = min(start + EPO_OPS_PAGE_SIZE - 1, EPO_OPS_MAX_RESULTS)
        if not is_first_page and total_results > 0:
            end = min(end, total_results)
        range_str = f"{start}-{end}"

        outcome = _fetch_search_page(
            dq, range_str, tokens, qps, base_qps, is_first_page=is_first_page
        )
        qps = outcome.qps
        if outcome.empty_result is not None:
            return outcome.empty_result
        if outcome.fault is not None:
            fetch_faults.append(outcome.fault)
            break

        is_black = outcome.is_black
        response = outcome.response
        page_bytes = response.content.strip()
        if total_raw_bytes + len(page_bytes) > _MAX_TOTAL_RAW_BYTES:
            if is_first_page:
                raise EndpointError(
                    "EPO OPS response exceeds cumulative size limit "
                    f"({_MAX_TOTAL_RAW_BYTES} bytes)"
                )
            fetch_faults.append(
                _fault_entry(range_str, None, reason="response_size_limit_exceeded")
            )
            break

        payload = _decode_strict_json(
            page_bytes, "EPO OPS search response is not valid JSON"
        )
        page_total, docs = _extract_page_documents(payload)
        if is_first_page:
            total_results = page_total

        raw_pages.append(page_bytes)
        total_raw_bytes += len(page_bytes)
        has_docs = bool(docs)
        for doc in docs:
            if len(all_patents) >= EPO_OPS_MAX_RESULTS:
                break
            all_patents.append(extract_exchange_document(doc))
        # Release parsed page structures before the next fetch or final join.
        outcome = None  # type: ignore[assignment]
        response = None
        payload = None
        docs = []

        if not has_docs:
            break
        target_cap = min(total_results, EPO_OPS_MAX_RESULTS)
        if len(all_patents) >= target_cap or end >= target_cap:
            break
        if is_black:
            next_start = end + 1
            next_end = min(next_start + EPO_OPS_PAGE_SIZE - 1, target_cap)
            fetch_faults.append(
                _fault_entry(
                    f"{next_start}-{next_end}", None, reason="throttling_black"
                )
            )
            break

    raw = _combine_raw_pages(raw_pages)
    exhaustible = total_results <= EPO_OPS_MAX_RESULTS
    complete = (not fetch_faults) and exhaustible and len(all_patents) >= total_results
    return EpoOpsResult(
        raw=raw,
        patents=all_patents,
        total_results=total_results,
        exhaustible=exhaustible,
        complete=complete,
        fetch_faults=fetch_faults,
        declared_query=dq,
    )
