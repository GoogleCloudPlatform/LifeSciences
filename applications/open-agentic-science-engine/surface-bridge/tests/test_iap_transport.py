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

"""Offline unit tests for IAP / Cloud Run transport auth, OAuth login, and IAP error detection."""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scicore import hub_transport, iap_transport, oase_client, portable_archive
from tools import oase_cli
from tools.mcp_server import hub_dav, session_store

HUB_URL = "https://iap-hub.example.org"
OTHER_HUB_URL = "https://other-hub.example.org"

_DIRECT_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_IAP_ENV_VARS = (
    "SCION_HUB_URL",
    "SCION_HUB_ENDPOINT",
    "SCION_BIN",
    "OASE_CONFIG_PATH",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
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
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_CONFIG",
    "APPDATA",
    "GCLOUD_BIN",
    "SCION_PREFER_CLI",
    "SCION_FORCE_HUB_REST",
    "SCION_CREDENTIALS_PATH",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def _make_jwt(claims: dict[str, Any]) -> str:
    hdr = base64.urlsafe_b64encode(
        json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8")
    ).rstrip(b"=")
    pay = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).rstrip(b"=")
    sig = base64.urlsafe_b64encode(b"fake-sig").rstrip(b"=")
    return f"{hdr.decode('ascii')}.{pay.decode('ascii')}.{sig.decode('ascii')}"


class _FakeResponse:
    def __init__(
        self,
        body: str | bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._buf = io.BytesIO(body.encode("utf-8") if isinstance(body, str) else body)
        self.status = status
        self.headers = dict(headers or {})

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def _http_error(
    url: str,
    code: int,
    body: str,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    import email.message

    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(
        url, code, f"HTTP {code}", msg, io.BytesIO(body.encode("utf-8"))
    )


@pytest.fixture(autouse=True)
def isolated_iap_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in _IAP_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("SCION_HUB_URL", HUB_URL)
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("OASE_DAV_CACHE_DIR", str(tmp_path / "dav_cache"))
    iap_transport.reset_caches()
    session_store.reset_session_bindings()
    yield fake_home
    iap_transport.reset_caches()
    session_store.reset_session_bindings()


# ---------------------------------------------------------------------------
# 1. Header injection & mode mapping
# ---------------------------------------------------------------------------


def test_direct_https_injects_iap_proxy_authorization_preserving_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok = _make_jwt(
        {
            "email": "alice@example.org",
            "aud": "123.apps.googleusercontent.com",
            "exp": int(time.time()) + 3600,
        }
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", tok)

    seen_headers: dict[str, str] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        seen_headers.update({k.lower(): v for k, v in req.header_items()})
        return _FakeResponse('{"ok": true}')

    ans = hub_transport.direct_https(
        "GET",
        f"{HUB_URL}/api/v1/projects",
        headers={"Authorization": "Bearer app-uat-token"},
        urlopen=fake_urlopen,
    )
    assert ans.status == 200
    assert ans.transport_mode == "iap"
    assert ans.transport_source == "env:SCION_TRANSPORT_TOKEN"
    assert seen_headers["proxy-authorization"] == f"Bearer {tok}"
    assert seen_headers["authorization"] == "Bearer app-uat-token"


def test_direct_https_injects_cloudrun_invoker_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok = _make_jwt({"exp": int(time.time()) + 3600})
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "cloudrun_invoker")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", tok)

    seen_headers: dict[str, str] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        seen_headers.update({k.lower(): v for k, v in req.header_items()})
        return _FakeResponse('{"ok": true}')

    ans = hub_transport.direct_https(
        "GET",
        f"{HUB_URL}/api/v1/auth/me",
        headers={"Authorization": "Bearer app-tok"},
        urlopen=fake_urlopen,
    )
    assert ans.status == 200
    assert ans.transport_mode == "cloudrun_invoker"
    assert seen_headers["x-serverless-authorization"] == f"Bearer {tok}"
    assert seen_headers["authorization"] == "Bearer app-tok"
    assert "proxy-authorization" not in seen_headers


def test_direct_https_skips_excluded_google_oauth_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", "should-not-leak")
    tr = iap_transport.resolve_transport_for_url("https://oauth2.googleapis.com/token")
    assert tr.active is False


def test_invalid_transport_mode_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "bogus_mode")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_CONFIG_ERROR"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


def test_transport_mode_none_disables_stored_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cred_file = iap_transport.iap_credentials_path()
    cred_file.parent.mkdir(parents=True, exist_ok=True)
    cred_file.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid",
                        "client_secret": "csec",
                        "refresh_token": "rtok",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "none")
    assert iap_transport.is_transport_configured(HUB_URL) is False
    assert iap_transport.resolve_transport_for_url(HUB_URL).active is False


# ---------------------------------------------------------------------------
# 2. Token file live reload, symlink rejection, and freshest token selection
# ---------------------------------------------------------------------------


def test_token_file_live_reload_and_symlink_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok_path = tmp_path / "iap-token"
    tok_v1 = _make_jwt({"email": "sa@example.iam", "exp": int(time.time()) + 1800})
    tok_v2 = _make_jwt({"email": "sa@example.iam", "exp": int(time.time()) + 3600})
    tok_path.write_text(tok_v1 + "\n", encoding="utf-8")

    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(tok_path))

    tr1 = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr1.active is True
    assert tr1.token == tok_v1

    # Atomically replace with a newer token file and bump mtime
    tmp_new = tmp_path / "iap-token.tmp"
    tmp_new.write_text(tok_v2 + "\n", encoding="utf-8")
    os.replace(tmp_new, tok_path)
    st = tok_path.stat()
    os.utime(tok_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    tr2 = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr2.token == tok_v2

    # Symlink must be refused fail-closed (both via real symlink when permitted and via lstat mock)
    link_path = tmp_path / "iap-token-link"
    try:
        link_path.symlink_to(tok_path)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        fake_st = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        monkeypatch.setattr(iap_transport.os, "lstat", lambda _p: fake_st)
        monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(tok_path))
        with pytest.raises(PermissionError, match="SCION_TRANSPORT_SYMLINK_FORBIDDEN"):
            iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    else:
        monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(link_path))
        with pytest.raises(PermissionError, match="SCION_TRANSPORT_SYMLINK_FORBIDDEN"):
            iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


def test_token_file_vs_env_token_prefers_later_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    older = _make_jwt({"exp": now + 600})
    newer = _make_jwt({"exp": now + 3600})
    tok_path = tmp_path / "iap-token"
    tok_path.write_text(older, encoding="utf-8")

    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(tok_path))
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", newer)

    tr = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr.token == newer
    assert tr.source == "env:SCION_TRANSPORT_TOKEN"


# ---------------------------------------------------------------------------
# 3. ~/.scion/context.yaml parsing & ADC/metadata fallback
# ---------------------------------------------------------------------------


def test_context_yaml_block_and_inline_flow_parsing(tmp_path: Path) -> None:
    ctx_text = """
current_hub: prod
hubs:
  prod:
    endpoint: "https://iap-hub.example.org"
    transport:
      mode: iap
      audience: "12345-prod.apps.googleusercontent.com"
  staging:
    endpoint: https://staging.example.org
    transport: {mode: cloudrun_invoker, audience: "https://staging.example.org"}
"""
    parsed = iap_transport.parse_scion_context_yaml(ctx_text)
    assert parsed["hubs"]["prod"]["transport"]["mode"] == "iap"
    assert (
        parsed["hubs"]["prod"]["transport"]["audience"]
        == "12345-prod.apps.googleusercontent.com"
    )
    assert parsed["hubs"]["staging"]["transport"]["mode"] == "cloudrun_invoker"

    ctx_path = tmp_path / "context.yaml"
    ctx_path.write_text(ctx_text, encoding="utf-8")
    env = {"SCION_CONTEXT_PATH": str(ctx_path)}
    prod = iap_transport.load_context_hub_transport(
        "https://iap-hub.example.org/api/v1/projects", env
    )
    assert prod is not None
    assert prod["mode"] == "iap"
    assert prod["audience"] == "12345-prod.apps.googleusercontent.com"

    stg = iap_transport.load_context_hub_transport("https://staging.example.org", env)
    assert stg is not None
    assert stg["mode"] == "cloudrun_invoker"


def test_context_yaml_rejects_authorized_user_adc_with_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx_path = tmp_path / "context.yaml"
    ctx_path.write_text(
        f'hubs:\n  myhub:\n    endpoint: "{HUB_URL}"\n'
        '    transport: {mode: iap, audience: "999.apps.googleusercontent.com"}\n',
        encoding="utf-8",
    )
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        json.dumps({"type": "authorized_user", "client_id": "gcloud"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(ctx_path))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))

    with pytest.raises(RuntimeError, match="authorized_user") as exc_info:
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert "oase-bridge iap-login" in str(exc_info.value)


