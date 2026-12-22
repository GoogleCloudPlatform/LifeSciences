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

"""Shared HTTP client: rate limiting and retry in one place.

Not re-implemented per subcommand, and not requested of the agent in
prose (docs/tool-design-guidance.md §8).

Error bodies are returned, not just codes — an agent can act on
"429, retry after 300s"; it cannot act on "request failed".

Pacing state is persisted to disk with ``flock(2)`` so that the
minimum interval between requests to a given host is honoured across
CLI invocations (not only within a single process).  When a shared
filesystem volume is available (``/scion-volumes/scratchpad/pace`` or
an explicit ``OASE_PACE_DIR``), cross-container coordination is active
and multiple agents on the same host observe the per-host interval.
When falling back to container-local pacing (``~/.cache/oase/pace``),
cross-container coordination is NOT covered — each container enforces
the interval independently.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, urlparse

from .errors import (
    DependencyError,
    EndpointError,
    EndpointUnavailable,
    PhaseContractError,
    Refusal,
)
from .paths import confine_path, is_safe_to_open

try:  # requests is the one hard HTTP dependency
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

DEFAULT_QPS = 1.0
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_MAX_RESPONSE_BYTES = 100 * 1024 * 1024  # 100 MB
# Note: max_response_bytes=0 rejects all responses (including empty ones)
# because Layer 2 checks ``total > 0`` after the first chunk.
DEFAULT_CHUNK_SIZE = 8192

USER_AGENT = "oase-cli/1.0 (+https://github.com/GoogleCloudPlatform/LifeSciences)"

RETRY_STATUS = {429, 500, 502, 503, 504}
# Retained for existing tests referencing ``http._RETRY_STATUS``.
_RETRY_STATUS = RETRY_STATUS
_ERROR_DETAIL_LIMIT = 500
_MAX_RETRY_AFTER_SECONDS = 60.0
_MAX_ERROR_DRAIN_BYTES = 65536


def _resolve_pace_dir() -> tuple[Path, str]:
    """Resolve the pacing directory with a three-tier fallback.

    Returns (path, tier) where tier is one of:
    - "shared" — cross-container coordination via env var or shared volume
    - "local" — container-local (~/.cache/oase/pace)
    - "memory" — in-process only (no disk pacing)

    Always completes without raising — even when
    ``OASE_PACE_REQUIRE_SHARED=1`` is set and no shared tier is found.
    The strict-mode check is deferred to :func:`_pace` so that the CLI
    (including ``oase doctor``) can import this module without crashing.
    """
    # Tier 1: explicit env var override
    env_path = os.environ.get("OASE_PACE_DIR", "")
    if env_path:
        p = Path(env_path)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        else:
            if p.is_dir():
                return p, "shared"
            # OASE_PACE_DIR exists as a file — misconfiguration; fall through
            # and let ``oase doctor`` show the resolved tier.

    # Tier 2: shared project volume (scion default)
    shared = Path("/scion-volumes/scratchpad/pace")
    try:
        shared.mkdir(parents=True, exist_ok=True)
        return shared, "shared"
    except OSError:
        pass

    # Tier 3: container-local (today's behavior)
    local = Path.home() / ".cache" / "oase" / "pace"
    try:
        local.mkdir(parents=True, exist_ok=True)
        return local, "local"
    except OSError:
        pass

    # Tier 4: no disk pacing possible
    return local, "memory"


_PACE_DIR, _PACE_TIER = _resolve_pace_dir()

# Strict-mode flag: deferred from _resolve_pace_dir() so the import
# succeeds and ``oase doctor`` can report the resolved tier.
_PACE_SHARED_REQUIRED = os.environ.get("OASE_PACE_REQUIRE_SHARED", "") == "1"

# In-process fallback when disk pacing is unavailable.
_last_call: dict[str, float] = {}

_REDACTED = "<REDACTED>"
_SECRET_KEYS = (
    r"(?:x[_-])?"
    r"(?:(?:client|consumer|access|auth|session|refresh|id|oauth|bearer|api)[_-]?)?"
    r"(?:secret|token)"
    r"|(?:x[_-])?(?:(?:goog[_-])?api[_-]?key|client[_-]?id|consumer[_-]?key)"
    r"|password|passwd|(?:proxy[_-])?authorization"
)
# Query-string parameter names that must never appear in error messages,
# log lines, or exception detail.  Checked case-insensitively.
_SENSITIVE_PARAM_NAMES = rf"{_SECRET_KEYS}|key"
# URL-scoped: redact through '&' or '#' (keeps RFC 3986 sub-delimiters like ',').
_SENSITIVE_PARAMS = re.compile(
    rf"([?&])({_SENSITIVE_PARAM_NAMES})=[^&#]*",
    re.IGNORECASE,
)
# Bare-text fragment scoped: stop before surrounding prose/JSON delimiters.
_SENSITIVE_TEXT_PARAMS = re.compile(
    rf"""([?&])({_SENSITIVE_PARAM_NAMES})=[^&\s)"',;}}\]]*""",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(
    r"""\b((?:Bearer|Basic)\s+)[^\s"',;}\]<>]+""",
    re.IGNORECASE,
)
_SECRET_KEY_BOUNDARY = rf"(?<![A-Za-z0-9_-])(?:{_SECRET_KEYS})"
_QUOTED_OR_BARE_KEY = rf"""(?:(?<![A-Za-z0-9_-])"(?:{_SECRET_KEYS})"|'(?:{_SECRET_KEYS})'|{_SECRET_KEY_BOUNDARY})"""


