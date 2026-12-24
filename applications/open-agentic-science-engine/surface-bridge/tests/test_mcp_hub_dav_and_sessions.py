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
"""Offline deterministic unit tests for MCP Hub/WebDAV, transport, sessions, relay, and bootstrap."""

from __future__ import annotations

import http.client
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scicore import hub_transport, oase_client
from tools.mcp_server import (
    hub_dav,
    inbound_relay,
    project_bootstrap,
    session_store,
    transport,
)

HUB_URL = "https://hub.example.org"
PROJ_A = "00000000-0000-4000-8000-00000000000a"
PROJ_B = "00000000-0000-4000-8000-00000000000b"
TEST_SA = "oase-runner@example-gcp-proj.iam.gserviceaccount.com"

_ENV_VARS_TO_CLEAR = (
    "SCION_HUB_URL",
    "SCION_HUB_ENDPOINT",
    "SCION_BEARER_TOKEN",
    "SCION_HUB_TOKEN",
    "SCION_USE_ADC_BEARER",
    "SCION_TRANSPORT_MODE",
    "SCION_TRANSPORT_TOKEN_FILE",
    "SCION_TRANSPORT_TOKEN",
    "SCION_TRANSPORT_AUDIENCE",
    "SCION_CONTEXT_PATH",
    "OASE_IAP_CREDENTIALS_PATH",
    "SCION_IAP_CLIENT_ID",
    "SCION_IAP_CLIENT_SECRET",
    "SCION_IAP_REFRESH_TOKEN",
    "SCION_PREFER_CLI",
    "SCION_FORCE_HUB_REST",
    "SCION_BIN",
    "GCLOUD_BIN",
    "SCION_CWD",
    "SCION_CREDENTIALS_PATH",
    "SCION_SESSION_ID",
    "OASE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "GEMINI_AGENT_SESSION_ID",
    "SCION_SESSION_STATE_DIR",
    "DDE_HUB_PROJECT_ID",
    "OASE_PROJECT",
    "OASE_PROJECT_NAME",
    "DDE_PROGRAM_SLUG",
    "OASE_PROGRAM_SLUG",
    "OASE_ALLOWED_LOCAL_ROOT",
    "OASE_DRAFT_STAGING_DIR",
    "OASE_SESSION_DB_PATH",
    "SCION_RAW_IO_DB",
    "OASE_GATEWAY_URL",
    "GEMINI_AGENT_GATEWAY_URL",
    "SCION_MCP_HTTP_TOKEN_FILE",
    "OASE_DAV_CACHE_DIR",
    "OASE_DAV_STAGED_DIR",
    "OASE_DAV_INLINE_MAX_BYTES",
    "OASE_HUB_MAX_RESPONSE_BYTES",
    "OASE_SURFACE_ID",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolates HOME, XDG config, session state, and caches per test."""
    for key in _ENV_VARS_TO_CLEAR:
        monkeypatch.delenv(key, raising=False)

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "sessions"
    dav_cache = tmp_path / "dav_cache"
    dav_staged = tmp_path / "dav_staged"

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(state_dir))
    monkeypatch.setenv("OASE_DAV_CACHE_DIR", str(dav_cache))
    monkeypatch.setenv("OASE_DAV_STAGED_DIR", str(dav_staged))
    monkeypatch.setenv("SCION_HUB_URL", HUB_URL)
    monkeypatch.setenv("SCION_BEARER_TOKEN", "test-tok")

    session_store.reset_session_bindings()
    with hub_dav._DAV_READ_CACHE_LOCK:
        hub_dav._DAV_READ_CACHE.clear()
        hub_dav._DAV_META_CACHE.clear()
    with hub_transport._SHARED_DAV_LOCK:
        hub_transport._SHARED_DAV_LRU.clear()

    yield fake_home

    session_store.reset_session_bindings()
    with hub_dav._DAV_READ_CACHE_LOCK:
        hub_dav._DAV_READ_CACHE.clear()
        hub_dav._DAV_META_CACHE.clear()
    with hub_transport._SHARED_DAV_LOCK:
        hub_transport._SHARED_DAV_LRU.clear()


def _make_propfind_xml(entries: list[tuple[str, bool, str, str]]) -> str:
    """Builds a WebDAV PROPFIND multistatus XML document."""
    blocks = []
    for href, is_dir, size_text, mtime in entries:
        rtype = "<D:collection/>" if is_dir else ""
        size_el = (
            f"<D:getcontentlength>{size_text}</D:getcontentlength>"
            if size_text is not None
            else ""
        )
        blocks.append(
            "<D:response>"
            f"<D:href>{href}</D:href>"
            "<D:propstat><D:prop>"
            f"<D:resourcetype>{rtype}</D:resourcetype>"
            f"{size_el}"
            f"<D:getlastmodified>{mtime}</D:getlastmodified>"
            "</D:prop></D:propstat>"
            "</D:response>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:multistatus xmlns:D="DAV:">' + "".join(blocks) + "</D:multistatus>"
    )


def _sample_byo_seed() -> dict[str, Any]:
    return oase_client.build_campaign_seed_from_byo(
        indication="idiopathic pulmonary fibrosis",
        scientific_objective="Evaluate synthetic target inhibition in fibrosis",
        target_gene="TESTGENE1",
        hypothesis_statement="Inhibiting TESTGENE1 reduces fibrotic collagen deposition.",
        falsifiable_predictions=[
            "Knockdown reduces COL1A1 mRNA by >50% in primary fibroblasts."
        ],
        modality="small_molecule_inhibitor",
        verified_pmids=["12345678"],
    )


def _make_fake_scion_bin(tmp_path: Path) -> Path:
    is_win = sys.platform == "win32" or os.name == "nt"
    fake_bin = tmp_path / ("fake-scion.cmd" if is_win else "fake-scion")
    fake_bin.write_text(
        "@echo off\r\nexit /b 0\r\n" if is_win else "#!/bin/sh\nexit 0\n",
        encoding="utf-8",
        newline="",
    )
    if not is_win:
        fake_bin.chmod(0o755)
    return fake_bin


# =============================================================================
# 1. tools/mcp_server/hub_dav.py
# =============================================================================


class TestHubAuthAndDirectTransport:
    def test_ensure_host_env_and_cli_selection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = hub_dav._ensure_host_env(require_hub_url=True)
        assert env["SCION_HUB_ENDPOINT"] == HUB_URL
        assert str(tmp_path / "home" / ".local" / "bin") in env["PATH"].split(
            os.pathsep
        )

        monkeypatch.delenv("SCION_HUB_URL", raising=False)
        env_optional = hub_dav._ensure_host_env(require_hub_url=False)
        assert "SCION_HUB_ENDPOINT" not in env_optional

        # Default uses Hub REST even when a scion binary exists.
        fake_bin = _make_fake_scion_bin(tmp_path)
        monkeypatch.setenv("SCION_BIN", str(fake_bin))
        assert hub_dav._scion_bin(str(tmp_path / "home")) == str(fake_bin)
        assert hub_dav._has_scion_cli() is True
        assert hub_dav._use_scion_cli() is False

        # Opting into CLI enables it; SCION_FORCE_HUB_REST overrides back to REST.
        monkeypatch.setenv("SCION_PREFER_CLI", "1")
        assert hub_dav._use_scion_cli() is True
        monkeypatch.setenv("SCION_FORCE_HUB_REST", "1")
        assert hub_dav._has_scion_cli() is False
        assert hub_dav._use_scion_cli() is False

        # Local ~/.local/bin/scion detection when SCION_BIN unset.
        monkeypatch.delenv("SCION_BIN", raising=False)
        monkeypatch.delenv("SCION_FORCE_HUB_REST", raising=False)
        is_win = sys.platform == "win32" or os.name == "nt"
        local_scion = (
            tmp_path / "home" / ".local" / "bin" / ("scion.cmd" if is_win else "scion")
        )
        local_scion.parent.mkdir(parents=True, exist_ok=True)
        local_scion.write_text(
            "@echo off\r\nexit /b 0\r\n" if is_win else "#!/bin/sh\nexit 0\n",
            encoding="utf-8",
            newline="",
        )
        if not is_win:
            local_scion.chmod(0o755)
        # normcase: on Windows shutil.which appends the PATHEXT casing (e.g. `.CMD`).
        assert os.path.normcase(
            hub_dav._scion_bin(str(tmp_path / "home"))
        ) == os.path.normcase(str(local_scion))
        assert hub_dav._has_scion_cli() is True

    def test_ensure_host_env_windows_pathsep_and_gcloud_bin_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        win_sdk_bin = (
            r"C:\Users\scientist\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin"
        )
        win_tools = r"D:\Tools"
        monkeypatch.setattr(hub_dav.os, "pathsep", ";")
        monkeypatch.setenv("PATH", f"{win_sdk_bin};{win_tools}")

        env = hub_dav._ensure_host_env(require_hub_url=True)
        parts = env["PATH"].split(";")
        local_bin = os.path.join(str(tmp_path / "home"), ".local", "bin")
        assert parts == [local_bin, win_sdk_bin, win_tools]

        # Re-running when local_bin is already on PATH does not duplicate it.
        monkeypatch.setenv("PATH", env["PATH"])
        env2 = hub_dav._ensure_host_env(require_hub_url=True)
        assert env2["PATH"].split(";") == [local_bin, win_sdk_bin, win_tools]

        # _gcloud_bin resolves gcloud.cmd via shutil.which using env["PATH"]
        seen_which: list[tuple[str, str | None]] = []

        def fake_which(cmd: str, path: str | None = None) -> str | None:
            seen_which.append((cmd, path))
            if cmd == "gcloud":
                return rf"{win_sdk_bin}\gcloud.cmd"
            return None

        monkeypatch.setattr(hub_dav.shutil, "which", fake_which)
        resolved = hub_dav._gcloud_bin(env)
        assert resolved == rf"{win_sdk_bin}\gcloud.cmd"
        assert seen_which[-1] == ("gcloud", env["PATH"])

        # Explicit GCLOUD_BIN is resolved via shutil.which(explicit, path=...) so
        # extensionless Windows paths / aliases pick up .cmd, and missing overrides
        # stay fail-closed (never falling back to bare "gcloud").
        def fake_which_override(cmd: str, path: str | None = None) -> str | None:
            seen_which.append((cmd, path))
            if cmd in (r"D:\custom\gcloud", "gcloud-custom"):
                return r"D:\custom\gcloud.cmd"
            if cmd == "gcloud":
                return rf"{win_sdk_bin}\gcloud.cmd"
            return None

        monkeypatch.setattr(hub_dav.shutil, "which", fake_which_override)
        monkeypatch.setenv("GCLOUD_BIN", r"D:\custom\gcloud")
        assert hub_dav._gcloud_bin(env) == r"D:\custom\gcloud.cmd"
        assert seen_which[-1] == (r"D:\custom\gcloud", env["PATH"])

        monkeypatch.setenv("GCLOUD_BIN", "gcloud-custom")
        assert hub_dav._gcloud_bin(env) == r"D:\custom\gcloud.cmd"

        monkeypatch.setenv("GCLOUD_BIN", r"D:\missing\gcloud")
        assert hub_dav._gcloud_bin(env) == r"D:\missing\gcloud"
        monkeypatch.delenv("GCLOUD_BIN")

        # Fallback to bare "gcloud" when not found on PATH
        monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: None)
        assert hub_dav._gcloud_bin(env) == "gcloud"

        # ADC login subprocess receives the shutil.which-resolved gcloud path
        monkeypatch.delenv("SCION_BEARER_TOKEN", raising=False)
        monkeypatch.setenv("SCION_USE_ADC_BEARER", "1")
        monkeypatch.setattr(hub_dav.shutil, "which", fake_which)
        captured_argv: list[list[str]] = []

        def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            captured_argv.append(list(argv))
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout="win-adc-tok\n", stderr=""
            )

        monkeypatch.setattr(hub_dav.subprocess, "run", fake_run)
        assert hub_dav._ensure_hub_token() == "win-adc-tok"
        assert captured_argv == [
            [
                rf"{win_sdk_bin}\gcloud.cmd",
                "auth",
                "application-default",
                "print-access-token",
            ]
        ]

        # Runtime OSError with explicit GCLOUD_BIN emits actionable GCLOUD_BIN remediation
        monkeypatch.setenv("GCLOUD_BIN", r"D:\missing\gcloud.cmd")

        def fake_missing(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("No such file")

        monkeypatch.setattr(hub_dav.subprocess, "run", fake_missing)
        with pytest.raises(RuntimeError, match="GCLOUD_BIN"):
            hub_dav._ensure_hub_token()
        monkeypatch.delenv("GCLOUD_BIN")

    def test_is_transient_status_and_direct_https_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert hub_dav._is_transient_status(503) is True
        assert hub_dav._is_transient_status(429) is True
        assert hub_dav._is_transient_status(404) is False

        # 200 OK
        def fake_ok(*_a: Any, **_kw: Any) -> hub_transport.HttpAnswer:
            return hub_transport.HttpAnswer(200, {"content-type": "text/plain"}, "ok")

        monkeypatch.setattr(hub_transport, "direct_https", fake_ok)
        assert hub_dav._direct_https_request(f"{HUB_URL}/ping") == "ok"

        # 500 error raises with remediation
        def fake_500(*_a: Any, **_kw: Any) -> hub_transport.HttpAnswer:
            return hub_transport.HttpAnswer(500, {}, "boom", attempts=3)

        monkeypatch.setattr(hub_transport, "direct_https", fake_500)
        with pytest.raises(RuntimeError, match="HTTP 500 after 3 attempt"):
            hub_dav._direct_https_request(f"{HUB_URL}/fail")

        # HTML Sign-in challenge rejected fail-closed
        def fake_signin(*_a: Any, **_kw: Any) -> hub_transport.HttpAnswer:
            return hub_transport.HttpAnswer(200, {}, "<html><title>Signin</title>")

        monkeypatch.setattr(hub_transport, "direct_https", fake_signin)
        with pytest.raises(RuntimeError, match="authentication rejected"):
            hub_dav._direct_https_request(f"{HUB_URL}/signin")

        # ResponseTooLarge and HubNetworkError translated cleanly
        def fake_large(*_a: Any, **_kw: Any) -> Any:
            raise hub_transport.ResponseTooLarge(1024, "test", "body")

        monkeypatch.setattr(hub_transport, "direct_https", fake_large)
        with pytest.raises(RuntimeError, match="RESPONSE_TOO_LARGE"):
            hub_dav._direct_https_answer(f"{HUB_URL}/huge")

        def fake_net(*_a: Any, **_kw: Any) -> Any:
            raise hub_transport.HubNetworkError(
                "GET", f"{HUB_URL}/net", 2, OSError("down")
            )

        monkeypatch.setattr(hub_transport, "direct_https", fake_net)
        with pytest.raises(RuntimeError, match="network error"):
            hub_dav._direct_https_answer(f"{HUB_URL}/net")

    def test_direct_https_transient_retry_with_mocked_urlopen(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {"n": 0}

        class _FakeResp:
            status = 200

            def __init__(self) -> None:
                self.headers = {"Content-Type": "application/json"}

            def read(self, _n: int = -1) -> bytes:
                return b'{"ok":true}'

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        def fake_urlopen(req: Any, timeout: Any = None) -> _FakeResp:
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Unavailable", {}, io.BytesIO(b"retry")
                )
            return _FakeResp()

        ans = hub_transport.direct_https(
            "GET",
            f"{HUB_URL}/api/v1/projects",
            {"Authorization": "Bearer test-tok"},
            urlopen=fake_urlopen,
            sleep=lambda _s: None,
        )
        assert ans.status == 200
        assert ans.attempts == 2
        assert ans.retried == ["HTTP 503"]
        assert json.loads(ans.body) == {"ok": True}

    def test_ensure_hub_token_cached_refresh_and_adc_login(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Explicit env token
        assert hub_dav._ensure_hub_token() == "test-tok"
        monkeypatch.delenv("SCION_BEARER_TOKEN")

        cred_path = tmp_path / "home" / ".scion" / "credentials.json"
        cred_path.parent.mkdir(parents=True, exist_ok=True)
        future_exp = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
        cred_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "cached-tok",
                            "refreshToken": "ref-tok",
                            "expiresAt": future_exp,
                            "user": {"email": "u@example.org"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        assert hub_dav._ensure_hub_token() == "cached-tok"

        # 2. Token without expiresAt returned as-is
        cred_path.write_text(
            json.dumps({"hubs": {HUB_URL: {"accessToken": "noexp-tok"}}}),
            encoding="utf-8",
        )
        assert hub_dav._ensure_hub_token() == "noexp-tok"

        # 3. Expired token rotates via HTTP refresh token
        past_exp = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        cred_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "old-tok",
                            "refreshToken": "ref-tok",
                            "expiresAt": past_exp,
                            "user": {"email": "u@example.org"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            hub_dav,
            "_direct_https_request",
            lambda url, **kw: json.dumps(
                {
                    "accessToken": "rotated-tok",
                    "refreshToken": "ref-tok-2",
                    "expiresIn": 900,
                }
            ),
        )
        assert hub_dav._ensure_hub_token() == "rotated-tok"

        # 4. Refresh fails -> falls back to gcloud ADC -> SCION_USE_ADC_BEARER=1
        cred_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hubs": {
                        HUB_URL: {
                            "accessToken": "old-tok",
                            "refreshToken": "bad-ref",
                            "expiresAt": past_exp,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        def fail_refresh(url: str, **kw: Any) -> str:
            if url.endswith("/refresh"):
                raise RuntimeError("refresh failed")
            return json.dumps(
                {
                    "accessToken": "login-tok",
                    "refreshToken": "new-ref",
                    "expiresIn": 900,
                    "user": {"email": "u@example.org"},
                }
            )

        monkeypatch.setattr(hub_dav, "_direct_https_request", fail_refresh)
        monkeypatch.setattr(
            hub_dav.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=a[0], returncode=0, stdout="adc-tok\n", stderr=""
            ),
        )
        monkeypatch.setenv("SCION_USE_ADC_BEARER", "1")
        assert hub_dav._ensure_hub_token() == "adc-tok"

        # 5. Full ADC -> /api/v1/auth/login exchange & 0600 write
        monkeypatch.delenv("SCION_USE_ADC_BEARER")
        assert hub_dav._ensure_hub_token() == "login-tok"
        saved = json.loads(cred_path.read_text(encoding="utf-8"))
        assert saved["hubs"][HUB_URL]["accessToken"] == "login-tok"
        assert (os.stat(cred_path).st_mode & 0o777) == 0o600

        # 6. Login missing accessToken fails closed
        cred_path.unlink()
        monkeypatch.setattr(hub_dav, "_direct_https_request", lambda *a, **kw: "{}")
        with pytest.raises(RuntimeError, match="SCION_HUB_AUTH_ERROR"):
            hub_dav._ensure_hub_token()

        # 7. gcloud failure fails closed
        monkeypatch.setattr(
            hub_dav.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=a[0], returncode=1, stdout="", stderr="no adc"
            ),
        )
        with pytest.raises(RuntimeError, match="SCION_HUB_AUTH_ERROR"):
            hub_dav._ensure_hub_token()

    def test_impl_sso_http_dav_primitives_and_run_scion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, str, dict[str, str]]] = []

        def fake_ans(
            url: str,
            method: str = "GET",
            headers: dict[str, str] | None = None,
            data: Any = None,
            timeout: Any = None,
        ) -> hub_transport.HttpAnswer:
            seen.append((method, url, dict(headers or {})))
            if method == "MKCOL" and url.endswith("/bad"):
                return hub_transport.HttpAnswer(403, {}, "forbidden")
            if url.endswith("/signin"):
                return hub_transport.HttpAnswer(200, {}, "401 Unauthorized")
            return hub_transport.HttpAnswer(201, {"etag": '"e1"'}, '{"ok":1}')

        monkeypatch.setattr(hub_dav, "_direct_https_answer", fake_ans)

        assert (
            hub_dav._impl_sso_http(f"{HUB_URL}/x", headers=["X-Test: val"])
            == '{"ok":1}'
        )
        assert seen[-1][2]["Authorization"] == "Bearer test-tok"
        assert seen[-1][2]["X-Test"] == "val"

        st, body = hub_dav._impl_sso_http_status(
            f"{HUB_URL}/x",
            method="POST",
            headers=["Content-Type: application/json"],
            data="{}",
        )
        assert st == 201 and body == '{"ok":1}'

        gst, ghdrs, gbody = hub_dav._impl_dav_get(
            f"{HUB_URL}/dav/a", {"If-None-Match": '"e0"'}
        )
        assert gst == 201 and ghdrs["etag"] == '"e1"' and gbody == '{"ok":1}'
        with pytest.raises(RuntimeError, match="Hub authentication rejected"):
            hub_dav._impl_dav_get(f"{HUB_URL}/signin")

        pst, pbody = hub_dav._impl_dav_put(
            f"{HUB_URL}/dav/a", b"hello", extra_headers={"If-Match": '"e1"'}
        )
        assert pst == 201 and pbody == '{"ok":1}'

        assert hub_dav._impl_dav_mkcol(f"{HUB_URL}/dav/dir") == 201
        with pytest.raises(RuntimeError, match="WebDAV MKCOL failed"):
            hub_dav._impl_dav_mkcol(f"{HUB_URL}/dav/bad")

        # _impl_run_scion materializes isolated per-project .scion dir for -g and --project
        captured_cmds: list[tuple[list[str], str]] = []

        def fake_subproc(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            captured_cmds.append((cmd, kw["cwd"]))
            if "fail" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "cli err")
            return subprocess.CompletedProcess(cmd, 0, "ok-out\n", "")

        monkeypatch.setattr(hub_dav.subprocess, "run", fake_subproc)
        assert hub_dav._impl_run_scion(["list", "-g", PROJ_A]) == "ok-out"
        assert Path(captured_cmds[-1][1], ".scion", "settings.yaml").is_file()
        assert (
            hub_dav._impl_run_scion(["conversation", "list", "--project", PROJ_A])
            == "ok-out"
        )
        with pytest.raises(RuntimeError, match="cli err"):
            hub_dav._impl_run_scion(["fail"])


class TestDavListReadCacheAndNdjson:
    def test_dav_url_validation_and_normalization(self) -> None:
        assert (
            hub_dav._dav_url(PROJ_A, "") == f"{HUB_URL}/api/v1/projects/{PROJ_A}/dav/"
        )
        assert (
            hub_dav._dav_url(PROJ_A, "/prog/a b/file.md")
            == f"{HUB_URL}/api/v1/projects/{PROJ_A}/dav/prog/a%20b/file.md"
        )
        for bad_path in (
            "../secret",
            "a/%2e%2e/b",
            "a/%2f/b",
            "a\\b",
            "a\x00b",
            "a/./b",
        ):
            with pytest.raises(ValueError):
                hub_dav._dav_url(PROJ_A, bad_path)
        with pytest.raises(ValueError, match="Invalid project_id"):
            hub_dav._dav_url("../bad", "file.md")

    def test_tool_dav_list_xml_whitespace_size_and_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xml = _make_propfind_xml(
            [
                (
                    f"/api/v1/projects/{PROJ_A}/dav/prog/",
                    True,
                    "",
                    "Mon, 01 Jan 2026 00:00:00 GMT",
                ),
                (
                    f"/api/v1/projects/{PROJ_A}/dav/prog/report%201.md",
                    False,
                    "  4096 \n",
                    "Tue, 02 Jan 2026 00:00:00 GMT",
                ),
                (
                    f"/api/v1/projects/{PROJ_A}/dav/prog/empty.txt",
                    False,
                    "  not-a-num ",
                    "",
                ),
            ]
        )
        seen_calls: list[tuple[str, str, list[str] | None]] = []

        def fake_status(
            url: str, method: str = "GET", headers: list[str] | None = None, **_kw: Any
        ) -> tuple[int | None, str]:
            seen_calls.append((method, url, headers))
            return 207, xml

        monkeypatch.setattr(hub_dav, "_impl_sso_http_status", fake_status)
        out = json.loads(
            hub_dav._tool_dav_list(
                {"project_id": PROJ_A, "path": "/prog", "session_id": "s-list"}
            )
        )
        assert seen_calls[0][0] == "PROPFIND"
        assert seen_calls[0][1].endswith("/dav/prog/")
        assert seen_calls[0][2] == ["Depth: 1"]
        assert out["entries"][0]["type"] == "directory"
        assert out["entries"][1]["href"].endswith("report 1.md")
        assert out["entries"][1]["size"] == 4096
        assert out["entries"][2]["size"] == 0

        # 404 -> FileNotFoundError
        monkeypatch.setattr(
            hub_dav, "_impl_sso_http_status", lambda *a, **kw: (404, "missing")
        )
        with pytest.raises(FileNotFoundError):
            hub_dav._tool_dav_list(
                {"project_id": PROJ_A, "path": "nope", "session_id": "s-list"}
            )

        # None status -> RuntimeError
        monkeypatch.setattr(
            hub_dav, "_impl_sso_http_status", lambda *a, **kw: (None, "timeout")
        )
        with pytest.raises(RuntimeError, match="HTTP None"):
            hub_dav._tool_dav_list(
                {"project_id": PROJ_A, "path": "prog", "session_id": "s-list"}
            )

    def test_tool_dav_read_modes_and_local_staging_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        md_doc = (
            "# Program Overview\n"
            "Intro line 1\n"
            "```markdown\n"
            "# Ignored Heading Inside Fence\n"
            "```\n"
            "## Methods\n"
            "Method details alpha\n"
            "### Sub-method\n"
            "Sub detail beta\n"
            "## Results\n"
            "Key metric: IC50 = 12 nM\n"
            "Conclusion line\n"
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (200, {"etag": '"v1"'}, md_doc),
        )

        # Full read (within inline cap)
        full = hub_dav._tool_dav_read(
            {"project_id": PROJ_A, "path": "prog/report.md", "session_id": "s-read"}
        )
        assert full == md_doc

        # TOC-only
        toc = json.loads(
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "toc_only": True,
                    "session_id": "s-read",
                }
            )
        )
        titles = [h["title"] for h in toc["headings"]]
        assert titles == ["Program Overview", "Methods", "Sub-method", "Results"]
        assert "Ignored Heading Inside Fence" not in titles

        # Named section (heading match)
        sec = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/report.md",
                "section": "## Methods",
                "session_id": "s-read",
            }
        )
        assert "Method details alpha" in sec
        assert "Sub detail beta" in sec
        assert "Key metric" not in sec

        # Named section fallback to line search (Markdown & NDJSON) & missing query error
        line_sec = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/report.md",
                "section": "IC50 = 12 nM",
                "session_id": "s-read",
            }
        )
        assert "IC50 = 12 nM" in line_sec

        with pytest.raises(ValueError, match="not found"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "section": "NONEXISTENT_TOKEN",
                    "session_id": "s-read",
                }
            )

        # Line range & max_chars truncation with next_start_line
        sliced = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/report.md",
                "start_line": 1,
                "end_line": 12,
                "max_chars": 64,
                "session_id": "s-read",
            }
        )
        meta_line = sliced.splitlines()[0]
        meta = json.loads(
            meta_line.removeprefix("<!-- OASE_DAV_SLICE ").removesuffix(" -->")
        )
        assert meta["truncated"] is True
        assert meta["next_start_line"] > 1

        # Tail on markdown
        tailed = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/report.md",
                "tail_lines": 2,
                "session_id": "s-read",
            }
        )
        assert "Conclusion line" in tailed
        assert "Intro line 1" not in tailed

        # Validation errors
        with pytest.raises(ValueError, match="`path` is required"):
            hub_dav._tool_dav_read({"project_id": PROJ_A, "session_id": "s-read"})
        with pytest.raises(ValueError, match="start_line"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "a.md",
                    "start_line": 0,
                    "session_id": "s-read",
                }
            )
        with pytest.raises(ValueError, match="end_line"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "a.md",
                    "start_line": 5,
                    "end_line": 2,
                    "session_id": "s-read",
                }
            )
        with pytest.raises(ValueError, match="tail_lines"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "a.md",
                    "tail_lines": 0,
                    "session_id": "s-read",
                }
            )
        with pytest.raises(ValueError, match="max_chars"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "a.md",
                    "max_chars": 32,
                    "session_id": "s-read",
                }
            )

        # Large-file summary over inline cap stages locally
        monkeypatch.setenv("OASE_DAV_INLINE_MAX_BYTES", "80")
        summary = json.loads(
            hub_dav._tool_dav_read(
                {"project_id": PROJ_A, "path": "prog/report.md", "session_id": "s-read"}
            )
        )
        assert summary["status"] == "LARGE_FILE_SUMMARY"
        assert Path(summary["saved_to"]).is_file()
        assert Path(summary["saved_to"]).read_text(encoding="utf-8") == md_doc
        monkeypatch.delenv("OASE_DAV_INLINE_MAX_BYTES")

        # save_to="auto" and relative save_to
        saved_res = json.loads(
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "save_to": "auto",
                    "session_id": "s-read",
                }
            )
        )
        assert saved_res["status"] == "SAVED"
        assert Path(saved_res["saved_to"]).is_file()

        saved_rel = json.loads(
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "save_to": "custom/copy.md",
                    "toc_only": True,
                    "session_id": "s-read",
                }
            )
        )
        assert saved_rel["saved_to"].endswith("custom/copy.md")

        # Path traversal & symlink staging rejection
        outside = tmp_path / "escape.md"
        with pytest.raises(ValueError, match="DAV_STAGE_PATH_OUTSIDE_CACHE"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "save_to": str(outside),
                    "session_id": "s-read",
                }
            )
        with pytest.raises(ValueError, match="DAV_STAGE_PATH_OUTSIDE_CACHE"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "save_to": "../../escape.md",
                    "session_id": "s-read",
                }
            )
        staged_dir = session_store._dav_staged_cache_dir()
        link_path = staged_dir / "link.md"
        link_path.symlink_to(outside)
        with pytest.raises(ValueError, match="DAV_STAGE_SYMLINK_FORBIDDEN"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/report.md",
                    "save_to": "link.md",
                    "session_id": "s-read",
                }
            )

    def test_dav_read_range_tail_and_ndjson_section(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ndjson_lines = "\n".join(
            json.dumps({"seq": i, "tag": f"t{i}"}) for i in range(1, 6)
        )

        # 206 partial content with r_start > 0 drops leading partial line
        def fake_range_206(
            url: str, extra: dict[str, str] | None = None, timeout: Any = None
        ) -> tuple[int, dict[str, str], str]:
            assert extra and extra["Range"].startswith("bytes=-")
            body = "partial-prefix\n" + ndjson_lines
            return 206, {"content-range": f"bytes 10-{10 + len(body) - 1}/500"}, body

        monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_range_206)
        out = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/events.ndjson",
                "tail_lines": 2,
                "session_id": "s-rng",
            }
        )
        hdr = json.loads(
            out.splitlines()[0]
            .removeprefix("<!-- OASE_DAV_SLICE ")
            .removesuffix(" -->")
        )
        assert hdr["slice_mode"] == "range_tail"
        assert hdr["returned_lines"] == 2
        assert '"seq": 5' in out and "partial-prefix" not in out

        # 206 with r_start == 0 includes start_line/total_lines and handles max_chars
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (
                206,
                {
                    "content-range": f"bytes 0-{len(ndjson_lines) - 1}/{len(ndjson_lines)}"
                },
                ndjson_lines,
            ),
        )
        out0 = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/events.ndjson",
                "tail_lines": 5,
                "max_chars": 64,
                "session_id": "s-rng",
            }
        )
        hdr0 = json.loads(
            out0.splitlines()[0]
            .removeprefix("<!-- OASE_DAV_SLICE ")
            .removesuffix(" -->")
        )
        assert hdr0["total_lines"] == 5
        assert hdr0["truncated"] is True

        # 200 full fallback on Range request
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (200, {"etag": '"e2"'}, ndjson_lines),
        )
        out200 = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/events.ndjson",
                "tail_lines": 2,
                "session_id": "s-rng",
            }
        )
        assert '"seq": 4' in out200 and '"seq": 5' in out200

        # NDJSON section query returns matching lines
        nd_sec = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/events.ndjson",
                "section": '"t3"',
                "session_id": "s-rng",
            }
        )
        assert '"t3"' in nd_sec and '"t1"' not in nd_sec

        # 404 and 500 during Range request fail closed
        monkeypatch.setattr(
            hub_dav, "_impl_dav_get", lambda *a, **kw: (404, {}, "404 page not found")
        )
        with pytest.raises(FileNotFoundError):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/events.ndjson",
                    "tail_lines": 2,
                    "session_id": "s-rng",
                }
            )
        monkeypatch.setattr(
            hub_dav, "_impl_dav_get", lambda *a, **kw: (502, {}, "bad gw")
        )
        with pytest.raises(RuntimeError, match="HTTP 502"):
            hub_dav._tool_dav_read(
                {
                    "project_id": PROJ_A,
                    "path": "prog/events.ndjson",
                    "tail_lines": 2,
                    "session_id": "s-rng",
                }
            )

    def test_dav_etag_304_cache_tamper_recovery_and_lru_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict[str, str] | None] = []
        mode = {"step": "first"}

        def fake_dav_get(
            url: str, extra: dict[str, str] | None = None, timeout: Any = None
        ) -> tuple[int, dict[str, str], str]:
            calls.append(extra)
            if mode["step"] == "first":
                return (
                    200,
                    {"etag": '"abc"', "last-modified": "Wed, 01 Jan 2026 00:00:00 GMT"},
                    "hello-v1",
                )
            if mode["step"] == "304":
                return 304, {}, ""
            if mode["step"] == "tampered":
                if extra and extra.get("If-None-Match"):
                    return 304, {}, ""
                return 200, {"etag": '"abc2"'}, "hello-refetched"
            return 404, {}, "not found"

        monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_dav_get)

        # 1. Initial 200 populates on-disk ETag cache
        body1, meta1 = hub_dav._fetch_dav_body_meta(
            PROJ_A, "prog/doc.md", use_cache=True
        )
        assert body1 == "hello-v1"
        assert meta1["etag"] == '"abc"'
        assert meta1["fetched"] == "200 (full GET)"

        # 2. Conditional GET -> 304 Not Modified serves verified local copy
        mode["step"] = "304"
        body2, meta2 = hub_dav._fetch_dav_body_meta(
            PROJ_A, "prog/doc.md", use_cache=True
        )
        assert body2 == "hello-v1"
        assert "304" in meta2["fetched"]
        assert calls[-1] is not None and calls[-1]["If-None-Match"] == '"abc"'

        # 3. Tampered local body file fails sha256 verification and forces full 200 re-fetch
        _, body_file = hub_dav._dav_cache_paths(PROJ_A, "prog/doc.md")
        Path(body_file).write_text("CORRUPTED", encoding="utf-8")
        mode["step"] = "tampered"
        body3, meta3 = hub_dav._fetch_dav_body_meta(
            PROJ_A, "prog/doc.md", use_cache=True
        )
        assert body3 == "hello-refetched"
        assert "failed verification" in meta3["fetched"]

        # 4. Explicit use_cache=True hits in-memory 15s LRU without extra GET
        count_before = len(calls)
        r1 = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/doc.md",
                "use_cache": True,
                "session_id": "s-lru",
            }
        )
        r2 = hub_dav._tool_dav_read(
            {
                "project_id": PROJ_A,
                "path": "prog/doc.md",
                "use_cache": True,
                "session_id": "s-lru",
            }
        )
        assert r1 == r2 == "hello-refetched"
        assert len(calls) == count_before + 1

        # 5. LRU TTL expiry & maxsize eviction
        for idx in range(hub_dav._DAV_READ_CACHE_MAXSIZE + 2):
            hub_dav._dav_cache_lru_put(
                (PROJ_A, f"f{idx}.md", 1), time.time(), f"b{idx}", {"etag": "e"}
            )
        assert len(hub_dav._DAV_READ_CACHE) == hub_dav._DAV_READ_CACHE_MAXSIZE
        expired_key = (PROJ_A, "expired.md", 1)
        hub_dav._dav_cache_lru_put(
            expired_key, time.time() - 100.0, "old", {"etag": "e"}
        )
        assert hub_dav._dav_cache_lru_get(expired_key, time.time()) is None

        # 6. 404 fails closed
        mode["step"] = "404"
        with pytest.raises(FileNotFoundError):
            hub_dav._fetch_dav_body(PROJ_A, "prog/missing.md", use_cache=False)

    def test_dav_append_ndjson_and_collaboration_bundle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mkcols: list[str] = []
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_mkcol",
            lambda url, timeout=None: mkcols.append(url) or 201,
        )

        # Case 1: 404 -> If-None-Match: *, 412 retry -> 200 with ETag -> If-Match -> 204
        from scicore import oase_collab

        prev_note = oase_collab.build_scientist_note_record(
            author="alice@example.org",
            body="initial note",
            project_id=PROJ_A,
            program_slug="prog-a",
        )
        new_note = oase_collab.build_scientist_note_record(
            author="bob@example.org",
            body="follow-up note",
            project_id=PROJ_A,
            program_slug="prog-a",
        )
        prev_line = json.dumps(prev_note, sort_keys=True, ensure_ascii=True)
        step = {"n": 0}
        put_headers: list[dict[str, str] | None] = []

        def fake_get(
            url: str, extra: Any = None, timeout: Any = None
        ) -> tuple[int, dict[str, str], str]:
            step["n"] += 1
            if step["n"] == 1:
                return 404, {}, ""
            return 200, {"etag": '"e-prev"'}, prev_line + "\n"

        def fake_put(
            url: str,
            content_bytes: bytes,
            content_type: str = "",
            timeout: Any = None,
            extra_headers: dict[str, str] | None = None,
        ) -> tuple[int, str]:
            put_headers.append(extra_headers)
            if len(put_headers) == 1:
                return 412, "precondition failed"
            lines = content_bytes.decode("utf-8").splitlines()
            assert len(lines) == 2
            assert lines[0] == prev_line
            written_rec = json.loads(lines[1])
            assert written_rec["body"] == new_note["body"]
            assert written_rec["stream_seq"] == 2
            assert written_rec["prev_record_sha256"] == prev_note["sha256"]
            return 204, ""

        monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_get)
        monkeypatch.setattr(hub_dav, "_impl_dav_put", fake_put)

        rel = hub_dav._dav_append_ndjson(
            PROJ_A, "prog-a", "program-state/scientist-notes.ndjson", new_note
        )
        assert rel == "prog-a/program-state/scientist-notes.ndjson"
        assert put_headers[0] == {"If-None-Match": "*"}
        assert put_headers[1] == {"If-Match": '"e-prev"'}
        assert len(mkcols) == 2

        # Exhausting optimistic concurrency retries raises RuntimeError
        monkeypatch.setattr(
            hub_dav, "_impl_dav_put", lambda *a, **kw: (412, "conflict")
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (404, {}, ""),
        )
        with pytest.raises(RuntimeError, match="optimistic concurrency conflict"):
            hub_dav._dav_append_ndjson(
                PROJ_A,
                "prog-retry",
                "program-state/scientist-notes.ndjson",
                new_note,
                max_attempts=2,
            )

        # Collaboration bundle concurrent fetch verifies 200 records and handles 404
        valid_note = oase_collab.build_scientist_note_record(
            author="alice@example.org",
            body="check IC50",
            project_id=PROJ_A,
            program_slug="prog-bundle",
        )

        def fake_collab_get(
            url: str, extra: Any = None, timeout: Any = None
        ) -> tuple[int, dict[str, str], str]:
            if url.endswith("notes.ndjson"):
                return 200, {}, json.dumps(valid_note) + "\n"
            return 404, {}, ""

        monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_collab_get)
        bundle = hub_dav._fetch_collaboration_bundle_optional(PROJ_A, "prog-bundle")
        assert isinstance(bundle, dict)
        assert len(bundle["notes"]) == 1
        assert bundle["integrity_errors"] == {}


class TestHubToolsRestAndCli:
    def test_hub_status_projects_agents_logs_conversations_messages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_rest(url: str, method: str = "GET", **_kw: Any) -> str:
            if url.endswith("/api/v1/projects"):
                return json.dumps(
                    {
                        "projects": [
                            {"id": PROJ_A, "slug": "proj-a", "name": "Project A"}
                        ]
                    }
                )
            if url.endswith("/api/v1/auth/me"):
                return json.dumps({"user": {"email": "scientist@example.org"}})
            if f"/projects/{PROJ_A}/agents/controller/logs" in url:
                return json.dumps({"logs": "line1\nline2"})
            if f"/projects/{PROJ_A}/agents/raw-ag/logs" in url:
                return "raw-log-text"
            if url.endswith(f"/projects/{PROJ_A}/agents"):
                return json.dumps(
                    {"agents": [{"name": "controller", "status": "running"}]}
                )
            if "/api/v1/conversations/conv-1/messages" in url:
                return json.dumps({"items": [{"id": "m1", "msg": "hello"}]})
            if "/api/v1/conversations" in url:
                return json.dumps(
                    {"conversations": [{"id": "conv-1", "projectId": PROJ_A}]}
                )
            if "/api/v1/messages" in url:
                return json.dumps(
                    {
                        "items": [
                            {"id": "m1", "projectId": PROJ_A, "msg": "a"},
                            {"id": "m2", "projectId": PROJ_B, "msg": "other"},
                            {"id": "m3", "projectId": PROJ_A, "msg": "b"},
                        ]
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_rest)

        # hub_status (REST healthy + degraded when /auth/me fails)
        status_ok = json.loads(hub_dav._tool_hub_status({}))
        assert status_ok["status"] == "ok"
        assert status_ok["authenticated"] is True
        assert status_ok["projectCount"] == 1
        assert status_ok["user"]["email"] == "scientist@example.org"

        def fake_rest_me_fail(url: str, method: str = "GET", **_kw: Any) -> str:
            if url.endswith("/auth/me"):
                raise RuntimeError("401")
            return fake_rest(url, method=method)

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_rest_me_fail)
        status_deg = json.loads(hub_dav._tool_hub_status({}))
        assert status_deg["status"] == "degraded"
        assert status_deg["authenticated"] is False
        assert "auth_error" in status_deg
        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_rest)

        # list_projects populates project cache
        projs = json.loads(hub_dav._tool_list_projects({}))
        assert projs["projects"][0]["id"] == PROJ_A

        # list_agents (REST)
        agents = json.loads(
            hub_dav._tool_list_agents(
                {"project_name": "proj-a", "session_id": "s-tools"}
            )
        )
        assert agents["agents"][0]["name"] == "controller"

        # agent_logs (JSON {"logs": ...}, plain text, and missing agent_name)
        assert (
            hub_dav._tool_agent_logs(
                {"agent_name": "controller", "tail": 20, "session_id": "s-tools"}
            )
            == "line1\nline2"
        )
        assert (
            hub_dav._tool_agent_logs({"agent_name": "raw-ag", "session_id": "s-tools"})
            == "raw-log-text"
        )
        with pytest.raises(ValueError, match="`agent_name` is required"):
            hub_dav._tool_agent_logs({"session_id": "s-tools"})

        # list_conversations & get_messages (by conversation_id and filtered by bound project)
        convs = json.loads(hub_dav._tool_list_conversations({"session_id": "s-tools"}))
        assert convs["conversations"][0]["id"] == "conv-1"
        cmsgs = json.loads(
            hub_dav._tool_get_messages(
                {"conversation_id": "conv-1", "session_id": "s-tools"}
            )
        )
        assert cmsgs["items"][0]["id"] == "m1"
        inbox = json.loads(
            hub_dav._tool_get_messages(
                {"agent_name": "controller", "limit": 1, "session_id": "s-tools"}
            )
        )
        assert [m["id"] for m in inbox["items"]] == ["m1"]

        # CLI opt-in paths (SCION_PREFER_CLI=1) + hub_status /healthz fallback
        fake_bin = _make_fake_scion_bin(tmp_path)
        monkeypatch.setenv("SCION_BIN", str(fake_bin))
        monkeypatch.setenv("SCION_PREFER_CLI", "1")

        def fake_cli_subproc(
            cmd: list[str], **kw: Any
        ) -> subprocess.CompletedProcess[str]:
            if cmd[1:3] == ["hub", "status"]:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "GET /healthz context deadline exceeded"
                )
            if cmd[1] == "list":
                return subprocess.CompletedProcess(
                    cmd, 0, '[{"name":"controller"}]', ""
                )
            if cmd[1] == "logs":
                return subprocess.CompletedProcess(cmd, 0, "cli-logs", "")
            if cmd[1:3] == ["conversation", "list"]:
                return subprocess.CompletedProcess(cmd, 0, '{"conversations": []}', "")
            if cmd[1:3] == ["conversation", "messages"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"items":[{"id":"cli-m1"}]}', ""
                )
            if cmd[1] == "messages":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps(
                        {
                            "items": [
                                {"id": "a1", "projectId": PROJ_A},
                                {"id": "b1", "projectId": PROJ_B},
                            ]
                        }
                    ),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, "cli-ok", "")

        monkeypatch.setattr(hub_dav.subprocess, "run", fake_cli_subproc)
        # hub_status falls back to REST when CLI fails on /healthz
        assert json.loads(hub_dav._tool_hub_status({}))["transport"] == "hub_rest"
        assert "controller" in hub_dav._tool_list_agents({"session_id": "s-tools"})
        assert (
            hub_dav._tool_agent_logs(
                {"agent_name": "controller", "session_id": "s-tools"}
            )
            == "cli-logs"
        )
        # Empty CLI conversation list triggers REST fallback
        conv_fb = json.loads(
            hub_dav._tool_list_conversations({"session_id": "s-tools"})
        )
        assert conv_fb["conversations"][0]["id"] == "conv-1"
        assert "cli-m1" in hub_dav._tool_get_messages(
            {"conversation_id": "conv-1", "session_id": "s-tools"}
        )
        cli_inbox = json.loads(
            hub_dav._tool_get_messages(
                {"agent_name": "controller", "session_id": "s-tools"}
            )
        )
        assert [m["id"] for m in cli_inbox["items"]] == ["a1"]

    def test_send_message_request_work_order_and_start_agent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent_bodies: list[dict[str, Any]] = []

        def fake_status(
            url: str,
            method: str = "GET",
            headers: Any = None,
            data: str | None = None,
            **_kw: Any,
        ) -> tuple[int | None, str]:
            payload = json.loads(data or "{}")
            sent_bodies.append({"url": url, "method": method, "payload": payload})
            if payload.get("name") == "dup-agent":
                return 409, "agent already exists"
            if payload.get("name") == "err-agent":
                return 200, json.dumps({"error": {"code": "DENIED", "message": "nope"}})
            if payload.get("name") == "bad-http":
                return 500, "internal error"
            if url.endswith("/agents/fail-rec/message"):
                return 502, "bad gateway"
            return 200, json.dumps({"id": "ag-1", "name": payload.get("name", "ok")})

        monkeypatch.setattr(hub_dav, "_impl_sso_http_status", fake_status)

        # send_message validation & 10 KB single-writer payload guard
        with pytest.raises(ValueError, match="`recipient` is required"):
            hub_dav._tool_send_message({"message": "hi", "project_id": PROJ_A})
        with pytest.raises(ValueError, match="`message` must be non-empty"):
            hub_dav._tool_send_message(
                {"recipient": "controller", "project_id": PROJ_A}
            )
        with pytest.raises(ValueError, match="10,240-byte safety limit"):
            hub_dav._tool_send_message(
                {
                    "recipient": "controller",
                    "message": "a" * 10241,
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )

        # send_message success & HTTP error
        dispatched = json.loads(
            hub_dav._tool_send_message(
                {
                    "recipient": "controller",
                    "message": "check status",
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )
        )
        assert dispatched["status"] == "DISPATCHED"
        assert dispatched["payload_bytes"] == len("check status")

        with pytest.raises(RuntimeError, match="HTTP 502"):
            hub_dav._tool_send_message(
                {
                    "recipient": "fail-rec",
                    "message": "ping",
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )

        # request_work_order validation, success, and >10 KB guard propagation
        with pytest.raises(ValueError, match="are all required"):
            hub_dav._tool_request_work_order(
                {"decision_question": "q", "project_id": PROJ_A}
            )

        wo_res = json.loads(
            hub_dav._tool_request_work_order(
                {
                    "decision_question": "Does compound X bind target Y?",
                    "requested_role": "computational-chemist",
                    "subject": "compound-x",
                    "why_decision_grade": "Gate 1 go/no-go",
                    "program_slug": "prog-x",
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )
        )
        assert wo_res["status"] == "DISPATCHED"
        assert wo_res["recipient"] == "science-program-lead"
        assert "REQUEST_WORK_ORDER" in sent_bodies[-1]["payload"]["message"]

        with pytest.raises(ValueError, match="10,240-byte safety limit"):
            hub_dav._tool_request_work_order(
                {
                    "decision_question": "q" * 6000,
                    "requested_role": "computational-chemist",
                    "subject": "s",
                    "why_decision_grade": "w" * 5000,
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )

        # _hub_rest_create_agent & _tool_start_agent (REST + error cases + CLI opt-in)
        with pytest.raises(ValueError, match="`agent_name` is required"):
            hub_dav._tool_start_agent({"project_id": PROJ_A, "session_id": "s-msg"})

        started = json.loads(
            hub_dav._tool_start_agent(
                {
                    "agent_name": "chem-1",
                    "template": "computational-chemist",
                    "role": "specialist",
                    "prompt": "Run docking",
                    "project_id": PROJ_A,
                    "session_id": "s-msg",
                }
            )
        )
        assert started["status"] == "STARTED"
        assert sent_bodies[-1]["payload"]["template"] == "computational-chemist"
        assert sent_bodies[-1]["payload"]["agentRole"] == "specialist"
        assert sent_bodies[-1]["payload"]["task"] == "Run docking"

        with pytest.raises(RuntimeError, match="already exists"):
            hub_dav._hub_rest_create_agent(PROJ_A, "dup-agent")
        with pytest.raises(RuntimeError, match="DENIED: nope"):
            hub_dav._hub_rest_create_agent(PROJ_A, "err-agent")
        with pytest.raises(RuntimeError, match="HTTP 500"):
            hub_dav._hub_rest_create_agent(PROJ_A, "bad-http")

        # CLI opt-in for send_message and start_agent
        fake_bin = _make_fake_scion_bin(tmp_path)
        monkeypatch.setenv("SCION_BIN", str(fake_bin))
        monkeypatch.setenv("SCION_PREFER_CLI", "1")
        monkeypatch.setattr(
            hub_dav.subprocess,
            "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "cli-done", ""),
        )
        cli_msg = json.loads(
            hub_dav._tool_send_message(
                {
                    "recipient": "controller",
                    "message": "hello cli",
                    "session_id": "s-msg",
                }
            )
        )
        assert cli_msg["scion_output"] == "cli-done"
        cli_start = json.loads(
            hub_dav._tool_start_agent(
                {
                    "agent_name": "chem-2",
                    "template": "computational-chemist",
                    "role": "specialist",
                    "prompt": "go",
                    "session_id": "s-msg",
                }
            )
        )
        assert cli_start["scion_output"] == "cli-done"

    def test_decision_log_and_dde_finding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_md = (
            "# Decision Log\n\n"
            "| ID | Date | Status |\n"
            "|---|---|---|\n"
            "| DEC-001 | 2026-01-01 | APPROVED |\n"
            "| DEC-002 | 2026-01-02 | PENDING |\n\n"
            "## DEC-001 — Target Validation (2026-01-01)\n"
            "**Type:** Gate\n"
            "Proceed with target TESTGENE1.\n\n"
            "## DEC-002 — Hit Expansion (2026-01-02)\n"
            "**Type:** Review\n"
            "Evaluate 3 scaffolds.\n"
        )
        session_store.bind_session_project("s-dec", PROJ_A, program_slug="prog-dec")

        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (200, {"etag": '"d1"'}, decision_md),
        )
        dec_json = json.loads(
            hub_dav._tool_decision_log(
                {"ids": "DEC-001,DEC-002", "n": 2, "session_id": "s-dec"}
            )
        )
        assert dec_json["project_id"] == PROJ_A
        assert dec_json["etag"] == '"d1"'
        assert len(dec_json["entries"]) == 2

        dec_md = hub_dav._tool_decision_log(
            {"format": "markdown", "session_id": "s-dec"}
        )
        assert "DEC-001" in dec_md

        with pytest.raises(ValueError, match="`n` must be >= 1"):
            hub_dav._tool_decision_log({"n": 0, "session_id": "s-dec"})

        # _tool_dde_finding: fallback from .oase/control -> .dde/control, run sort, outputs preview
        with pytest.raises(ValueError, match="`work_order_id` is required"):
            hub_dav._tool_dde_finding({"session_id": "s-dec"})

        run_rec = {
            "run_id": "run2",
            "revision": 2,
            "state": "scientifically_accepted",
            "validation_1_result": "PASS",
            "context_sha256": "a" * 64,
            "output_paths": ["artifacts/summary.json", "artifacts/missing.txt"],
        }
        wo_rec = {
            "decision_question": "Does scaffold A bind?",
            "requested_role": "computational-chemist",
            "expected_outputs": ["artifacts/fallback.md"],
        }

        def fake_propfind(url: str, method: str = "GET", **_kw: Any) -> tuple[int, str]:
            if ".oase/control/runs" in url:
                return 404, "not found"
            if ".dde/control/runs" in url:
                return 207, _make_propfind_xml(
                    [
                        (
                            "/dav/prog-dec/.dde/control/runs/WO-001-r1-run1.json",
                            False,
                            "10",
                            "",
                        ),
                        (
                            "/dav/prog-dec/.dde/control/runs/WO-001-r2-run2.json",
                            False,
                            "20",
                            "",
                        ),
                    ]
                )
            return 404, "not found"

        files = {
            "prog-dec/.dde/control/runs/WO-001-r2-run2.json": json.dumps(run_rec),
            "prog-dec/.dde/control/work-orders/WO-001-r2.json": json.dumps(wo_rec),
            "prog-dec/artifacts/summary.json": json.dumps({"ic50_nm": 12.5}),
            "prog-dec/artifacts/fallback.md": "fallback text",
        }

        def fake_get_file(
            url: str, extra: Any = None, timeout: Any = None
        ) -> tuple[int, dict[str, str], str]:
            for rel, body in files.items():
                if url.endswith(rel):
                    return 200, {}, body
            return 404, {}, "not found"

        monkeypatch.setattr(hub_dav, "_impl_sso_http_status", fake_propfind)
        monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_get_file)

        finding = json.loads(
            hub_dav._tool_dde_finding(
                {"work_order_id": "WO-001", "session_id": "s-dec"}
            )
        )
        assert finding["revision"] == 2
        assert finding["outputs"]["prog-dec/artifacts/summary.json"] == {
            "ic50_nm": 12.5
        }
        assert finding["outputs"]["prog-dec/artifacts/missing.txt"].startswith(
            "<unreadable:"
        )

        # Fallback expected_outputs when run_record has empty output_paths
        run_rec["output_paths"] = []
        files["prog-dec/.dde/control/runs/WO-001-r2-run2.json"] = json.dumps(run_rec)
        finding_fb = json.loads(
            hub_dav._tool_dde_finding(
                {"work_order_id": "WO-001", "session_id": "s-dec"}
            )
        )
        assert (
            finding_fb["outputs"]["prog-dec/artifacts/fallback.md"] == "fallback text"
        )

        # Rejected validation & rejected state fail closed
        run_rec["validation_1_result"] = "FAIL"
        files["prog-dec/.dde/control/runs/WO-001-r2-run2.json"] = json.dumps(run_rec)
        with pytest.raises(RuntimeError, match="failed validation"):
            hub_dav._tool_dde_finding(
                {"work_order_id": "WO-001", "session_id": "s-dec"}
            )

        run_rec["state"] = "running"
        files["prog-dec/.dde/control/runs/WO-001-r2-run2.json"] = json.dumps(run_rec)
        with pytest.raises(RuntimeError, match="scientifically_accepted"):
            hub_dav._tool_dde_finding(
                {"work_order_id": "WO-001", "session_id": "s-dec"}
            )

        # Missing work order raises FileNotFoundError
        with pytest.raises(FileNotFoundError, match="No OASE/DDE run records"):
            hub_dav._tool_dde_finding(
                {"work_order_id": "WO-999", "session_id": "s-dec"}
            )


# =============================================================================
# 2. tools/mcp_server/transport.py
# =============================================================================


class TestMcpTransport:
    def test_handle_tool_call_variants_and_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Unknown tool
        unk = transport.handle_tool_call("no_such_tool", {})
        assert unk["isError"] is True
        assert "Unknown tool 'no_such_tool'" in unk["content"][0]["text"]

        # Strips _workspace_cwd and wraps plain string result
        seen_args: dict[str, Any] = {}

        def fake_str_handler(args: dict[str, Any]) -> str:
            seen_args.update(args)
            return "hello-result"

        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", fake_str_handler)
        ok_str = transport.handle_tool_call(
            "hub_status", {"_workspace_cwd": "/tmp", "k": "v"}
        )
        assert ok_str == {
            "content": [{"type": "text", "text": "hello-result"}],
            "isError": False,
        }
        assert "_workspace_cwd" not in seen_args

        # Dict return with str content, list content, structuredContent, _meta, and non-list content
        monkeypatch.setitem(
            transport.TOOL_HANDLERS,
            "hub_status",
            lambda _a: {
                "content": "rich-str",
                "structuredContent": {"k": 1},
                "_meta": {"ui": True},
            },
        )
        ok_dict = transport.handle_tool_call("hub_status", {})
        assert ok_dict["content"] == [{"type": "text", "text": "rich-str"}]
        assert ok_dict["structuredContent"] == {"k": 1}
        assert ok_dict["_meta"] == {"ui": True}

        monkeypatch.setitem(
            transport.TOOL_HANDLERS,
            "hub_status",
            lambda _a: {"content": [{"type": "text", "text": "blk"}], "isError": True},
        )
        assert transport.handle_tool_call("hub_status", {})["isError"] is True

        monkeypatch.setitem(
            transport.TOOL_HANDLERS,
            "hub_status",
            lambda _a: {"content": {"nested": 2}},
        )
        assert json.loads(
            transport.handle_tool_call("hub_status", {})["content"][0]["text"]
        ) == {"nested": 2}

        # ValueError and RuntimeError caught and surfaced as isError=True
        def raise_val(_a: dict[str, Any]) -> str:
            raise ValueError("bad arg value")

        def raise_rt(_a: dict[str, Any]) -> str:
            raise RuntimeError("hub down")

        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", raise_val)
        v_res = transport.handle_tool_call("hub_status", {})
        assert v_res["isError"] is True
        assert "ERROR: bad arg value" in v_res["content"][0]["text"]

        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", raise_rt)
        r_res = transport.handle_tool_call("hub_status", {})
        assert r_res["isError"] is True
        assert "ERROR: hub down" in r_res["content"][0]["text"]

        # OaseInitiationInputRequiredError serialized as A2UI_INPUT_REQUIRED JSON
        def raise_a2ui(_a: dict[str, Any]) -> str:
            raise session_store.OaseInitiationInputRequiredError(
                "missing field",
                missing_required_fields=[{"field": "program_slug"}],
                a2ui_card={"card_type": "test"},
                a2ui_html="<div>form</div>",
                a2ui_markdown="# form",
                session_id="s-a2ui",
            )

        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", raise_a2ui)
        a2ui_res = transport.handle_tool_call("hub_status", {})
        assert a2ui_res["isError"] is True
        assert (
            json.loads(a2ui_res["content"][0]["text"])["status"]
            == "A2UI_INPUT_REQUIRED"
        )

    def test_process_mcp_request_protocol_methods_and_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Notifications return None
        assert (
            transport.process_mcp_request(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            is None
        )

        # Non-dict params -> -32602
        bad_params = transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": ["bad"]}
        )
        assert bad_params is not None and bad_params["error"]["code"] == -32602

        # initialize & ping
        init = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        assert init is not None and init["result"]["protocolVersion"] == "2025-03-26"
        assert transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 3, "method": "ping"}
        ) == {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {},
        }

        # tools/list & resources/list & resources/read
        tlist = transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
        )
        assert tlist is not None and len(tlist["result"]["tools"]) == 18

        rlist = transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 5, "method": "resources/list"}
        )
        assert (
            rlist is not None
            and rlist["result"]["resources"][0]["uri"]
            == session_store.MISSION_CONTROL_RESOURCE_URI
        )

        rread = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": session_store.MISSION_CONTROL_RESOURCE_URI},
            }
        )
        assert (
            rread is not None
            and rread["result"]["contents"][0]["mimeType"]
            == session_store.MISSION_CONTROL_MIME_TYPE
        )

        rbad = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "resources/read",
                "params": {"uri": "ui://wrong"},
            }
        )
        assert rbad is not None and rbad["error"]["code"] == -32602

        monkeypatch.setattr(
            transport,
            "_load_mission_control_html",
            lambda: (_ for _ in ()).throw(RuntimeError("asset missing")),
        )
        rfail = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "resources/read",
                "params": {"uri": session_store.MISSION_CONTROL_RESOURCE_URI},
            }
        )
        assert rfail is not None and rfail["error"]["code"] == -32603

        # tools/call validation errors (-32602) & success
        no_name = transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": ""}}
        )
        assert no_name is not None and no_name["error"]["code"] == -32602
        bad_args = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "hub_status", "arguments": ["not-obj"]},
            }
        )
        assert bad_args is not None and bad_args["error"]["code"] == -32602

        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", lambda _a: "ok")
        tcall = transport.process_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "hub_status"},
            }
        )
        assert tcall is not None and tcall["result"]["isError"] is False

        # Unknown method -> -32601
        unk = transport.process_mcp_request(
            {"jsonrpc": "2.0", "id": 12, "method": "unknown/method"}
        )
        assert unk is not None and unk["error"]["code"] == -32601

    def test_run_stdio_server_with_stringio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            transport.TOOL_HANDLERS, "hub_status", lambda _a: "stdio-ok"
        )
        orig_process = transport.process_mcp_request

        def flaky_process(req: dict[str, Any]) -> dict[str, Any] | None:
            if req.get("method") == "boom":
                raise RuntimeError("boom-internal")
            return orig_process(req)

        monkeypatch.setattr(transport, "process_mcp_request", flaky_process)

        stdin_lines = (
            "\n".join(
                [
                    "",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                    json.dumps(
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}
                    ),
                    "{bad-json",
                    json.dumps([1, 2, 3]),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "hub_status", "arguments": {}},
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "boom"}),
                ]
            )
            + "\n"
        )
        out_buf = io.StringIO()
        transport.run_stdio_server(io.StringIO(stdin_lines), out_buf, max_workers=2)
        responses = [
            json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()
        ]
        by_id = {r.get("id"): r for r in responses if r.get("id") is not None}
        errors_no_id = [r["error"]["code"] for r in responses if r.get("id") is None]

        assert by_id[1]["result"] == {}
        assert by_id[2]["result"]["content"][0]["text"] == "stdio-ok"
        assert by_id[3]["error"]["code"] == -32603
        assert -32700 in errors_no_id
        assert -32600 in errors_no_id

    def test_ensure_http_bearer_token_permissions_and_reuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tok_file = tmp_path / "tokens" / "mcp.token"
        monkeypatch.setenv("SCION_MCP_HTTP_TOKEN_FILE", str(tok_file))
        assert transport._default_http_token_file() == str(tok_file)

        # Generates 0600 file
        tok1, path1 = transport.ensure_http_bearer_token()
        assert path1 == str(tok_file)
        assert len(tok1) >= 32
        assert (os.stat(tok_file).st_mode & 0o777) == 0o600

        # Reuses existing valid 0600 token
        tok2, _ = transport.ensure_http_bearer_token(str(tok_file))
        assert tok2 == tok1

        # Short token is regenerated
        tok_file.write_text("short\n", encoding="utf-8")
        tok3, _ = transport.ensure_http_bearer_token(str(tok_file))
        assert tok3 != "short" and len(tok3) >= 32

        # Group-readable or world-readable token file fails closed
        tok_file.chmod(0o640)
        with pytest.raises(PermissionError, match="HTTP_TOKEN_INSECURE_PERMISSIONS"):
            transport.ensure_http_bearer_token(str(tok_file))

        tok_file.chmod(0o604)
        with pytest.raises(PermissionError, match="HTTP_TOKEN_INSECURE_PERMISSIONS"):
            transport.ensure_http_bearer_token(str(tok_file))

    def test_loopback_http_server_endpoints_and_guards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", lambda _a: "http-ok")
        tok_file = tmp_path / "http.token"
        httpd, token, _ = transport.create_mcp_http_server(
            "127.0.0.1", 0, token_file=str(tok_file)
        )
        port = httpd.server_address[1]
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()

        def _req(
            method: str,
            path: str,
            body: bytes | None = None,
            auth: str | None = f"Bearer {token}",
        ) -> tuple[int, str, dict[str, str]]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                hdrs: dict[str, str] = {}
                if auth is not None:
                    hdrs["Authorization"] = auth
                if body is not None:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                data = resp.read().decode("utf-8")
                return resp.status, data, {k.lower(): v for k, v in resp.getheaders()}
            finally:
                conn.close()

        try:
            # 1. GET /healthz with valid auth -> 200
            st, body, _ = _req("GET", "/healthz")
            assert st == 200
            assert json.loads(body)["status"] == "ok"

            # 2. Missing / invalid auth -> 401 with WWW-Authenticate
            st, body, hdrs = _req("GET", "/healthz", auth=None)
            assert st == 401 and hdrs.get("www-authenticate") == "Bearer"
            st, _, _ = _req("POST", "/mcp", body=b"{}", auth="Bearer wrong")
            assert st == 401

            # 3. Wrong method GET /mcp -> 405
            st, _, _ = _req("GET", "/mcp")
            assert st == 405

            # 4. Unknown POST path -> 404
            st, _, _ = _req("POST", "/not-found", body=b"{}")
            assert st == 404

            # 5. Valid POST /mcp single request -> 200
            st, body, _ = _req(
                "POST",
                "/mcp",
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "hub_status", "arguments": {}},
                    }
                ).encode("utf-8"),
            )
            assert st == 200
            assert json.loads(body)["result"]["content"][0]["text"] == "http-ok"

            # 6. Notification -> 202
            st, body, _ = _req(
                "POST",
                "/mcp",
                body=json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                ).encode("utf-8"),
            )
            assert st == 202 and body == ""

            # 7. Batch request (mixed + non-dict item + notification) and notification-only batch
            st, body, _ = _req(
                "POST",
                "/mcp",
                body=json.dumps(
                    [
                        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        {"jsonrpc": "2.0", "method": "notifications/ping"},
                        "not-an-object",
                    ]
                ).encode("utf-8"),
            )
            assert st == 200
            batch_res = json.loads(body)
            assert len(batch_res) == 2
            assert any(item.get("id") == 1 for item in batch_res)
            assert any(
                item.get("error", {}).get("code") == -32600 for item in batch_res
            )

            st, _, _ = _req(
                "POST",
                "/mcp",
                body=json.dumps(
                    [{"jsonrpc": "2.0", "method": "notifications/only"}]
                ).encode("utf-8"),
            )
            assert st == 202

            # 8. Empty batch, parse error, non-dict JSON -> 400
            st, body, _ = _req("POST", "/mcp", body=b"[]")
            assert st == 400 and json.loads(body)["error"]["code"] == -32600
            st, body, _ = _req("POST", "/mcp", body=b"{bad")
            assert st == 400 and json.loads(body)["error"]["code"] == -32700
            st, body, _ = _req("POST", "/mcp", body=b'"str"')
            assert st == 400 and json.loads(body)["error"]["code"] == -32600

            # 9. Oversized payload -> 413
            with monkeypatch.context() as mp:
                mp.setattr(transport, "MAX_MCP_HTTP_BODY_BYTES", 64)
                st, body, _ = _req("POST", "/mcp", body=b'{"x":"' + b"a" * 120 + b'"}')
                assert st == 413 and json.loads(body)["error"]["code"] == -32600

            # 10. Internal exception inside process_mcp_request -> -32603
            orig_proc = transport.process_mcp_request
            monkeypatch.setattr(
                transport,
                "process_mcp_request",
                lambda req: (
                    (_ for _ in ()).throw(RuntimeError("crash"))
                    if req.get("method") == "crash"
                    else orig_proc(req)
                ),
            )
            st, body, _ = _req(
                "POST",
                "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 99, "method": "crash"}).encode(
                    "utf-8"
                ),
            )
            assert st == 200 and json.loads(body)["error"]["code"] == -32603
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_run_self_test_and_cli_main(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert transport._default_http_token_file().endswith("scion_mcp_http.token")
        assert transport.main(["--self-test"]) == 0
        assert "scion_mcp_server self-test: OK" in capsys.readouterr().out

        # --poll-inbound
        monkeypatch.setattr(
            transport, "poll_inbound_oase_messages", lambda session_id=None: [{"ok": 1}]
        )
        assert transport.main(["--poll-inbound", "--session-id", "s1"]) == 0
        assert json.loads(capsys.readouterr().out) == {"events": [{"ok": 1}]}

        # --cli success, error, bad --args JSON, non-dict --args
        monkeypatch.setitem(transport.TOOL_HANDLERS, "hub_status", lambda _a: "cli-res")
        assert transport.main(["--cli", "hub_status", "--args", "{}"]) == 0
        assert "cli-res" in capsys.readouterr().out

        assert transport.main(["--cli", "hub_status", "--args", "{bad"]) == 2
        assert transport.main(["--cli", "hub_status", "--args", "[]"]) == 2
        assert transport.main(["--cli", "unknown_tool", "--args", "{}"]) == 2

        # --http and default --stdio dispatch
        called: list[str] = []
        monkeypatch.setattr(
            transport, "run_http_server", lambda *a, **kw: called.append("http") or 0
        )
        monkeypatch.setattr(
            transport, "run_stdio_server", lambda *a, **kw: called.append("stdio")
        )
        assert transport.main(["--http", "--port", "0"]) == 0
        assert transport.main([]) == 0
        assert called == ["http", "stdio"]


# =============================================================================
# 3. tools/mcp_server/session_store.py
# =============================================================================


class TestSessionStoreLockingAndConfinement:
    def test_validators_and_env_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OASE_TEST_SEC", "unlimited")
        assert session_store._env_seconds("OASE_TEST_SEC", 10.0) is None
        monkeypatch.setenv("OASE_TEST_SEC", "42.5")
        assert session_store._env_seconds("OASE_TEST_SEC", 10.0) == 42.5
        monkeypatch.setenv("OASE_TEST_SEC", "-1")
        with pytest.raises(ValueError):
            session_store._env_seconds("OASE_TEST_SEC", 10.0)

        assert session_store._sanitize_local_token("sess-1_a", what="sid") == "sess-1_a"
        for bad in ("", ".", "..", ".hidden", "a/b", "a\\b", "a..b", "a\x00b"):
            with pytest.raises(ValueError):
                session_store._sanitize_local_token(bad, what="sid")

        assert session_store._safe_parse_xml("<root><a/></root>").tag == "root"
        with pytest.raises(ValueError, match="must be a string"):
            session_store._safe_parse_xml(123)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="safety ceiling"):
            session_store._safe_parse_xml("<a/>" * 50, max_bytes=20)
        with pytest.raises(ValueError, match="DTD/ENTITY"):
            session_store._safe_parse_xml("<!DOCTYPE foo><foo/>")

        assert (
            session_store._validate_cli_identifier("agent-1", what="agent") == "agent-1"
        )
        for bad_cli in ("", "-flag", "a..b", "a b", "a\nb"):
            with pytest.raises(ValueError):
                session_store._validate_cli_identifier(bad_cli, what="agent")

        assert session_store._validate_git_url(
            "https://github.com/org/repo.git"
        ).startswith("https://")
        assert session_store._validate_git_url(
            "ssh://git.example.org/repo.git"
        ).startswith("ssh://")
        for bad_git in (
            "",
            "-o",
            "http://example.org/r",
            "file:///etc/passwd",
            "https://a b/r",
        ):
            with pytest.raises(ValueError):
                session_store._validate_git_url(bad_git)

        assert (
            session_store._validate_gateway_url("https://gw.example.org/")
            == "https://gw.example.org"
        )
        assert (
            session_store._validate_gateway_url("http://127.0.0.1:8080")
            == "http://127.0.0.1:8080"
        )
        assert (
            session_store._validate_gateway_url("http://localhost:8080")
            == "http://localhost:8080"
        )
        with pytest.raises(ValueError, match="non-loopback"):
            session_store._validate_gateway_url("http://gw.example.org")
        with pytest.raises(ValueError, match="Invalid gateway URL"):
            session_store._validate_gateway_url("ftp://127.0.0.1")

    def test_resolve_allowed_local_path_rejects_credentials_and_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        creds = home / ".scion" / "credentials.json"
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text('{"hubs":{}}', encoding="utf-8")

        # Must reject ~/.scion/credentials.json even though ~/.scion/mcp-projects is allowed
        with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
            session_store._resolve_allowed_local_path(str(creds), what="seed_file")
        with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
            session_store._resolve_allowed_local_path(
                "~/.scion/credentials.json", what="seed_file"
            )

        # Allowed inside default cache root
        allowed_file = home / ".cache" / "oase" / "seed.json"
        allowed_file.parent.mkdir(parents=True, exist_ok=True)
        allowed_file.write_text("{}", encoding="utf-8")
        assert (
            session_store._resolve_allowed_local_path(
                str(allowed_file), what="seed_file", must_exist=True
            )
            == allowed_file.resolve()
        )
        with pytest.raises(FileNotFoundError):
            session_store._resolve_allowed_local_path(
                str(home / ".cache" / "oase" / "missing.json"),
                what="seed_file",
                must_exist=True,
            )

        # Allowed via OASE_ALLOWED_LOCAL_ROOT
        custom_root = tmp_path / "ws"
        custom_root.mkdir()
        custom_file = custom_root / "draft.json"
        custom_file.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(custom_root))
        assert custom_root.resolve() in session_store._allowed_local_roots()
        assert (
            session_store._resolve_allowed_local_path(str(custom_file), what="draft")
            == custom_file.resolve()
        )

        # Symlink leaf and intermediate symlink both rejected
        leaf_link = custom_root / "creds-link.json"
        leaf_link.symlink_to(creds)
        with pytest.raises(ValueError, match="LOCAL_PATH_SYMLINK_FORBIDDEN"):
            session_store._resolve_allowed_local_path(str(leaf_link), what="seed_file")

        dir_link = custom_root / "scion-link"
        dir_link.symlink_to(creds.parent)
        with pytest.raises(ValueError, match="LOCAL_PATH_SYMLINK_FORBIDDEN"):
            session_store._resolve_allowed_local_path(
                str(dir_link / "credentials.json"), what="seed_file"
            )

        # Empty / NUL rejected
        with pytest.raises(ValueError, match="empty path"):
            session_store._resolve_allowed_local_path("", what="seed_file")

    def test_one_project_per_session_lock_unlock_and_persistence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Fresh bind writes 0600 JSON to disk
        bound = session_store.bind_session_project(
            "chat-1", PROJ_A, project_name="alpha", program_slug="prog-a"
        )
        assert bound["project_id"] == PROJ_A
        assert bound["project_name"] == "alpha"
        assert bound["program_slug"] == "prog-a"

        sfile = session_store._session_state_file("chat-1")
        assert sfile is not None and Path(sfile).is_file()
        assert (os.stat(sfile).st_mode & 0o777) == 0o600

        # Persistence across process memory reset
        session_store._SESSION_BINDINGS.clear()
        reloaded = session_store.get_session_binding("chat-1")
        assert reloaded is not None and reloaded["project_id"] == PROJ_A

        # Conflicting project_id -> SESSION_PROJECT_LOCKED
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store.bind_session_project("chat-1", PROJ_B, project_name="beta")

        # Conflicting project_name on same project_id -> SESSION_PROJECT_LOCKED
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store.bind_session_project(
                "chat-1", PROJ_A, project_name="wrong-name"
            )

        # Conflicting program_slug -> SESSION_PROGRAM_LOCKED
        with pytest.raises(ValueError, match="SESSION_PROGRAM_LOCKED"):
            session_store.bind_session_project("chat-1", PROJ_A, program_slug="prog-b")

        # Explicit unlock via reset_session_bindings allows switching to PROJ_B
        session_store.reset_session_bindings("chat-1")
        assert session_store.get_session_binding("chat-1") is None
        assert not Path(sfile).exists()
        rebound = session_store.bind_session_project(
            "chat-1", PROJ_B, project_name="beta", program_slug="prog-b"
        )
        assert rebound["project_id"] == PROJ_B

        # Upgrading fields on same-project rebind (e.g. adding slug, surface & resolved human name)
        session_store.bind_session_project("session_gem1", PROJ_A, surface="cli")
        upgraded = session_store.bind_session_project(
            "session_gem1",
            PROJ_A,
            project_name="alpha-human",
            project_ref="alpha-ref",
            program_slug="prog-a",
        )
        assert upgraded["program_slug"] == "prog-a"
        assert upgraded["surface"] == "gemini_agent"
        assert upgraded["project_name"] == "alpha-human"
        # Once upgraded to a real human project_name, a conflicting name still locks fail-closed
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store.bind_session_project(
                "session_gem1", PROJ_A, project_name="beta-other"
            )

        # State dir default (XDG_CONFIG_HOME) and disabled ("none")
        monkeypatch.delenv("SCION_SESSION_STATE_DIR")
        assert str(session_store._session_state_dir()).endswith("/oase/sessions")
        monkeypatch.setenv("SCION_SESSION_STATE_DIR", "none")
        assert session_store._session_state_dir() is None
        assert session_store._session_state_file("chat-1") is None

        with pytest.raises(ValueError, match="must be non-empty"):
            session_store.bind_session_project("chat-2", "")

    def test_project_and_program_resolution_cache_and_db_inference(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # _resolve_project_id: UUID fast-path, live fetch, TTL cache hit, unknown failure
        assert session_store._resolve_project_id(PROJ_A) == PROJ_A
        with pytest.raises(ValueError, match="`project_id` is required"):
            session_store._resolve_project_id("")

        fetch_count = {"n": 0}

        def fake_projects_http(url: str, **_kw: Any) -> str:
            fetch_count["n"] += 1
            return json.dumps(
                {
                    "projects": [
                        {"id": PROJ_A, "slug": "alpha-slug", "name": "Alpha Project"}
                    ]
                }
            )

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_projects_http)
        assert session_store._resolve_project_id("alpha-slug") == PROJ_A
        assert session_store._resolve_project_id("Alpha Project") == PROJ_A
        assert fetch_count["n"] == 1  # second lookup served from 60s TTL cache

        with pytest.raises(ValueError, match="Unknown OASE Scion project"):
            session_store._resolve_project_id("does-not-exist")

        # _resolve_session_project_id: env fallback, bind, and SESSION_PROJECT_LOCKED
        monkeypatch.setenv("OASE_PROJECT", "alpha-slug")
        assert (
            session_store._resolve_session_project_id({"session_id": "s-env"}) == PROJ_A
        )
        monkeypatch.delenv("OASE_PROJECT")

        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store._resolve_session_project_id(
                {"session_id": "s-env", "project_name": "other-proj"}
            )
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store._resolve_session_project_id(
                {"session_id": "s-env", "project_id": PROJ_B}
            )
        with pytest.raises(ValueError, match="`project_id` is required"):
            session_store._resolve_session_project_id({"session_id": "s-unbound"})

        # _resolve_session_program_slug: env, WebDAV lockfile discovery, and error
        monkeypatch.setenv("OASE_PROGRAM_SLUG", "env-prog")
        assert (
            session_store._resolve_session_program_slug({"session_id": "s-env"}, PROJ_A)
            == "env-prog"
        )
        monkeypatch.delenv("OASE_PROGRAM_SLUG")

        session_store.bind_session_project("s-lock", PROJ_A)
        monkeypatch.setattr(
            hub_dav,
            "_impl_dav_get",
            lambda url, extra=None, timeout=None: (
                (200, {}, json.dumps({"bound_program_dir": "workspace/locked-prog"}))
                if url.endswith(".oase-project-lock.json")
                else (404, {}, "missing")
            ),
        )
        assert (
            session_store._resolve_session_program_slug(
                {"session_id": "s-lock"}, PROJ_A
            )
            == "locked-prog"
        )

        session_store.bind_session_project("s-noslug", PROJ_A)
        monkeypatch.setattr(
            hub_dav, "_impl_dav_get", lambda *a, **kw: (404, {}, "missing")
        )
        with pytest.raises(ValueError, match="`program_slug` is required"):
            session_store._resolve_session_program_slug(
                {"session_id": "s-noslug"}, PROJ_A
            )

        # _infer_session_id_from_db with SQLite raw_llm_io + cache hit
        db_file = tmp_path / "raw_io.sqlite"
        con = sqlite3.connect(str(db_file))
        con.execute(
            "CREATE TABLE raw_llm_io (id INTEGER PRIMARY KEY, session_id TEXT, direction TEXT, timestamp REAL, payload TEXT)"
        )
        con.execute(
            "INSERT INTO raw_llm_io VALUES (1, 'abc123', 'response', ?, ?)",
            (
                time.time(),
                '{"tool":"scion","project_id":"00000000-0000-4000-8000-00000000000a"}',
            ),
        )
        con.commit()
        con.close()
        monkeypatch.setenv("OASE_SESSION_DB_PATH", str(db_file))
        assert (
            session_store._resolve_session_id({"project_id": PROJ_A})
            == "session_abc123"
        )
        # Second call hits _SESSION_RAW_IO_CACHE
        assert (
            session_store._infer_session_id_from_db({"project_id": PROJ_A})
            == "session_abc123"
        )
        monkeypatch.delenv("OASE_SESSION_DB_PATH")
        assert session_store._resolve_session_id({}).startswith("stdio-pid-")

        # _ensure_project_scion_dir idempotency & YAML reserved scalar quoting
        pdir = session_store._ensure_project_scion_dir(str(tmp_path / "home"), "true")
        settings_text = Path(pdir, ".scion", "settings.yaml").read_text(
            encoding="utf-8"
        )
        assert 'project_id: "true"' in settings_text
        assert (
            session_store._ensure_project_scion_dir(str(tmp_path / "home"), "true")
            == pdir
        )
        with pytest.raises(ValueError, match="Invalid Scion project_id"):
            session_store._ensure_project_scion_dir(str(tmp_path / "home"), "../bad")

        # _collect_local_staged_drafts confinement & symlink guard
        cdir = tmp_path / "home" / ".cache" / "oase" / "camp"
        (cdir / "staged_drafts").mkdir(parents=True)
        assert (
            session_store._collect_local_staged_drafts({"campaign_dir": str(cdir)})
            == []
        )
        assert (
            session_store._collect_local_staged_drafts(
                {"staging_dir": str(cdir / "staged_drafts")}
            )
            == []
        )
        cdir2 = tmp_path / "home" / ".cache" / "oase" / "camp2"
        cdir2.mkdir(parents=True)
        (cdir2 / "staged_drafts").symlink_to(cdir)
        with pytest.raises(ValueError, match="LOCAL_PATH_SYMLINK_FORBIDDEN"):
            session_store._collect_local_staged_drafts({"campaign_dir": str(cdir2)})

        # OASE_DRAFT_STAGING_DIR preserves symlinks so list_staged_drafts fails closed
        ext_stage = tmp_path / "ext_stage"
        ext_stage.mkdir(mode=0o700)
        ext_stage.chmod(0o700)
        env_link = tmp_path / "env_stage_link"
        env_link.symlink_to(ext_stage)
        dangling_link = tmp_path / "env_dangling_link"
        dangling_link.symlink_to(tmp_path / "missing_stage_target")
        from scicore.draft_staging import DraftIntegrityError

        with monkeypatch.context() as mp:
            mp.setenv("OASE_DRAFT_STAGING_DIR", str(tmp_path / "not_created_yet"))
            assert session_store._collect_local_staged_drafts({}) == []
            mp.setenv("OASE_DRAFT_STAGING_DIR", str(env_link))
            with pytest.raises(DraftIntegrityError, match="symlink"):
                session_store._collect_local_staged_drafts({})
            mp.setenv("OASE_DRAFT_STAGING_DIR", str(dangling_link))
            with pytest.raises(DraftIntegrityError, match="symlink"):
                session_store._collect_local_staged_drafts({})


# =============================================================================
# 4. tools/mcp_server/inbound_relay.py
# =============================================================================


class TestInboundRelay:
    def test_semantic_utc_timestamp_comparisons(self) -> None:
        z_ts = "2026-05-01T12:00:00Z"
        plus0 = "2026-05-01T12:00:00+00:00"
        plus2_same = "2026-05-01T14:00:00+02:00"
        minus4_earlier = "2026-05-01T07:59:59-04:00"
        plus2_later = "2026-05-01T14:00:01+02:00"
        naive_same = "2026-05-01T12:00:00"

        assert inbound_relay._iso_ts_lte(z_ts, plus0) is True
        assert inbound_relay._iso_ts_lte(plus0, z_ts) is True
        assert inbound_relay._iso_ts_lte(plus2_same, z_ts) is True
        assert inbound_relay._iso_ts_lte(naive_same, z_ts) is True
        assert inbound_relay._iso_ts_gt(plus2_same, z_ts) is False
        assert inbound_relay._iso_ts_gt(plus2_later, z_ts) is True
        assert inbound_relay._iso_ts_lte(minus4_earlier, z_ts) is True
        assert inbound_relay._iso_ts_gt(z_ts, minus4_earlier) is True

        # Non-ISO fallback comparisons and sort key
        assert inbound_relay._iso_ts_lte("a", "b") is True
        assert inbound_relay._iso_ts_gt("b", "a") is True
        assert inbound_relay._parse_iso_utc("") is None
        assert inbound_relay._parse_iso_utc("not-a-date") is None
        assert inbound_relay._iso_ts_sort_key("not-a-date")[0] == 1
        ordered = sorted(
            [plus2_later, minus4_earlier, z_ts], key=inbound_relay._iso_ts_sort_key
        )
        assert ordered == [minus4_earlier, z_ts, plus2_later]

    def test_format_wakeup_dm_tokens_and_surface_delivery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wakeup = inbound_relay.format_inbound_oase_wakeup(
            {
                "id": "m-42",
                "sender": "agent:science-program-lead",
                "type": "alert",
                "createdAt": "2026-05-01T12:05:00Z",
                "msg": "Gate 1 ready for sponsor sign-off.",
            },
            project_id=PROJ_A,
            project_name="proj-a",
            program_slug="prog-a",
        )
        assert "MANDATORY VERBATIM RELAY DIRECTIVE" in wakeup
        assert "Gate 1 ready for sponsor sign-off." in wakeup
        assert 'program="prog-a"' in wakeup

        ag_uuid_1 = "11111111-1111-1111-1111-111111111111"
        ag_uuid_2 = "22222222-2222-2222-2222-222222222222"
        ag_uuid_3 = "33333333-3333-3333-3333-333333333333"
        ag_uuid_4 = "44444444-4444-4444-4444-444444444444"
        tokens = inbound_relay._extract_dm_agent_tokens(
            {
                "externalRef": f"dm:user:u1:agent:{ag_uuid_1.upper()}",
                "defaultAgentId": ag_uuid_2,
                "participants": [
                    {"type": "agent", "slug": "hypex", "id": f"agent:{ag_uuid_3}"},
                    {"type": "agent", "slug": "controller", "name": "Controller"},
                    {"type": "user", "id": "user-1"},
                    f"agent:{ag_uuid_4}",
                    "agent:reviewer",
                ],
            }
        )
        assert tokens == [ag_uuid_1, ag_uuid_2, ag_uuid_3, ag_uuid_4]

        # Surface delivery via custom gateway_poster (success + error)
        posted: list[tuple[str, dict[str, Any]]] = []
        res_ok = inbound_relay._deliver_inbound_to_surface(
            "session_g1",
            {"surface": "cli"},
            wakeup,
            gateway_poster=lambda p, b: posted.append((p, b)),
        )
        assert res_ok == {
            "delivered": True,
            "surface": "gemini_agent",
            "target_session": "g1",
        }
        assert posted[0][0] == "/api/sessions/g1/messages"

        res_err = inbound_relay._deliver_inbound_to_surface(
            "session_g1",
            {"surface": "gemini_agent"},
            wakeup,
            gateway_poster=lambda _p, _b: (_ for _ in ()).throw(
                RuntimeError("gw down")
            ),
        )
        assert res_err["delivered"] is False and "gw down" in res_err["error"]

        # Without gateway_poster: missing URL, bad non-loopback URL, HTTP 200, HTTP 500, exception
        res_no_url = inbound_relay._deliver_inbound_to_surface("session_g1", {}, wakeup)
        assert (
            res_no_url["delivered"] is False and "not configured" in res_no_url["error"]
        )

        monkeypatch.setenv("OASE_GATEWAY_URL", "http://remote.example.org")
        res_bad_url = inbound_relay._deliver_inbound_to_surface(
            "session_g1", {}, wakeup
        )
        assert (
            res_bad_url["delivered"] is False and "non-loopback" in res_bad_url["error"]
        )

        monkeypatch.setenv("OASE_GATEWAY_URL", "https://gw.example.org")

        class _GwResp:
            def __init__(self, status: int) -> None:
                self.status = status

            def __enter__(self) -> _GwResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        monkeypatch.setattr(
            inbound_relay._NO_REDIRECT_GATEWAY_OPENER,
            "open",
            lambda req, timeout=None: _GwResp(200),
        )
        assert (
            inbound_relay._deliver_inbound_to_surface("session_g1", {}, wakeup)[
                "delivered"
            ]
            is True
        )

        monkeypatch.setattr(
            inbound_relay._NO_REDIRECT_GATEWAY_OPENER,
            "open",
            lambda req, timeout=None: _GwResp(503),
        )
        res_503 = inbound_relay._deliver_inbound_to_surface("session_g1", {}, wakeup)
        assert res_503["delivered"] is False and res_503["error"] == "HTTP 503"

        monkeypatch.setattr(
            inbound_relay._NO_REDIRECT_GATEWAY_OPENER,
            "open",
            lambda req, timeout=None: (_ for _ in ()).throw(OSError("refused")),
        )
        assert (
            inbound_relay._deliver_inbound_to_surface("session_g1", {}, wakeup)[
                "delivered"
            ]
            is False
        )

        # Non-interactive surface fails closed
        res_cli = inbound_relay._deliver_inbound_to_surface(
            "cli-1", {"surface": "cli"}, wakeup
        )
        assert res_cli["delivered"] is False and "non-interactive" in res_cli["error"]

    def test_poll_inbound_dedup_watermarks_dm_filtering_and_cursor_persistence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state_dir = Path(os.environ["SCION_SESSION_STATE_DIR"])
        state_dir.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        stale_iso = (
            (datetime.now(UTC) - timedelta(hours=48)).isoformat().replace("+00:00", "Z")
        )
        old_cursor = "2026-05-01T12:00:00Z"

        # Write a stale session, an older duplicate session for PROJ_A, and a fresh active session for PROJ_A
        Path(
            session_store._session_state_file("session_stale", create_dir=True) or ""
        ).write_text(
            json.dumps(
                {
                    "session_id": "session_stale",
                    "project_id": PROJ_B,
                    "surface": "gemini_agent",
                    "updated_at": stale_iso,
                    "last_inbound_cursor_at": old_cursor,
                }
            ),
            encoding="utf-8",
        )
        Path(
            session_store._session_state_file("session_older", create_dir=True) or ""
        ).write_text(
            json.dumps(
                {
                    "session_id": "session_older",
                    "project_id": PROJ_A,
                    "project_name": "proj-a",
                    "surface": "gemini_agent",
                    "updated_at": "2026-05-01T12:00:00Z",
                    "last_inbound_cursor_at": old_cursor,
                }
            ),
            encoding="utf-8",
        )
        newest_file = Path(
            session_store._session_state_file("session_newest", create_dir=True) or ""
        )
        newest_file.write_text(
            json.dumps(
                {
                    "session_id": "session_newest",
                    "project_id": PROJ_A,
                    "project_name": "proj-a",
                    "program_slug": "prog-a",
                    "surface": "gemini_agent",
                    "updated_at": now_iso,
                    "last_inbound_cursor_at": old_cursor,
                    "delivered_message_ids": ["m-already"],
                }
            ),
            encoding="utf-8",
        )
        # Also drop junk & cli files to verify they are skipped cleanly
        (state_dir / "ignore.txt").write_text("hi", encoding="utf-8")
        (state_dir / "corrupt.json").write_text("{bad", encoding="utf-8")
        Path(
            session_store._session_state_file("cli-only", create_dir=True) or ""
        ).write_text(
            json.dumps(
                {"session_id": "cli-only", "project_id": PROJ_A, "surface": "cli"}
            ),
            encoding="utf-8",
        )

        # Messages: tests +00:00 == Z (skipped), +02:00 later (delivered), alert, dedup across inbox+DM,
        # user sender skipped, agent-to-agent skipped, empty body skipped, other project skipped
        inbox_items = [
            {
                "id": "m-already",
                "projectId": PROJ_A,
                "sender": "agent:ctrl",
                "recipient": "user:u1",
                "createdAt": "2026-05-01T12:01:00Z",
                "msg": "dup",
            },
            {
                "id": "m-old-tz",
                "projectId": PROJ_A,
                "sender": "agent:ctrl",
                "recipient": "user:u1",
                "createdAt": "2026-05-01T13:59:59+02:00",
                "msg": "older than cursor across timezone",
            },
            {
                "id": "m-user",
                "projectId": PROJ_A,
                "sender": "user:u1",
                "recipient": "agent:ctrl",
                "createdAt": "2026-05-01T12:02:00Z",
                "msg": "from human",
            },
            {
                "id": "m-a2a",
                "projectId": PROJ_A,
                "sender": "agent:ctrl",
                "recipient": "agent:lead",
                "createdAt": "2026-05-01T12:02:00Z",
                "msg": "internal",
            },
            {
                "id": "m-empty",
                "projectId": PROJ_A,
                "sender": "agent:ctrl",
                "recipient": "user:u1",
                "createdAt": "2026-05-01T12:02:00Z",
                "msg": "   ",
            },
            {
                "id": "m-other-proj",
                "projectId": PROJ_B,
                "sender": "agent:ctrl",
                "recipient": "user:u1",
                "createdAt": "2026-05-01T12:02:00Z",
                "msg": "wrong proj",
            },
            {
                "id": "m-alert-2",
                "projectId": PROJ_A,
                "sender": "agent:lead",
                "recipient": "user:u1",
                "type": "alert",
                "createdAt": "2026-05-01T14:05:00+02:00",
                "msg": "ALERT: second",
            },
        ]
        ctrl_uuid = "11111111-2222-3333-4444-555555555555"
        stranger_uuid = "99999999-2222-3333-4444-555555555555"
        convs = [
            {
                "id": "c-dm-match",
                "externalRef": f"dm:user:u1:agent:{ctrl_uuid}",
                "lastActivityAt": "2026-05-01T12:06:00Z",
            },
            {
                "id": "c-dm-generic-slug-ignored",
                "externalRef": "dm:user:u1:agent:controller",
                "lastActivityAt": "2026-05-01T12:06:00Z",
            },
            {
                "id": "c-dm-other",
                "externalRef": f"dm:user:u1:agent:{stranger_uuid}",
                "lastActivityAt": "2026-05-01T12:06:00Z",
            },
            {
                "id": "c-other-proj",
                "projectId": PROJ_B,
                "lastActivityAt": "2026-05-01T12:06:00Z",
            },
            {
                "id": "c-old",
                "projectId": PROJ_A,
                "lastActivityAt": "2026-05-01T11:59:59+00:00",
            },
        ]
        dm_messages = [
            {
                "id": "m-dm-1",
                "sender": "agent:controller",
                "recipient": "user:u1",
                "type": "decision",
                "createdAt": "2026-05-01T08:03:00-04:00",
                "msg": "FIRST by UTC",
            },
            # Same ID as inbox item -> deduplicated
            {
                "id": "m-alert-2",
                "projectId": PROJ_A,
                "sender": "agent:lead",
                "recipient": "user:u1",
                "type": "alert",
                "createdAt": "2026-05-01T14:05:00+02:00",
                "msg": "ALERT: second",
            },
        ]
        marked_read: list[str] = []

        def fake_http(url: str, method: str = "GET", **_kw: Any) -> str:
            if "/api/v1/messages?all=true" in url:
                return json.dumps({"items": inbox_items})
            if url.endswith("/api/v1/conversations"):
                return json.dumps({"conversations": convs})
            if f"/projects/{PROJ_A}/agents" in url:
                return json.dumps({"agents": [{"slug": "controller", "id": ctrl_uuid}]})
            if "/conversations/c-dm-match/messages" in url:
                return json.dumps({"items": dm_messages})
            raise AssertionError(f"Unexpected poll URL: {url}")

        def fake_status(url: str, method: str = "POST", **_kw: Any) -> tuple[int, str]:
            marked_read.append(url)
            return 200, ""

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_http)
        monkeypatch.setattr(hub_dav, "_impl_sso_http_status", fake_status)

        delivered_payloads: list[dict[str, Any]] = []
        events = inbound_relay.poll_inbound_oase_messages(
            gateway_poster=lambda p, b: delivered_payloads.append(
                {"path": p, "body": b}
            )
        )
        # Only session_newest (deduped for PROJ_A), ordered semantically: m-dm-1 (12:03Z) before m-alert-2 (12:05Z)
        assert [e["message_id"] for e in events] == ["m-dm-1", "m-alert-2"]
        assert all(
            e["session_id"] == "session_newest" and e["delivered"] for e in events
        )
        assert events[1]["type"] == "alert"
        assert "FIRST by UTC" in delivered_payloads[0]["body"]["text"]
        assert "ALERT: second" in delivered_payloads[1]["body"]["text"]
        assert len(marked_read) == 2

        # Cursor persisted to collision-free relay ledger; second poll yields zero duplicate events
        relay_file_str = session_store._session_relay_file("session_newest")
        assert relay_file_str is not None
        relay_file = Path(relay_file_str)
        persisted = json.loads(relay_file.read_text(encoding="utf-8"))
        assert persisted["last_inbound_cursor_at"] == "2026-05-01T14:05:00+02:00"
        assert "m-dm-1" in persisted["delivered_message_ids"]
        assert "m-alert-2" in persisted["delivered_message_ids"]

        session_store._SESSION_BINDINGS.clear()
        events_2 = inbound_relay.poll_inbound_oase_messages(
            gateway_poster=lambda p, b: delivered_payloads.append(
                {"path": p, "body": b}
            )
        )
        assert events_2 == []

    def test_poll_inbound_initial_cursor_and_delivery_failure_stops_watermark(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Session with no last_inbound_cursor_at: default initializes to now and returns []
        session_store.bind_session_project("session_init", PROJ_A, project_name="p-a")
        session_store._SESSION_BINDINGS["session_init"].pop(
            "last_inbound_cursor_at", None
        )
        assert (
            inbound_relay.poll_inbound_oase_messages(
                session_id="session_init", include_unread_since_bound=False
            )
            == []
        )
        assert session_store._SESSION_BINDINGS["session_init"].get(
            "last_inbound_cursor_at"
        )

        # Delivery failure stops advancing cursor to preserve order
        session_store.bind_session_project("session_fail", PROJ_A, project_name="p-a")
        session_store._SESSION_BINDINGS["session_fail"]["last_inbound_cursor_at"] = (
            "2026-05-01T10:00:00Z"
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, **_kw: (
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "m1",
                                "projectId": PROJ_A,
                                "sender": "agent:a",
                                "recipient": "user:u",
                                "createdAt": "2026-05-01T10:01:00Z",
                                "msg": "one",
                            },
                            {
                                "id": "m2",
                                "projectId": PROJ_A,
                                "sender": "agent:a",
                                "recipient": "user:u",
                                "createdAt": "2026-05-01T10:02:00Z",
                                "msg": "two",
                            },
                        ]
                    }
                )
                if "/messages" in url
                else json.dumps([])
            ),
        )
        ev = inbound_relay.poll_inbound_oase_messages(
            session_id="session_fail",
            gateway_poster=lambda _p, _b: (_ for _ in ()).throw(
                RuntimeError("offline")
            ),
        )
        assert len(ev) == 1
        assert ev[0]["delivered"] is False
        assert (
            session_store._SESSION_BINDINGS["session_fail"]["last_inbound_cursor_at"]
            == "2026-05-01T10:00:00Z"
        )

    def test_poll_inbound_empty_and_hub_error_resilience(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No bound sessions -> []
        assert inbound_relay.poll_inbound_oase_messages() == []

        session_store.bind_session_project("session_err", PROJ_A, project_name="p-a")
        session_store._SESSION_BINDINGS["session_err"]["last_inbound_cursor_at"] = (
            "2026-05-01T10:00:00Z"
        )

        # Both /messages and /conversations fail -> degrades cleanly to []
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, **_kw: (_ for _ in ()).throw(RuntimeError("hub down")),
        )
        assert inbound_relay.poll_inbound_oase_messages(session_id="session_err") == []

        # /agents and /conversations/{cid}/messages errors plus mark_read error handled cleanly
        def fake_partial_err(url: str, **_kw: Any) -> str:
            if "/messages?all=true" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": "m-ok",
                                "projectId": PROJ_A,
                                "sender": "agent:ctrl",
                                "recipient": "user:u",
                                "createdAt": "2026-05-01T10:05:00Z",
                                "msg": "hello",
                            }
                        ]
                    }
                )
            if url.endswith("/conversations"):
                return json.dumps(
                    [
                        {
                            "id": "c-dm-err",
                            "externalRef": "dm:agent:11111111-2222-3333-4444-555555555555",
                            "lastActivityAt": "2026-05-01T10:06:00Z",
                        },
                        {"id": "c-no-tok", "lastActivityAt": "2026-05-01T10:06:00Z"},
                    ]
                )
            raise RuntimeError("sub-call failed")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_partial_err)
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http_status",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("mark read failed")),
        )
        ev = inbound_relay.poll_inbound_oase_messages(
            session_id="session_err",
            gateway_poster=lambda _p, _b: None,
            mark_read=True,
        )
        assert len(ev) == 1 and ev[0]["delivered"] is True


# =============================================================================
# 5. tools/mcp_server/project_bootstrap.py
# =============================================================================


class TestProjectBootstrapAndProvisioning:
    def test_service_account_shared_dirs_templates_members_and_controller_verify(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert (
            project_bootstrap._infer_gcp_project_from_sa_email(TEST_SA)
            == "example-gcp-proj"
        )
        assert project_bootstrap._infer_gcp_project_from_sa_email("u@example.org") == ""

        # _configure_project_service_account: conflict -> GET -> verify -> GET/PUT settings
        sa_calls: list[tuple[str, str]] = []

        def fake_sa_http(
            url: str, method: str = "GET", data: str | None = None, **_kw: Any
        ) -> str:
            sa_calls.append((method, url))
            if url.endswith("/gcp-service-accounts") and method == "POST":
                return json.dumps(
                    {"error": {"code": "CONFLICT", "message": "already exists"}}
                )
            if url.endswith("/gcp-service-accounts") and method == "GET":
                return json.dumps(
                    {"items": [{"id": "sa-1", "email": TEST_SA, "verified": False}]}
                )
            if url.endswith("/gcp-service-accounts/sa-1/verify"):
                return json.dumps({"serviceAccount": {"id": "sa-1", "verified": True}})
            if url.endswith("/settings") and method == "GET":
                return json.dumps({"existingSetting": "keep"})
            if url.endswith("/settings") and method == "PUT":
                parsed = json.loads(data or "{}")
                assert parsed["existingSetting"] == "keep"
                assert parsed["defaultGCPIdentityMode"] == "assign"
                assert parsed["defaultGCPIdentityServiceAccountID"] == "sa-1"
                return json.dumps(parsed)
            raise AssertionError(f"Unexpected SA URL: {method} {url}")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_sa_http)
        sa_info = project_bootstrap._configure_project_service_account(
            PROJ_A, service_account_email=TEST_SA
        )
        assert sa_info["service_account_id"] == "sa-1" and sa_info["verified"] is True

        # SA error paths: missing args, unverified failure, non-JSON settings
        with pytest.raises(ValueError, match="`project_id` is required"):
            project_bootstrap._configure_project_service_account("")
        with pytest.raises(ValueError, match="`service_account_email` is required"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=""
            )
        with pytest.raises(ValueError, match="Could not infer"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email="plain@example.org"
            )

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: json.dumps(
                {
                    "id": "sa-2",
                    "verified": False,
                    "verificationFailed": True,
                    "verificationError": "no IAM",
                }
            ),
        )
        with pytest.raises(RuntimeError, match="failed Hub impersonation verification"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        # Additional SA error propagation: conflict not in GET, non-conflict POST error, missing id, bad GET/PUT settings
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: (
                json.dumps({"error": {"code": "CONFLICT", "message": "already exists"}})
                if method == "POST"
                else json.dumps({"items": []})
            ),
        )
        with pytest.raises(RuntimeError, match="did not return it"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda *a, **kw: json.dumps(
                {"error": {"code": "FORBIDDEN", "message": "denied"}}
            ),
        )
        with pytest.raises(RuntimeError, match="refused service account registration"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        monkeypatch.setattr(hub_dav, "_impl_sso_http", lambda *a, **kw: json.dumps({}))
        with pytest.raises(RuntimeError, match="missing service account id"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: (
                json.dumps({"id": "sa-1", "verified": True})
                if "gcp-service-accounts" in url
                else "not-json"
            ),
        )
        with pytest.raises(RuntimeError, match="did not return JSON"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: (
                json.dumps({"id": "sa-1", "verified": True})
                if "gcp-service-accounts" in url
                else (
                    json.dumps({"ok": True})
                    if method == "GET"
                    else json.dumps(
                        {"error": {"code": "BAD", "message": "put refused"}}
                    )
                )
            ),
        )
        with pytest.raises(RuntimeError, match="refused PUT"):
            project_bootstrap._configure_project_service_account(
                PROJ_A, service_account_email=TEST_SA
            )

        # _ensure_project_shared_dirs: creates missing 'tools' and handles error propagation
        with pytest.raises(ValueError, match="`project_id` is required"):
            project_bootstrap._ensure_project_shared_dirs("")

        def fake_sd_http(url: str, method: str = "GET", **_kw: Any) -> str:
            if method == "GET":
                return json.dumps(["other"])
            return json.dumps({"name": "tools"})

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_sd_http)
        sd_res = project_bootstrap._ensure_project_shared_dirs(PROJ_A)
        assert sd_res == {"shared_dirs": ["other", "tools"], "created": ["tools"]}

        monkeypatch.setattr(hub_dav, "_impl_sso_http", lambda *a, **kw: "not-json")
        with pytest.raises(RuntimeError, match="SHARED_DIRS_CHECK_FAILED"):
            project_bootstrap._ensure_project_shared_dirs(PROJ_A)

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: (
                json.dumps({"sharedDirs": []})
                if method == "GET"
                else json.dumps({"error": {"code": "DENIED", "message": "forbidden"}})
            ),
        )
        with pytest.raises(RuntimeError, match="SHARED_DIRS_PROVISION_FAILED"):
            project_bootstrap._ensure_project_shared_dirs(PROJ_A)

        # _ensure_project_oase_templates: imports missing templates, fails closed on errors
        with pytest.raises(ValueError, match="`project_id` is required"):
            project_bootstrap._ensure_project_oase_templates("")

        def fake_tpl_http(url: str, method: str = "GET", **_kw: Any) -> str:
            if method == "GET":
                return json.dumps(
                    {
                        "templates": [
                            {"slug": "bootstrapper", "status": "active"},
                            {"slug": "head-of-discovery", "status": "draft"},
                        ]
                    }
                )
            return json.dumps(
                {
                    "imported": [
                        {"slug": t, "status": "active"}
                        for t in project_bootstrap.CRITICAL_OASE_TEMPLATES
                    ]
                }
            )

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_tpl_http)
        tpl_res = project_bootstrap._ensure_project_oase_templates(PROJ_A)
        assert tpl_res["template_count"] == len(
            project_bootstrap.CRITICAL_OASE_TEMPLATES
        )
        assert tpl_res["imported_from"] is not None

        monkeypatch.setattr(hub_dav, "_impl_sso_http", lambda *a, **kw: "not-json")
        with pytest.raises(RuntimeError, match="OASE_TEMPLATES_CHECK_FAILED"):
            project_bootstrap._ensure_project_oase_templates(PROJ_A)

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, method="GET", **kw: (
                json.dumps({"templates": []})
                if method == "GET"
                else json.dumps({"error": {"code": "IMPORT_ERR", "message": "network"}})
            ),
        )
        with pytest.raises(RuntimeError, match=r"OASE_TEMPLATES_MISSING.*IMPORT_ERR"):
            project_bootstrap._ensure_project_oase_templates(PROJ_A)

        # _ensure_project_members: normalizes, handles already_member, missing role, and refusal
        assert project_bootstrap._normalize_members_arg(
            "a@example.org, b@example.org"
        ) == [
            "a@example.org",
            "b@example.org",
        ]
        assert project_bootstrap._normalize_members_arg(
            ["a@example.org,b@example.org"]
        ) == [
            "a@example.org",
            "b@example.org",
        ]
        assert project_bootstrap._normalize_members_arg(123) == []
        assert project_bootstrap._ensure_project_members(PROJ_A, []) == []

        def fake_mem_http(
            url: str, method: str = "GET", data: str | None = None, **_kw: Any
        ) -> str:
            if url.endswith("/admin/roles"):
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": "role-1",
                                "scopeType": "project",
                                "name": "project-member",
                            }
                        ]
                    }
                )
            body = json.loads(data or "{}")
            if body["principalId"] == "dup@example.org":
                return json.dumps(
                    {"error": {"code": "CONFLICT", "message": "already member"}}
                )
            if body["principalId"] == "bad@example.org":
                return json.dumps({"error": {"code": "FORBIDDEN", "message": "no"}})
            return json.dumps({"principalId": body["principalId"], "status": "added"})

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_mem_http)
        added = project_bootstrap._ensure_project_members(
            PROJ_A, ["ok@example.org", "dup@example.org"]
        )
        assert added[0]["status"] == "added"
        assert added[1]["status"] == "already_member"
        with pytest.raises(RuntimeError, match="PROJECT_MEMBER_ADD_FAILED"):
            project_bootstrap._ensure_project_members(PROJ_A, ["bad@example.org"])

        monkeypatch.setattr(
            hub_dav, "_impl_sso_http", lambda *a, **kw: json.dumps({"items": []})
        )
        with pytest.raises(RuntimeError, match="PROJECT_ROLE_NOT_FOUND"):
            project_bootstrap._ensure_project_members(PROJ_A, ["ok@example.org"])

        # _verify_controller_template: valid, missing, errors, and default-template auto-delete (REST & CLI)
        with pytest.raises(ValueError, match="`project_id` is required"):
            project_bootstrap._verify_controller_template("")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", lambda *a, **kw: "not-json")
        with pytest.raises(RuntimeError, match="CONTROLLER_VERIFY_FAILED"):
            project_bootstrap._verify_controller_template(PROJ_A)

        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda *a, **kw: json.dumps(
                {
                    "agents": [
                        {
                            "id": "c1",
                            "name": "controller",
                            "template": "research-operations-controller",
                            "status": "running",
                        }
                    ]
                }
            ),
        )
        v_ok = project_bootstrap._verify_controller_template(PROJ_A)
        assert v_ok["template"] == "research-operations-controller"

        deleted_urls: list[str] = []
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda *a, **kw: json.dumps(
                {"agents": [{"id": "c1", "name": "controller", "template": "default"}]}
            ),
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http_status",
            lambda url, method="DELETE", **kw: (
                deleted_urls.append(f"{method} {url}") or (204, "")
            ),
        )
        with pytest.raises(
            RuntimeError, match=r"CONTROLLER_TEMPLATE_MISMATCH.*deleted=True"
        ):
            project_bootstrap._verify_controller_template(PROJ_A)
        assert deleted_urls and "DELETE " in deleted_urls[0]

        # CLI auto-delete branch when SCION_PREFER_CLI=1
        fake_bin = _make_fake_scion_bin(tmp_path)
        monkeypatch.setenv("SCION_BIN", str(fake_bin))
        monkeypatch.setenv("SCION_PREFER_CLI", "1")
        monkeypatch.setattr(
            hub_dav, "_impl_run_scion", lambda argv, timeout=None: "deleted"
        )
        with pytest.raises(
            RuntimeError, match=r"CONTROLLER_TEMPLATE_MISMATCH.*deleted=True"
        ):
            project_bootstrap._verify_controller_template(PROJ_A)
        monkeypatch.delenv("SCION_PREFER_CLI")

        monkeypatch.setattr(
            hub_dav, "_impl_sso_http", lambda *a, **kw: json.dumps({"agents": []})
        )
        with pytest.raises(RuntimeError, match="CONTROLLER_VERIFY_FAILED"):
            project_bootstrap._verify_controller_template(PROJ_A)

    def test_create_project_rest_git_and_missing_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Missing slug & SA -> OaseInitiationInputRequiredError (writes out_html inside allowed root)
        out_html = tmp_path / "home" / ".cache" / "oase" / "create_card.html"
        with pytest.raises(session_store.OaseInitiationInputRequiredError) as exc_info:
            project_bootstrap._tool_create_project(
                {"session_id": "s-miss", "out_html": str(out_html)}
            )
        assert len(exc_info.value.missing_required_fields) == 2
        assert out_html.is_file()

        # Invalid workspace_mode rejected
        with pytest.raises(ValueError, match="cannot be honoured"):
            project_bootstrap._tool_create_project(
                {"slug": "p1", "workspace_mode": "per-agent", "session_id": "s-wm"}
            )

        # Live REST create_project with SA, shared dirs, templates, members, local_shadow_dir
        def fake_create_http(
            url: str, method: str = "GET", data: str | None = None, **_kw: Any
        ) -> str:
            if url.endswith("/api/v1/projects") and method == "POST":
                return json.dumps(
                    {
                        "project": {
                            "id": PROJ_A,
                            "slug": "demo-proj",
                            "name": "Demo Proj",
                        }
                    }
                )
            if url.endswith("/gcp-service-accounts") and method == "POST":
                return json.dumps({"id": "sa-1", "verified": True})
            if url.endswith("/settings"):
                return json.dumps({"defaultGCPIdentityMode": "assign"})
            if url.endswith("/shared-dirs") and method == "GET":
                return json.dumps({"sharedDirs": [{"name": "tools"}]})
            if "/api/v1/templates" in url:
                return json.dumps(
                    {
                        "templates": [
                            {"slug": t, "status": "active"}
                            for t in project_bootstrap.CRITICAL_OASE_TEMPLATES
                        ]
                    }
                )
            if url.endswith("/admin/roles"):
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": "r1",
                                "scopeType": "project",
                                "name": "project-member",
                            }
                        ]
                    }
                )
            if url.endswith("/members"):
                return json.dumps({"principalId": "colleague@example.org"})
            raise AssertionError(f"Unexpected URL: {method} {url}")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_create_http)
        shadow_dir = tmp_path / "home" / ".cache" / "oase" / "shadow"
        created = json.loads(
            project_bootstrap._tool_create_project(
                {
                    "project_name": "Demo Proj",
                    "workspace_mode": "hub-managed",
                    "service_account_email": TEST_SA,
                    "labels": ["domain=oncology"],
                    "members": "colleague@example.org",
                    "local_shadow_dir": str(shadow_dir),
                    "session_id": "s-create",
                }
            )
        )
        assert created["status"] == "CREATED"
        assert created["project_id"] == PROJ_A
        assert (shadow_dir / ".scion" / "settings.yaml").is_file()

        # Creating a second project in the same bound session fails closed
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            project_bootstrap._tool_create_project(
                {
                    "slug": "second-proj",
                    "service_account_email": TEST_SA,
                    "session_id": "s-create",
                }
            )

        # git_url creation path uses _run_scion
        monkeypatch.setattr(
            hub_dav,
            "_impl_run_scion",
            lambda argv, timeout=None: json.dumps(
                {"id": PROJ_B, "slug": "git-proj", "name": "Git Proj"}
            ),
        )
        git_created = json.loads(
            project_bootstrap._tool_create_project(
                {
                    "slug": "git-proj",
                    "git_url": "https://github.com/org/repo.git",
                    "branch": "main",
                    "configure_service_account": False,
                    "ensure_shared_dirs": False,
                    "import_templates": False,
                    "session_id": "s-git",
                }
            )
        )
        assert git_created["project_id"] == PROJ_B

    def test_bootstrap_campaign_dry_run_with_readonly_home_and_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Read-only $HOME must still succeed cleanly for dry_run=True
        ro_home = tmp_path / "ro_home"
        ro_home.mkdir()
        ro_home.chmod(stat.S_IRUSR | stat.S_IXUSR)
        monkeypatch.setenv("HOME", str(ro_home))
        monkeypatch.setenv("SCION_SESSION_STATE_DIR", "none")
        try:
            dry = json.loads(
                project_bootstrap._tool_bootstrap_campaign(
                    {
                        "session_id": "s-dry",
                        "project_name": "dry-proj",
                        "create_project": True,
                        "program_slug": "dry-prog",
                        "program_directive": "Evaluate synthetic target in dry run",
                        "sponsor_gate_policy": "strict",
                        "target": "TESTGENE1",
                        "indication": "fibrosis",
                        "modality": "small_molecule",
                        "dry_run": True,
                    }
                )
            )
            assert dry["status"] == "DRY_RUN_READY"
            assert dry["sponsor_gate_policy"] == "manual"
            assert dry["seed_mode"] == "hypex"
            assert dry["a2ui_card"]["card_type"] == "dde_campaign_bootstrap"
        finally:
            ro_home.chmod(0o700)

        # Validation refusals
        with pytest.raises(ValueError, match="sponsor_gate_policy"):
            project_bootstrap._tool_bootstrap_campaign(
                {"sponsor_gate_policy": "invalid"}
            )
        with pytest.raises(ValueError, match="seed_mode"):
            project_bootstrap._tool_bootstrap_campaign({"seed_mode": "invalid"})
        with pytest.raises(ValueError, match="stage0_hypex"):
            project_bootstrap._tool_bootstrap_campaign(
                {"seed_mode": "hypex", "stage_entry_point": "stage1_direct"}
            )
        with pytest.raises(ValueError, match="stage0_verification"):
            project_bootstrap._tool_bootstrap_campaign(
                {"seed_mode": "bring_your_own", "stage_entry_point": "stage0_hypex"}
            )
        with pytest.raises(ValueError, match="were both given"):
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "create_project": True,
                    "project_id": PROJ_A,
                    "program_slug": "p",
                    "program_directive": "d",
                }
            )

        # Invalid campaign_seed fails closed during seed validation
        with pytest.raises(ValueError):
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "seed_mode": "bring_your_own",
                    "campaign_seed": {"schema": "wrong.schema"},
                    "program_slug": "p",
                    "program_directive": "d",
                }
            )

        # Missing campaign_seed on live BYO raises OaseInitiationInputRequiredError
        with pytest.raises(session_store.OaseInitiationInputRequiredError) as exc_info:
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-byo-miss",
                    "project_id": PROJ_A,
                    "program_slug": "p-byo",
                    "program_directive": "d",
                    "seed_mode": "bring_your_own",
                }
            )
        missing_names = [f["field"] for f in exc_info.value.missing_required_fields]
        assert "campaign_seed" in missing_names

    def test_bootstrap_campaign_live_webdav_seed_and_existing_controller_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Prepare a validated BYO seed file inside an allowed local root
        seed = _sample_byo_seed()
        seed_path = tmp_path / "home" / ".cache" / "oase" / "byo-seed.json"
        seed_path.parent.mkdir(parents=True, exist_ok=True)
        seed_path.write_text(json.dumps(seed), encoding="utf-8")

        dav_store: dict[str, str] = {}

        def fake_http(
            url: str, method: str = "GET", data: str | None = None, **_kw: Any
        ) -> str:
            if url.endswith("/api/v1/projects") and method == "POST":
                return json.dumps(
                    {"project": {"id": PROJ_A, "slug": "fib-proj", "name": "Fib Proj"}}
                )
            if url.endswith("/gcp-service-accounts"):
                return json.dumps({"id": "sa-1", "verified": True})
            if url.endswith("/settings"):
                return json.dumps({"defaultGCPIdentityMode": "assign"})
            if url.endswith("/shared-dirs"):
                return json.dumps({"sharedDirs": [{"name": "tools"}]})
            if "/api/v1/templates" in url:
                return json.dumps(
                    {
                        "templates": [
                            {"slug": t, "status": "active"}
                            for t in project_bootstrap.CRITICAL_OASE_TEMPLATES
                        ]
                    }
                )
            if url.endswith(f"/projects/{PROJ_A}/agents"):
                return json.dumps(
                    {
                        "agents": [
                            {
                                "id": "c1",
                                "name": "controller",
                                "template": "research-operations-controller",
                                "status": "running",
                            }
                        ]
                    }
                )
            raise AssertionError(f"Unexpected bootstrap GET/POST: {method} {url}")

        ctrl_mode = {"conflict": False}

        def fake_status(
            url: str,
            method: str = "GET",
            headers: Any = None,
            data: str | None = None,
            **_kw: Any,
        ) -> tuple[int, str]:
            if "/dav/" in url:
                if method == "MKCOL":
                    return 201, ""
                if method == "PUT":
                    dav_store[url] = data or ""
                    return 201, ""
                if method == "GET":
                    if url in dav_store:
                        return 200, dav_store[url]
                    return 404, "missing"
            if url.endswith(f"/projects/{PROJ_A}/agents") and method == "POST":
                if ctrl_mode["conflict"]:
                    return 409, "controller already exists"
                return 201, json.dumps({"id": "c1", "name": "controller"})
            if (
                url.endswith(f"/projects/{PROJ_A}/agents/controller/message")
                and method == "POST"
            ):
                return 200, "queued"
            raise AssertionError(f"Unexpected status call: {method} {url}")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_http)
        monkeypatch.setattr(hub_dav, "_impl_sso_http_status", fake_status)

        # 1. Live bootstrap with create_project=True + BYO seed_file + companion_files over WebDAV
        res = json.loads(
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-live-1",
                    "create_project": True,
                    "project_name": "Fib Proj",
                    "program_slug": "fib-prog",
                    "program_directive": "Evaluate TESTGENE1 inhibition in fibrosis",
                    "service_account_email": TEST_SA,
                    "seed_mode": "bring_your_own",
                    "seed_file": str(seed_path),
                    "companion_files": {"notes/context.md": "Supporting context\n"},
                    "sponsor_gate_policy": "advisory",
                }
            )
        )
        assert res["status"] == "BOOTSTRAPPED"
        assert res["dispatch_mode"] == "hub_rest_start_controller"
        assert res["project_id"] == PROJ_A
        assert res["staged_seed"]["transport"] == "webdav"
        assert any(u.endswith("/CHECKSUMS.json") for u in dav_store)
        assert (
            res["controller_verification"]["template"]
            == "research-operations-controller"
        )

        # 2. Session lock prevents bootstrapping a different program or creating another project
        with pytest.raises(ValueError, match="SESSION_PROGRAM_LOCKED"):
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-live-1",
                    "project_id": PROJ_A,
                    "program_slug": "other-prog",
                    "program_directive": "Other objective",
                }
            )
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-live-1",
                    "create_project": True,
                    "program_slug": "fib-prog",
                    "program_directive": "Other objective",
                    "service_account_email": TEST_SA,
                }
            )

        # 3. Attaching to existing project when controller already exists falls back to send_message
        ctrl_mode["conflict"] = True
        shadow2 = tmp_path / "home" / ".cache" / "oase" / "shadow2"
        res2 = json.loads(
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-live-2",
                    "project_id": PROJ_A,
                    "program_slug": "fib-prog-2",
                    "program_directive": "Second directive to existing controller",
                    "local_shadow_dir": str(shadow2),
                    "configure_service_account": True,
                    "service_account_email": TEST_SA,
                    "seed_mode": "bring_your_own",
                    "campaign_seed": seed,
                }
            )
        )
        assert res2["status"] == "BOOTSTRAPPED"
        assert res2["dispatch_mode"] == "scion_message_existing_controller"
        assert res2["staged_seed"]["transport"] == "webdav"
        assert (shadow2 / ".scion" / "settings.yaml").is_file()

        # 4. Attaching via already-bound session (no project_id passed) + CLI opt-in controller start
        session_store.bind_session_project(
            "s-live-cli", PROJ_A, project_name="Fib Proj"
        )
        fake_bin = _make_fake_scion_bin(tmp_path)
        monkeypatch.setenv("SCION_BIN", str(fake_bin))
        monkeypatch.setenv("SCION_PREFER_CLI", "1")
        cli_cmds: list[list[str]] = []
        monkeypatch.setattr(
            hub_dav,
            "_impl_run_scion",
            lambda argv, timeout=None: cli_cmds.append(list(argv)) or "started-via-cli",
        )
        res3 = json.loads(
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-live-cli",
                    "program_slug": "fib-prog-cli",
                    "program_directive": "Start controller via CLI",
                    "controller_role": "lead-controller",
                }
            )
        )
        assert res3["dispatch_mode"] == "scion_start_controller"
        assert "--role" in cli_cmds[0] and "lead-controller" in cli_cmds[0]
        monkeypatch.delenv("SCION_PREFER_CLI")

        # 5. dry_run with out_html writes HTML inside allowed local root
        dry_html = tmp_path / "home" / ".cache" / "oase" / "bootstrap_dry.html"
        dry_out = json.loads(
            project_bootstrap._tool_bootstrap_campaign(
                {
                    "session_id": "s-dry-html",
                    "project_id": PROJ_A,
                    "program_slug": "dry-html-prog",
                    "program_directive": "Dry run with HTML card",
                    "dry_run": True,
                    "out_html": str(dry_html),
                }
            )
        )
        assert dry_out["status"] == "DRY_RUN_READY"
        assert dry_html.is_file()