def test_context_yaml_impersonated_sa_adc_mints_id_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx_path = tmp_path / "context.yaml"
    ctx_path.write_text(
        f'hubs:\n  myhub:\n    endpoint: "{HUB_URL}"\n'
        '    transport: {mode: iap, audience: "999.apps.googleusercontent.com"}\n',
        encoding="utf-8",
    )
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(
        json.dumps(
            {
                "type": "impersonated_service_account",
                "service_account_impersonation_url": (
                    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                    "transport-sa@my-proj.iam.gserviceaccount.com:generateAccessToken"
                ),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(ctx_path))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    monkeypatch.setattr(
        iap_transport.shutil, "which", lambda *_a, **_kw: r"C:\gcloud\bin\gcloud.cmd"
    )

    minted = _make_jwt(
        {
            "email": "transport-sa@my-proj.iam.gserviceaccount.com",
            "aud": "999.apps.googleusercontent.com",
            "exp": int(time.time()) + 3600,
        }
    )
    seen_cmd: list[str] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmd.extend(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=minted + "\n", stderr=""
        )

    monkeypatch.setattr(iap_transport.subprocess, "run", fake_run)

    tr = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr.active is True
    assert tr.token == minted
    assert tr.header_name == "Proxy-Authorization"
    assert seen_cmd[0] == r"C:\gcloud\bin\gcloud.cmd"
    assert "--audiences=999.apps.googleusercontent.com" in seen_cmd
    assert (
        "--impersonate-service-account=transport-sa@my-proj.iam.gserviceaccount.com"
        in seen_cmd
    )
    assert "--include-email" in seen_cmd

    # Invalid explicit GCLOUD_BIN fails closed with clear remediation
    iap_transport.reset_caches()
    monkeypatch.setenv("GCLOUD_BIN", r"D:\missing\gcloud.cmd")
    monkeypatch.setattr(iap_transport.shutil, "which", lambda *_a, **_kw: None)
    with pytest.raises(RuntimeError, match="GCLOUD_BIN"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


# ---------------------------------------------------------------------------
# 4. User-identity OAuth programmatic login (`iap-login`) & refresh caching
# ---------------------------------------------------------------------------


def test_interactive_iap_login_pkce_loopback_and_auto_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets_file = tmp_path / "client_secret.json"
    secrets_file.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "desktop-client-id.example.org",
                    "client_secret": "dummy-csec",
                }
            }
        ),
        encoding="utf-8",
    )
    cid, csec = iap_transport.load_desktop_client_secrets(secrets_file)
    assert cid == "desktop-client-id.example.org"
    assert csec == "dummy-csec"

    now = int(time.time())
    initial_id_tok = _make_jwt(
        {
            "email": "researcher@example.org",
            "aud": cid,
            "exp": now + 3600,
        }
    )
    refreshed_id_tok = _make_jwt(
        {
            "email": "researcher@example.org",
            "aud": cid,
            "exp": now + 7200,
        }
    )
    mirror_tok_file = tmp_path / "iap-transport-token"
    cred_file = iap_transport.iap_credentials_path()

    oauth_requests: list[dict[str, str]] = []

    def fake_oauth_urlopen(
        req: urllib.request.Request, timeout: float | None = None
    ) -> Any:
        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
        oauth_requests.append(form)
        if form.get("grant_type") == "authorization_code":
            assert form.get("code") == "auth-code-xyz"
            assert form.get("code_verifier")
            return _FakeResponse(
                json.dumps(
                    {
                        "id_token": initial_id_tok,
                        "refresh_token": "dummy-rtok",
                        "expires_in": 3600,
                    }
                )
            )
        if form.get("grant_type") == "refresh_token":
            assert form.get("refresh_token") == "dummy-rtok"
            return _FakeResponse(
                json.dumps({"id_token": refreshed_id_tok, "expires_in": 3600})
            )
        raise AssertionError(f"Unexpected grant_type: {form}")

    def fake_browser_open(auth_url: str) -> bool:
        parsed = urllib.parse.urlsplit(auth_url)
        qs = dict(urllib.parse.parse_qsl(parsed.query))
        assert qs["client_id"] == cid
        assert qs["scope"] == "openid email"
        assert qs["access_type"] == "offline"
        assert qs["code_challenge_method"] == "S256"
        cb_url = f"{qs['redirect_uri']}?{urllib.parse.urlencode({'code': 'auth-code-xyz', 'state': qs['state']})}"

        def _hit_callback() -> None:
            with _DIRECT_LOOPBACK_OPENER.open(cb_url, timeout=5) as resp:
                assert resp.status == 200

        threading.Thread(target=_hit_callback, daemon=True).start()
        return True

    res = iap_transport.run_interactive_iap_login(
        hub_url=HUB_URL,
        client_id=cid,
        client_secret=csec,
        credentials_file=cred_file,
        write_token_file_path=str(mirror_tok_file),
        urlopen=fake_oauth_urlopen,
        browser_opener=fake_browser_open,
    )
    assert res["status"] == "ok"
    assert res["email"] == "researcher@example.org"
    if os.name != "nt":
        assert (stat.S_IMODE(cred_file.stat().st_mode)) == 0o600
        assert (stat.S_IMODE(mirror_tok_file.stat().st_mode)) == 0o600
    assert mirror_tok_file.read_text(encoding="utf-8").strip() == initial_id_tok

    # Verify stored credentials are outside MCP allowed local roots and detected by secret scanner
    with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
        session_store._resolve_allowed_local_path(str(cred_file), what="seed_file")
    findings = portable_archive.scan_bytes_for_secrets(
        "iap_credentials.json", cred_file.read_bytes()
    )
    assert findings

    # Resolving for HUB_URL reuses cached id_token without extra OAuth call
    tr1 = iap_transport.resolve_transport_for_url(
        f"{HUB_URL}/api/v1/auth/me", oauth_urlopen=fake_oauth_urlopen
    )
    assert tr1.active is True
    assert tr1.token == initial_id_tok
    assert tr1.header_name == "Proxy-Authorization"
    assert tr1.email == "researcher@example.org"
    assert len(oauth_requests) == 1

    # Unrelated hub MUST NOT receive HUB_URL's stored IAP credentials
    tr_other = iap_transport.resolve_transport_for_url(
        f"{OTHER_HUB_URL}/api/v1/auth/me", oauth_urlopen=fake_oauth_urlopen
    )
    assert tr_other.active is False

    # Advance clock past refresh buffer -> auto-refreshes via refresh_token & updates mirrored token file
    iap_transport.reset_caches()
    tr2 = iap_transport.resolve_transport_for_url(
        f"{HUB_URL}/api/v1/auth/me",
        oauth_urlopen=fake_oauth_urlopen,
        now_wall=lambda: float(now + 3500),
    )
    assert tr2.token == refreshed_id_tok
    assert len(oauth_requests) == 2
    assert mirror_tok_file.read_text(encoding="utf-8").strip() == refreshed_id_tok


def test_env_oauth_refresh_credentials_for_headless_workbench(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    minted = _make_jwt(
        {
            "email": "wb-user@example.org",
            "aud": "wb-cid.apps.googleusercontent.com",
            "exp": now + 3600,
        }
    )
    monkeypatch.setenv("SCION_IAP_CLIENT_ID", "wb-cid.example.org")
    monkeypatch.setenv("SCION_IAP_CLIENT_SECRET", "dummy-wb-csec")
    monkeypatch.setenv("SCION_IAP_REFRESH_TOKEN", "dummy-wb-rtok")

    calls = 0

    def fake_oauth_urlopen(
        req: urllib.request.Request, timeout: float | None = None
    ) -> Any:
        nonlocal calls
        calls += 1
        return _FakeResponse(json.dumps({"id_token": minted, "expires_in": 3600}))

    tr1 = iap_transport.resolve_transport_for_url(
        f"{HUB_URL}/api/v1/projects", oauth_urlopen=fake_oauth_urlopen
    )
    tr2 = iap_transport.resolve_transport_for_url(
        f"{HUB_URL}/api/v1/projects", oauth_urlopen=fake_oauth_urlopen
    )
    assert tr1.token == minted
    assert tr2.token == minted
    assert tr1.header_name == "Proxy-Authorization"
    assert calls == 1  # cached in memory


# ---------------------------------------------------------------------------
# 5. Hub client: auth.mode=proxy bypass vs dual-layer (SCION_HUB_TOKEN)
# ---------------------------------------------------------------------------


def test_hub_dav_proxy_mode_bypasses_adc_login_and_omits_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    id_tok = _make_jwt(
        {
            "email": "alice@example.org",
            "aud": "desktop-cid.apps.googleusercontent.com",
            "exp": int(time.time()) + 3600,
        }
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", id_tok)

    def fail_gcloud(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("gcloud ADC login must NOT be invoked in IAP proxy mode")

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_gcloud)

    seen_calls: list[tuple[str, str, dict[str, str]]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_calls.append((req.get_method(), req.full_url, hdrs))
        if req.full_url.endswith("/api/v1/auth/me"):
            return _FakeResponse(json.dumps({"user": {"email": "alice@example.org"}}))
        if req.full_url.endswith("/api/v1/projects"):
            return _FakeResponse(json.dumps({"projects": [{"id": "p1"}]}))
        if "/dav/" in req.full_url and req.get_method() == "GET":
            return _FakeResponse("hello from dav")
        if "/dav/" in req.full_url and req.get_method() == "MKCOL":
            return _FakeResponse("", status=201)
        if "/dav/" in req.full_url and req.get_method() == "PUT":
            return _FakeResponse("", status=201)
        return _FakeResponse("{}")

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_urlopen)

    status_obj = json.loads(hub_dav._tool_hub_status({}))
    assert status_obj["authenticated"] is True
    assert status_obj["user"]["email"] == "alice@example.org"

    st, _h, body = hub_dav._impl_dav_get(f"{HUB_URL}/api/v1/projects/p1/dav/README.md")
    assert st == 200
    assert body == "hello from dav"
    assert hub_dav._impl_dav_mkcol(f"{HUB_URL}/api/v1/projects/p1/dav/dir/") == 201
    put_st, _ = hub_dav._impl_dav_put(
        f"{HUB_URL}/api/v1/projects/p1/dav/dir/a.txt", b"data"
    )
    assert put_st == 201

    assert len(seen_calls) == 5
    for _method, _url, hdrs in seen_calls:
        assert hdrs["proxy-authorization"] == f"Bearer {id_tok}"
        assert "authorization" not in hdrs


def test_hub_dav_dual_layer_sends_both_proxy_auth_and_scion_hub_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    id_tok = _make_jwt({"exp": int(time.time()) + 3600})
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", id_tok)
    monkeypatch.setenv("SCION_HUB_TOKEN", "scion_pat_user_token")

    seen: dict[str, str] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        seen.update({k.lower(): v for k, v in req.header_items()})
        return _FakeResponse(json.dumps({"projects": []}))

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_urlopen)

    raw = hub_dav._tool_list_projects({})
    assert json.loads(raw) == {"projects": []}
    assert seen["proxy-authorization"] == f"Bearer {id_tok}"
    assert seen["authorization"] == "Bearer scion_pat_user_token"

    # HubToken.get() also honors SCION_HUB_TOKEN
    assert oase_client.HubToken(HUB_URL).get() == "scion_pat_user_token"


# ---------------------------------------------------------------------------
# 6. IAP rejection detection & actionable error messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,headers,body,expected_fragment",
    [
        (
            401,
            {"X-Goog-IAP-Generated-Response": "true"},
            "Invalid IAP credentials: empty token.",
            "Invalid IAP credentials",
        ),
        (
            403,
            {},
            "Invalid IAP credentials: JWT signature invalid",
            "Invalid IAP credentials",
        ),
        (
            302,
            {
                "Location": "https://accounts.google.com/o/oauth2/v2/auth?client_id=secret-query-param"
            },
            "",
            "redirect to https://accounts.google.com",
        ),
    ],
)
def test_iap_rejection_detection_without_transport_token(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: str,
    expected_fragment: str,
) -> None:
    monkeypatch.setenv("SCION_BEARER_TOKEN", "app-only-token")

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        raise _http_error(req.full_url, status, body, headers)

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_urlopen)

    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR") as exc_info:
        hub_dav._sso_http(f"{HUB_URL}/api/v1/projects")
    msg = str(exc_info.value)
    assert expected_fragment in msg
    assert "oase-bridge iap-login" in msg
    assert "no IAP transport credential was sent" in msg
    assert "gcloud auth application-default login" not in msg
    assert "secret-query-param" not in msg  # redirect query string never leaked


def test_iap_rejection_when_transport_token_was_sent_gives_token_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_tok = _make_jwt({"exp": int(time.time()) + 3600})
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", bad_tok)

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        raise _http_error(
            req.full_url,
            401,
            "Invalid IAP credentials: bad audience",
            {"X-Goog-IAP-Generated-Response": "true"},
        )

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_urlopen)

    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR") as exc_info:
        hub_dav._impl_sso_http_status(
            f"{HUB_URL}/api/v1/projects/p1/dav/", method="PROPFIND"
        )
    msg = str(exc_info.value)
    assert "rejected the transport token" in msg
    assert "programmaticClients" in msg
    assert "roles/iap.httpsResourceAccessor" in msg
    assert bad_tok not in msg  # token value never leaked


