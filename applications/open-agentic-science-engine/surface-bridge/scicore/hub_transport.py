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

"""Shared HTTP and WebDAV transport plumbing for OASE Scion Hub requests.

Provides bounded response reads, transient retry with jittered backoff,
WebDAV ETag / SHA-256 caching, and direct HTTPS execution over the Python
standard library.

Capability state: ``LOCAL_DETERMINISTIC`` (stdlib HTTP and cache plumbing).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from scicore import economics_ledger as _econ
from scicore import iap_transport as _iap
from scicore import transient as _transient

ENV_MAX_RESPONSE_BYTES = "OASE_HUB_MAX_RESPONSE_BYTES"
CONFIG_MAX_RESPONSE_KEY = "hub_max_response_bytes"
DEFAULT_MAX_RESPONSE_BYTES = 64 << 20
_CONTENT_RANGE_BYTES_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


def _record_transport_economics(
    method: str, url: str, ans: HttpAnswer, latency_ms: float
) -> None:
    rx_bytes = len((ans.body or "").encode("utf-8", errors="replace"))
    hdrs = ans.headers or {}
    ledger = _econ.default_economics_ledger()
    if ans.status == 304:
        cl_raw = str(hdrs.get("content-length") or "").strip()
        avoided = max(0, int(cl_raw) - rx_bytes) if cl_raw.isdigit() else 0
        ledger.record_http_call(
            url,
            method=method,
            status_code=304,
            bytes_received=rx_bytes,
            bytes_avoided=avoided,
            cache_hit=True,
            cache_mode="etag_304",
            latency_ms=latency_ms,
        )
    elif ans.status == 206:
        cr_raw = str(hdrs.get("content-range") or "").strip()
        m_cr = _CONTENT_RANGE_BYTES_RE.match(cr_raw)
        avoided = (
            max(0, int(m_cr.group(3)) - rx_bytes)
            if (m_cr and m_cr.group(3).isdigit())
            else 0
        )
        ledger.record_http_call(
            url,
            method=method,
            status_code=206,
            bytes_received=rx_bytes,
            bytes_avoided=avoided,
            cache_hit=True,
            cache_mode="range_206",
            latency_ms=latency_ms,
        )
    else:
        ledger.record_http_call(
            url,
            method=method,
            status_code=ans.status,
            bytes_received=rx_bytes,
            bytes_avoided=0,
            cache_hit=False,
            cache_mode=None,
            latency_ms=latency_ms,
        )


class ResponseTooLarge(RuntimeError):
    """A Hub response exceeded the configured maximum; nothing of it is used."""

    code = "RESPONSE_TOO_LARGE"

    def __init__(self, limit: int, source: str, what: str = "") -> None:
        self.limit = limit
        self.source = source
        super().__init__(
            f"{self.code}: {what or 'Hub response'} is larger than {limit} bytes ({source}). "
            f"Raise ${ENV_MAX_RESPONSE_BYTES} or [oase] {CONFIG_MAX_RESPONSE_KEY} if this size is expected."
        )


class HubNetworkError(RuntimeError):
    """Every attempt failed without an HTTP answer (DNS, refused, reset, timeout)."""

    code = "HUB_NETWORK_ERROR"

    def __init__(
        self, method: str, url: str, attempts: int, last: BaseException
    ) -> None:
        self.attempts = attempts
        self.last = last
        super().__init__(
            f"{self.code}: {method} {url} failed after {attempts} attempt(s): "
            f"{type(last).__name__}: {getattr(last, 'reason', None) or last}"
        )


def max_response_bytes(env: Mapping[str, str] | None = None) -> tuple[int, str]:
    """Return ``(bytes, source)`` for the largest Hub response read into memory."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_MAX_RESPONSE_BYTES) or "").strip()
    src = f"env:{ENV_MAX_RESPONSE_BYTES}"
    if not raw:
        from scicore import platform_config as _pc

        path = _pc.config_path(env)
        if path.is_file():
            table = _pc.read_config(path).get("oase")
            if (
                isinstance(table, dict)
                and table.get(CONFIG_MAX_RESPONSE_KEY) is not None
            ):
                raw = str(table[CONFIG_MAX_RESPONSE_KEY]).strip()
                src = f"file:{path} [oase] {CONFIG_MAX_RESPONSE_KEY}"
    if not raw:
        return DEFAULT_MAX_RESPONSE_BYTES, "default"
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{src}={raw!r} is not an integer") from exc
    if val < 1:
        raise ValueError(f"{src}={raw!r} must be >= 1")
    return val, src


