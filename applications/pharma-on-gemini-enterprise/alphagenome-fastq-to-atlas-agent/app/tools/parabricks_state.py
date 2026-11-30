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

"""Per-user ADK session state isolation and cryptographic multi-turn confirmation tokens."""

from __future__ import annotations

import copy
import hashlib
import os
import secrets
from datetime import UTC, datetime
from typing import Any

from google.adk.tools.tool_context import ToolContext

from app.tools.parabricks_config import (
    USER_CUSTOM_DATASETS_STATE_KEY,
    USER_RUN_REGISTRY_STATE_KEY,
)

# Local fallback stores used ONLY in unit tests / local CLI calls when GOOGLE_CLOUD_AGENT_ENGINE_ID is unset
_LOCAL_TEST_CUSTOM_DATASETS: dict[str, dict[str, Any]] = {}
_LOCAL_TEST_RUN_REGISTRY: dict[str, dict[str, Any]] = {}
_IMPERSONATED_CRED_CACHE: dict[tuple[str, str], Any] = {}


def reset_local_parabricks_state_for_tests() -> None:
    """Clear local non-Agent-Engine test stores and credential cache between unit tests."""
    _LOCAL_TEST_CUSTOM_DATASETS.clear()
    _LOCAL_TEST_RUN_REGISTRY.clear()
    _IMPERSONATED_CRED_CACHE.clear()


def _use_tool_context_state(tool_context: ToolContext | None) -> bool:
    """Return True when ADK `ToolContext.state` is available; fail closed in production if missing."""
    if tool_context is not None and getattr(tool_context, "state", None) is not None:
        raw_uid = getattr(tool_context, "user_id", None)
        if not isinstance(raw_uid, str) or not raw_uid.strip():
            raise PermissionError(
                "Authenticated ToolContext.user_id is required to access per-user Parabricks state."
            )
        return True
    if os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
        raise PermissionError(
            "Authenticated ADK ToolContext is required in Agent Engine production environments."
        )
    return False


def _validate_tool_caller_or_error(
    tool_context: ToolContext | None,
) -> dict[str, Any] | None:
    """Validate ToolContext identity before any state or GCP operation.

    - In production (`GOOGLE_CLOUD_AGENT_ENGINE_ID` set) with missing `tool_context`,
      raises `PermissionError` immediately (fail-closed wiring violation).
    - When a `ToolContext` is supplied with an empty/whitespace `user_id`, returns a
      structured error dict cleanly at the tool boundary.
    """
    if tool_context is None:
        _use_tool_context_state(None)
        return None
    try:
        _use_tool_context_state(tool_context)
    except PermissionError as exc:
        return {
            "valid": False,
            "status": "error",
            "error": str(exc),
        }
    return None


def _current_user_id(tool_context: ToolContext | None) -> str:
    """Return the authenticated caller's user_id (or 'local-test-user' outside Agent Engine)."""
    if _use_tool_context_state(tool_context):
        return str(getattr(tool_context, "user_id", "")).strip()
    return "local-test-user"


def _current_invocation_id(tool_context: ToolContext | None) -> str:
    """Return the current ADK turn `invocation_id` for turn-separated confirmation binding."""
    if tool_context is not None:
        inv = getattr(tool_context, "invocation_id", None)
        if inv:
            return str(inv)
    return f"local-inv-{secrets.token_hex(6)}"


def _record_visible_to_caller(record: Any, caller_uid: str) -> bool:
    """Return True only if `record` is a dict owned by `caller_uid` (constant-time UTF-8 compare)."""
    if not isinstance(record, dict):
        return False
    owner = record.get("owner_user_id")
    if not isinstance(owner, str) or not owner.strip():
        return False
    return secrets.compare_digest(
        owner.strip().encode("utf-8"),
        caller_uid.encode("utf-8"),
    )


def _load_user_datasets(tool_context: ToolContext | None) -> dict[str, dict[str, Any]]:
    """Load per-user custom datasets from ADK `ToolContext.state` (partitioned by `user_id`)."""
    if _use_tool_context_state(tool_context):
        assert tool_context is not None
        caller_uid = _current_user_id(tool_context)
        raw = tool_context.state.get(USER_CUSTOM_DATASETS_STATE_KEY, {})
        if isinstance(raw, dict):
            return {
                k: copy.deepcopy(v)
                for k, v in raw.items()
                if _record_visible_to_caller(v, caller_uid)
            }
        return {}
    return copy.deepcopy(_LOCAL_TEST_CUSTOM_DATASETS)