def test_adc_login_behind_iap_surfaces_iap_error_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hub_dav.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout="adc-access-tok\n", stderr=""
        ),
    )

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> Any:
        raise _http_error(
            req.full_url,
            401,
            "Invalid IAP credentials: empty token.",
            {"X-Goog-IAP-Generated-Response": "true"},
        )

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", fake_urlopen)

    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR") as exc_info:
        hub_dav._ensure_hub_token()
    msg = str(exc_info.value)
    assert "appears to be behind Identity-Aware Proxy (IAP)" in msg
    assert "gcloud auth application-default login" not in msg


# ---------------------------------------------------------------------------
# 7. `oase-bridge doctor` & `oase-bridge iap-login` CLI
# ---------------------------------------------------------------------------


def test_oase_doctor_reports_iap_status_and_expired_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Active unexpired token file
    valid_tok = _make_jwt(
        {
            "email": "alice@example.org",
            "aud": "cid.apps.googleusercontent.com",
            "exp": int(time.time()) + 3600,
        }
    )
    tok_file = tmp_path / "iap-tok"
    tok_file.write_text(valid_tok, encoding="utf-8")
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(tok_file))
    monkeypatch.setattr(oase_cli.shutil, "which", lambda *_a, **_kw: None)

    rep = oase_cli.run_oase_doctor(live=False)
    assert rep["healthy"] is True
    raw_json = json.dumps(rep)
    assert valid_tok not in raw_json  # never prints raw token
    auth_chk = next(
        c for c in rep["checks"] if c["check"] == "hub_transport_and_auth_prereqs"
    )
    assert auth_chk["iap_transport"]["configured"] is True
    assert auth_chk["iap_transport"]["mode"] == "iap"
    assert auth_chk["iap_transport"]["email"] == "alice@example.org"

    # Expired token file -> doctor fails closed with actionable remediation
    expired_tok = _make_jwt({"email": "alice@example.org", "exp": 1_000_000})
    tok_file.write_text(expired_tok, encoding="utf-8")
    st = tok_file.stat()
    os.utime(tok_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    iap_transport.reset_caches()

    rep_exp = oase_cli.run_oase_doctor(live=False)
    assert rep_exp["healthy"] is False
    assert "hub_transport_and_auth_prereqs" in rep_exp["failed_checks"]
    assert any("iap-login" in r for r in rep_exp["remediations"])


def test_oase_cli_iap_login_subcommand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secrets_file = tmp_path / "client_secret.json"
    secrets_file.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "cli-client-id.example.org",
                    "client_secret": "dummy-cli-csec",
                }
            }
        ),
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    def fake_login(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "status": "ok",
            "hub_url": kwargs["hub_url"],
            "mode": "iap",
            "header": "Proxy-Authorization",
            "client_id": kwargs["client_id"],
            "email": "scientist@example.org",
            "expires_at": "2026-12-03T18:00:00Z",
            "credentials_path": str(tmp_path / "iap_credentials.json"),
        }

    monkeypatch.setattr(iap_transport, "run_interactive_iap_login", fake_login)

    rc = oase_cli.main(
        [
            "iap-login",
            "--client-secrets-file",
            str(secrets_file),
            "--no-browser",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["email"] == "scientist@example.org"
    assert captured["hub_url"] == HUB_URL
    assert captured["client_id"] == "cli-client-id.example.org"
    assert captured["open_browser"] is False


# ---------------------------------------------------------------------------
# 8. Regression tests: HTTPS_PROXY tunnel isolation, parity, races, hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "proxy_url,expected_tunnel_auth",
    [
        ("http://proxy.example.org:8080", None),
        ("http://puser:ppass@proxy.example.org:8080", "Basic cHVzZXI6cHBhc3M="),
    ],
)
def test_https_proxy_keeps_iap_proxy_authorization_inside_tls_tunnel(
    monkeypatch: pytest.MonkeyPatch,
    proxy_url: str,
    expected_tunnel_auth: str | None,
) -> None:
    """Origin IAP Proxy-Authorization must never leak on CONNECT or be overwritten by proxy auth."""
    iap_tok = _make_jwt({"email": "alice@example.org", "exp": int(time.time()) + 3600})
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", iap_tok)
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    recorded: dict[str, Any] = {}

    class _FakeInnerResponse:
        status = 200
        code = 200
        reason = "OK"
        msg = "OK"

        def __init__(self) -> None:
            self.headers = {"Content-Type": "application/json"}
            self._buf = io.BytesIO(b'{"ok": true}')

        def info(self) -> dict[str, str]:
            return self.headers

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            return None

        def __enter__(self) -> _FakeInnerResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def fake_set_tunnel(
        self: http.client.HTTPSConnection,
        host: str,
        port: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        recorded["tunnel_host"] = host
        recorded["tunnel_headers"] = dict(headers or {})

    def fake_request(
        self: http.client.HTTPSConnection,
        method: str,
        url: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        recorded["proxy_connect_host"] = self.host
        recorded["inner_method"] = method
        recorded["inner_url"] = url
        recorded["inner_headers"] = {k.lower(): v for k, v in (headers or {}).items()}

    def fake_getresponse(self: http.client.HTTPSConnection) -> _FakeInnerResponse:
        return _FakeInnerResponse()

    monkeypatch.setattr(http.client.HTTPSConnection, "set_tunnel", fake_set_tunnel)
    monkeypatch.setattr(http.client.HTTPSConnection, "request", fake_request)
    monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", fake_getresponse)
    monkeypatch.setattr(hub_transport.urllib.request, "proxy_bypass", lambda _h: False)

    ans = hub_transport.direct_https(
        "GET",
        f"{HUB_URL}/api/v1/projects",
        headers={"Authorization": "Bearer app-tok"},
    )
    assert ans.status == 200
    assert json.loads(ans.body) == {"ok": True}
    assert recorded["proxy_connect_host"] == "proxy.example.org"
    assert recorded["tunnel_host"] == "iap-hub.example.org"

    tunnel_hdrs = {k.lower(): v for k, v in recorded["tunnel_headers"].items()}
    if expected_tunnel_auth is None:
        assert "proxy-authorization" not in tunnel_hdrs
    else:
        assert tunnel_hdrs["proxy-authorization"] == expected_tunnel_auth
    assert iap_tok not in json.dumps(tunnel_hdrs)

    assert recorded["inner_headers"]["proxy-authorization"] == f"Bearer {iap_tok}"
    assert recorded["inner_headers"]["authorization"] == "Bearer app-tok"


def test_write_private_token_file_preserves_existing_parent_dir_mode(
    tmp_path: Path,
) -> None:
    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir(mode=0o755)
    if os.name != "nt":
        os.chmod(existing_dir, 0o755)
    tok_file = existing_dir / "iap-token"
    iap_transport.write_private_token_file(str(tok_file), "tok-val")
    assert tok_file.read_text(encoding="utf-8").strip() == "tok-val"
    if os.name != "nt":
        assert stat.S_IMODE(existing_dir.stat().st_mode) == 0o755
        assert stat.S_IMODE(tok_file.stat().st_mode) == 0o600

    # Newly created parent directory gets 0700
    new_dir = tmp_path / "brand_new_private_dir"
    tok_file2 = new_dir / "iap-token"
    iap_transport.write_private_token_file(str(tok_file2), "tok-val-2")
    if os.name != "nt":
        assert stat.S_IMODE(new_dir.stat().st_mode) == 0o700


def test_oauth_loopback_ignores_bad_state_and_duplicate_trailing_requests(
    tmp_path: Path,
) -> None:
    id_tok = _make_jwt(
        {
            "email": "alice@example.org",
            "aud": "cid.example.org",
            "exp": int(time.time()) + 3600,
        }
    )
    callback_bodies: list[tuple[int, str]] = []

    def fake_oauth_urlopen(
        req: urllib.request.Request, timeout: float | None = None
    ) -> Any:
        return _FakeResponse(
            json.dumps(
                {
                    "id_token": id_tok,
                    "refresh_token": "dummy-rtok-2",
                    "expires_in": "not-an-int",
                }
            )
        )

    def fake_browser_open(auth_url: str) -> bool:
        parsed = urllib.parse.urlsplit(auth_url)
        qs = dict(urllib.parse.parse_qsl(parsed.query))
        base_cb = qs["redirect_uri"]

        def _drive_callbacks() -> None:
            # 1. Stray request with wrong state & error param must NOT abort login
            bad_url = f"{base_cb}?error=access_denied&state=wrong-state"
            try:
                _DIRECT_LOOPBACK_OPENER.open(bad_url, timeout=5)
            except urllib.error.HTTPError as exc:
                callback_bodies.append((exc.code, exc.read().decode("utf-8")))
                exc.close()

            # 2. Valid callback with matching state succeeds
            good_url = f"{base_cb}?{urllib.parse.urlencode({'code': 'good-code', 'state': qs['state']})}"
            with _DIRECT_LOOPBACK_OPENER.open(good_url, timeout=5) as resp:
                callback_bodies.append((resp.status, resp.read().decode("utf-8")))

        threading.Thread(target=_drive_callbacks, daemon=True).start()
        return True

    res = iap_transport.run_interactive_iap_login(
        hub_url=HUB_URL,
        client_id="cid.example.org",
        client_secret="dummy-csec",
        credentials_file=tmp_path / "iap_creds.json",
        urlopen=fake_oauth_urlopen,
        browser_opener=fake_browser_open,
    )
    assert res["status"] == "ok"
    assert res["email"] == "alice@example.org"
    assert callback_bodies[0][0] == 400
    assert callback_bodies[1][0] == 200
    assert "Authorization code received" in callback_bodies[1][1]
    assert "Credentials saved" not in callback_bodies[1][1]


def test_validator_executor_parity_for_partial_iap_env_invalid_mode_and_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Invalid SCION_TRANSPORT_MODE returns True from is_transport_configured so hub_dav fails closed
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "typo_mode")
    assert iap_transport.is_transport_configured(HUB_URL) is True
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False

    def fail_gcloud(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "gcloud ADC must NOT run when SCION_TRANSPORT_MODE is invalid"
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_gcloud)
    with pytest.raises(ValueError, match="SCION_TRANSPORT_CONFIG_ERROR"):
        hub_dav._sso_http(f"{HUB_URL}/api/v1/projects")
    monkeypatch.delenv("SCION_TRANSPORT_MODE")

    # 2. Partial SCION_IAP_* env without matching stored entry fails closed in BOTH doctor and runtime
    monkeypatch.setenv("SCION_IAP_CLIENT_ID", "orphan-cid.example.org")
    assert iap_transport.is_transport_configured(HUB_URL) is True
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False
    with pytest.raises(ValueError, match="SCION_TRANSPORT_CONFIG_ERROR"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")

    # Matching stored iap-login entry allows SCION_IAP_CLIENT_ID in env cleanly in BOTH
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    fresh_tok = _make_jwt({"email": "u@example.org", "exp": int(time.time()) + 3600})
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "orphan-cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": fresh_tok,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is True
    assert iap_transport.resolve_transport_for_url(HUB_URL).token == fresh_tok

    # Invalid stored mode fails closed in doctor too
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "bad_stored_mode",
                        "client_id": "orphan-cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False
    monkeypatch.delenv("SCION_IAP_CLIENT_ID")
    cred_path.unlink()

    # 3. Expired token file + fresh SCION_TRANSPORT_TOKEN succeeds in BOTH doctor and runtime
    expired_file = tmp_path / "expired.tok"
    expired_file.write_text(_make_jwt({"exp": 1_000_000}), encoding="utf-8")
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(expired_file))
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", fresh_tok)
    status = iap_transport.describe_transport_status(HUB_URL)
    assert status["ok"] is True
    assert status["source"] == "env:SCION_TRANSPORT_TOKEN"
    assert iap_transport.resolve_transport_for_url(HUB_URL).token == fresh_tok

    # 4. Empty / multiline token file fails closed in doctor EVEN when SCION_TRANSPORT_TOKEN is set
    bad_file = tmp_path / "multiline.tok"
    bad_file.write_text("line1\r\nX-Injected: evil", encoding="utf-8")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(bad_file))
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False
    with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_TOKEN"):
        iap_transport.resolve_transport_for_url(HUB_URL)

    # 5. Plain authorized_user ADC with mode+audience fails closed in doctor too
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN_FILE")
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    adc_path = tmp_path / "adc.json"
    adc_path.write_text(json.dumps({"type": "authorized_user"}), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    doc_status = iap_transport.describe_transport_status(HUB_URL)
    assert doc_status["ok"] is False
    assert "authorized_user" in doc_status["error"]


def test_oauth_cache_isolates_refresh_tokens_and_preserves_stored_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    tok_user_a = _make_jwt({"email": "a@example.org", "exp": now + 3600})
    tok_user_b = _make_jwt({"email": "b@example.org", "exp": now + 3600})

    def fake_oauth_urlopen(
        req: urllib.request.Request, timeout: float | None = None
    ) -> Any:
        form = dict(urllib.parse.parse_qsl((req.data or b"").decode("utf-8")))
        if form["refresh_token"] == "rtok-a":
            return _FakeResponse(
                json.dumps({"id_token": tok_user_a, "expires_in": 3600})
            )
        return _FakeResponse(json.dumps({"id_token": tok_user_b, "expires_in": 3600}))

    monkeypatch.setenv("SCION_IAP_CLIENT_ID", "shared-cid.example.org")
    monkeypatch.setenv("SCION_IAP_CLIENT_SECRET", "dummy-csec")
    monkeypatch.setenv("SCION_IAP_REFRESH_TOKEN", "rtok-a")
    tr_a = iap_transport.resolve_transport_for_url(
        HUB_URL, oauth_urlopen=fake_oauth_urlopen
    )
    assert tr_a.email == "a@example.org"

    # Switching refresh_token under same client_id MUST bust cache immediately
    monkeypatch.setenv("SCION_IAP_REFRESH_TOKEN", "rtok-b")
    tr_b = iap_transport.resolve_transport_for_url(
        HUB_URL, oauth_urlopen=fake_oauth_urlopen
    )
    assert tr_b.email == "b@example.org"

    # One-off SCION_TRANSPORT_MODE=cloudrun_invoker override must NOT clobber stored mode="iap"
    for k in (
        "SCION_IAP_CLIENT_ID",
        "SCION_IAP_CLIENT_SECRET",
        "SCION_IAP_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(k)
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "shared-cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "rtok-b",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "cloudrun_invoker")
    iap_transport.reset_caches()
    tr_override = iap_transport.resolve_transport_for_url(
        HUB_URL, oauth_urlopen=fake_oauth_urlopen
    )
    assert tr_override.mode == "cloudrun_invoker"
    saved = json.loads(cred_path.read_text(encoding="utf-8"))
    assert saved["hubs"][HUB_URL]["mode"] == "iap"


def test_impl_run_scion_injects_oauth_token_even_when_mode_env_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh_tok = _make_jwt(
        {"email": "alice@example.org", "exp": int(time.time()) + 3600}
    )
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": fresh_tok,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", "")
    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")

    captured_env: dict[str, str] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok": true}', stderr=""
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", fake_run)
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")

    out = hub_dav._impl_run_scion(["hub", "status", "--format", "json"])
    assert out == '{"ok": true}'
    assert captured_env["SCION_TRANSPORT_MODE"] == "iap"
    assert captured_env["SCION_TRANSPORT_TOKEN"] == fresh_tok


def test_resolve_gcloud_bin_includes_local_bin_and_honors_empty_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_paths: list[str | None] = []

    def fake_which(cmd: str, path: str | None = None) -> str | None:
        seen_paths.append(path)
        return None

    monkeypatch.setattr(iap_transport.shutil, "which", fake_which)
    fake_home = tmp_path / "custom_home"
    iap_transport._resolve_gcloud_bin({"HOME": str(fake_home), "PATH": ""})
    assert seen_paths[-1] == os.path.join(str(fake_home), ".local", "bin")


def test_read_token_file_retain_grace_after_cache_hit_and_size_cap(
    tmp_path: Path,
) -> None:
    tok = _make_jwt({"exp": int(time.time()) + 3600})
    tok_file = tmp_path / "rot.tok"
    tok_file.write_text(tok + "\n", encoding="utf-8")

    # Initial read at t=100, cache hit at t=3000 -> file temporarily absent at t=3001 (<2s grace)
    assert (
        iap_transport.read_token_file(str(tok_file), now_monotonic=lambda: 100.0)[0]
        == tok
    )
    assert (
        iap_transport.read_token_file(str(tok_file), now_monotonic=lambda: 3000.0)[0]
        == tok
    )
    tok_file.unlink()
    assert (
        iap_transport.read_token_file(str(tok_file), now_monotonic=lambda: 3001.0)[0]
        == tok
    )

    # Oversized token file (>64 KiB) fails closed
    big_file = tmp_path / "big.tok"
    big_file.write_text("A" * 70000, encoding="utf-8")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_FILE"):
        iap_transport.read_token_file(str(big_file))


def test_incomplete_or_whitespace_stored_credentials_fail_closed_in_both_validator_and_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    for bad_rtok in ("", "   \t  "):
        cred_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hubs": {
                        HUB_URL: {
                            "mode": "iap",
                            "client_id": "cid.example.org",
                            "client_secret": "dummy-csec",
                            "refresh_token": bad_rtok,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        status = iap_transport.describe_transport_status(HUB_URL)
        assert status["ok"] is False
        assert status["auto_refresh"] is False
        with pytest.raises(ValueError, match="SCION_IAP_CREDENTIALS_INVALID"):
            iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


def test_describe_transport_status_checks_gcloud_for_sa_adc_and_userprofile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adc_path = tmp_path / "sa_adc.json"
    adc_path.write_text(
        json.dumps({"type": "impersonated_service_account"}), encoding="utf-8"
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    monkeypatch.setattr(iap_transport.shutil, "which", lambda *_a, **_kw: None)

    # Missing gcloud fails closed in doctor
    st_missing = iap_transport.describe_transport_status(HUB_URL)
    assert st_missing["ok"] is False
    assert "gcloud" in st_missing["error"]

    # Invalid explicit GCLOUD_BIN fails closed naming GCLOUD_BIN
    monkeypatch.setenv("GCLOUD_BIN", "nonexistent-gcloud-bin")
    st_bad = iap_transport.describe_transport_status(HUB_URL)
    assert st_bad["ok"] is False
    assert "GCLOUD_BIN" in st_bad["error"]

    # _home_dir honors USERPROFILE when HOME is omitted
    assert iap_transport._home_dir({"USERPROFILE": str(tmp_path / "win_home")}) == str(
        tmp_path / "win_home"
    )


def test_relative_scion_bin_resolves_to_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "rel_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bin_name = "my-scion.cmd" if os.name == "nt" else "my-scion"
    fake_scion = bin_dir / bin_name
    fake_scion.write_text(
        "@echo off\r\necho ok\r\n" if os.name == "nt" else "#!/bin/sh\necho ok\n",
        encoding="utf-8",
        newline="",
    )
    if os.name != "nt":
        os.chmod(fake_scion, 0o755)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCION_BIN", os.path.join(".", "rel_bin", bin_name))
    assert hub_dav._has_scion_cli(str(tmp_path / "home")) is True
    resolved = hub_dav._scion_bin(str(tmp_path / "home"))
    assert os.path.isabs(resolved)
    assert Path(resolved).resolve() == fake_scion.resolve()


def test_invalid_google_application_credentials_fails_closed_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    # Unrelated truthy fallback must not mask an explicit invalid override.
    monkeypatch.setenv("SCION_BEARER_TOKEN", "dummy-app-bearer")

    missing_adc = tmp_path / "does_not_exist.json"
    dir_adc = tmp_path / "adc_dir"
    dir_adc.mkdir()

    meta_called = False

    def fail_if_metadata_called(*_a: Any, **_kw: Any) -> Any:
        nonlocal meta_called
        meta_called = True
        raise AssertionError("metadata server should not be called")

    for bad_path in (missing_adc, dir_adc):
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(bad_path))

        status = iap_transport.describe_transport_status(HUB_URL)
        assert status["configured"] is True
        assert status["ok"] is False
        assert "GOOGLE_APPLICATION_CREDENTIALS" in str(status.get("error") or "")

        with pytest.raises(RuntimeError, match="GOOGLE_APPLICATION_CREDENTIALS"):
            iap_transport.resolve_transport_for_url(
                f"{HUB_URL}/api/v1/projects",
                metadata_urlopen=fail_if_metadata_called,
            )
        assert meta_called is False

        rep = oase_cli.run_oase_doctor(live=False)
        assert rep["healthy"] is False
        assert "hub_transport_and_auth_prereqs" in rep["failed_checks"]
        assert any("GOOGLE_APPLICATION_CREDENTIALS" in r for r in rep["remediations"])


def test_adc_file_path_supports_cloudsdk_config_and_windows_appdata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_adc = (
        tmp_path
        / "home"
        / ".config"
        / "gcloud"
        / "application_default_credentials.json"
    )
    home_adc.parent.mkdir(parents=True, exist_ok=True)
    home_adc.write_text('{"type": "authorized_user"}', encoding="utf-8")

    # CLOUDSDK_CONFIG takes precedence over default locations.
    cfg_dir = tmp_path / "custom_gcloud_cfg"
    cfg_adc = cfg_dir / "application_default_credentials.json"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_adc.write_text('{"type": "service_account"}', encoding="utf-8")
    assert (
        iap_transport._adc_file_path(
            {"HOME": str(tmp_path / "home"), "CLOUDSDK_CONFIG": str(cfg_dir)}
        )
        == cfg_adc
    )

    # On Windows, %APPDATA%\gcloud is checked before ~/.config/gcloud.
    appdata_dir = tmp_path / "appdata"
    win_adc = appdata_dir / "gcloud" / "application_default_credentials.json"
    win_adc.parent.mkdir(parents=True, exist_ok=True)
    win_adc.write_text('{"type": "service_account"}', encoding="utf-8")
    monkeypatch.setattr(iap_transport, "_is_windows", lambda: True)
    assert (
        iap_transport._adc_file_path(
            {"HOME": str(tmp_path / "home"), "APPDATA": str(appdata_dir)}
        )
        == win_adc
    )

    # Falls back to ~/.config/gcloud when %APPDATA%\gcloud has no ADC file.
    empty_appdata = tmp_path / "empty_appdata"
    empty_appdata.mkdir(parents=True, exist_ok=True)
    assert (
        iap_transport._adc_file_path(
            {"HOME": str(tmp_path / "home"), "APPDATA": str(empty_appdata)}
        )
        == home_adc
    )


def test_impl_run_scion_validates_native_transport_and_honors_iap_login_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned = False

    def fail_run(*_a: Any, **_kw: Any) -> Any:
        nonlocal spawned
        spawned = True
        raise AssertionError("subprocess.run should not be called on invalid transport")

    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.subprocess, "run", fail_run)

    # 1. Invalid SCION_TRANSPORT_MODE alongside SCION_TRANSPORT_TOKEN fails closed.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "typo_mode")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", "dummy-tok")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_MODE"):
        hub_dav._impl_run_scion(["hub", "status"])
    assert spawned is False

    # 2. Symlink SCION_TRANSPORT_TOKEN_FILE alongside SCION_TRANSPORT_MODE=iap fails closed.
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN", raising=False)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    real_tok = tmp_path / "real.tok"
    real_tok.write_text(_make_jwt({"exp": int(time.time()) + 3600}), encoding="utf-8")
    sym_tok = tmp_path / "sym.tok"
    symlink_created = False
    try:
        sym_tok.symlink_to(real_tok)
        symlink_created = True
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
    if symlink_created:
        monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(sym_tok))
        with pytest.raises(PermissionError, match="SCION_TRANSPORT_SYMLINK_FORBIDDEN"):
            hub_dav._impl_run_scion(["hub", "status"])
        assert spawned is False
        monkeypatch.delenv("SCION_TRANSPORT_TOKEN_FILE", raising=False)

    # 3. Stored iap-login (Priority 2) takes precedence over SCION_TRANSPORT_AUDIENCE (Priority 3).
    fresh_tok = _make_jwt(
        {"email": "alice@example.org", "exp": int(time.time()) + 3600}
    )
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": fresh_tok,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")

    captured_env: dict[str, str] = {}

    def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok": true}', stderr=""
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", capture_run)
    out = hub_dav._impl_run_scion(["hub", "status"])
    assert out == '{"ok": true}'
    assert captured_env["SCION_TRANSPORT_MODE"] == "iap"
    assert captured_env["SCION_TRANSPORT_TOKEN"] == fresh_tok


