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

"""Transient-failure policy for HTTP and model calls: classify, back off, and retry.

Capability state: LOCAL_DETERMINISTIC (policy only; it sends nothing itself).
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import email.utils
import json
import logging
import math
import os
import random
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

logger = logging.getLogger("scicore.transient")

#: HTTP statuses a retry can change. ``None`` = nothing came back at all.
TRANSIENT_STATUSES = frozenset({None, 408, 429, 499, 500, 502, 503, 504})
#: Statuses that say "this model, here, now" rather than "your request": try another model.
FAILOVER_STATUSES = frozenset({403, 404})
#: Explicit safety / policy finishReasons / blockReasons that refuse even if partial text exists.
STRICT_BLOCK_REASONS = frozenset(
    {
        "SAFETY",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "RECITATION",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
        "IMAGE_OTHER",
        "OTHER_BLOCKED",
        "MODEL_ARMOR",
    }
)
#: finishReasons / blockReasons that mean the answer was filtered, not empty.
#: ``OTHER`` with zero visible output is Vertex's SpeculativeInputPolicy / takedown signal.
BLOCK_REASONS = STRICT_BLOCK_REASONS | frozenset({"OTHER"})
#: finishReasons where structured decoding emitted a malformed/unexpected call; retryable.
MALFORMED_REASONS = frozenset({"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"})

#: Structured HTTP 400/403/422/451 phrases indicating a safety / content-filter / safeguard block
#: rather than a malformed schema, token cap, thinking field, or IAM grant error (r40).
_HTTP_SAFETY_PATTERNS = re.compile(
    r"(?:"
    r"safety\s*filter"
    r"|blocked\s+(?:by|due\s+to)\s+(?:safety|content|policy|safeguard|model\s*armor)"
    r"|prohibited[_\s]+content"
    r"|content\s+filter(?:ing)?(?:\s+policy)?"
    r"|violat(?:es|ed|ing)\s+(?:[a-z0-9_'-]+\s+){0,3}"
    r"(?:usage\s+(?:guidelines|polic\w*)|safety\s+polic\w*|acceptable\s+use|content\s+polic\w*)"
    r"|harm_category_[a-z0-9_]+"
    r"|model\s*armor\s+blocked"
    r"|prompt\s+was\s+blocked"
    r"|output\s+blocked\s+by\s+(?:content|safety|policy|safeguard)"
    r"|takedownpreprocessor|speculativeinputpolicy"
    r")",
    re.I,
)
_HTTP_IAM_GUARD = re.compile(
    r"(?:"
    r"aiplatform\.endpoints\.predict"
    r"|iam\.permission|roles/aiplatform"
    r"|restrictserviceusage"
    r"|has\s+not\s+been\s+used\s+in\s+project"
    r"|data_sharing_enabled_provider"
    r"|allowedpartnermodelfeatures"
    r")",
    re.I,
)
_HTTP_SCHEMA_GUARD = re.compile(
    r"(?:"
    r"thinkinglevel|thinkingbudget|thinking_config|thinkingconfig"
    r"|max_output_tokens|maxoutputtokens|max_tokens[^\n]{0,40}maximum"
    r"|invalid\s+json\s+payload|response_schema|responseschema|unknown\s+name\s+\""
    r"|temperature.*deprecated"
    r")",
    re.I,
)
_HTTP_STRICT_SAFETY_MARKERS = re.compile(
    r"(?:"
    r"blockreason|prohibited[_\s]+content|harm_category_[a-z0-9_]+"
    r"|model\s*armor\s+blocked|takedownpreprocessor|speculativeinputpolicy"
    r"|blocked\s+(?:by|due\s+to)\s+(?:safety|content\s+filter|model\s*armor)"
    r")",
    re.I,
)

TRANSIENT, FAILOVER, PERMANENT, OK = "transient", "failover", "permanent", "ok"
TRUNCATED_MAX_TOKENS = "truncated_max_tokens"

ENV_BASE = "OASE_LLM_BACKOFF_BASE_S"
ENV_CAP = "OASE_LLM_BACKOFF_CAP_S"
ENV_ATTEMPTS = "OASE_LLM_ATTEMPTS_PER_MODEL"
ENV_PAUSE = "OASE_LLM_NO_PROGRESS_PAUSE_S"
ENV_RESUME_BACKOFF = "OASE_LLM_RESUME_BACKOFF_S"
ENV_CONTENT_BLOCK_REASKS = "OASE_LLM_CONTENT_BLOCK_REASKS"
#: r15: how many times the SAME model is asked again after it filtered an answer
#: it had already generated (a 200 carrying a block reason with candidate tokens
#: counted) before failing over. An engineering setting, not a threshold on
#: science. Provenance: run 20261017T082453Z-cca081 -- 78 of ~5.6k critic reviews
#: on the catalog's top deep_reasoning model came back as 200 + promptFeedback
#: blockReason=SAFETY after ~400-600 candidate tokens and were failed over to the
#: next model at once; re-sending three of those exact prompts unchanged to the
#: same model was served (STOP, schema-valid JSON) on 1 of 3 and 2 of 3 tries
#: (r15 repro), so the block is stochastic per sample, and an immediate failover
#: needlessly downgraded the reviewer. The prompt is cached server-side on a
#: re-ask (cachedContentTokenCount ~97% in the repro).
DEFAULT_CONTENT_BLOCK_REASKS = 2
DEFAULT_BASE_S = 2.0
#: Longest single sleep between two attempts (a sleep, not a limit on the work).
DEFAULT_BACKOFF_CAP_S = 300.0
DEFAULT_ATTEMPTS_PER_MODEL = 5
#: No successful model call anywhere in the process for this long -> pause the
#: run (resumable, auto-resumed). Never a cap on a run that is making progress.
DEFAULT_NO_PROGRESS_PAUSE_S = 2 * 3600.0
#: First wait before the queue worker resumes a paused run; doubles per pause.
DEFAULT_RESUME_BACKOFF_S = 600.0


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return float(default)
    try:
        val = float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number") from None
    if not math.isfinite(val):
        raise ValueError(f"{name}={raw!r} must be finite")
    if val < minimum:
        raise ValueError(f"{name}={val} must be >= {minimum}")
    return val


@dataclasses.dataclass(frozen=True)
class RetryPolicy:
    base_s: float = DEFAULT_BASE_S
    backoff_cap_s: float = DEFAULT_BACKOFF_CAP_S
    attempts_per_model: int = DEFAULT_ATTEMPTS_PER_MODEL
    #: 0 = never pause (keep going forever).
    no_progress_pause_s: float = DEFAULT_NO_PROGRESS_PAUSE_S
    resume_backoff_s: float = DEFAULT_RESUME_BACKOFF_S
    #: r15: same-model re-asks after a post-generation content block (see above).
    content_block_reasks: int = DEFAULT_CONTENT_BLOCK_REASKS

    @classmethod
    def from_env(cls) -> RetryPolicy:
        attempts = _env_float(ENV_ATTEMPTS, DEFAULT_ATTEMPTS_PER_MODEL, minimum=1)
        return cls(
            base_s=_env_float(ENV_BASE, DEFAULT_BASE_S),
            backoff_cap_s=_env_float(ENV_CAP, DEFAULT_BACKOFF_CAP_S),
            attempts_per_model=int(attempts),
            no_progress_pause_s=_env_float(ENV_PAUSE, DEFAULT_NO_PROGRESS_PAUSE_S),
            resume_backoff_s=_env_float(ENV_RESUME_BACKOFF, DEFAULT_RESUME_BACKOFF_S),
            content_block_reasks=int(
                _env_float(
                    ENV_CONTENT_BLOCK_REASKS, DEFAULT_CONTENT_BLOCK_REASKS, minimum=0
                )
            ),
        )


def is_safety_block_http(status: int | None, body: str = "") -> bool:
    """True when a non-200 HTTP reply is a safety / content-filter refusal (r40)."""
    if status not in (400, 403, 422, 451):
        return False
    text = body or ""
    if not text or _HTTP_IAM_GUARD.search(text):
        return False
    if _HTTP_SCHEMA_GUARD.search(text) and not _HTTP_STRICT_SAFETY_MARKERS.search(text):
        return False
    return bool(_HTTP_SAFETY_PATTERNS.search(text))


def _has_blocked_safety_rating(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    for r in obj.get("safetyRatings") or []:
        if isinstance(r, Mapping) and r.get("blocked") is True:
            return True
    return False


def _has_inline_media(parts: Iterable[Any]) -> bool:
    for p in parts:
        if not isinstance(p, Mapping):
            continue
        inline = p.get("inlineData") or {}
        if isinstance(inline, Mapping) and inline.get("data"):
            return True
    return False


def is_safety_block_payload(payload: Any) -> bool:
    """True when a parsed HTTP 200 payload indicates a safety / safeguard refusal (r40)."""
    if not isinstance(payload, Mapping):
        return False
    if "candidates" not in payload and isinstance(payload.get("content"), list):
        return str(payload.get("stop_reason") or "").strip().lower() == "refusal"
    fb = payload.get("promptFeedback")
    if isinstance(fb, Mapping):
        if fb.get("blockReason") or _has_blocked_safety_rating(fb):
            return True
    cands = payload.get("candidates") or []
    if not cands:
        return False
    cand = cands[0] if isinstance(cands[0], Mapping) else {}
    finish = str(cand.get("finishReason") or "").strip().upper()
    if finish in STRICT_BLOCK_REASONS or _has_blocked_safety_rating(cand):
        return True
    if finish == "OTHER":
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, Mapping) and not p.get("thought")
        ).strip()
        if not text and not _has_inline_media(parts):
            return True
    return False


def safety_block_reason(
    status: int | None, body: str = "", payload: Any = None
) -> str | None:
    """Short human-auditable safety block tag if the response tripped a safety filter, else None."""
    if status == 200 and isinstance(payload, Mapping):
        if not is_safety_block_payload(payload):
            return None
        if "candidates" not in payload and isinstance(payload.get("content"), list):
            return "anthropic.stop_reason=refusal"
        fb = payload.get("promptFeedback") or {}
        if isinstance(fb, Mapping) and fb.get("blockReason"):
            return f"promptFeedback.blockReason={fb.get('blockReason')}"
        if isinstance(fb, Mapping) and _has_blocked_safety_rating(fb):
            cats = [
                r.get("category")
                for r in (fb.get("safetyRatings") or [])
                if isinstance(r, Mapping) and r.get("blocked") is True
            ]
            return f"promptFeedback.safetyRatings.blocked={cats}"
        cands = payload.get("candidates") or []
        cand = cands[0] if (cands and isinstance(cands[0], Mapping)) else {}
        if _has_blocked_safety_rating(cand):
            cats = [
                r.get("category")
                for r in (cand.get("safetyRatings") or [])
                if isinstance(r, Mapping) and r.get("blocked") is True
            ]
            return f"candidate.safetyRatings.blocked={cats}"
        return f"candidate.finishReason={cand.get('finishReason') or 'SAFETY'}"
    if is_safety_block_http(status, body):
        m = _HTTP_SAFETY_PATTERNS.search(body or "")
        matched = m.group(0) if m else "safety_filter"
        return f"http_{status}:{matched}"
    return None


def classify_http(status: int | None, body: str = "") -> str:
    """OK / TRANSIENT / FAILOVER / PERMANENT for one HTTP answer (status, body)."""
    if status == 200:
        return OK
    if status in TRANSIENT_STATUSES:
        return TRANSIENT
    low = (body or "").upper()
    if status == 409 and "ABORTED" in low:
        return TRANSIENT
    if is_safety_block_http(status, body):
        return FAILOVER
    if status in FAILOVER_STATUSES:
        return FAILOVER
    return PERMANENT


def classify_payload(payload: Any, *, refuse_max_tokens: bool = False) -> str:
    """For a 200: OK, TRUNCATED_MAX_TOKENS, TRANSIENT (empty/malformed), FAILOVER (filtered) or PERMANENT.

    A 200 that stopped at the output cap (``MAX_TOKENS`` / ``max_tokens``) is classified as
    ``TRUNCATED_MAX_TOKENS`` (never ``OK``) unless ``refuse_max_tokens=True``,
    in which case ``PERMANENT`` is returned for backward compatibility (#200).
    """
    if not isinstance(payload, Mapping):
        return TRANSIENT
    if "candidates" not in payload and isinstance(payload.get("content"), list):
        stop = str(payload.get("stop_reason") or "").strip().lower()
        if stop == "refusal":
            return FAILOVER
        if stop == "max_tokens":
            return PERMANENT if refuse_max_tokens else TRUNCATED_MAX_TOKENS
        text = "".join(
            str(b.get("text", ""))
            for b in (payload.get("content") or [])
            if isinstance(b, Mapping) and b.get("type") == "text"
        ).strip()
        return OK if text else TRANSIENT
    cands = payload.get("candidates") or []
    if not cands:
        return FAILOVER if is_safety_block_payload(payload) else TRANSIENT
    cand = cands[0] if isinstance(cands[0], Mapping) else {}
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(
        str(p.get("text", ""))
        for p in parts
        if isinstance(p, Mapping) and not p.get("thought")
    ).strip()
    finish = str(cand.get("finishReason") or "")
    if finish in MALFORMED_REASONS:
        return TRANSIENT
    if is_safety_block_payload(payload):
        return FAILOVER
    if finish == "MAX_TOKENS":
        return PERMANENT if refuse_max_tokens else TRUNCATED_MAX_TOKENS
    if text:
        return OK
    if finish == "CONTINUATION" and cand.get("continuationToken"):
        # r32: a long decode crossed a request boundary; the caller resumes
        # with the token (llm_client.LlmClient.generate). Not an empty answer.
        return OK
    return TRANSIENT


def payload_detail(payload: Any, body: str = "") -> str:
    """Why a 200 was not accepted, in the server's own words (r15).

    Names the block reason and message, the finishReason, whether any candidate
    text came back and how many candidate tokens the server counted, so a
    failover or retry line says what the model actually returned.
    """
    if not isinstance(payload, Mapping):
        return f"body is not JSON ({len(body or '')} bytes)"
    if "candidates" not in payload and isinstance(payload.get("content"), list):
        stop = payload.get("stop_reason") or "unspecified"
        text = "".join(
            str(b.get("text", ""))
            for b in (payload.get("content") or [])
            if isinstance(b, Mapping) and b.get("type") == "text"
        ).strip()
        out_toks = (payload.get("usage") or {}).get("output_tokens")
        bits = [f"stop_reason={stop}", f"text_chars={len(text)}"]
        if out_toks is not None:
            bits.append(f"output_tokens={out_toks}")
        return "; ".join(bits)
    usage = payload.get("usageMetadata") or {}
    toks = usage.get("candidatesTokenCount")
    fb = payload.get("promptFeedback") or {}
    cands = payload.get("candidates") or []
    bits = []
    if fb.get("blockReason"):
        bits.append(
            f"promptFeedback.blockReason={fb.get('blockReason')}"
            + (
                f" ({fb.get('blockReasonMessage')})"
                if fb.get("blockReasonMessage")
                else ""
            )
        )
    fb_blocked = [
        r.get("category")
        for r in (fb.get("safetyRatings") or [])
        if isinstance(r, Mapping) and r.get("blocked")
    ]
    if fb_blocked:
        bits.append(f"promptFeedback.blocked_categories={fb_blocked}")
    if not cands:
        bits.append("no candidates")
    else:
        cand = cands[0] if isinstance(cands[0], Mapping) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, Mapping) and not p.get("thought")
        ).strip()
        bits.append(f"finishReason={cand.get('finishReason') or 'unspecified'}")
        if cand.get("finishMessage"):
            bits.append(f"finishMessage={str(cand.get('finishMessage'))[:160]}")
        bits.append(f"text_chars={len(text)}")
        blocked = [
            r.get("category")
            for r in (cand.get("safetyRatings") or [])
            if isinstance(r, Mapping) and r.get("blocked")
        ]
        if blocked:
            bits.append(f"blocked_categories={blocked}")
    if toks is not None:
        bits.append(f"candidatesTokenCount={toks}")
    return "; ".join(bits)


def is_post_generation_block(payload: Any) -> bool:
    """A filtered 200 for which the server says it generated candidate tokens (r15).

    That is an answer withheld after sampling, which a fresh sample of the same
    model may pass; a block with no generated tokens is a judgement on the
    prompt itself and is failed over at once, as before.
    """
    if not isinstance(payload, Mapping) or classify_payload(payload) != FAILOVER:
        return False
    if "candidates" not in payload and isinstance(payload.get("content"), list):
        toks = (payload.get("usage") or {}).get("output_tokens")
        return isinstance(toks, int) and not isinstance(toks, bool) and toks > 0
    toks = (payload.get("usageMetadata") or {}).get("candidatesTokenCount")
    return isinstance(toks, int) and not isinstance(toks, bool) and toks > 0


_DELAY_RX = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')


def retry_after_s(body: str = "", header: str | None = None) -> float | None:
    """Seconds the server asked us to wait (Retry-After header or RetryInfo), else None."""
    if header:
        raw_hdr = str(header).strip()
        try:
            val = float(raw_hdr)
        except ValueError:
            val = None
        if val is not None and math.isfinite(val):
            return max(0.0, val)
        try:
            dt = email.utils.parsedate_to_datetime(raw_hdr)
        except (TypeError, ValueError, IndexError, OverflowError):
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.UTC)
            delta = (dt - _dt.datetime.now(_dt.UTC)).total_seconds()
            if math.isfinite(delta):
                return max(0.0, delta)
    m = _DELAY_RX.search(body or "")
    return float(m.group(1)) if m else None


def backoff_wait(
    attempt: int,
    policy: RetryPolicy,
    rng: random.Random,
    server_hint: float | None = None,
) -> float:
    """Full jitter: uniform(0, min(cap, base * 2**(attempt-1))), honoring server_hint up to backoff_cap_s."""
    span = min(policy.backoff_cap_s, policy.base_s * (2 ** max(0, attempt - 1)))
    wait = rng.uniform(0.0, span) if span > 0 else 0.0
    if server_hint is not None and math.isfinite(server_hint):
        capped_hint = (
            min(server_hint, policy.backoff_cap_s)
            if policy.backoff_cap_s > 0
            else server_hint
        )
        wait = max(wait, capped_hint)
    return wait


# --- progress clock -----------------------------------------------------------

_LOCK = threading.Lock()
_LAST_SUCCESS = [time.monotonic()]


def note_success(clock: Callable[[], float] = time.monotonic) -> None:
    """Any model call in the process succeeded: the run is making progress."""
    with _LOCK:
        _LAST_SUCCESS[0] = clock()


def seconds_without_success(
    since: float, clock: Callable[[], float] = time.monotonic
) -> float:
    """Seconds since the later of ``since`` and the last success anywhere."""
    with _LOCK:
        last = max(_LAST_SUCCESS[0], since)
    return clock() - last


# --- deferrable scope (thread-carried) ------------------------------------------

_SCOPE = threading.local()


class deferrable:  # pylint: disable=invalid-name
    """Within this scope an exhausted call raises TransientExhausted (requeue) instead of waiting."""

    def __init__(self, on: bool = True):
        self.on = on

    def __enter__(self):
        self._prev = getattr(_SCOPE, "on", False)
        _SCOPE.on = self.on
        return self

    def __exit__(self, *exc):
        _SCOPE.on = self._prev
        return False


def in_deferrable_scope() -> bool:
    return bool(getattr(_SCOPE, "on", False))


def carry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` wrapped to run, in a worker thread, inside the caller's deferrable scope."""
    on = in_deferrable_scope()

    def run(*a, **kw):
        with deferrable(on):
            return fn(*a, **kw)

    return run


# --- errors -------------------------------------------------------------------


class RunPausedTransient(BaseException):
    """No model has answered for the configured period: pause (checkpointed), resume later.

    A ``BaseException`` on purpose: no ``except Exception`` on the way up may
    turn it into a FAILED match, a NOT_SCORED debate or a skipped modality. It
    reaches the run lifecycle, which records PAUSED_TRANSIENT.
    """

    transient = True

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"PAUSED_TRANSIENT: {reason}")


def is_transient(exc: BaseException) -> bool:
    """True when ``exc`` or anything in its cause chain is marked ``transient = True``."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, "transient", False) is True:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def failover_candidates(task_class: str | None, exclude: Iterable[str]) -> list[Any]:
    """Return failover model candidates (none configured in standalone bridge mode)."""
    _ = (task_class, exclude)
    return []


def safety_failover_candidates(
    task_class: str | None,
    blocked_model: str,
    exclude: Iterable[str],
    *,
    allow_partner_apis: bool = True,
) -> list[Any]:
    """Return safety-failover model candidates (none configured in standalone bridge mode)."""
    _ = (task_class, blocked_model, exclude, allow_partner_apis)
    return []


def summarize_attempts(log: list[Mapping[str, Any]], limit: int = 12) -> str:
    return json.dumps(list(log)[-limit:], default=str)