def read_bounded(stream: Any, limit: int | None = None, what: str = "") -> bytes:
    """Read at most ``limit`` bytes from ``stream``; raise :class:`ResponseTooLarge` if exceeded."""
    if limit is None:
        limit, source = max_response_bytes()
    else:
        source = "argument"
    data = stream.read(limit + 1)
    if data is None:
        data = b""
    if len(data) > limit:
        raise ResponseTooLarge(limit, source, what)
    return data


def check_text_size(text: str, what: str = "") -> str:
    """Refuse a text body exceeding the configured maximum byte size."""
    limit, source = max_response_bytes()
    if len((text or "").encode("utf-8", errors="replace")) > limit:
        raise ResponseTooLarge(limit, source, what)
    return text


@dataclass
class HttpAnswer:
    status: int
    headers: dict[str, str]
    body: str
    attempts: int = 1
    retried: list[str] = field(default_factory=list)
    transport_tier: str = "direct_https"
    transport_mode: str = ""
    transport_source: str = ""


Urlopen = Callable[..., Any]


def _is_login_redirect_or_challenge(
    status: int, headers: Mapping[str, str], body: str
) -> bool:
    """Detect an authentication sign-in redirect or HTML sign-in challenge page."""
    if status in (301, 302, 303, 307, 308):
        loc = (headers.get("location") or "").lower()
        if "accounts.google.com" in loc or "/signin" in loc or "/login" in loc:
            return True
    head = (body or "")[:600]
    if "<title>Signin</title>" in head or "<title>Sign in" in head:
        return True
    return False


IDEMPOTENT_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "OPTIONS", "PROPFIND", "PUT", "DELETE"}
)


def _get_header_ci(req: urllib.request.Request, name: str) -> str | None:
    target = name.lower()
    for store in (req.headers, req.unredirected_hdrs):
        for k, v in store.items():
            if k.lower() == target:
                return v
    return None


def _pop_header_ci(req: urllib.request.Request, name: str) -> str | None:
    target = name.lower()
    found: str | None = None
    for store in (req.headers, req.unredirected_hdrs):
        for k in [key for key in store if key.lower() == target]:
            val = store.pop(k)
            if found is None:
                found = val
    return found


class _OriginProxyAuthHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that sends origin IAP Proxy-Authorization strictly inside TLS."""

    def __init__(
        self,
        host: str,
        *,
        origin_proxy_auth: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, **kwargs)
        self._origin_proxy_auth = origin_proxy_auth

    def request(
        self,
        method: str,
        url: str,
        body: Any = None,
        headers: Mapping[str, str] = (),  # type: ignore[assignment]
        *,
        encode_chunked: bool = False,
    ) -> None:
        inner_headers = dict(headers)
        for existing_k in [
            k for k in inner_headers if k.lower() == "proxy-authorization"
        ]:
            del inner_headers[existing_k]
        inner_headers["Proxy-Authorization"] = self._origin_proxy_auth
        super().request(
            method,
            url,
            body=body,
            headers=inner_headers,
            encode_chunked=encode_chunked,
        )


class _IapSafeProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler that keeps origin IAP Proxy-Authorization off HTTP CONNECT tunnels."""

    handler_order = 100

    def __init__(self, proxies: Mapping[str, str] | None = None) -> None:
        self._explicit_proxies = (
            {k.lower(): v for k, v in proxies.items()} if proxies is not None else None
        )
        super().__init__(
            dict(self._explicit_proxies) if self._explicit_proxies is not None else {}
        )

    def https_open(self, req: urllib.request.Request) -> Any:
        proxies = (
            self._explicit_proxies
            if self._explicit_proxies is not None
            else {k.lower(): v for k, v in urllib.request.getproxies().items()}
        )
        proxy_url = proxies.get("https")
        if not proxy_url:
            return None
        return self.proxy_open(req, proxy_url, "https")

    def proxy_open(
        self,
        req: urllib.request.Request,
        proxy: str,
        type: str,
    ) -> Any:
        origin_pa = _pop_header_ci(req, "Proxy-Authorization")
        if origin_pa is not None:
            req._oase_origin_proxy_auth = origin_pa  # type: ignore[attr-defined]
        try:
            return super().proxy_open(req, proxy, type)
        finally:
            if not getattr(req, "_tunnel_host", None):
                stashed = getattr(req, "_oase_origin_proxy_auth", None)
                if stashed is not None:
                    req.add_header("Proxy-Authorization", stashed)
                    delattr(req, "_oase_origin_proxy_auth")