def test_inaccessible_adc_location_fails_closed_naming_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")

    # Simulate EACCES for the ADC locations only (host-independent; also holds as root).
    real_is_file = Path.is_file

    def deny_is_file(self: Path, *a: Any, **kw: Any) -> bool:
        if "locked" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *a, **kw)

    monkeypatch.setattr(Path, "is_file", deny_is_file)

    for var, value in (
        ("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "locked" / "adc.json")),
        ("CLOUDSDK_CONFIG", str(tmp_path / "locked_cfg")),
    ):
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
        monkeypatch.delenv("CLOUDSDK_CONFIG", raising=False)
        monkeypatch.setenv(var, value)

        status = iap_transport.describe_transport_status(HUB_URL)
        assert status["ok"] is False
        assert var in status["error"]

        with pytest.raises(RuntimeError, match=var):
            iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


def test_adc_mint_cache_notices_adc_file_replaced_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_adc(sa_email: str) -> None:
        adc_path.write_text(
            json.dumps(
                {
                    "type": "impersonated_service_account",
                    "service_account_impersonation_url": (
                        "https://iamcredentials.googleapis.com/v1/projects/-/"
                        f"serviceAccounts/{sa_email}:generateAccessToken"
                    ),
                }
            ),
            encoding="utf-8",
        )

    adc_path = tmp_path / "adc.json"
    write_adc("sa-a@example-proj.iam.gserviceaccount.com")
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_path))
    monkeypatch.setattr(
        iap_transport.shutil, "which", lambda *_a, **_kw: "/usr/bin/gcloud"
    )

    mint_calls: list[str] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sa = next(
            a.split("=", 1)[1]
            for a in cmd
            if a.startswith("--impersonate-service-account=")
        )
        mint_calls.append(sa)
        tok = _make_jwt({"email": sa, "exp": int(time.time()) + 3600})
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=tok + "\n", stderr=""
        )

    monkeypatch.setattr(iap_transport.subprocess, "run", fake_run)
    url = f"{HUB_URL}/api/v1/projects"

    first = iap_transport.resolve_transport_for_url(url)
    again = iap_transport.resolve_transport_for_url(url)
    assert first.email == "sa-a@example-proj.iam.gserviceaccount.com"
    assert again.token == first.token
    assert len(mint_calls) == 1  # unchanged file -> served from cache

    # Same path, different contents (different length, so size changes even if mtime does not).
    write_adc("other-sa-b@example-proj.iam.gserviceaccount.com")
    replaced = iap_transport.resolve_transport_for_url(url)
    assert replaced.email == "other-sa-b@example-proj.iam.gserviceaccount.com"
    assert len(mint_calls) == 2