def _compile_quoted_secret_re(quote_char: str) -> re.Pattern[str]:
    return re.compile(
        rf"({_QUOTED_OR_BARE_KEY}\s*[:=]\s*{quote_char})"
        rf"(?:\\[\s\S]|[^{quote_char}\\])*\\?({quote_char}|\Z)",
        re.IGNORECASE,
    )


_SECRET_DQUOTED_RE = _compile_quoted_secret_re('"')
_SECRET_SQUOTED_RE = _compile_quoted_secret_re("'")
# 4-backslash literal, 3-backslash escaped quote, or 1-3 other backslashes;
# disjoint prefixes keep matching linear while stopping before an unescaped '"'.
_SECRET_ESCAPED_JSON_RE = re.compile(
    rf'((?:(?<![A-Za-z0-9_-])\\"(?:{_SECRET_KEYS})\\"|{_SECRET_KEY_BOUNDARY})\s*[:=]\s*\\")'
    r'(?:[^\\"]|\\{4}|\\{3}"|\\{1,3}(?![\\"]))*(?:(\\")|\\{0,2}(?=")|\Z)',
    re.IGNORECASE,
)
_SECRET_UNQUOTED_RE = re.compile(
    rf"""({_QUOTED_OR_BARE_KEY}\s*[:=]\s*['"]?)[^\s,'"&;)}}\]]+""",
    re.IGNORECASE,
)
_URL_IN_TEXT_RE = re.compile(r"""https?://[^\s"'<>]+""", re.IGNORECASE)
_AUTH_PREFIX_RE = re.compile(
    r"\A[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.\t\r\n-]*:[\t\r\n]*/[\t\r\n]*/|/[\t\r\n]*/)"
)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


class _Span(NamedTuple):
    start: int
    end: int
    replacement: str


def strip_control_chars(text: str) -> str:
    """Replace C0/C1 control characters with spaces after secret redaction."""
    return CONTROL_RE.sub(" ", text)


_SecretsInput = str | Iterable[str | None] | None


def _normalize_secrets(raw_secrets: _SecretsInput) -> tuple[str, ...]:
    """Validate and materialize *raw_secrets* into a reusable tuple of non-empty strings.

    Wraps a bare ``str`` (preventing char-by-char redaction), rejects ``bytes``-like
    and mapping containers fail-fast, ignores ``None``/``""``, and consumes iterators once.
    """
    if raw_secrets is None:
        return ()
    if isinstance(raw_secrets, str):
        return (raw_secrets,) if raw_secrets else ()
    if isinstance(raw_secrets, (bytes, bytearray, memoryview, Mapping)):
        raise TypeError(
            "secrets must be a str or iterable of str, "
            f"not {type(raw_secrets).__name__}"
        )
    normalized: list[str] = []
    for item in raw_secrets:
        if item is None or item == "":
            continue
        if not isinstance(item, str):
            raise TypeError(f"secrets entries must be str, got {type(item).__name__}")
        normalized.append(item)
    return tuple(normalized)