class _IapSafeHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler that attaches origin IAP Proxy-Authorization strictly inside TLS."""

    def https_open(self, req: urllib.request.Request) -> Any:
        origin_pa: str | None = getattr(req, "_oase_origin_proxy_auth", None)
        if origin_pa is None and getattr(req, "_tunnel_host", None):
            hdr_val = _get_header_ci(req, "Proxy-Authorization")
            if hdr_val is not None and not hdr_val.lower().startswith("basic "):
                origin_pa = _pop_header_ci(req, "Proxy-Authorization")

        if origin_pa is None:
            return super().https_open(req)

        def _conn_factory(host: str, **conn_kwargs: Any) -> http.client.HTTPSConnection:
            return _OriginProxyAuthHTTPSConnection(
                host, origin_proxy_auth=origin_pa, **conn_kwargs
            )

        return self.do_open(_conn_factory, req, context=self._context)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse automatic redirects so Authorization headers are never leaked cross-origin."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    _IapSafeProxyHandler(),
    _IapSafeHTTPSHandler(),
    _NoRedirectHandler(),
)


def _default_https_urlopen(
    req: urllib.request.Request, timeout: float | None = None
) -> Any:
    """Open an HTTPS URL without following redirects or permitting non-HTTPS schemes."""
    parsed = urllib.parse.urlsplit(req.full_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Refusing non-HTTPS Hub URL: {req.full_url!r}")
    return _NO_REDIRECT_OPENER.open(req, timeout=timeout)


def direct_https(
    method: str,
    url: str,
    headers: Mapping[str, str] | None = None,
    data: str | bytes | None = None,
    *,
    timeout: float | None = None,
    policy: _transient.RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    urlopen: Urlopen = _default_https_urlopen,
    max_bytes: int | None = None,
    allow_non_idempotent_retry: bool = False,
    include_transport_auth: bool = True,
) -> HttpAnswer:
    """Execute one Hub HTTPS request with transient retries (idempotent methods only by default) and bounded reads."""
    t0 = time.monotonic()
    pol = policy or _transient.RetryPolicy.from_env()
    configured_attempts = max(1, int(pol.attempts_per_model))
    is_idempotent = method.upper() in IDEMPOTENT_HTTP_METHODS
    attempts = (
        configured_attempts if (allow_non_idempotent_retry or is_idempotent) else 1
    )
    rnd = rng or random.Random()
    payload = data.encode("utf-8") if isinstance(data, str) else data
    retried: list[str] = []
    last_answer: HttpAnswer | None = None
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        req_headers = dict(headers or {})
        transport_mode = ""
        transport_source = ""
        if include_transport_auth:
            tr = _iap.resolve_transport_for_url(url)
            if tr.active:
                transport_mode = tr.mode
                transport_source = tr.source
                existing_lower = {k.lower() for k in req_headers}
                for hk, hv in tr.headers().items():
                    if hk.lower() not in existing_lower:
                        req_headers[hk] = hv
        req = urllib.request.Request(
            url, data=payload, headers=req_headers, method=method
        )
        hint: float | None = None
        try:
            with urlopen(req, timeout=timeout) as resp:
                body = read_bounded(resp, max_bytes, f"{method} {url}").decode(
                    "utf-8", errors="replace"
                )
                ans = HttpAnswer(
                    int(resp.status),
                    {k.lower(): v for k, v in resp.headers.items()},
                    body,
                    attempt,
                    retried,
                    transport_tier="direct_https",
                    transport_mode=transport_mode,
                    transport_source=transport_source,
                )
                _record_transport_economics(
                    method, url, ans, (time.monotonic() - t0) * 1000.0
                )
                return ans
        except urllib.error.HTTPError as exc:
            try:
                try:
                    body = read_bounded(
                        exc, max_bytes, f"{method} {url} error body"
                    ).decode("utf-8", errors="replace")
                except ResponseTooLarge:
                    raise
                except Exception:
                    body = ""
                hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            last_answer = HttpAnswer(
                int(exc.code),
                hdrs,
                body,
                attempt,
                retried,
                transport_tier="direct_https",
                transport_mode=transport_mode,
                transport_source=transport_source,
            )
            last_exc = None
            if int(exc.code) not in _transient.TRANSIENT_STATUSES:
                _record_transport_economics(
                    method, url, last_answer, (time.monotonic() - t0) * 1000.0
                )
                return last_answer
            hint = _transient.retry_after_s(body, hdrs.get("retry-after"))
            retried.append(f"HTTP {exc.code}")
        except ResponseTooLarge:
            raise
        except (urllib.error.URLError, OSError) as exc:
            last_exc, last_answer = exc, None
            retried.append(
                f"{type(exc).__name__}: {getattr(exc, 'reason', None) or exc}"
            )
        if attempt < attempts:
            sleep(_transient.backoff_wait(attempt, pol, rnd, hint))
    if last_answer is not None:
        last_answer.attempts = attempts
        _record_transport_economics(
            method, url, last_answer, (time.monotonic() - t0) * 1000.0
        )
        return last_answer
    raise HubNetworkError(
        method, url, attempts, last_exc or RuntimeError("no attempt made")
    )


# -- shared WebDAV ETag / SHA-256 disk + LRU cache ---------------------------
_SHARED_DAV_LOCK = threading.Lock()
_SHARED_DAV_LRU: OrderedDict[tuple[str, str], tuple[float, str, dict[str, Any]]] = (
    OrderedDict()
)
SHARED_DAV_LRU_MAXSIZE = 64


def dav_cache_dir(env: Mapping[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    explicit = str(env_map.get("OASE_DAV_CACHE_DIR") or "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    xdg_cache = str(env_map.get("XDG_CACHE_HOME") or "").strip()
    if xdg_cache:
        return os.path.join(os.path.expanduser(xdg_cache), "oase", "dav")
    return os.path.expanduser(os.path.join("~", ".cache", "oase", "dav"))


def dav_cache_paths(
    project_id: str, rel_path: str, env: Mapping[str, str] | None = None
) -> tuple[str, str]:
    key = hashlib.sha256(f"{project_id}\n{rel_path.lstrip('/')}".encode()).hexdigest()[
        :32
    ]
    base = os.path.join(dav_cache_dir(env), key)
    return base + ".json", base + ".body"


def dav_etag_validators(
    project_id: str, rel_path: str, env: Mapping[str, str] | None = None
) -> tuple[dict[str, str], dict[str, Any]]:
    """Return ``(request_headers_dict, cached_meta)`` for a conditional WebDAV GET."""
    meta_file, body_file = dav_cache_paths(project_id, rel_path, env)
    cached_meta: dict[str, Any] = {}
    if os.path.isfile(meta_file) and os.path.isfile(body_file):
        try:
            with open(meta_file, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cached_meta = loaded
        except (OSError, ValueError):
            cached_meta = {}
    validators: dict[str, str] = {}
    if cached_meta.get("etag"):
        validators["If-None-Match"] = str(cached_meta["etag"])
    if cached_meta.get("last_modified"):
        validators["If-Modified-Since"] = str(cached_meta["last_modified"])
    return validators, cached_meta


def dav_etag_load_verified_304(
    project_id: str,
    rel_path: str,
    cached_meta: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the verified on-disk body for a ``304 Not Modified`` response, or ``None``."""
    _, body_file = dav_cache_paths(project_id, rel_path, env)
    try:
        with open(body_file, encoding="utf-8") as fh:
            body = fh.read()
    except OSError:
        return None
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != cached_meta.get("sha256"):
        return None
    return body