def test_impl_run_scion_leaves_audience_minting_to_the_scion_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_mint(**_kw: Any) -> Any:
        raise AssertionError("bridge must not mint when delegating to the scion CLI")

    monkeypatch.setattr(iap_transport, "_mint_oidc_via_adc_or_metadata", fail_mint)
    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")

    spawned_envs: list[dict[str, str]] = []

    def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        spawned_envs.append(dict(kwargs.get("env") or {}))
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="ok", stderr=""
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", capture_run)

    # mode + audience, no ADC file and no reachable metadata server: scion is still spawned
    # with the user's settings and no bridge-minted token.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "IAP")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    assert hub_dav._impl_run_scion(["hub", "status"]) == "ok"
    assert spawned_envs[-1]["SCION_TRANSPORT_MODE"] == "iap"
    assert spawned_envs[-1]["SCION_TRANSPORT_AUDIENCE"] == "aud.example.org"
    assert not spawned_envs[-1].get("SCION_TRANSPORT_TOKEN")
    assert not spawned_envs[-1].get("SCION_TRANSPORT_TOKEN_FILE")

    # cloudrun_invoker with no audience behaves the same way.
    monkeypatch.delenv("SCION_TRANSPORT_AUDIENCE", raising=False)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "cloudrun_invoker")
    assert hub_dav._impl_run_scion(["hub", "status"]) == "ok"
    assert spawned_envs[-1]["SCION_TRANSPORT_MODE"] == "cloudrun_invoker"
    assert not spawned_envs[-1].get("SCION_TRANSPORT_TOKEN")

    # An invalid explicit ADC override still fails closed before spawning.
    n_spawned = len(spawned_envs)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="GOOGLE_APPLICATION_CREDENTIALS"):
        hub_dav._impl_run_scion(["hub", "status"])
    assert len(spawned_envs) == n_spawned

    # The REST path is unchanged: it still mints for the same configuration.
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    with pytest.raises(AssertionError, match="bridge must not mint"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")


def _assert_transport_fails_closed_naming(var: str) -> None:
    """Validator, executor and doctor all reject the config and name ``var``."""
    status = iap_transport.describe_transport_status(HUB_URL)
    assert status["configured"] is True
    assert status["ok"] is False
    assert var in str(status.get("error") or "")

    with pytest.raises((RuntimeError, PermissionError), match=var):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")

    rep = oase_cli.run_oase_doctor(live=False)
    assert rep["healthy"] is False
    assert "hub_transport_and_auth_prereqs" in rep["failed_checks"]
    assert any(var in r for r in rep["remediations"])


def test_explicit_scion_context_path_fails_closed_when_missing_symlink_or_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unrelated app-layer credential must not mask the invalid explicit override.
    monkeypatch.setenv("SCION_BEARER_TOKEN", "dummy-app-bearer")

    # Default location absent (no override): transport is simply not configured.
    assert iap_transport.is_transport_configured(HUB_URL) is False
    assert iap_transport.describe_transport_status(HUB_URL)["configured"] is False

    real_ctx = tmp_path / "context.yaml"
    real_ctx.write_text(
        "hubs:\n"
        "  prod:\n"
        f"    endpoint: {HUB_URL}\n"
        "    transport:\n"
        "      mode: iap\n"
        "      audience: aud.example.org\n",
        encoding="utf-8",
    )

    # 1. Missing file.
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(tmp_path / "typo" / "context.yaml"))
    assert iap_transport.is_transport_configured(HUB_URL) is True
    _assert_transport_fails_closed_naming("SCION_CONTEXT_PATH")

    # 2. Symlink (real one when permitted; otherwise a path-scoped lstat stand-in).
    link_ctx = tmp_path / "context-link.yaml"
    try:
        link_ctx.symlink_to(real_ctx)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        link_ctx.write_text(real_ctx.read_text(encoding="utf-8"), encoding="utf-8")
        real_lstat = os.lstat
        fake_st = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        monkeypatch.setattr(
            iap_transport.os,
            "lstat",
            lambda p: fake_st if Path(p) == link_ctx else real_lstat(p),
        )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(link_ctx))
    with pytest.raises(PermissionError, match="SCION_TRANSPORT_SYMLINK_FORBIDDEN"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    _assert_transport_fails_closed_naming("SCION_CONTEXT_PATH")

    # 3. Unreadable file (simulated EACCES for this path only).
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(real_ctx))
    real_read_text = Path.read_text

    def deny_read_text(self: Path, *a: Any, **kw: Any) -> str:
        if self == real_ctx:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", deny_read_text)
    _assert_transport_fails_closed_naming("SCION_CONTEXT_PATH")

    # 4. Readable again: the explicit file is honoured.
    monkeypatch.setattr(Path, "read_text", real_read_text)
    cfg = iap_transport.load_context_hub_transport(HUB_URL)
    assert cfg is not None and cfg["mode"] == "iap"


def test_explicit_iap_credentials_path_fails_closed_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCION_BEARER_TOKEN", "dummy-app-bearer")
    missing = tmp_path / "typo" / "iap_credentials.json"

    # Default location absent (no override): not configured, no error.
    assert iap_transport.describe_transport_status(HUB_URL)["configured"] is False

    monkeypatch.setenv("OASE_IAP_CREDENTIALS_PATH", str(missing))
    assert iap_transport.is_transport_configured(HUB_URL) is True
    _assert_transport_fails_closed_naming("OASE_IAP_CREDENTIALS_PATH")

    # `oase-bridge iap-login` can still create the store at the explicit path.
    assert iap_transport._load_iap_credentials_store(missing) == {
        "version": 1,
        "hubs": {},
    }


def _write_expired_hub_credentials(home: Path) -> Path:
    cred = home / ".scion" / "credentials.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "accessToken": "dummy-expired-access",
                        "refreshToken": "dummy-hub-rtok",
                        "expiresAt": "2001-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return cred