def _expand_secrets(secrets: _SecretsInput) -> tuple[str, ...]:
    """Return deduplicated raw, percent-encoded, and JSON-escaped secret variants."""
    normalized = _normalize_secrets(secrets)
    if not normalized:
        return ()
    variants: list[str] = []
    for secret in normalized:
        variants.append(secret)
        variants.append(quote(secret, safe=""))
        variants.append(json.dumps(secret)[1:-1])
    return tuple(dict.fromkeys(variants))


def _kmp_lps(pattern: str) -> list[int]:
    """Compute the KMP longest-proper-prefix-suffix table without caching secrets."""
    lps = [0] * len(pattern)
    length = 0
    for i in range(1, len(pattern)):
        while length and pattern[i] != pattern[length]:
            length = lps[length - 1]
        if pattern[i] == pattern[length]:
            length += 1
            lps[i] = length
    return lps


def _append_literal_spans(text: str, secret: str, spans: list[_Span]) -> None:
    """Append merged ``_REDACTED`` spans for all (including overlapping) *secret* hits."""
    slen = len(secret)
    if slen > len(text):
        return
    idx = text.find(secret)
    if idx == -1:
        return
    cur_start, cur_end = idx, idx + slen
    lps = _kmp_lps(secret)
    if lps[-1] == 0:
        while (idx := text.find(secret, cur_end)) != -1:
            if idx <= cur_end:
                cur_end = idx + slen
            else:
                spans.append(_Span(cur_start, cur_end, _REDACTED))
                cur_start, cur_end = idx, idx + slen
        spans.append(_Span(cur_start, cur_end, _REDACTED))
        return
    j = lps[-1]
    for i in range(cur_end, len(text)):
        ch = text[i]
        while j and ch != secret[j]:
            j = lps[j - 1]
        if ch == secret[j]:
            j += 1
            if j == slen:
                hit_end = i + 1
                hit_start = hit_end - slen
                if hit_start <= cur_end:
                    cur_end = hit_end
                else:
                    spans.append(_Span(cur_start, cur_end, _REDACTED))
                    cur_start, cur_end = hit_start, hit_end
                j = lps[-1]
    spans.append(_Span(cur_start, cur_end, _REDACTED))


def _url_redaction_spans(url: str, offset: int = 0) -> list[_Span]:
    """Collect spans for URL authority credentials and sensitive query parameters."""
    spans: list[_Span] = []
    prefix = _AUTH_PREFIX_RE.match(url)
    if prefix is not None:
        auth_start = prefix.end()
        auth_end = min(
            (i for ch in "/?#" if (i := url.find(ch, auth_start)) != -1),
            default=len(url),
        )
        at = url.rfind("@", auth_start, auth_end)
        if at != -1:
            spans.append(_Span(offset + auth_start, offset + at + 1, ""))
    for match in _SENSITIVE_PARAMS.finditer(url):
        spans.append(_Span(offset + match.end(2) + 1, offset + match.end(), _REDACTED))
    return spans