def _atomic_write_private_cache_file(target_path: str, text: str) -> None:
    cache_dir = os.path.dirname(target_path)
    os.makedirs(cache_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(cache_dir, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".dav_cache_", dir=cache_dir)
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def dav_etag_store(
    project_id: str,
    rel_path: str,
    body: str,
    *,
    etag: str | None,
    last_modified: str | None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Persist ``body`` and its ``ETag`` / ``Last-Modified`` + SHA-256 to the WebDAV cache."""
    clean_rel = rel_path.lstrip("/")
    now = time.time()
    body_bytes = body.encode("utf-8")
    body_sha256 = hashlib.sha256(body_bytes).hexdigest()
    meta_obj = {"etag": etag, "last_modified": last_modified}
    with _SHARED_DAV_LOCK:
        _SHARED_DAV_LRU[(project_id, clean_rel)] = (now, body_sha256, meta_obj)
        _SHARED_DAV_LRU.move_to_end((project_id, clean_rel))
        while len(_SHARED_DAV_LRU) > SHARED_DAV_LRU_MAXSIZE:
            _SHARED_DAV_LRU.popitem(last=False)

    if not (etag or last_modified):
        return
    meta_file, body_file = dav_cache_paths(project_id, clean_rel, env)
    try:
        meta_json = json.dumps(
            {
                "project_id": project_id,
                "path": clean_rel,
                "etag": etag,
                "last_modified": last_modified,
                "sha256": body_sha256,
                "bytes": len(body_bytes),
                "stored_at": now,
            }
        )
        _atomic_write_private_cache_file(body_file, body)
        _atomic_write_private_cache_file(meta_file, meta_json)
    except OSError:
        pass