def test_hub_token_refresh_surfaces_iap_errors_instead_of_falling_back_to_gcloud(
    isolated_iap_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred = _write_expired_hub_credentials(isolated_iap_env)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv(
        "SCION_TRANSPORT_TOKEN", _make_jwt({"exp": int(time.time()) + 3600})
    )

    def iap_401(req: urllib.request.Request, timeout: float | None = None) -> Any:
        raise _http_error(
            req.full_url,
            401,
            "Invalid IAP credentials: bad audience",
            {"X-Goog-IAP-Generated-Response": "true"},
        )

    monkeypatch.setattr(hub_transport._NO_REDIRECT_OPENER, "open", iap_401)

    def fail_run(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("gcloud must not be invoked after an IAP rejection")

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_run)

    # MCP server path: /api/v1/auth/refresh rejected by IAP -> the IAP error is raised.
    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR"):
        hub_dav._ensure_hub_token(HUB_URL)

    # Library path (no injected refresh_http): same error instead of a silent None.
    helper = oase_client.HubToken(HUB_URL, path=str(cred), runner=fail_run)
    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR"):
        helper.get()

    # A transport config error raised while sending the refresh is surfaced too.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "typo_mode")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_MODE"):
        helper._try_http_refresh("dummy-hub-rtok", {})

    # Failures unrelated to transport auth still fall back (return None).
    def boom(_url: str, _payload: str) -> Any:
        raise OSError("connection reset")

    plain = oase_client.HubToken(HUB_URL, path=str(cred), refresh_http=boom)
    assert plain._try_http_refresh("dummy-hub-rtok", {}) is None


def test_impl_run_scion_validates_transport_before_refreshing_hub_token(
    isolated_iap_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_expired_hub_credentials(isolated_iap_env)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "typo_mode")
    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")

    calls: list[str] = []
    monkeypatch.setattr(
        hub_dav, "_ensure_hub_token", lambda *_a, **_kw: calls.append("token") or "t"
    )

    def fail_run(*_a: Any, **_kw: Any) -> Any:
        calls.append("subprocess")
        raise AssertionError("no process may be spawned on invalid transport config")

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_run)

    with pytest.raises(ValueError, match="SCION_TRANSPORT_MODE"):
        hub_dav._impl_run_scion(["hub", "status"])
    assert calls == []  # neither token refresh / gcloud nor scion ran


def test_unreadable_and_non_utf8_transport_files_wrap_errors_and_never_mask_in_refresh(
    isolated_iap_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cred = _write_expired_hub_credentials(isolated_iap_env)
    helper = oase_client.HubToken(HUB_URL, path=str(cred))

    # 1. Explicit OASE_IAP_CREDENTIALS_PATH inside an unreadable directory fails closed
    # with a transport-tagged error naming OASE_IAP_CREDENTIALS_PATH (not swallowed in refresh).
    locked_creds = tmp_path / "locked_creds_dir" / "iap_credentials.json"
    real_exists = Path.exists

    def deny_locked_exists(self: Path) -> bool:
        if "locked_creds_dir" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", deny_locked_exists)
    monkeypatch.setenv("OASE_IAP_CREDENTIALS_PATH", str(locked_creds))
    status = iap_transport.describe_transport_status(HUB_URL)
    assert status["ok"] is False
    assert "OASE_IAP_CREDENTIALS_PATH" in str(status.get("error") or "")
    with pytest.raises(RuntimeError, match="OASE_IAP_CREDENTIALS_PATH") as exc_info:
        helper._try_http_refresh("dummy-hub-rtok", {})
    assert iap_transport.is_transport_error(exc_info.value) is True

    # 2. Unset OASE_IAP_CREDENTIALS_PATH with unreadable default XDG_CONFIG_HOME
    # does not crash non-IAP lookups.
    monkeypatch.delenv("OASE_IAP_CREDENTIALS_PATH", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "locked_creds_dir"))
    assert iap_transport._find_stored_iap_entry(HUB_URL, os.environ) is None
    monkeypatch.setattr(Path, "exists", real_exists)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated_iap_env / ".config"))

    # 3. Unreadable SCION_TRANSPORT_TOKEN_FILE wraps PermissionError with transport prefix
    # and is re-raised (not swallowed) by HubToken._try_http_refresh.
    tok_file = tmp_path / "unreadable.tok"
    tok_file.write_text("dummy-tok\n", encoding="utf-8")
    real_open = os.open

    def deny_tok_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == tok_file:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(iap_transport.os, "open", deny_tok_open)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(tok_file))
    with pytest.raises(PermissionError, match="SCION_TRANSPORT_TOKEN_FILE") as tok_exc:
        helper._try_http_refresh("dummy-hub-rtok", {})
    assert iap_transport.is_transport_error(tok_exc.value) is True
    monkeypatch.setattr(iap_transport.os, "open", real_open)
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN_FILE", raising=False)
    monkeypatch.delenv("SCION_TRANSPORT_MODE", raising=False)

    # 4. Non-UTF-8 explicit SCION_CONTEXT_PATH wraps UnicodeDecodeError with transport prefix
    # and is re-raised (not swallowed) by HubToken._try_http_refresh.
    bad_ctx = tmp_path / "binary_context.yaml"
    bad_ctx.write_bytes(b"\xff\xfe\x00not-utf8")
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(bad_ctx))
    with pytest.raises(RuntimeError, match="SCION_CONTEXT_PATH") as ctx_exc:
        helper._try_http_refresh("dummy-hub-rtok", {})
    assert iap_transport.is_transport_error(ctx_exc.value) is True


def test_resolve_app_auth_headers_validates_transport_before_gcloud_and_preserves_transport_errors(
    isolated_iap_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Expired access-only credentials (no refreshToken) force _ensure_hub_token_locked
    # straight to gcloud ADC if called prematurely.
    cred = isolated_iap_env / ".scion" / "credentials.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "accessToken": "dummy-expired-access",
                        "expiresAt": "2001-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def fail_gcloud(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("gcloud must not run before transport config validation")

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_gcloud)

    # Invalid SCION_TRANSPORT_MODE fails with the mode error instead of gcloud failure.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "typo_mode")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_MODE"):
        hub_dav._resolve_app_auth_headers(HUB_URL)
    monkeypatch.delenv("SCION_TRANSPORT_MODE", raising=False)

    # Missing explicit SCION_CONTEXT_PATH fails naming SCION_CONTEXT_PATH.
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(tmp_path / "missing_ctx.yaml"))
    with pytest.raises(RuntimeError, match="SCION_CONTEXT_PATH"):
        hub_dav._resolve_app_auth_headers(HUB_URL)
    monkeypatch.delenv("SCION_CONTEXT_PATH", raising=False)

    # _ensure_hub_token_locked preserves SCION_IAP_* / SCION_TRANSPORT_* errors directly
    # without wrapping them in SCION_HUB_AUTH_ERROR.
    monkeypatch.setattr(
        hub_dav.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="dummy-adc-tok\n", stderr=""
        ),
    )

    def raise_oauth_refresh(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError("SCION_IAP_OAUTH_REFRESH_FAILED: invalid_grant")

    monkeypatch.setattr(hub_dav, "_direct_https_request", raise_oauth_refresh)
    with pytest.raises(
        RuntimeError, match=r"^SCION_IAP_OAUTH_REFRESH_FAILED:"
    ) as exc_info:
        hub_dav._ensure_hub_token(HUB_URL)
    assert "SCION_HUB_AUTH_ERROR" not in str(exc_info.value)


def test_is_transport_error_export_and_doctor_live_probe_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "is_transport_error" in iap_transport.__all__
    assert iap_transport.is_transport_error(RuntimeError("SCION_HUB_IAP_ERROR: x"))
    assert iap_transport.is_transport_error(
        RuntimeError("SCION_IAP_OAUTH_REFRESH_FAILED: x")
    )
    assert iap_transport.is_transport_error(
        ValueError("SCION_TRANSPORT_CONFIG_ERROR: x")
    )
    assert not iap_transport.is_transport_error(RuntimeError("generic network error"))

    monkeypatch.setenv("SCION_BEARER_TOKEN", "dummy-app-bearer")

    def fail_live(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("SCION_IAP_OAUTH_REFRESH_FAILED: token revoked")

    monkeypatch.setattr(oase_cli.scion_mcp_server, "_tool_hub_status", fail_live)
    rep = oase_cli.run_oase_doctor(live=True)
    assert rep["healthy"] is False
    assert "live_hub_connectivity" in rep["failed_checks"]
    assert any("oase-bridge iap-login" in r for r in rep["remediations"])
    assert not any(
        "gcloud auth application-default login" in r for r in rep["remediations"]
    )


# ---------------------------------------------------------------------------
# 9. Patchset 8 regressions: metadata proxy bypass, BOM/ASCII tokens,
#    origin key dedupe, failed mirror write, non-dict ADC, exp=0, IAP header,
#    loopback preconnect, and scion CLI leftover env stripping
# ---------------------------------------------------------------------------


def test_metadata_opener_bypasses_http_proxy_and_refuses_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ProxyHandler({}) registers no proxy handler at all on _METADATA_OPENER.
    assert not any(
        isinstance(h, urllib.request.ProxyHandler)
        for h in iap_transport._METADATA_OPENER.handlers
    )
    assert any(
        isinstance(h, iap_transport._NoRedirectOAuthHandler)
        for h in iap_transport._METADATA_OPENER.handlers
    )

    # Even with HTTP_PROXY set, _default_metadata_urlopen connects directly to 169.254.169.254.
    monkeypatch.setenv("HTTP_PROXY", "http://corp-proxy.example.org:8080")
    monkeypatch.setenv("http_proxy", "http://corp-proxy.example.org:8080")
    seen_hosts: list[str] = []

    class _FakeMetaResp:
        status = 200
        code = 200
        reason = "OK"
        msg = "OK"

        def __init__(self) -> None:
            self.headers = {"Content-Type": "text/plain"}
            self._buf = io.BytesIO(b"meta-id-token")

        def info(self) -> dict[str, str]:
            return self.headers

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            return None

        def __enter__(self) -> _FakeMetaResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def fake_request(
        self: http.client.HTTPConnection,
        method: str,
        url: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        seen_hosts.append(self.host)

    monkeypatch.setattr(http.client.HTTPConnection, "request", fake_request)
    monkeypatch.setattr(
        http.client.HTTPConnection,
        "getresponse",
        lambda _self: _FakeMetaResp(),
    )

    req = urllib.request.Request(
        f"{iap_transport.GCE_METADATA_IDENTITY_URL}?audience=aud.example.org",
        headers={"Metadata-Flavor": "Google"},
    )
    with iap_transport._default_metadata_urlopen(req, timeout=2.0) as resp:
        assert resp.read().decode("utf-8") == "meta-id-token"
    assert seen_hosts == [iap_transport.GCE_METADATA_HOST]


def test_utf8_bom_and_non_ascii_token_and_context_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    good_tok = _make_jwt({"email": "win@example.org", "exp": now + 3600})

    # 1. UTF-8 BOM token file and BOM context.yaml are accepted cleanly.
    tok_file = tmp_path / "bom.tok"
    tok_file.write_bytes(b"\xef\xbb\xbf" + (good_tok + "\r\n").encode("utf-8"))
    ctx_file = tmp_path / "bom_context.yaml"
    ctx_file.write_bytes(
        b"\xef\xbb\xbf"
        + (
            "hubs:\n"
            "  prod:\n"
            f"    endpoint: {HUB_URL}\n"
            "    transport:\n"
            "      mode: iap\n"
            f"      token_file: {tok_file}\n"
        ).encode()
    )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(ctx_file))
    tr = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr.active is True
    assert tr.token == good_tok
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is True
    monkeypatch.delenv("SCION_CONTEXT_PATH", raising=False)

    # 2. Non-ASCII, whitespace, and control characters fail closed with transport tag.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    for bad in ("bad\u00e9token", "tok with space", "tok\ttab", "tok\x7fdel"):
        monkeypatch.setenv("SCION_TRANSPORT_TOKEN", bad)
        doc = iap_transport.describe_transport_status(HUB_URL)
        assert doc["ok"] is False
        assert "SCION_TRANSPORT_INVALID_TOKEN" in str(doc.get("error") or "")
        with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_TOKEN") as exc:
            iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
        assert iap_transport.is_transport_error(exc.value) is True
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN", raising=False)

    # 3. Non-UTF-8 binary token file wraps UnicodeDecodeError as transport error.
    bin_tok = tmp_path / "binary.tok"
    bin_tok.write_bytes(b"\xff\xfe\x00not-utf8")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(bin_tok))
    with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_TOKEN") as exc:
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert iap_transport.is_transport_error(exc.value) is True
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN_FILE", raising=False)
    monkeypatch.delenv("SCION_TRANSPORT_MODE", raising=False)

    # 4. Corrupt cached id_token in iap_credentials.json fails closed in both doctor and runtime.
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": "bad\u00e9cached-token",
                        "expires_at": "2099-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False
    with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_TOKEN"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    cred_path.unlink()

    # 5. Invalid gcloud stdout & metadata responses are also validated.
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    with pytest.raises(ValueError, match="SCION_TRANSPORT_INVALID_TOKEN"):
        iap_transport.resolve_transport_for_url(
            f"{HUB_URL}/api/v1/projects",
            metadata_urlopen=lambda _r, timeout=None: _FakeResponse("bad\u00e9meta"),
        )


def test_iap_login_deduplicates_origin_keys_and_lookup_prefers_canonical_origin(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    tok_old = _make_jwt({"email": "old@example.org", "exp": now + 3600})
    tok_new = _make_jwt({"email": "new@example.org", "exp": now + 3600})
    cred_file = tmp_path / "iap_creds.json"

    def _run_login(target_url: str, id_tok: str) -> None:
        def fake_oauth(
            req: urllib.request.Request, timeout: float | None = None
        ) -> Any:
            return _FakeResponse(
                json.dumps(
                    {
                        "id_token": id_tok,
                        "refresh_token": "dummy-rtok",
                        "expires_in": 3600,
                    }
                )
            )

        def fake_browser(auth_url: str) -> bool:
            qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(auth_url).query))
            cb_url = (
                f"{qs['redirect_uri']}?"
                f"{urllib.parse.urlencode({'code': 'ok-code', 'state': qs['state']})}"
            )
            threading.Thread(
                target=lambda: _DIRECT_LOOPBACK_OPENER.open(cb_url, timeout=5).close(),
                daemon=True,
            ).start()
            return True

        iap_transport.run_interactive_iap_login(
            hub_url=target_url,
            client_id="cid.example.org",
            client_secret="dummy-csec",
            credentials_file=cred_file,
            urlopen=fake_oauth,
            browser_opener=fake_browser,
        )

    _run_login("https://IAP-HUB.EXAMPLE.ORG/", tok_old)
    _run_login("https://iap-hub.example.org:443", tok_new)

    saved = json.loads(cred_file.read_text(encoding="utf-8"))
    assert list(saved["hubs"].keys()) == [HUB_URL]
    assert saved["hubs"][HUB_URL]["email"] == "new@example.org"

    # Even if a pre-existing file has both mixed-case and canonical keys, exact
    # target_origin wins over sorted mixed-case keys for API calls.
    saved["hubs"]["https://IAP-HUB.EXAMPLE.ORG"] = {
        "mode": "iap",
        "client_id": "cid.example.org",
        "client_secret": "dummy-csec",
        "refresh_token": "stale-rtok",
        "id_token": tok_old,
        "email": "old@example.org",
    }
    cred_file.write_text(json.dumps(saved, sort_keys=True), encoding="utf-8")
    found = iap_transport._find_stored_iap_entry(
        f"{HUB_URL}/api/v1/projects",
        {"OASE_IAP_CREDENTIALS_PATH": str(cred_file)},
    )
    assert found is not None
    assert found[1] == HUB_URL
    assert found[2]["email"] == "new@example.org"