def _text_redaction_spans(
    text: str,
    expanded_secrets: tuple[str, ...] = (),
    *,
    include_urls: bool,
    truncated: bool = False,
) -> list[_Span]:
    """Collect regex and literal-secret spans against unmodified *text*."""
    spans: list[_Span] = []
    if include_urls:
        last_url_match: re.Match[str] | None = None
        for match in _URL_IN_TEXT_RE.finditer(text):
            last_url_match = match
            trimmed = match.group(0).rstrip(")]}.,;:")
            spans.extend(_url_redaction_spans(trimmed, offset=match.start()))
        if (
            truncated
            and last_url_match is not None
            and last_url_match.end() == len(text)
        ):
            raw_url = last_url_match.group(0)
            auth_start = last_url_match.start() + raw_url.find("://") + 3
            if not any(ch in text[auth_start:] for ch in "/?#"):
                spans.append(_Span(auth_start, len(text), _REDACTED))
    for match in _SENSITIVE_TEXT_PARAMS.finditer(text):
        spans.append(_Span(match.end(2) + 1, match.end(), _REDACTED))
    for pattern in (_AUTH_HEADER_RE, _SECRET_UNQUOTED_RE):
        for match in pattern.finditer(text):
            spans.append(_Span(match.end(1), match.end(), _REDACTED))
    for match in _SECRET_ESCAPED_JSON_RE.finditer(text):
        end = match.start(2) if match.group(2) is not None else match.end()
        spans.append(_Span(match.end(1), end, _REDACTED))
    for pattern in (_SECRET_DQUOTED_RE, _SECRET_SQUOTED_RE):
        for match in pattern.finditer(text):
            spans.append(_Span(match.end(1), match.start(2), _REDACTED))
    for secret in expanded_secrets:
        _append_literal_spans(text, secret, spans)
    return spans


def _apply_redaction_spans(text: str, spans: list[_Span]) -> str:
    """Merge overlapping spans and apply substitutions in a single pass.

    Empty replacements (stripped ``user:pass@``) win over a nested ``<REDACTED>``
    span when covering strictly more text, while ``<REDACTED>`` wins if it
    extends past the strip or starts first at equal/longer length.
    """
    if not spans:
        return text
    spans.sort(key=lambda s: (s.start, -s.end, 0 if s.replacement == "" else 1))
    parts: list[str] = []
    cursor = 0
    cur_start, cur_end, cur_repl = spans[0]
    for start, end, repl in spans[1:]:
        if start < cur_end or (start == cur_end and cur_repl == repl):
            if repl and (cur_repl or end > cur_end):
                cur_repl = repl
            if end > cur_end:
                cur_end = end
        else:
            parts.append(text[cursor:cur_start])
            parts.append(cur_repl)
            cursor = cur_end
            cur_start, cur_end, cur_repl = start, end, repl
    parts.append(text[cursor:cur_start])
    parts.append(cur_repl)
    parts.append(text[cur_end:])
    return "".join(parts)


def _scrub_bounded_expanded(
    text: str,
    expanded_secrets: tuple[str, ...],
    limit: int,
    *,
    truncated: bool = False,
) -> str:
    """Cap *text*, redact using pre-expanded secrets, strip control chars, and slice."""
    max_secret_len = max((len(s) for s in expanded_secrets), default=0)
    cap = min(max(limit, 4096) + max_secret_len, _MAX_ERROR_DRAIN_BYTES)
    if len(text) > cap:
        text = text[:cap]
        truncated = True
    spans = _text_redaction_spans(
        text, expanded_secrets, include_urls=True, truncated=truncated
    )
    if truncated and max_secret_len > 0:
        spans.append(_Span(max(0, len(text) - max_secret_len), len(text), ""))
    return strip_control_chars(_apply_redaction_spans(text, spans))[:limit]


def scrub_bounded(text: str, *, secrets: _SecretsInput = (), limit: int) -> str:
    """Bound, redact (with expanded *secrets*), strip control chars, and slice *text*."""
    return _scrub_bounded_expanded(text, _expand_secrets(secrets), limit)


def _sanitize_url_expanded(url: str, expanded_secrets: tuple[str, ...]) -> str:
    spans = _url_redaction_spans(url)
    spans.extend(_text_redaction_spans(url, expanded_secrets, include_urls=False))
    return _apply_redaction_spans(url, spans)


def _sanitize_url(url: str, *, secrets: _SecretsInput = ()) -> str:
    """Strip credential-bearing query parameters, authority credentials, and *secrets*."""
    return _sanitize_url_expanded(url, _expand_secrets(secrets))


def _sanitize_text(text: str, *, secrets: _SecretsInput = ()) -> str:
    """Redact credentials that may appear in error response bodies."""
    expanded = _expand_secrets(secrets)
    return _apply_redaction_spans(
        text, _text_redaction_spans(text, expanded, include_urls=True)
    )


def _require_requests():
    if requests is None:
        raise DependencyError(
            "the 'requests' package is not installed",
            remedy="install it into the tools environment (see tools/requirements.txt)",
        )
    return requests


