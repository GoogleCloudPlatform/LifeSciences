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

"""Open Agentic Science Engine (OASE) Hub auth token management and seed-staging facade.

Re-exports campaign seed validation (:mod:`scicore.seed_validation`), SciArchitect
bundle assembly (:mod:`scicore.sciarchitect_bundle`), and WebDAV seed staging
(:mod:`scicore.webdav_staging`) alongside :class:`HubToken` for credentials caching
and HTTP token refresh via :func:`scicore.hub_transport.direct_https`.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from scicore import hub_transport as _ht
from scicore import iap_transport as _iap
from scicore import timeouts as _timeouts
from scicore.sciarchitect_bundle import (
    build_seed_bundle_from_sciarchitect_run,
)
from scicore.seed_validation import (
    ACCEPTED_STATES,
    CAMPAIGN_SEED_CHECKSUM_ALGORITHM,
    CAMPAIGN_SEED_SCHEMA,
    CAMPAIGN_SEED_VERSION,
    CAPABILITY,
    CRITICAL_OASE_TEMPLATES,
    DEFAULT_AGENT_MODEL,
    DEFAULT_OASE_TEMPLATE_SOURCE_URLS,
    ENV_HUB_URL,
    ENV_OASE_PROGRAM,
    ENV_OASE_PROJECT,
    ENV_PROGRAM,
    ENV_PROJECT,
    FAILED_STATES,
    OASE_CAMPAIGN_SEED_SCHEMA,
    OASE_CAMPAIGN_SEED_V2_SCHEMA,
    SEED_CHECKSUMS_DIGEST_FORMAT,
    SEED_CHECKSUMS_MANIFEST_DIGEST_ALGORITHM,
    SEED_CHECKSUMS_SCHEMA,
    SSO_INLINE_DATA_LIMIT_BYTES,
    VALID_AGENT_MODELS,
    VALID_CAMPAIGN_SEED_SCHEMAS,
    VALID_HARNESS_CONFIGS,
    VALID_SEED_MODES,
    VALID_SPONSOR_GATE_POLICIES,
    VALID_STAGE_ENTRY_POINTS,
    WEBDAV_HARD_CEILING_BYTES,
    WEBDAV_MAX_PUT_BYTES,
    WEBDAV_MKCOL_OK,
    WEBDAV_PUT_OK,
    StatusRequest,
    _unavailable,
    build_campaign_seed_from_byo,
    build_campaign_seed_from_sciarchitect,
    build_seed_checksums_manifest,
    check_seed_pmids_exist,
    compute_campaign_seed_checksum,
    labels_to_map,
    normalize_pmid_lists_in_markdown,
    validate_campaign_seed,
)
from scicore.seed_validation import (
    _normalize_companion_files as _normalize_companion_files,
)
from scicore.seed_validation import (
    _validate_safe_rel_path as _validate_safe_rel_path,
)
from scicore.seed_validation import (
    _validate_safe_slug as _validate_safe_slug,
)
from scicore.webdav_staging import (
    stage_seed_bundle_over_webdav,
    stage_seed_over_webdav,
)


def _default_scion_bin() -> str:
    found = shutil.which("scion")
    if found:
        return found
    local_bin = os.path.expanduser("~/.local/bin/scion")
    return local_bin if os.path.exists(local_bin) else "scion"


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]: ...


def _default_runner(
    argv: Sequence[str], *, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = list(argv)
    if cmd and cmd[0] == "scion":
        cmd[0] = _default_scion_bin()
    return subprocess.run(
        cmd,
        input=input,
        capture_output=True,
        text=True,
        timeout=_timeouts.get("service_call_s"),
    )


class HubToken:
    """The Hub bearer token ``scion`` keeps in ``~/.scion/credentials.json`` (or ``SCION_BEARER_TOKEN``).

    The token lives about fifteen minutes. When it has expired, ``refresh_argv``
    (``scion hub status``) is run once and the file re-read; if it is still
    expired, that is a refused token and it is reported as one.
    """

    REFRESH_BUFFER = _dt.timedelta(minutes=2)

    def __init__(
        self,
        hub_url: str,
        *,
        path: str | None = None,
        refresh_argv: Sequence[str] = ("scion", "hub", "status"),
        runner: Runner = _default_runner,
        now: Callable[[], _dt.datetime] = lambda: _dt.datetime.now(_dt.UTC),
        refresh_http: Callable[[str, str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.path = Path(path or os.path.expanduser("~/.scion/credentials.json"))
        self.refresh_argv = list(refresh_argv)
        self.runner = runner
        self.now = now
        self.refresh_http = refresh_http

    def _read_entry(self) -> tuple[str, _dt.datetime | None, str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise _unavailable(
                f"token refused: cannot read Hub credentials at {self.path}: {exc}",
                "Run `scion hub auth login` (or set SCION_BEARER_TOKEN) to sign in to the Hub.",
            ) from exc
        entry = (data.get("hubs") or {}).get(self.hub_url)
        if not entry or not entry.get("accessToken"):
            raise _unavailable(
                f"token refused: no Hub credentials for {self.hub_url} in {self.path}",
                f"Sign in to {self.hub_url} with `scion hub auth login` or set SCION_BEARER_TOKEN.",
            )
        exp = entry.get("expiresAt")
        when = None
        if exp:
            try:
                when = _dt.datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=_dt.UTC)
            except (ValueError, TypeError, AttributeError):
                when = None
        refresh_tok = str(entry.get("refreshToken") or "").strip()
        cached_user = dict(entry["user"]) if isinstance(entry.get("user"), dict) else {}
        return entry["accessToken"], when, refresh_tok, cached_user

    def _read(self) -> tuple[str, _dt.datetime | None]:
        tok, when, _rt, _usr = self._read_entry()
        return tok, when

    def _try_http_refresh(
        self, refresh_tok: str, cached_user: dict[str, Any]
    ) -> str | None:
        if not refresh_tok:
            return None
        refresh_url = f"{self.hub_url}/api/v1/auth/refresh"
        payload = json.dumps({"refreshToken": refresh_tok})
        try:
            if self.refresh_http is not None:
                ref_resp = self.refresh_http(refresh_url, payload)
            else:
                ans = _ht.direct_https(
                    "POST",
                    refresh_url,
                    {"Content-Type": "application/json"},
                    payload,
                    timeout=_timeouts.get("auth_token_s"),
                )
                if ans.status < 200 or ans.status >= 300:
                    rejection = _iap.detect_iap_response(
                        ans.status,
                        getattr(ans, "headers", None),
                        getattr(ans, "body", None),
                    )
                    if rejection is not None:
                        t_mode = str(getattr(ans, "transport_mode", "") or "")
                        raise RuntimeError(
                            _iap.format_iap_error(
                                refresh_url,
                                "POST",
                                rejection,
                                body=str(getattr(ans, "body", "") or ""),
                                transport_sent=bool(t_mode),
                                transport_mode=t_mode,
                                transport_source=str(
                                    getattr(ans, "transport_source", "") or ""
                                ),
                            )
                        )
                    return None
                ref_resp = json.loads(ans.body)
        except Exception as exc:
            # IAP / transport-auth failures are not a reason to fall back to another
            # login method: surface them instead of masking the real cause.
            if _iap.is_transport_error(exc):
                raise
            return None
        if not isinstance(ref_resp, dict):
            return None
        ref_access = str(ref_resp.get("accessToken") or "").strip()
        if not ref_access:
            return None
        raw_exp = ref_resp.get("expiresIn", 900)
        if isinstance(raw_exp, bool) or raw_exp is None:
            exp_seconds = 900
        else:
            try:
                exp_seconds = int(raw_exp)
            except (TypeError, ValueError):
                exp_seconds = 900
            if exp_seconds <= 0:
                exp_seconds = 900
        exp_time = (
            (self.now() + _dt.timedelta(seconds=exp_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        existing: dict[str, Any] = {"version": 1, "hubs": {}}
        try:
            loaded = json.loads(self.path.read_text())
            if isinstance(loaded, dict) and isinstance(loaded.get("hubs"), dict):
                existing = loaded
        except (OSError, ValueError):
            pass
        existing["hubs"][self.hub_url] = {
            "accessToken": ref_access,
            "refreshToken": str(ref_resp.get("refreshToken") or refresh_tok),
            "expiresAt": exp_time,
            "user": ref_resp.get("user")
            if isinstance(ref_resp.get("user"), dict)
            else cached_user,
        }
        try:
            from scicore import figure_waiver as _fw

            _fw.write_private_json(str(self.path), existing)
        except OSError:
            pass
        return ref_access

    def get(self) -> str:
        explicit = (
            os.environ.get("SCION_BEARER_TOKEN", "").strip()
            or os.environ.get("SCION_HUB_TOKEN", "").strip()
        )
        if explicit:
            return explicit
        tok, exp, refresh_tok, cached_user = self._read_entry()
        if exp is None or exp > self.now() + self.REFRESH_BUFFER:
            return tok
        rotated = self._try_http_refresh(refresh_tok, cached_user)
        if rotated:
            return rotated
        try:
            self.runner(self.refresh_argv)
        except (OSError, subprocess.SubprocessError) as exc:
            if exp > self.now():
                return tok
            raise _unavailable(
                f"token refused: Hub token expired at {exp.isoformat()} and "
                f"`{' '.join(self.refresh_argv)}` could not run: {exc}",
                "Install the scion CLI or run `scion hub status` by hand to refresh the token.",
            ) from exc
        tok, exp = self._read()
        if exp is not None and exp <= self.now():
            raise _unavailable(
                f"token refused: Hub token still expired ({exp.isoformat()}) after refresh",
                "Run `scion hub auth login` to sign in again.",
            )
        return tok


__all__ = [
    "ACCEPTED_STATES",
    "CAMPAIGN_SEED_CHECKSUM_ALGORITHM",
    "CAMPAIGN_SEED_SCHEMA",
    "CAMPAIGN_SEED_VERSION",
    "CAPABILITY",
    "CRITICAL_OASE_TEMPLATES",
    "DEFAULT_AGENT_MODEL",
    "DEFAULT_OASE_TEMPLATE_SOURCE_URLS",
    "ENV_HUB_URL",
    "ENV_OASE_PROGRAM",
    "ENV_OASE_PROJECT",
    "ENV_PROGRAM",
    "ENV_PROJECT",
    "FAILED_STATES",
    "OASE_CAMPAIGN_SEED_SCHEMA",
    "OASE_CAMPAIGN_SEED_V2_SCHEMA",
    "SEED_CHECKSUMS_DIGEST_FORMAT",
    "SEED_CHECKSUMS_MANIFEST_DIGEST_ALGORITHM",
    "SEED_CHECKSUMS_SCHEMA",
    "SSO_INLINE_DATA_LIMIT_BYTES",
    "VALID_AGENT_MODELS",
    "VALID_CAMPAIGN_SEED_SCHEMAS",
    "VALID_HARNESS_CONFIGS",
    "VALID_SEED_MODES",
    "VALID_SPONSOR_GATE_POLICIES",
    "VALID_STAGE_ENTRY_POINTS",
    "WEBDAV_HARD_CEILING_BYTES",
    "WEBDAV_MAX_PUT_BYTES",
    "WEBDAV_MKCOL_OK",
    "WEBDAV_PUT_OK",
    "HubToken",
    "Runner",
    "StatusRequest",
    "build_campaign_seed_from_byo",
    "build_campaign_seed_from_sciarchitect",
    "build_seed_bundle_from_sciarchitect_run",
    "build_seed_checksums_manifest",
    "check_seed_pmids_exist",
    "compute_campaign_seed_checksum",
    "labels_to_map",
    "normalize_pmid_lists_in_markdown",
    "stage_seed_bundle_over_webdav",
    "stage_seed_over_webdav",
    "validate_campaign_seed",
]
