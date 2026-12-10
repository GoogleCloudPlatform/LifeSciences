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

"""Zero-quota GCS milestone progress writer and bounded generation/attempt-aware reader.

Allows Cloud Batch worker containers (``msa_runner``, ``af2_runner``, ``hmmer``,
``cli``) to publish ~10-20 compact structured JSONL milestones to
``batch_progress.jsonl`` while ``poll_batch_job()`` streams newly emitted lines
using generation-gated, strictly byte-bounded GCS reads without consuming any
Cloud Logging read quota.

Each ``ProgressReporter`` stamps a unique ``attempt_id`` on its records so Cloud
Batch task retries cleanly reset line tracking even when Attempt 2's overwritten
blob is the same size as or larger than Attempt 1's last offset. Per-poll chunk
caps, cumulative read budgets, and per-line byte limits ensure a runaway or
untrusted worker can never OOM-kill the lightweight ``batch-launcher`` pod.

All operations are strictly best-effort and non-fatal so transient GCS hiccups
never fail a healthy computation. Maintains Python 3.11-3.14 compatibility.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import UTC, datetime
from typing import Any

from batch_runner.gcs_cache import _get_storage_client, parse_gcs_uri

logger = logging.getLogger(__name__)

__all__ = [
    "ProgressReporter",
    "ProgressStreamReader",
    "format_progress_event",
]

_DEFAULT_MAX_LINES = 200
_DEFAULT_MAX_CHUNK_BYTES = 64 * 1024  # 64 KiB cap per poll read
_DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024  # 1 MiB cumulative read budget per job
_DEFAULT_MAX_LINE_BYTES = 16 * 1024  # 16 KiB max per JSONL line


def format_progress_event(event: dict[str, Any]) -> str:
    """Format a parsed milestone record for KFP step logs."""
    phase = str(event.get("phase") or "").strip()
    message = str(event.get("message") or "").strip()
    if phase and message:
        return f"[batch-progress] [{phase}] {message}"
    if message:
        return f"[batch-progress] {message}"
    return f"[batch-progress] {json.dumps(event, sort_keys=True)}"


class ProgressReporter:
    """Thread-safe, best-effort worker milestone publisher backed by a single GCS JSONL blob."""

    def __init__(
        self,
        progress_gcs_uri: str | None = None,
        *,
        client: Any | None = None,
        max_lines: int = _DEFAULT_MAX_LINES,
        max_bytes: int = _DEFAULT_MAX_CHUNK_BYTES,
        attempt_id: str | None = None,
    ) -> None:
        cleaned = (progress_gcs_uri or "").strip()
        if cleaned:
            self._bucket_name, self._blob_name = parse_gcs_uri(cleaned)
            self._gcs_uri: str | None = cleaned
        else:
            self._bucket_name = ""
            self._blob_name = ""
            self._gcs_uri = None
        self._client = client
        self._max_lines = max(1, int(max_lines))
        self._max_bytes = max(256, int(max_bytes))
        self._attempt_id = (attempt_id or "").strip() or uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._bytes_used: int = 0

    @property
    def gcs_uri(self) -> str | None:
        return self._gcs_uri

    @property
    def attempt_id(self) -> str:
        return self._attempt_id

    def emit(self, phase: str, message: str, **details: Any) -> None:
        """Record a milestone locally and upload the updated JSONL progress blob (best-effort)."""
        clean_phase = str(phase or "progress").strip()
        clean_msg = str(message or "").strip()
        record: dict[str, Any] = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "attempt_id": self._attempt_id,
            "phase": clean_phase,
            "message": clean_msg,
        }
        for k, v in details.items():
            if v is not None:
                record[k] = v

        logger.info("%s", format_progress_event(record))

        if not self._gcs_uri:
            return

        line = json.dumps(record, separators=(",", ":"), sort_keys=False) + "\n"
        line_bytes = len(line.encode("utf-8"))
        with self._lock:
            if len(self._lines) >= self._max_lines:
                return
            if self._bytes_used + line_bytes > self._max_bytes:
                return
            self._lines.append(line)
            self._bytes_used += line_bytes
            payload = "".join(self._lines)
            try:
                storage_client = _get_storage_client(self._client)
                blob = storage_client.bucket(self._bucket_name).blob(self._blob_name)
                blob.upload_from_string(payload, content_type="application/x-ndjson")
            except Exception as exc:
                logger.warning(
                    "Best-effort progress milestone upload to %s failed (non-fatal): %s",
                    self._gcs_uri,
                    exc,
                )


class ProgressStreamReader:
    """Bounded, generation- and attempt-aware GCS reader for ``batch_progress.jsonl``."""

    def __init__(
        self,
        progress_gcs_uri: str | None = None,
        *,
        client: Any | None = None,
        max_chunk_bytes: int = _DEFAULT_MAX_CHUNK_BYTES,
        max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
        max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        cleaned = (progress_gcs_uri or "").strip()
        if cleaned:
            self._bucket_name, self._blob_name = parse_gcs_uri(cleaned)
            self._gcs_uri: str | None = cleaned
        else:
            self._bucket_name = ""
            self._blob_name = ""
            self._gcs_uri = None
        self._client = client
        self._max_chunk_bytes = max(256, int(max_chunk_bytes))
        self._max_total_bytes = max(self._max_chunk_bytes, int(max_total_bytes))
        self._max_line_bytes = max(128, int(max_line_bytes))
        self._offset: int = 0
        self._seen_lines: int = 0
        self._last_generation: Any = None
        self._last_attempt_id: str | None = None
        self._last_first_line: bytes | None = None
        self._total_bytes_read: int = 0
        self._budget_exhausted: bool = False
        self._chunk_limit_warned: bool = False

    @property
    def offset(self) -> int:
        return self._offset

    @property
    def seen_lines(self) -> int:
        return self._seen_lines

    @property
    def total_bytes_read(self) -> int:
        return self._total_bytes_read

    def reset(self) -> None:
        """Reset tracking state (e.g., when Cloud Batch retries a task on a fresh worker VM)."""
        self._offset = 0
        self._seen_lines = 0
        self._last_generation = None
        self._last_attempt_id = None
        self._last_first_line = None

    @staticmethod
    def _parse_line(raw_line: bytes, max_line_bytes: int) -> dict[str, Any] | None:
        if len(raw_line) > max_line_bytes:
            raw_line = raw_line[:max_line_bytes]
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
            return {"message": text}
        except json.JSONDecodeError:
            return {"message": text}

    def read_new_events(self) -> list[dict[str, Any]]:
        """Read newly published complete JSONL milestones within strict byte/memory bounds."""
        if not self._gcs_uri or self._budget_exhausted:
            return []

        try:
            from google.api_core import exceptions as gexc

            not_found_types: tuple[type[BaseException], ...] = (gexc.NotFound,)
            range_types: tuple[type[BaseException], ...] = (gexc.RequestRangeNotSatisfiable,)
        except ImportError:
            not_found_types = ()
            range_types = ()

        try:
            storage_client = _get_storage_client(self._client)
            bucket = storage_client.bucket(self._bucket_name)
            blob_meta = bucket.get_blob(self._blob_name)
        except not_found_types:
            return []
        except Exception as exc:
            if getattr(exc, "code", None) == 404:
                return []
            logger.debug(
                "Could not inspect Cloud Batch progress stream %s (non-fatal): %s",
                self._gcs_uri,
                exc,
            )
            return []

        if blob_meta is None:
            return []

        current_gen = getattr(blob_meta, "generation", None)
        current_size = getattr(blob_meta, "size", None)
        if current_gen is not None and current_gen == self._last_generation:
            return []
        if isinstance(current_size, int) and current_size <= 0:
            return []

        remaining_budget = self._max_total_bytes - self._total_bytes_read
        if remaining_budget <= 0:
            self._budget_exhausted = True
            logger.warning(
                "Stopping Cloud Batch progress stream %s after reaching cumulative %d-byte budget.",
                self._gcs_uri,
                self._max_total_bytes,
            )
            return []

        read_cap = min(self._max_chunk_bytes, remaining_budget)
        download_kwargs: dict[str, Any] = {"start": 0, "end": read_cap - 1}
        if isinstance(current_gen, int):
            download_kwargs["if_generation_match"] = current_gen

        try:
            raw = blob_meta.download_as_bytes(**download_kwargs)
        except not_found_types + range_types:
            return []
        except Exception as exc:
            if getattr(exc, "code", None) in (404, 412, 416):
                return []
            logger.debug(
                "Could not read Cloud Batch progress stream %s (non-fatal): %s",
                self._gcs_uri,
                exc,
            )
            return []

        if not raw:
            return []

        # Enforce hard client-side cap even if a test double ignores end=.
        if len(raw) > read_cap:
            raw = raw[:read_cap]

        self._total_bytes_read += len(raw)
        if current_gen is not None:
            self._last_generation = current_gen

        if isinstance(current_size, int) and current_size > self._max_chunk_bytes:
            if not self._chunk_limit_warned:
                self._chunk_limit_warned = True
                logger.warning(
                    "Cloud Batch progress stream %s (%d bytes) exceeds per-poll %d-byte cap; "
                    "truncating read cleanly at line boundary.",
                    self._gcs_uri,
                    current_size,
                    self._max_chunk_bytes,
                )

        if self._total_bytes_read >= self._max_total_bytes:
            self._budget_exhausted = True
            logger.warning(
                "Cloud Batch progress stream %s reached cumulative %d-byte budget; "
                "stopping further progress reads.",
                self._gcs_uri,
                self._max_total_bytes,
            )

        # Only process newline-terminated complete lines; discard any trailing partial
        # bytes rather than buffering unbounded chunks across polls.
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return []
        complete_bytes = raw[: last_nl + 1]
        complete_lines = [ln for ln in complete_bytes.split(b"\n")[:-1] if ln.strip()]
        if not complete_lines:
            return []

        first_event = self._parse_line(complete_lines[0], self._max_line_bytes)
        first_attempt_id: str | None = None
        if isinstance(first_event, dict):
            raw_aid = first_event.get("attempt_id")
            if isinstance(raw_aid, str) and raw_aid.strip():
                first_attempt_id = raw_aid.strip()
        first_line_fp = complete_lines[0][:512]

        # Detect Cloud Batch task retry overwrite regardless of whether Attempt 2's blob
        # is shorter than, equal to, or longer than Attempt 1's previous content.
        if self._seen_lines > 0:
            attempt_changed = (
                first_attempt_id is not None
                and self._last_attempt_id is not None
                and first_attempt_id != self._last_attempt_id
            )
            truncated = len(complete_lines) < self._seen_lines
            head_changed = (
                first_attempt_id is None
                and self._last_first_line is not None
                and first_line_fp != self._last_first_line
            )
            if attempt_changed or truncated or head_changed:
                self._seen_lines = 0

        self._last_attempt_id = first_attempt_id
        self._last_first_line = first_line_fp
        self._offset = len(complete_bytes)

        if len(complete_lines) <= self._seen_lines:
            return []

        new_raw_lines = complete_lines[self._seen_lines :]
        self._seen_lines = len(complete_lines)

        events: list[dict[str, Any]] = []
        for raw_line in new_raw_lines:
            parsed = self._parse_line(raw_line, self._max_line_bytes)
            if parsed is not None:
                events.append(parsed)
        return events