#: Set by the CLI before a phase-2 command runs. Non-None means every
#: call through this module raises. Deliberately a module-level latch and
#: not a parameter: a parameter would have to be passed correctly by the
#: very call site the guard exists to catch.
_network_forbidden: str | None = None


def forbid_network(reason: str) -> None:
    """Latch this process offline for the rest of the invocation."""
    global _network_forbidden
    _network_forbidden = reason


def network_forbidden() -> str | None:
    return _network_forbidden


def pace(url: str, qps: float) -> None:
    """Enforce the phase-2 latch and shared per-host pacing for SDK clients."""
    if _network_forbidden is not None:
        raise PhaseContractError(
            f"a phase-2 command attempted network access to {_sanitize_url(url)}",
            detail=_network_forbidden,
        )
    if (
        isinstance(qps, bool)
        or not isinstance(qps, (int, float))
        or not math.isfinite(qps)
        or qps <= 0
    ):
        raise ValueError(f"qps must be a positive finite number, got {qps!r}")
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or host in (".", "..")
        or "/" in host
        or "\\" in host
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host)
        or (
            _PACE_DIR is not None
            and confine_path(_PACE_DIR, Path(host.replace(":", "_"))) is None
        )
    ):
        raise ValueError("pace url must be an http(s) URL with a valid hostname")
    _pace(url, float(qps))


def _pace(url: str, qps: float) -> None:
    """Enforce per-host request pacing.

    Persists pacing state to disk with ``flock(2)``, fixing
    cross-invocation pacing within one filesystem.  When the resolved
    pacing directory lives on a shared volume, cross-container
    coordination is active.  When falling back to container-local
    pacing, each container enforces the interval independently.

    Falls back to in-process-only pacing if the pace directory cannot
    be created or the lock file cannot be acquired (e.g. read-only
    filesystem), or if the resolved tier is ``"memory"`` (no disk
    pacing was possible at startup).
    """
    if qps <= 0:
        return
    if _PACE_SHARED_REQUIRED and _PACE_TIER != "shared":
        raise Refusal(
            "OASE_PACE_REQUIRE_SHARED is set but pacing is not using a shared path",
            detail=f"Resolved tier: {_PACE_TIER}, path: {_PACE_DIR}",
            remedy="set OASE_PACE_DIR to a shared path or ensure "
            "/scion-volumes/scratchpad is mounted",
        )
    host = urlparse(url).hostname or ""
    interval = 1.0 / qps
    if _PACE_TIER == "memory":
        _pace_memory(host, interval)
        return
    try:
        _pace_disk(host, interval)
    except OSError:
        _pace_memory(host, interval)