def test_failed_mirror_token_file_write_does_not_pass_stale_file_to_scion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    stale_tok = _make_jwt({"email": "alice@example.org", "exp": now - 600})
    fresh_tok = _make_jwt({"email": "alice@example.org", "exp": now + 3600})
    mirror_file = tmp_path / "mirror.tok"
    mirror_file.write_text(stale_tok + "\n", encoding="utf-8")

    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": stale_tok,
                        "token_file": str(mirror_file),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def fail_mirror_write(_path: str, _tok: str) -> Path:
        raise PermissionError(13, "Read-only mirror file")

    monkeypatch.setattr(iap_transport, "write_private_token_file", fail_mirror_write)
    monkeypatch.setattr(
        iap_transport,
        "_default_oauth_urlopen",
        lambda _req, timeout=None: _FakeResponse(
            json.dumps({"id_token": fresh_tok, "expires_in": 3600})
        ),
    )

    # 1. Refresh path: mirror write fails -> token_file is empty, fresh token returned.
    tr1 = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr1.token == fresh_tok
    assert tr1.token_file == ""

    # 2. In-memory cache hit still omits stale mirror file.
    tr2 = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr2.token == fresh_tok
    assert tr2.token_file == ""

    # 3. Cold-cache on-disk hit sees mirror still holds stale_tok and write fails -> omits mirror.
    iap_transport.reset_caches()
    tr3 = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr3.token == fresh_tok
    assert tr3.token_file == ""

    # 4. _impl_run_scion passes SCION_TRANSPORT_TOKEN=fresh_tok instead of stale mirror_file.
    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")
    spawned_env: dict[str, str] = {}

    def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        spawned_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="ok", stderr=""
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", capture_run)
    assert hub_dav._impl_run_scion(["hub", "status"]) == "ok"
    assert spawned_env.get("SCION_TRANSPORT_TOKEN") == fresh_tok
    assert not spawned_env.get("SCION_TRANSPORT_TOKEN_FILE")