def _save_user_datasets(
    tool_context: ToolContext | None,
    datasets: dict[str, dict[str, Any]],
) -> None:
    """Persist per-user custom datasets into ADK `ToolContext.state` without clobbering other users."""
    if _use_tool_context_state(tool_context):
        assert tool_context is not None
        caller_uid = _current_user_id(tool_context)
        existing = tool_context.state.get(USER_CUSTOM_DATASETS_STATE_KEY, {})
        merged: dict[str, Any] = {}
        if isinstance(existing, dict):
            for k, v in existing.items():
                if not _record_visible_to_caller(v, caller_uid):
                    merged[k] = v
        for k, v in datasets.items():
            rec = copy.deepcopy(v)
            rec["owner_user_id"] = caller_uid
            merged[k] = rec
        tool_context.state[USER_CUSTOM_DATASETS_STATE_KEY] = merged
        return
    _LOCAL_TEST_CUSTOM_DATASETS.clear()
    _LOCAL_TEST_CUSTOM_DATASETS.update(copy.deepcopy(datasets))


def _load_user_run_registry(
    tool_context: ToolContext | None,
) -> dict[str, dict[str, Any]]:
    """Load per-user pipeline run registry from ADK `ToolContext.state`."""
    if _use_tool_context_state(tool_context):
        assert tool_context is not None
        caller_uid = _current_user_id(tool_context)
        raw = tool_context.state.get(USER_RUN_REGISTRY_STATE_KEY, {})
        if isinstance(raw, dict):
            return {
                k: copy.deepcopy(v)
                for k, v in raw.items()
                if _record_visible_to_caller(v, caller_uid)
            }
        return {}
    return copy.deepcopy(_LOCAL_TEST_RUN_REGISTRY)


def _save_user_run_registry(
    tool_context: ToolContext | None,
    registry: dict[str, dict[str, Any]],
) -> None:
    """Persist per-user pipeline run registry into ADK `ToolContext.state` without clobbering others."""
    if _use_tool_context_state(tool_context):
        assert tool_context is not None
        caller_uid = _current_user_id(tool_context)
        existing = tool_context.state.get(USER_RUN_REGISTRY_STATE_KEY, {})
        merged: dict[str, Any] = {}
        if isinstance(existing, dict):
            for k, v in existing.items():
                if not _record_visible_to_caller(v, caller_uid):
                    merged[k] = v
        for k, v in registry.items():
            rec = copy.deepcopy(v)
            rec["owner_user_id"] = caller_uid
            merged[k] = rec
        tool_context.state[USER_RUN_REGISTRY_STATE_KEY] = merged
        return
    _LOCAL_TEST_RUN_REGISTRY.clear()
    _LOCAL_TEST_RUN_REGISTRY.update(copy.deepcopy(registry))


def _mint_step1_confirmation_token(cleanup_option: str) -> str:
    """Mint a cryptographically random Step-1 confirmation token."""
    nonce = secrets.token_urlsafe(16)
    if cleanup_option == "delete_all_resources":
        return f"CONFIRM-OUTPUT-ASK1-{nonce}"
    return f"CONFIRM-KEEP-STORAGE-{nonce}"


def _mint_step2_output_delete_token() -> str:
    """Mint a distinct cryptographically random Step-2 final output-deletion token."""
    return f"FINAL-OUTPUT-ASK2-{secrets.token_urlsafe(16)}"


def _constant_time_token_match(provided: str, expected: str) -> bool:
    """Compare UTF-8 confirmation tokens in constant time."""
    if not provided or not expected:
        return False
    return secrets.compare_digest(
        provided.strip().encode("utf-8"),
        expected.strip().encode("utf-8"),
    )


def _generate_run_id(seed_text: str) -> str:
    """Generate a unique canonical `pb-<10 hex>` run ID."""
    ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    digest = hashlib.sha256(
        f"{seed_text}:{ts}:{secrets.token_hex(8)}".encode()
    ).hexdigest()[:10]
    return f"pb-{digest}"