def _pace_disk(host: str, interval: float) -> None:
    """Disk-based pacing with flock for cross-invocation coordination."""
    pace_file = _PACE_DIR / host.replace(":", "_")

    # Refuse to open symlinks — fall back to memory pacing.
    if not is_safe_to_open(pace_file):
        _pace_memory(host, interval)
        return

    # Open atomically with O_NOFOLLOW to prevent TOCTOU symlink attacks.
    # This collapses the symlink check and open into one kernel operation,
    # complementing the is_safe_to_open belt-and-suspenders pre-check above.
    fd = os.open(str(pace_file), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            content = f.read().strip()
            try:
                previous = float(content) if content else 0.0
            except ValueError:
                previous = 0.0
            now = time.time()
            wait = interval - (now - previous)
            if wait > 0:
                time.sleep(min(wait, interval))
            f.seek(0)
            f.truncate()
            f.write(str(time.time()))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _pace_memory(host: str, interval: float) -> None:
    """In-process-only pacing fallback when disk is unavailable."""
    previous = _last_call.get(host)
    now = time.monotonic()
    if previous is not None:
        wait = interval - (now - previous)
        if wait > 0:
            time.sleep(min(wait, interval))
    _last_call[host] = time.monotonic()


def _drain_limited(response, max_bytes=1024) -> bool:
    """Read up to *max_bytes* of a streamed response; return True if truncated."""
    chunks = []
    total = 0
    truncated = False
    for chunk in response.iter_content(chunk_size=max_bytes):
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            truncated = True
            break
    response._content = b"".join(chunks)
    response.close()
    return truncated


_RETRY_AFTER_SENTINEL = 10**9


def _parse_retry_after_seconds(header: Any) -> int | None:
    """Parse a strict non-negative ASCII-digit ``Retry-After`` value in seconds."""
    if not isinstance(header, str) or len(header) > 4096:
        return None
    stripped = header.strip()
    if not (stripped.isascii() and stripped.isdigit()):
        return None
    digits = stripped.lstrip("0") or "0"
    return _RETRY_AFTER_SENTINEL if len(digits) > 9 else int(digits)


def _retry_after_delay(header: Any, default: float) -> float:
    """Return a bounded intermediate sleep delay for ``Retry-After``."""
    seconds = _parse_retry_after_seconds(header)
    if seconds is None:
        return default
    return float(min(seconds, _MAX_RETRY_AFTER_SECONDS))


def request(
    method: str,
    url: str,
    *,
    qps: float = DEFAULT_QPS,
    timeout: float = DEFAULT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff: float = 2.0,
    expect_status: int = 200,
    tolerate_status: frozenset[int] | set[int] | tuple[int, ...] = (),
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    secrets: _SecretsInput = (),
    **kwargs: Any,
):
    """Perform an HTTP request with pacing and bounded retry.

    Raises EndpointUnavailable when the retry budget is exhausted on a
    retryable status, EndpointError on a non-retryable one.

    `tolerate_status` names statuses that are an *answer* rather than a
    failure and should be returned to the caller. A 404 from a
    single-record endpoint is the model case: "this identifier does not
    exist" is exactly what the caller asked, and raising would turn a
    definitive negative into an apparent outage. Tolerated statuses are
    opt-in per call site so that no ordinary request can swallow one by
    accident.
    """
    normalized_secrets = _normalize_secrets(secrets)
    expanded_cache: tuple[str, ...] | None = None
    safe_url_cache: str | None = None

    def _expanded() -> tuple[str, ...]:
        nonlocal expanded_cache
        if expanded_cache is None:
            expanded_cache = _expand_secrets(normalized_secrets)
        return expanded_cache

    def _safe_url() -> str:
        nonlocal safe_url_cache
        if safe_url_cache is None:
            safe_url_cache = strip_control_chars(
                _sanitize_url_expanded(url, _expanded())
            )
        return safe_url_cache

    if _network_forbidden:
        raise PhaseContractError(
            f"a phase-2 command attempted {method} {_safe_url()}",
            detail=_network_forbidden,
            remedy=(
                "phase 2 reads what phase 1 wrote and applies thresholds to it. "
                "Whatever this call was fetching belongs in the fetch phase, "
                "written to Layer 0 with a sidecar, so that re-analysis stays "
                "offline and the reviewer's re-run does not depend on an "
                "endpoint being reachable"
            ),
        )
    lib = _require_requests()
    last_detail = ""
    last_status: int | None = None
    kwargs["stream"] = True

    # Inject default User-Agent unless the caller supplied one.
    headers = kwargs.pop("headers", None) or {}
    headers.setdefault("User-Agent", USER_AGENT)
    kwargs["headers"] = headers

    for attempt in range(1, max_attempts + 1):
        _pace(url, qps)
        response = None
        try:
            response = lib.request(method, url, timeout=timeout, **kwargs)

            if (
                response.status_code == expect_status
                or response.status_code in tolerate_status
            ):
                # Layer 1: Content-Length pre-check
                content_length = response.headers.get("Content-Length")
                if content_length is not None:
                    try:
                        cl = int(content_length)
                    except ValueError:
                        cl = -1
                    if cl > max_response_bytes:
                        response.close()
                        raise EndpointError(
                            f"response from {_safe_url()} exceeds size limit "
                            f"({max_response_bytes} bytes)",
                            detail=f"Content-Length: {str(cl)[:64]}",
                            remedy="if this endpoint legitimately returns large "
                            "responses, pass a higher max_response_bytes",
                        )

                # Layer 2: Streaming read with byte cap
                chunks = []
                total = 0
                for chunk in response.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                    total += len(chunk)
                    if total > max_response_bytes:
                        response.close()
                        raise EndpointError(
                            f"response from {_safe_url()} exceeds size limit "
                            f"({max_response_bytes} bytes)",
                            detail="size exceeded during streaming read",
                            remedy="if this endpoint legitimately returns large "
                            "responses, pass a higher max_response_bytes",
                        )
                    chunks.append(chunk)
                response._content = b"".join(chunks)
                return response

            is_retryable = response.status_code in RETRY_STATUS
            if is_retryable and attempt < max_attempts:
                _drain_limited(response)
                body = ""
                last_status = response.status_code
            else:
                exp = _expanded()
                max_secret_len = max((len(s) for s in exp), default=0)
                # Up to 4 UTF-8 bytes per char plus one secret width so a secret
                # straddling _ERROR_DETAIL_LIMIT (500) is scrubbed before slicing.
                error_drain_bytes = min(
                    4 * (_ERROR_DETAIL_LIMIT + 1 + max_secret_len),
                    _MAX_ERROR_DRAIN_BYTES,
                )
                truncated = _drain_limited(response, max_bytes=error_drain_bytes)
                body = _scrub_bounded_expanded(
                    response.text or "",
                    exp,
                    _ERROR_DETAIL_LIMIT,
                    truncated=truncated,
                )
                last_status = response.status_code
                last_detail = f"HTTP {response.status_code}: {body}"

        except (EndpointError, EndpointUnavailable):
            raise
        except Exception as exc:  # transport-level (connect or stream)
            if response is not None:
                response.close()
            last_status = None
            if attempt == max_attempts:
                last_detail = _scrub_bounded_expanded(
                    f"{type(exc).__name__}: {exc}", _expanded(), _ERROR_DETAIL_LIMIT
                )
                raise EndpointUnavailable(
                    f"transport failure calling {_safe_url()}",
                    detail=last_detail,
                    remedy="check network access and endpoint health, then retry",
                ) from None
            time.sleep(backoff**attempt)
            continue

        if is_retryable:
            retry_after = response.headers.get("Retry-After")
            if attempt == max_attempts:
                retry_seconds = _parse_retry_after_seconds(retry_after)
                display_seconds = (
                    retry_seconds
                    if retry_seconds is not None
                    and retry_seconds < _RETRY_AFTER_SENTINEL
                    else None
                )
                raise EndpointUnavailable(
                    f"{_safe_url()} still returning {response.status_code} after "
                    f"{max_attempts} attempts",
                    detail=last_detail,
                    remedy=(
                        f"endpoint is rate-limited or unhealthy; retry after "
                        f"{display_seconds}s"
                        if display_seconds is not None
                        else "endpoint is rate-limited or unhealthy; retry later or "
                        "run `oase doctor`"
                    ),
                    status_code=response.status_code,
                )
            time.sleep(_retry_after_delay(retry_after, backoff**attempt))
            continue

        raise EndpointError(
            f"{_safe_url()} returned HTTP {response.status_code}",
            detail=body or None,
        )

    raise EndpointUnavailable(
        f"exhausted attempts calling {_safe_url()}",
        detail=last_detail or f"last status {last_status}",
        status_code=last_status,
    )


def get_json(url: str, *, secrets: _SecretsInput = (), **kwargs: Any) -> Any:
    normalized = _normalize_secrets(secrets)
    if normalized:
        kwargs["secrets"] = normalized
    response = request("GET", url, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        # Capture only str(exc) and raise outside `except` so JSONDecodeError
        # (whose `.doc` retains the unredacted body) is not pinned to __context__.
        raw_detail = str(exc)
    expanded = _expand_secrets(normalized)
    safe_url = strip_control_chars(_sanitize_url_expanded(url, expanded))
    detail = _scrub_bounded_expanded(raw_detail, expanded, _ERROR_DETAIL_LIMIT)
    raise EndpointError(
        f"{safe_url} did not return valid JSON", detail=detail
    ) from None


def get_bytes(url: str, **kwargs: Any) -> bytes:
    return request("GET", url, **kwargs).content
