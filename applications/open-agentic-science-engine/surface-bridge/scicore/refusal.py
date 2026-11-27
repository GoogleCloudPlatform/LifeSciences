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

"""Fail-closed refusals: the exceptions retry machinery must not retry.

Issue #119 (SciArchitect #110 follow-up). A *refusal* is the system declining
to produce an answer because a precondition it can name is not met: no model
configured, no evidence lock, a ranking it will not compute. It is not a
transient fault, so retrying it with backoff only delays the same refusal and
hides it from the caller for the length of the backoff schedule.

Classes that are refusals inherit :class:`FailClosedRefusal` explicitly; the
retry loops in :mod:`scicore.async_concurrency_governor` test for it with
``isinstance`` (never by matching message text). Current members:

- ``scicore.provenance.CapabilityUnavailable`` (and so
  ``scicore.llm_client.LlmUnavailable``, raised after the client's own
  bounded transport retries are spent)
- co-scientist ``critic_personas.CriticModelUnavailable``
- co-scientist ``score_provenance.RankingRefused``

Capability state: LOCAL_DETERMINISTIC (a type marker; no I/O).
"""


class FailClosedRefusal(Exception):
    """Base marker for a named refusal; never retried by the governor."""


#: The exception types the governor's retry loops re-raise after one attempt.
NON_RETRYABLE: tuple[type[BaseException], ...] = (FailClosedRefusal,)


def is_refusal(exc: BaseException) -> bool:
    """True when ``exc`` is a named fail-closed refusal (by type, not text)."""
    return isinstance(exc, NON_RETRYABLE)