def test_non_dict_adc_json_exp_zero_and_false_iap_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Corrupt, non-object ([] / null), and unreadable ADC files fail closed naming
    # GOOGLE_APPLICATION_CREDENTIALS (never falling back to ambient gcloud).
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    monkeypatch.setattr(
        iap_transport.shutil, "which", lambda *_a, **_kw: "/usr/bin/gcloud"
    )

    def fail_gcloud(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("ambient gcloud must not run on invalid ADC file")

    monkeypatch.setattr(iap_transport.subprocess, "run", fail_gcloud)
    for idx, raw_json in enumerate(("[]", "null", "{bad-json")):
        adc_file = tmp_path / f"bad_adc_{idx}.json"
        adc_file.write_text(raw_json, encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_file))
        st = iap_transport.describe_transport_status(HUB_URL)
        assert st["ok"] is False
        assert "GOOGLE_APPLICATION_CREDENTIALS" in str(st.get("error") or "")
        for mint_flag in (True, False):
            with pytest.raises(RuntimeError, match="GOOGLE_APPLICATION_CREDENTIALS"):
                iap_transport.resolve_transport_for_url(
                    f"{HUB_URL}/api/v1/projects", mint_from_audience=mint_flag
                )

    unreadable_adc = tmp_path / "unreadable_adc.json"
    unreadable_adc.write_text('{"type": "authorized_user"}', encoding="utf-8")
    real_read_text = Path.read_text

    def deny_adc_read(self: Path, *a: Any, **kw: Any) -> str:
        if self == unreadable_adc:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", deny_adc_read)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(unreadable_adc))
    st_unr = iap_transport.describe_transport_status(HUB_URL)
    assert st_unr["ok"] is False
    assert "GOOGLE_APPLICATION_CREDENTIALS" in str(st_unr.get("error") or "")
    with pytest.raises(RuntimeError, match="GOOGLE_APPLICATION_CREDENTIALS"):
        iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    monkeypatch.setattr(Path, "read_text", real_read_text)

    # 2. Valid service_account ADC with numeric exp: 0 is preserved (not cached as now + 3600).
    sa_adc = tmp_path / "valid_sa_adc.json"
    sa_adc.write_text('{"type": "service_account"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(sa_adc))
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is True

    exp0_tok = _make_jwt({"email": "sa@example.org", "exp": 0})
    calls = 0

    def fake_gcloud(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=exp0_tok + "\n", stderr=""
        )

    monkeypatch.setattr(iap_transport.subprocess, "run", fake_gcloud)
    iap_transport.reset_caches()
    tr_a = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    tr_b = iap_transport.resolve_transport_for_url(f"{HUB_URL}/api/v1/projects")
    assert tr_a.expires_at == 0.0
    assert tr_b.expires_at == 0.0
    assert calls == 2

    # 3. X-Goog-IAP-Generated-Response: false / 0 are not treated as IAP rejections.
    assert (
        iap_transport.detect_iap_response(
            401, {"X-Goog-IAP-Generated-Response": "false"}, "app auth error"
        )
        is None
    )
    assert (
        iap_transport.detect_iap_response(
            403, {"X-Goog-IAP-Generated-Response": "0"}, "app forbidden"
        )
        is None
    )
    assert (
        iap_transport.detect_iap_response(
            401, {"X-Goog-IAP-Generated-Response": "true"}, ""
        )
        is not None
    )


def test_oauth_loopback_handles_idle_preconnect_socket_without_blocking(
    tmp_path: Path,
) -> None:
    import socket

    id_tok = _make_jwt(
        {"email": "preconnect@example.org", "exp": int(time.time()) + 3600}
    )
    idle_socks: list[socket.socket] = []

    def fake_oauth(req: urllib.request.Request, timeout: float | None = None) -> Any:
        return _FakeResponse(
            json.dumps(
                {
                    "id_token": id_tok,
                    "refresh_token": "dummy-rtok-preconnect",
                    "expires_in": 3600,
                }
            )
        )

    def fake_browser(auth_url: str) -> bool:
        parsed = urllib.parse.urlsplit(auth_url)
        qs = dict(urllib.parse.parse_qsl(parsed.query))
        cb_parsed = urllib.parse.urlsplit(qs["redirect_uri"])
        assert cb_parsed.port is not None

        def _drive() -> None:
            # Open an idle TCP preconnect socket (like Chromium) and leave it silent.
            s = socket.create_connection(("127.0.0.1", cb_parsed.port), timeout=2.0)
            idle_socks.append(s)
            cb_url = (
                f"{qs['redirect_uri']}?"
                f"{urllib.parse.urlencode({'code': 'pre-code', 'state': qs['state']})}"
            )
            with _DIRECT_LOOPBACK_OPENER.open(cb_url, timeout=5) as resp:
                assert resp.status == 200

        threading.Thread(target=_drive, daemon=True).start()
        return True

    t0 = time.monotonic()
    try:
        res = iap_transport.run_interactive_iap_login(
            hub_url=HUB_URL,
            client_id="cid.example.org",
            client_secret="dummy-csec",
            timeout_s=5.0,
            credentials_file=tmp_path / "preconnect_creds.json",
            urlopen=fake_oauth,
            browser_opener=fake_browser,
        )
    finally:
        for s in idle_socks:
            try:
                s.close()
            except OSError:
                pass
    assert res["status"] == "ok"
    assert res["email"] == "preconnect@example.org"
    assert (time.monotonic() - t0) < 4.0


def test_impl_run_scion_strips_leftover_token_env_on_oauth_and_expands_tilde_token_file(
    isolated_iap_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh_tok = _make_jwt(
        {"email": "oauth@example.org", "exp": int(time.time()) + 3600}
    )
    cred_path = iap_transport.iap_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "mode": "iap",
                        "client_id": "cid.example.org",
                        "client_secret": "dummy-csec",
                        "refresh_token": "dummy-rtok",
                        "id_token": fresh_tok,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("SCION_BIN", "/usr/bin/scion")
    monkeypatch.setattr(hub_dav.shutil, "which", lambda *_a, **_kw: "/usr/bin/scion")
    # SCION_TRANSPORT_MODE unset, leftover SCION_TRANSPORT_TOKEN_FILE & SCION_TRANSPORT_TOKEN set.
    leftover_file = tmp_path / "leftover.tok"
    leftover_file.write_text("stale-leftover-token\n", encoding="utf-8")
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN_FILE", str(leftover_file))
    monkeypatch.setenv("SCION_TRANSPORT_TOKEN", "stale-inline-token")

    spawned_envs: list[dict[str, str]] = []

    def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        spawned_envs.append(dict(kwargs.get("env") or {}))
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="ok", stderr=""
        )

    monkeypatch.setattr(hub_dav.subprocess, "run", capture_run)
    assert hub_dav._impl_run_scion(["hub", "status"]) == "ok"
    assert spawned_envs[-1]["SCION_TRANSPORT_MODE"] == "iap"
    assert spawned_envs[-1]["SCION_TRANSPORT_TOKEN"] == fresh_tok
    assert "SCION_TRANSPORT_TOKEN_FILE" not in spawned_envs[-1]

    # Tilde path in context.yaml token_file is expanded when passed to scion CLI.
    cred_path.unlink()
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN_FILE", raising=False)
    monkeypatch.delenv("SCION_TRANSPORT_TOKEN", raising=False)
    home_tok = isolated_iap_env / ".scion" / "iap-tok"
    home_tok.parent.mkdir(parents=True, exist_ok=True)
    home_tok.write_text(fresh_tok + "\n", encoding="utf-8")
    ctx_path = tmp_path / "tilde_context.yaml"
    ctx_path.write_text(
        "hubs:\n"
        "  prod:\n"
        f"    endpoint: {HUB_URL}\n"
        "    transport:\n"
        "      mode: iap\n"
        "      token_file: ~/.scion/iap-tok\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(ctx_path))
    assert hub_dav._impl_run_scion(["hub", "status"]) == "ok"
    assert spawned_envs[-1]["SCION_TRANSPORT_MODE"] == "iap"
    assert spawned_envs[-1]["SCION_TRANSPORT_TOKEN_FILE"] == str(home_tok)
    assert "SCION_TRANSPORT_TOKEN" not in spawned_envs[-1]


def test_mint_from_audience_false_blocks_authorized_user_and_bad_gcloud_before_hub_auth(
    isolated_iap_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Expired access-only credentials.json + missing gcloud: _resolve_app_auth_headers
    # must surface SCION_HUB_IAP_ERROR (not SCION_HUB_AUTH_ERROR).
    cred = isolated_iap_env / ".scion" / "credentials.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "accessToken": "dummy-expired-access",
                        "expiresAt": "2001-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    auth_user_adc = tmp_path / "auth_user_adc.json"
    auth_user_adc.write_text('{"type": "authorized_user"}', encoding="utf-8")
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv("SCION_TRANSPORT_AUDIENCE", "aud.example.org")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(auth_user_adc))

    def fail_gcloud(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("gcloud must not be invoked when ADC is authorized_user")

    monkeypatch.setattr(hub_dav.subprocess, "run", fail_gcloud)
    with pytest.raises(RuntimeError, match="SCION_HUB_IAP_ERROR") as exc_info:
        hub_dav._resolve_app_auth_headers(HUB_URL)
    assert "authorized_user" in str(exc_info.value)

    # Valid SA ADC + invalid explicit GCLOUD_BIN also fails closed with SCION_HUB_IAP_ERROR.
    sa_adc = tmp_path / "sa_adc.json"
    sa_adc.write_text('{"type": "service_account"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(sa_adc))
    monkeypatch.setenv("GCLOUD_BIN", str(tmp_path / "missing-gcloud"))
    monkeypatch.setattr(iap_transport.shutil, "which", lambda *_a, **_kw: None)
    with pytest.raises(RuntimeError, match="GCLOUD_BIN") as g_exc:
        hub_dav._resolve_app_auth_headers(HUB_URL)
    assert iap_transport.is_transport_error(g_exc.value) is True


def test_oauth_opener_honors_runtime_https_proxy_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unproxied initially -> no ProxyHandler registered.
    opener_direct = iap_transport._build_oauth_opener()
    assert not any(
        isinstance(h, urllib.request.ProxyHandler) for h in opener_direct.handlers
    )

    # Set HTTPS_PROXY at runtime after import -> ProxyHandler picks it up dynamically.
    monkeypatch.setenv("HTTPS_PROXY", "http://dynamic-proxy.example.org:8080")
    opener_proxied = iap_transport._build_oauth_opener()
    proxy_handlers = [
        h for h in opener_proxied.handlers if isinstance(h, urllib.request.ProxyHandler)
    ]
    assert len(proxy_handlers) == 1
    assert (
        proxy_handlers[0].proxies.get("https")
        == "http://dynamic-proxy.example.org:8080"
    )

    # Clearing HTTPS_PROXY at runtime removes the proxy on the next request.
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    opener_cleared = iap_transport._build_oauth_opener()
    assert not any(
        isinstance(h, urllib.request.ProxyHandler) for h in opener_cleared.handlers
    )


def test_context_yaml_mode_false_bom_oauth_json_and_eager_iap_login_path_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. YAML `mode: false` fails closed like `mode: true` (does not silently disable).
    ctx = tmp_path / "bool_mode.yaml"
    ctx.write_text(
        f"hubs:\n  prod:\n    endpoint: {HUB_URL}\n    transport:\n      mode: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SCION_CONTEXT_PATH", str(ctx))
    with pytest.raises(ValueError, match="SCION_TRANSPORT_CONFIG_ERROR"):
        iap_transport.load_context_hub_transport(HUB_URL)
    assert iap_transport.describe_transport_status(HUB_URL)["ok"] is False
    monkeypatch.delenv("SCION_CONTEXT_PATH", raising=False)

    # 2. UTF-8 BOM in client_secret.json and iap_credentials.json decodes cleanly.
    bom_secrets = tmp_path / "bom_client_secret.json"
    bom_secrets.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {"installed": {"client_id": "bom-cid", "client_secret": "bom-csec"}}
        ).encode("utf-8")
    )
    assert iap_transport.load_desktop_client_secrets(bom_secrets) == (
        "bom-cid",
        "bom-csec",
    )
    bom_store = tmp_path / "bom_iap_creds.json"
    bom_store.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"version": 1, "hubs": {}}).encode("utf-8")
    )
    assert iap_transport._load_iap_credentials_store(bom_store) == {
        "version": 1,
        "hubs": {},
    }

    # 3. Empty/whitespace output paths and corrupt existing store fail BEFORE opening browser.
    browser_called = False

    def fail_browser(_url: str) -> bool:
        nonlocal browser_called
        browser_called = True
        raise AssertionError("browser must not open on invalid output path")

    with pytest.raises(ValueError, match="credentials_file"):
        iap_transport.run_interactive_iap_login(
            hub_url=HUB_URL,
            client_id="cid",
            client_secret="csec",
            credentials_file="",
            browser_opener=fail_browser,
        )
    with pytest.raises(ValueError, match="write_token_file_path"):
        iap_transport.run_interactive_iap_login(
            hub_url=HUB_URL,
            client_id="cid",
            client_secret="csec",
            credentials_file=tmp_path / "ok.json",
            write_token_file_path="   ",
            browser_opener=fail_browser,
        )
    corrupt_store = tmp_path / "corrupt.json"
    corrupt_store.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="SCION_IAP_CREDENTIALS_INVALID"):
        iap_transport.run_interactive_iap_login(
            hub_url=HUB_URL,
            client_id="cid",
            client_secret="csec",
            credentials_file=corrupt_store,
            browser_opener=fail_browser,
        )
    assert browser_called is False


def test_hub_dav_dual_layer_matches_canonical_origin_and_doctor_omits_missing_token_file(
    isolated_iap_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Stored credentials.json under canonical origin still matches SCION_HUB_URL with
    # uppercase host and explicit :443, preserving Authorization in dual-layer IAP mode.
    cred = isolated_iap_env / ".scion" / "credentials.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps(
            {
                "version": 1,
                "hubs": {
                    HUB_URL: {
                        "accessToken": "cached-app-access-token",
                        "expiresAt": "2099-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    mixed_hub_url = "https://IAP-HUB.EXAMPLE.ORG:443/"
    monkeypatch.setenv("SCION_HUB_URL", mixed_hub_url)
    monkeypatch.setenv("SCION_TRANSPORT_MODE", "iap")
    monkeypatch.setenv(
        "SCION_TRANSPORT_TOKEN", _make_jwt({"exp": int(time.time()) + 3600})
    )
    assert hub_dav._has_app_layer_credentials(mixed_hub_url) is True
    assert hub_dav._resolve_app_auth_headers(mixed_hub_url) == {
        "Authorization": "Bearer cached-app-access-token"
    }

    # 2. When SCION_TRANSPORT_TOKEN_FILE is missing and SCION_TRANSPORT_TOKEN wins,
    # describe_transport_status omits the missing token_file path.
    monkeypatch.setenv(
        "SCION_TRANSPORT_TOKEN_FILE", str(tmp_path / "does_not_exist.tok")
    )
    doc = iap_transport.describe_transport_status(HUB_URL)
    assert doc["ok"] is True
    assert doc["source"] == "env:SCION_TRANSPORT_TOKEN"
    assert "token_file" not in doc
