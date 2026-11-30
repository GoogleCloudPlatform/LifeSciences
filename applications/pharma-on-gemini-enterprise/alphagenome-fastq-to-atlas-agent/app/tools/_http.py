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

"""Shared async HTTP helpers with retry/backoff for genomic annotation APIs.

Uses `httpx.AsyncClient` when available and falls back to `asyncio.to_thread` +
standard library `urllib.request` if `httpx` is not installed in a minimal test
environment.
"""

import asyncio
import json
import logging
import urllib.parse
import urllib.request
from typing import Any

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3
_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
_DEFAULT_HEADERS = {
    "User-Agent": "AlphaGenome-Variant-Agent-ADK/0.1.0 (GoogleCloudLifeSciences)",
    "Accept": "application/json",
}


def _urllib_get(
    url: str,
    params: dict[str, Any] | None,
    headers: dict[str, str],
) -> str:
    full_url = url
    if params:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        sep = "&" if "?" in url else "?"
        full_url = f"{url}{sep}{qs}"
    req = urllib.request.Request(full_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        return resp.read().decode("utf-8")


def _urllib_post(
    url: str,
    json_body: dict[str, Any],
    headers: dict[str, str],
) -> str:
    body_bytes = json.dumps(json_body).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        return resp.read().decode("utf-8")


async def get_json(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | list[Any]:
    """Perform an async GET request and return parsed JSON with retry logic."""
    merged_headers = {**_DEFAULT_HEADERS, **(headers or {})}
    if httpx is None:
        raw = await asyncio.to_thread(_urllib_get, url, params, merged_headers)
        return json.loads(raw) if raw else {}

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers=merged_headers,
    ) as client:
        for attempt in range(_MAX_RETRIES):
            try:
                resp = await client.get(url, params=params)
                if (
                    resp.status_code in _RETRY_STATUS_CODES
                    and attempt < _MAX_RETRIES - 1
                ):
                    wait = 2**attempt
                    logger.warning(
                        "HTTP %d from %s, retrying in %ds...",
                        resp.status_code,
                        url,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError:
                raise
            except httpx.HTTPError as exc:
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2**attempt)
                    continue
                raise exc
    return {}


async def post_json(
    url: str,
    json_body: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | list[Any]:
    """Perform an async POST request with a JSON body and return parsed JSON."""
    merged_headers = {
        **_DEFAULT_HEADERS,
        "Content-Type": "application/json",
        **(headers or {}),
    }
    if httpx is None:
        raw = await asyncio.to_thread(_urllib_post, url, json_body, merged_headers)
        return json.loads(raw) if raw else {}

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers=merged_headers,
    ) as client:
        for attempt in range(_MAX_RETRIES):
            try:
                resp = await client.post(url, json=json_body)
                if (
                    resp.status_code in _RETRY_STATUS_CODES
                    and attempt < _MAX_RETRIES - 1
                ):
                    wait = 2**attempt
                    logger.warning(
                        "HTTP %d from %s, retrying in %ds...",
                        resp.status_code,
                        url,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError:
                raise
            except httpx.HTTPError as exc:
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2**attempt)
                    continue
                raise exc
    return {}


async def get_text(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    """Perform an async GET request and return raw response text."""
    merged_headers = {**_DEFAULT_HEADERS, **(headers or {})}
    if httpx is None:
        return await asyncio.to_thread(_urllib_get, url, params, merged_headers)

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers=merged_headers,
    ) as client:
        for attempt in range(_MAX_RETRIES):
            try:
                resp = await client.get(url, params=params)
                if (
                    resp.status_code in _RETRY_STATUS_CODES
                    and attempt < _MAX_RETRIES - 1
                ):
                    await asyncio.sleep(2**attempt)
                    continue
                resp.raise_for_status()
                return resp.text
            except httpx.HTTPStatusError:
                raise
            except httpx.HTTPError as exc:
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2**attempt)
                    continue
                raise exc
    return ""
