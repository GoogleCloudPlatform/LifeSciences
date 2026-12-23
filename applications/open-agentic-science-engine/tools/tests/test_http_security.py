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

"""Regression tests for http.py security fixes (#213, #214).

#213 — Streaming transport exceptions must be caught by the retry loop
        and wrapped into EndpointUnavailable, not allowed to escape raw.
#214 — Credential redaction must cover URL authority credentials,
        expanded token parameter names, and error response bodies.
"""

from __future__ import annotations

import json
import time
import unittest
from unittest.mock import MagicMock, call, patch
from urllib.parse import quote

from oase.core import http
from oase.core.errors import EndpointError, EndpointUnavailable, SchemaError
from oase.core.http import _sanitize_text, _sanitize_url


class _ChunkedResp:
    """Streaming response fake whose ``.text`` reflects bytes drained so far."""

    def __init__(self, status: int, data: bytes, headers=None, chunk_limit: int = 256):
        self.status_code = status
        self.headers = headers or {}
        self._raw = data
        self._content = b""
        self._chunk_limit = chunk_limit

    @property
    def text(self) -> str:
        return self._content.decode("utf-8", errors="replace")

    def iter_content(self, chunk_size: int = 8192):
        step = min(chunk_size, self._chunk_limit)
        for i in range(0, len(self._raw), step):
            yield self._raw[i : i + step]

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(
    *,
    status_code: int = 200,
    headers: dict | None = None,
    content: bytes = b"",
    chunks: list[bytes] | None = None,
    iter_content_side_effect=None,
):
    """Build a mock ``requests.Response``-like object.

    *iter_content_side_effect* can be set to make ``iter_content`` raise
    after yielding zero or more chunks.
    """
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}

    if iter_content_side_effect is not None:
        resp.iter_content = MagicMock(side_effect=iter_content_side_effect)
    elif chunks is not None:
        resp.iter_content = MagicMock(return_value=iter(chunks))
    else:
        resp.iter_content = MagicMock(
            return_value=iter([content] if content else [b""])
        )

    resp.close = MagicMock()
    resp._content = content
    resp.text = content.decode("utf-8", errors="replace") if content else ""
    return resp


# ===================================================================
# Issue #213 — Streaming exceptions bypass retry logic
# ===================================================================


class TestStreamingRetry(unittest.TestCase):
    """Transport errors during response body streaming must enter the
    retry loop and, when retries are exhausted, raise
    ``EndpointUnavailable`` rather than the raw exception."""

    def setUp(self):
        http._network_forbidden = None

    # ------------------------------------------------------------------
    # 1. ChunkedEncodingError during iter_content retries and wraps
    # ------------------------------------------------------------------
    def test_chunked_encoding_error_retries_and_wraps(self):
        """A ChunkedEncodingError on the first chunk must be retried
        ``max_attempts`` times and then raise EndpointUnavailable."""

        def _exploding_iter(*_a, **_kw):
            yield b"partial"
            raise ConnectionError("connection reset during chunked read")

        call_count = 0

        def _make_exploding_response(*_a, **_kw):
            nonlocal call_count
            call_count += 1
            return _make_response(
                content=b"",
                iter_content_side_effect=_exploding_iter,
            )

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.side_effect = _make_exploding_response
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request(
                    "GET",
                    "https://api.example.com/stream",
                    qps=0,
                    max_attempts=3,
                )

        # All 3 attempts must have been made.
        self.assertEqual(call_count, 3)
        self.assertIn("transport failure", str(ctx.exception))

    # ------------------------------------------------------------------
    # 2. Streaming error on first attempt retries (not immediate abort)
    # ------------------------------------------------------------------
    def test_streaming_error_does_not_abort_immediately(self):
        """If iter_content fails on attempt 1 but succeeds on attempt 2,
        the call must succeed — proving retry logic is engaged."""

        attempt = 0

        def _request_side_effect(*_a, **_kw):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                # First attempt: response OK, but streaming fails.
                def _exploding(*_a2, **_kw2):
                    raise ConnectionError("stream reset")

                return _make_response(
                    iter_content_side_effect=_exploding,
                )
            # Second attempt: normal response.
            return _make_response(content=b"hello")

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.side_effect = _request_side_effect
            result = http.request(
                "GET", "https://api.example.com/data", qps=0, max_attempts=3
            )

        self.assertEqual(result._content, b"hello")
        self.assertEqual(attempt, 2)

    # ------------------------------------------------------------------
    # 3. Response is closed on streaming failure
    # ------------------------------------------------------------------
    def test_response_closed_on_streaming_error(self):
        """When iter_content raises, the response handle must be closed
        to prevent socket leaks."""
        responses = []

        def _request_side_effect(*_a, **_kw):
            def _exploding(*_a2, **_kw2):
                raise OSError("read timeout")

            resp = _make_response(iter_content_side_effect=_exploding)
            responses.append(resp)
            return resp

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.side_effect = _request_side_effect
            with self.assertRaises(EndpointUnavailable):
                http.request("GET", "https://api.example.com/r", qps=0, max_attempts=2)

        # Every failed response must have had .close() called.
        for resp in responses:
            resp.close.assert_called()

    # ------------------------------------------------------------------
    # 4. Streaming error during error-body drain retries
    # ------------------------------------------------------------------
    def test_drain_error_retries(self):
        """If _drain_limited (called for non-200 responses) raises during
        iter_content, the retry loop must catch and retry."""
        call_count = 0

        def _request_side_effect(*_a, **_kw):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:

                def _exploding(*_a2, **_kw2):
                    raise ConnectionError("drain failed")

                return _make_response(
                    status_code=500,
                    iter_content_side_effect=_exploding,
                )
            # Third attempt: clean 200
            return _make_response(content=b"ok")

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.side_effect = _request_side_effect
            result = http.request(
                "GET", "https://api.example.com/r", qps=0, max_attempts=3
            )

        self.assertEqual(result._content, b"ok")
        self.assertEqual(call_count, 3)


# ===================================================================
# Issue #214 — Incomplete credential redaction
# ===================================================================


class TestSanitizeUrl(unittest.TestCase):
    """_sanitize_url must redact URL authority credentials and all
    sensitive query-string parameter names."""

    # ------------------------------------------------------------------
    # 5. URL authority credentials (user:pass@host)
    # ------------------------------------------------------------------
    def test_authority_credentials_redacted(self):
        url = "https://user:password123@api.example.com/data?x=1"
        result = _sanitize_url(url)
        self.assertNotIn("user", result)
        self.assertNotIn("password123", result)
        self.assertIn("api.example.com", result)
        self.assertIn("/data", result)

    # ------------------------------------------------------------------
    # 6. URL authority with only username (no password)
    # ------------------------------------------------------------------
    def test_authority_username_only_redacted(self):
        url = "https://apiuser@api.example.com/v2"
        result = _sanitize_url(url)
        self.assertNotIn("apiuser", result)
        self.assertIn("api.example.com", result)

    # ------------------------------------------------------------------
    # 7. URL authority with port preserved
    # ------------------------------------------------------------------
    def test_authority_port_preserved(self):
        url = "https://user:pass@host.example.com:8443/path"
        result = _sanitize_url(url)
        self.assertNotIn("user", result)
        self.assertNotIn("pass@", result)
        self.assertIn("host.example.com:8443", result)
        self.assertIn("/path", result)

    # ------------------------------------------------------------------
    # 8. access_token parameter redacted
    # ------------------------------------------------------------------
    def test_access_token_redacted(self):
        url = "https://api.example.com/data?access_token=secret_val"
        result = _sanitize_url(url)
        self.assertNotIn("secret_val", result)
        self.assertIn("access_token=<REDACTED>", result)

    # ------------------------------------------------------------------
    # 9. password parameter redacted
    # ------------------------------------------------------------------
    def test_password_param_redacted(self):
        url = "https://example.com/login?password=hunter2&user=bob"
        result = _sanitize_url(url)
        self.assertNotIn("hunter2", result)
        self.assertIn("password=<REDACTED>", result)
        # Non-sensitive param preserved.
        self.assertIn("user=bob", result)

    # ------------------------------------------------------------------
    # 10. api-key (hyphenated) redacted
    # ------------------------------------------------------------------
    def test_api_key_hyphenated_redacted(self):
        url = "https://example.com/api?api-key=k3y_value"
        result = _sanitize_url(url)
        self.assertNotIn("k3y_value", result)
        self.assertIn("api-key=<REDACTED>", result)

    # ------------------------------------------------------------------
    # 11. Multiple sensitive params all redacted
    # ------------------------------------------------------------------
    def test_multiple_sensitive_params(self):
        url = (
            "https://example.com/q"
            "?client_secret=cs1&refresh_token=rt1&session_token=st1"
        )
        result = _sanitize_url(url)
        self.assertNotIn("cs1", result)
        self.assertNotIn("rt1", result)
        self.assertNotIn("st1", result)

    # ------------------------------------------------------------------
    # 12. Original params still redacted (backward compat)
    # ------------------------------------------------------------------
    def test_original_params_still_redacted(self):
        url = "https://example.com/?api_key=ak&apikey=ak2&key=k&token=t&secret=s"
        result = _sanitize_url(url)
        for val in ("ak", "ak2", "k", "t", "s"):
            self.assertNotIn(f"={val}", result)

    # ------------------------------------------------------------------
    # 13. URL without credentials unchanged
    # ------------------------------------------------------------------
    def test_clean_url_unchanged(self):
        url = "https://api.example.com/data?format=json&limit=10"
        self.assertEqual(_sanitize_url(url), url)

    def test_query_subdelimiters_and_oauth_params_redacted(self):
        cleaned = _sanitize_url(
            "https://api.ex.com/x?secret=cs_3,part2;s3's4)&x-api-key=xk1"
            "&x-goog-api-key=xg2&consumer_secret=cs9&keep=ok#frag"
        )
        for leaked in ("cs_3", "part2", "s3", "s4", "xk1", "xg2", "cs9"):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("keep=ok#frag", cleaned)

    def test_authority_at_sign_in_password_redacted(self):
        cleaned = _sanitize_url("https://user:p@ss@host.example:8443/path")
        self.assertEqual(cleaned, "https://host.example:8443/path")

    def test_authority_redacted_for_protocol_relative_ctrl_chars_and_malformed_urls(
        self,
    ):
        cases = [
            (
                "//user:secret@example.com/cb?next=https://other.example",
                "//example.com/cb?next=https://other.example",
            ),
            (
                "//user:secret@example.com/cb?next=https://a@other.example",
                "//example.com/cb?next=https://a@other.example",
            ),
            (
                "https://user:secret\t\t\t\t\t@a.co/path",
                "https://a.co/path",
            ),
            (
                "https://u:p@ss\r\n\r\n\r\n@a.co/path",
                "https://a.co/path",
            ),
            (
                "http:/\n/user:secret@a.co/path",
                "http:/\n/a.co/path",
            ),
            (
                "https://user:p[ass@proxy:8080/path",
                "https://proxy:8080/path",
            ),
            (
                "https://user:secret@evil\uff0ecom/path",
                "https://evil\uff0ecom/path",
            ),
            ("mailto:user@example.com", "mailto:user@example.com"),
            ("/path/to/file@2x.png", "/path/to/file@2x.png"),
        ]
        for raw, expected in cases:
            with self.subTest(url=raw):
                self.assertEqual(_sanitize_url(raw), expected)


class TestSanitizeText(unittest.TestCase):
    """_sanitize_text must redact credentials in free-form error bodies."""

    # ------------------------------------------------------------------
    # 14. Embedded URL with authority creds in error body
    # ------------------------------------------------------------------
    def test_embedded_url_authority_redacted(self):
        body = "Error connecting to https://admin:s3cret@db.internal:5432/main"
        result = _sanitize_text(body)
        self.assertNotIn("admin", result)
        self.assertNotIn("s3cret", result)
        self.assertIn("db.internal:5432", result)

    # ------------------------------------------------------------------
    # 15. Server-echoed token in error body
    # ------------------------------------------------------------------
    def test_server_echoed_token_redacted(self):
        body = '{"error": "invalid request", "url": "https://api.ex.com/x?access_token=LEAKED"}'
        result = _sanitize_text(body)
        self.assertNotIn("LEAKED", result)

    def test_auth_headers_and_json_secrets_redacted(self):
        body = (
            "Authorization: Bearer tok_live_12345 Basic dXNlcjpwYXNz "
            '{"access_token": "tok_json_999", "client_secret":"sec_xyz", '
            '"code": "CLIENT.InvalidAccessToken"} client_secret=form_sec'
        )
        result = _sanitize_text(body)
        for secret in (
            "tok_live_12345",
            "dXNlcjpwYXNz",
            "tok_json_999",
            "sec_xyz",
            "form_sec",
        ):
            self.assertNotIn(secret, result)
        self.assertIn("CLIENT.InvalidAccessToken", result)

    def test_extra_oauth_keys_escaped_json_and_punctuation_redacted(self):
        body = (
            "Authorization: Bearer abc:def "
            '{"client_id": "cid_1", "consumer_key": "ck_2", '
            '"consumer_secret": "cs_3,part2", "accessToken": "at_tok\\"4", '
            '"oauth_token": "ot_5", "authorization": "Bearer nested_6"} '
            '"{\\"access_token\\": \\"escaped_7\\"}" '
            "(Caused by ProxyError: https://puser:ppass@proxy:8080/path?token=q8)"
        )
        result = _sanitize_text(body)
        for secret in (
            "abc:def",
            "cid_1",
            "ck_2",
            "cs_3",
            "part2",
            "at_tok",
            "ot_5",
            "nested_6",
            "escaped_7",
            "puser",
            "ppass",
            "q8",
        ):
            self.assertNotIn(secret, result)
        self.assertIn("proxy:8080/path", result)
        self.assertTrue(result.endswith(")"))

    def test_literal_secret_raw_url_and_json_variants_redacted(self):
        secret = 'sec/val+1=2"q'
        for variant in (secret, quote(secret, safe=""), r"sec/val+1=2\"q"):
            scrubbed = _sanitize_text(f"err {variant} end", secrets=(secret,))
            self.assertNotIn("sec/val", scrubbed)
            self.assertNotIn("sec%2Fval", scrubbed)
            self.assertIn("<REDACTED>", scrubbed)

    def test_overlapping_literal_secrets_and_linear_time_kmp(self):
        self.assertEqual(_sanitize_text("ababa", secrets=("aba",)), "<REDACTED>")
        self.assertEqual(_sanitize_text("aaaaa", secrets=("aaa",)), "<REDACTED>")
        self.assertEqual(
            _sanitize_text("abaxaba", secrets=("aba",)), "<REDACTED>x<REDACTED>"
        )
        self.assertEqual(
            _sanitize_text("abcxabc", secrets=("abc",)), "<REDACTED>x<REDACTED>"
        )
        t0 = time.monotonic()
        scrubbed = _sanitize_text("a" * 65536, secrets=("a" * 8192,))
        self.assertEqual(scrubbed, "<REDACTED>")
        self.assertLess(time.monotonic() - t0, 0.5)

    def test_escaped_json_inner_quote_and_truncated_embedded_json_redacted(self):
        double_encoded = json.dumps(
            {"upstream": json.dumps({"access_token": 'abc"def', "ok": 1})}
        )
        scrubbed = _sanitize_text(double_encoded)
        self.assertNotIn("abc", scrubbed)
        self.assertNotIn("def", scrubbed)
        self.assertIn(r"\"ok\": 1", scrubbed)

        with_backslash = json.dumps(
            {"upstream": json.dumps({"access_token": "abc\\", "ok": 2})}
        )
        scrubbed_bs = _sanitize_text(with_backslash)
        self.assertNotIn("abc", scrubbed_bs)
        self.assertIn(r"\"ok\": 2", scrubbed_bs)

        truncated = '{"upstream": "{\\"access_token\\": \\"SUPERSECRET"}'
        scrubbed_trunc = _sanitize_text(truncated)
        self.assertNotIn("SUPERSECRET", scrubbed_trunc)
        self.assertEqual(
            scrubbed_trunc, '{"upstream": "{\\"access_token\\": \\"<REDACTED>"}'
        )

    def test_escaped_json_and_quoted_regex_linear_time(self):
        for rem in range(4):
            payload = '"{\\"access_token\\": \\"' + ("\\" * (20_000 + rem)) + '"'
            t0 = time.monotonic()
            self.assertIn("<REDACTED>", _sanitize_text(payload))
            self.assertLess(time.monotonic() - t0, 0.5)


class TestErrorBodySanitization(unittest.TestCase):
    """Error response bodies attached to EndpointError/EndpointUnavailable
    must be sanitized before inclusion in exception detail."""

    def setUp(self):
        http._network_forbidden = None

    # ------------------------------------------------------------------
    # 16. Non-retryable error body with credentials is sanitized
    # ------------------------------------------------------------------
    def test_non_retryable_error_body_sanitized(self):
        """When a 403 response body echoes credentials, the detail
        attached to EndpointError must have them redacted."""
        error_body = (
            b'{"error":"bad token","url":"https://x.com/a?access_token=LEAKED"}'
        )
        resp = _make_response(
            status_code=403,
            content=error_body,
        )
        resp.iter_content = MagicMock(return_value=iter([error_body]))
        resp.text = error_body.decode()

        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointError) as ctx:
                http.request("GET", "https://example.com/api", qps=0)

        self.assertNotIn("LEAKED", ctx.exception.detail or "")
        self.assertNotIn("LEAKED", str(ctx.exception))

    # ------------------------------------------------------------------
    # 17. Retryable error body with credentials is sanitized
    # ------------------------------------------------------------------
    def test_retryable_error_body_sanitized(self):
        """When a 503 response body echoes credentials, the detail
        on the final EndpointUnavailable must have them redacted."""
        error_body = b"retry: see https://user:pwd@internal/status"
        resp = _make_response(
            status_code=503,
            content=error_body,
        )
        resp.iter_content = MagicMock(return_value=iter([error_body]))
        resp.text = error_body.decode()

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request("GET", "https://example.com/api", qps=0, max_attempts=1)

        self.assertNotIn("pwd", ctx.exception.detail or "")
        self.assertNotIn("user:", ctx.exception.detail or "")
        self.assertEqual(ctx.exception.status_code, 503)

    def test_secret_across_truncation_boundary_redacted(self):
        prefix = "x" * 490
        error_body = f'{prefix} "access_token": "SUPERSECRETVALUE123456"'.encode()
        resp = _make_response(status_code=403, content=error_body)
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointError) as ctx:
                http.request("GET", "https://example.com/api", qps=0)
        self.assertNotIn("SUPER", ctx.exception.detail or "")

    def test_bare_secret_straddling_500_cutoff_redacted(self):
        secret = "bare_secret_straddle_token"
        body = (("x" * 490) + secret + " end").encode("utf-8")
        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.return_value = _ChunkedResp(500, body)
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request(
                    "GET",
                    "https://example.com/api",
                    qps=0,
                    max_attempts=1,
                    secrets=(secret,),
                )
        self.assertNotIn(secret[:10], ctx.exception.detail or "")

    def test_transport_exception_and_retry_after_sanitized(self):
        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.side_effect = ValueError(
                "InvalidHeader: 'Bearer tok_hdr_secret' via (https://u:p@proxy:8080)"
            )
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request("GET", "https://example.com/api", qps=0, max_attempts=1)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertIsNone(ctx.exception.status_code)
        detail = ctx.exception.detail or ""
        self.assertNotIn("tok_hdr_secret", detail)
        self.assertNotIn("u:p", detail)

        resp = _ChunkedResp(
            503, b"busy", headers={"Retry-After": "10; Bearer leaked_retry_tok"}
        )
        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointUnavailable) as ctx2:
                http.request("GET", "https://example.com/api", qps=0, max_attempts=1)
        self.assertNotIn("leaked_retry_tok", ctx2.exception.remedy or "")

    def test_retry_after_capped_and_non_ascii_fallback(self):
        for header_val, expected_delay in (
            ("999999999", 60.0),
            ("9" * 400, 60.0),
            ("15", 15.0),
            ("\u00b2", 2.0),
            ("a" * 200_000, 2.0),
        ):
            with (
                patch.object(http, "requests") as mock_lib,
                patch("time.sleep") as mock_sleep,
            ):
                mock_lib.request.side_effect = [
                    _make_response(
                        status_code=429,
                        content=b"slow",
                        headers={"Retry-After": header_val},
                    ),
                    _make_response(status_code=429, content=b"slow"),
                ]
                with self.assertRaises(EndpointUnavailable):
                    http.request(
                        "GET", "https://example.com/api", qps=0, max_attempts=2
                    )
            self.assertEqual(mock_sleep.call_args_list, [call(expected_delay)])

    def test_content_length_error_uses_bounded_integer(self):
        resp = _make_response(status_code=200, headers={"Content-Length": "9" * 200})
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointError) as ctx:
                http.request("GET", "https://example.com/api", qps=0)
        self.assertEqual(ctx.exception.detail, f"Content-Length: {'9' * 64}")

    def test_control_chars_stripped_from_error_detail_and_remedy(self):
        secret = "tab\tsec_val"
        payload = f"bad \x1b[31m{secret}\r\n\x00end".encode()
        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.return_value = _ChunkedResp(
                503, payload, headers={"Retry-After": "5\x1b[2J\r\n"}
            )
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request(
                    "GET",
                    "https://example.com/api",
                    qps=0,
                    max_attempts=1,
                    secrets=(secret,),
                )
        for text in (ctx.exception.detail or "", ctx.exception.remedy or ""):
            for ch in ("\x1b", "\r", "\n", "\x00", "sec_val"):
                self.assertNotIn(ch, text)

    def test_whitespace_only_retry_after_uses_generic_remedy(self):
        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            mock_lib.request.return_value = _ChunkedResp(
                503, b"busy", headers={"Retry-After": "\x1b\r\n"}
            )
            with self.assertRaises(EndpointUnavailable) as ctx:
                http.request("GET", "https://example.com/api", qps=0, max_attempts=1)
        remedy = ctx.exception.remedy or ""
        self.assertNotIn("retry after", remedy)
        self.assertIn("retry later", remedy)

    def test_truncated_url_authority_redacted_when_prefix_shrinks(self):
        body = b"\n" * 1979 + b"https://admin:supersecret@proxy:8080"
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = _ChunkedResp(403, body, chunk_limit=10_000)
            with self.assertRaises(EndpointError) as ctx:
                http.request("GET", "https://example.com/api", qps=0)
        detail = ctx.exception.detail or ""
        self.assertNotIn("admin", detail)
        self.assertNotIn("supersecret", detail)
        self.assertIn("https://<REDACTED>", detail)

        padded_body = b"\n" * 2019 + b"https://admin:supersecret@proxy:8080"
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = _ChunkedResp(
                403, padded_body, chunk_limit=10_000
            )
            with self.assertRaises(EndpointError) as ctx2:
                http.request(
                    "GET", "https://example.com/api", qps=0, secrets=("x" * 10,)
                )
        detail2 = ctx2.exception.detail or ""
        self.assertNotIn("admin", detail2)
        self.assertNotIn("supersecret", detail2)

        for raw in (
            "\n" * 4071 + "https://admin:supersecret@proxy:8080",
            "\n" * 4082 + "https://admin:supersecret@proxy:8080",
            "\n" * 4074 + "https://admin:p@ssword@proxy:8080/path",
            "\n" * 4080 + "https://admin:p@ssword@proxy:8080/path",
        ):
            scrubbed = http.scrub_bounded(raw, limit=500)
            for leaked in ("admin", "supersecret", "ssword", "p@"):
                self.assertNotIn(leaked, scrubbed)

        bearer_body = (
            b"Bearer " + b"x" * 1974 + b" https://admin:p@ssword@proxy:8080/path"
        )
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = _ChunkedResp(
                403, bearer_body, chunk_limit=10_000
            )
            with self.assertRaises(EndpointError) as ctx3:
                http.request("GET", "https://example.com/api", qps=0)
        self.assertNotIn("ssword", ctx3.exception.detail or "")
        self.assertIn("https://<REDACTED>", ctx3.exception.detail or "")

    def test_retry_after_remedy_accepts_only_bounded_ascii_integers(self):
        for header, expected_sub, forbidden_sub in (
            ("300", "retry after 300s", "retry later"),
            ("0", "retry after 0s", "retry later"),
            ("Wed, 21 Oct 2026 07:28:00 GMT", "retry later", "GMT"),
            ("10; run rm -rf /", "retry later", "rm -rf"),
            ("9" * 400, "retry later", "retry after"),
        ):
            with (
                self.subTest(header=header[:24]),
                patch.object(http, "requests") as mock_lib,
                patch("time.sleep"),
            ):
                mock_lib.request.return_value = _ChunkedResp(
                    503, b"busy", headers={"Retry-After": header}
                )
                with self.assertRaises(EndpointUnavailable) as ctx:
                    http.request(
                        "GET", "https://example.com/api", qps=0, max_attempts=1
                    )
            remedy = ctx.exception.remedy or ""
            self.assertIn(expected_sub, remedy)
            self.assertNotIn(forbidden_sub, remedy)

    def test_x_prefixed_auth_headers_and_proxy_authorization_redacted(self):
        text = (
            "X-Auth-Token: t1, X-Access-Token=t2, X-Session-Token: t3, "
            "X-Api-Secret=s4, X-Client-Secret: s5, X-Consumer-Key=k6, "
            "X-Consumer-Secret: s7, Proxy-Authorization: Digest_cred8, "
            "page_token=keep_cursor"
        )
        scrubbed = _sanitize_text(text)
        for leaked in ("t1", "t2", "t3", "s4", "s5", "k6", "s7", "Digest_cred8"):
            self.assertNotIn(leaked, scrubbed)
        self.assertIn("page_token=keep_cursor", scrubbed)

        self.assertEqual(
            http.scrub_bounded(
                "\n" * 4071 + "https://example.com/api/v1/extra", limit=500
            ),
            " https://example.com/api/v",
        )
        self.assertEqual(
            http.scrub_bounded("see https://example.com", limit=500),
            "see https://example.com",
        )

    def test_get_json_redacts_secrets_control_chars_and_detaches_raw_cause(self):
        dummy_val = "demo/aaa+aaa"
        raw_body = (
            f"<html><body>Bearer {dummy_val} and api_key=demo_leak "
            f"and {quote(dummy_val, safe='')}</body></html>"
        )

        # Real json.JSONDecodeError: secrets/control chars stripped from URL,
        # and raw unredacted HTML body is NOT retained on __cause__ or __context__.
        resp = _make_response(status_code=200, content=raw_body.encode("utf-8"))
        resp.json.side_effect = lambda: json.loads(raw_body)
        url = (
            f"https://user:pw@example.com/api/{quote(dummy_val, safe='')}"
            f"\r\nX-Injected: bad?custom={dummy_val}"
        )
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp
            with self.assertRaises(EndpointError) as ctx:
                http.get_json(url, qps=0, secrets=(dummy_val,))

        err = ctx.exception
        self.assertIsNone(err.__cause__)
        self.assertIsNone(err.__context__)
        self.assertTrue(err.__suppress_context__)
        combined = f"{err} {err.detail or ''}"
        for leaked in (
            dummy_val,
            quote(dummy_val, safe=""),
            "user:pw",
            "demo_leak",
            "\r",
            "\n",
        ):
            self.assertNotIn(leaked, combined)
        self.assertIn("<REDACTED>", str(err))

        # Noisy ValueError: detail is scrubbed, control-char-free, and bounded.
        noisy_detail = (
            f"bad json: Bearer {dummy_val}\r\n\x1b[31m{dummy_val} "
            f"https://admin:pw@internal.local/x " + ("A" * 2000)
        )
        resp_noisy = _make_response(status_code=200, content=b"not-json")
        resp_noisy.json.side_effect = ValueError(noisy_detail)
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp_noisy
            with self.assertRaises(EndpointError) as ctx_noisy:
                http.get_json(
                    f"https://example.com/v1/{dummy_val}", qps=0, secrets=(dummy_val,)
                )

        err_noisy = ctx_noisy.exception
        self.assertIsNone(err_noisy.__cause__)
        self.assertIsNone(err_noisy.__context__)
        detail = err_noisy.detail or ""
        self.assertEqual(len(detail), http._ERROR_DETAIL_LIMIT)
        self.assertIn("bad json:", detail)
        self.assertIn("<REDACTED>", detail)
        self.assertIn("https://internal.local/x", detail)
        for leaked in (dummy_val, "admin:pw", "\r", "\n", "\x1b"):
            self.assertNotIn(leaked, detail)
        self.assertNotIn(dummy_val, str(err_noisy))

    def test_secrets_normalization_handles_bare_strings_and_iterators(self):
        dummy_val = "demo/aaa+aaa"

        # Bare-string secrets must not split character-by-character in get_json or request.
        for label, call_fn, path_seg, body_prefix in (
            (
                "get_json",
                lambda u: http.get_json(u, qps=0, secrets=dummy_val),
                "status",
                "denied for",
            ),
            (
                "request",
                lambda u: http.request("GET", u, qps=0, secrets=dummy_val),
                "direct",
                "direct denied",
            ),
        ):
            with (
                self.subTest(caller=label),
                patch.object(http, "requests") as mock_lib,
            ):
                mock_lib.request.return_value = _ChunkedResp(
                    403, f"{body_prefix} {dummy_val}".encode()
                )
                with self.assertRaises(EndpointError) as ctx:
                    call_fn(f"https://example.com/{path_seg}/{dummy_val}")
            err = ctx.exception
            self.assertNotIn(dummy_val, str(err))
            self.assertNotIn(dummy_val, err.detail or "")
            self.assertIn(f"https://example.com/{path_seg}/<REDACTED>", str(err))
            self.assertIn(f"{body_prefix} <REDACTED>", err.detail or "")

        # Single-use generator secrets must be materialized once before JSON-parse error handling.
        resp_gen = _make_response(status_code=200, content=b"not-json")
        resp_gen.json.side_effect = ValueError(f"parse failed for {dummy_val}")
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = resp_gen
            with self.assertRaises(EndpointError) as ctx_gen:
                http.get_json(
                    f"https://example.com/gen/{dummy_val}",
                    qps=0,
                    secrets=(s for s in (dummy_val,)),
                )
        err_gen = ctx_gen.exception
        self.assertNotIn(dummy_val, str(err_gen))
        self.assertNotIn(dummy_val, err_gen.detail or "")
        self.assertIn("https://example.com/gen/<REDACTED>", str(err_gen))
        self.assertIn("parse failed for <REDACTED>", err_gen.detail or "")

        # None and empty entries inside valid iterables are ignored cleanly.
        self.assertEqual(
            http._sanitize_url(
                f"https://example.com/{dummy_val}", secrets=(None, "", dummy_val)
            ),
            "https://example.com/<REDACTED>",
        )

    def test_invalid_secrets_types_fail_fast_before_http_call(self):
        dummy_val = "demo/aaa+aaa"
        for case_name, bad_secrets in (
            ("empty_dict", {}),
            ("non_empty_dict", {"api_key": dummy_val}),
            ("empty_bytes", b""),
            ("non_empty_bytes", b"dummy-bytes"),
            ("bytearray", bytearray(b"buf")),
            ("memoryview", memoryview(b"view")),
            ("tuple_of_bytes", (b"nested-bytes",)),
            ("tuple_of_int", (123,)),
        ):
            with (
                self.subTest(case=case_name),
                patch.object(http, "requests") as mock_lib,
            ):
                with self.assertRaises(TypeError):
                    http.request(
                        "GET",
                        "https://example.com/api",
                        qps=0,
                        secrets=bad_secrets,  # type: ignore[arg-type]
                    )
                with self.assertRaises(TypeError):
                    http.get_json(
                        "https://example.com/api",
                        qps=0,
                        secrets=bad_secrets,  # type: ignore[arg-type]
                    )
                mock_lib.request.assert_not_called()


class TestHttpsUrlAllowlistAndRedirects(unittest.TestCase):
    """validate_https_url() and request(..., allowed_hosts=...) block SSRF and HTTP downgrade."""

    def setUp(self):
        http._network_forbidden = None

    def test_validate_https_url_accepts_allowlisted_host(self):
        allowed = frozenset({"www.ebi.ac.uk"})
        self.assertEqual(
            http.validate_https_url(
                "https://www.ebi.ac.uk/gwas/rest/api/v2/associations",
                allowed_hosts=allowed,
            ),
            "https://www.ebi.ac.uk/gwas/rest/api/v2/associations",
        )
        self.assertEqual(
            http.validate_https_url(
                "HTTPS://WWW.EBI.AC.UK:443/chembl/api/data/molecule.json",
                allowed_hosts=allowed,
            ),
            "HTTPS://WWW.EBI.AC.UK:443/chembl/api/data/molecule.json",
        )

    def test_validate_https_url_rejects_untrusted_schemes_hosts_ports_creds_and_ctrl(
        self,
    ):
        allowed = frozenset({"www.ebi.ac.uk"})
        bad_urls: list[object] = [
            None,
            123,
            "",
            "   ",
            " https://www.ebi.ac.uk/x",
            "http://www.ebi.ac.uk/gwas/rest/api/v2/associations",
            "ftp://www.ebi.ac.uk/file",
            "file:///etc/passwd",
            "//www.ebi.ac.uk/path",
            "https://evil.example/path",
            "https://www.ebi.ac.uk.evil.example/path",
            "https://169.254.169.254/latest/meta-data/",
            "https://user:pass@www.ebi.ac.uk/path",
            "https://user@www.ebi.ac.uk/path",
            "https://www.ebi.ac.uk:8443/path",
            "https://www.ebi.ac.uk:99999/path",
            "https://www.ebi.ac.uk\\@evil.example/path",
            "https://www.ebi.ac.uk/path\r\nX-Injected: 1",
            "https://www.ebi.ac.uk/path with space",
            "https://evil.example[www.ebi.ac.uk]/path",
            "https://evil.example:8443[www.ebi.ac.uk]/path",
            "https://[www.ebi.ac.uk]evil.example:443/path",
            "https://www.ebi.ac.u\u212a/path",
            "https://www.ebi.ac.uk:/path",
            "https://www.ebi.ac.uk:0443/path",
            "https://www.ebi.ac.uk/" + ("a" * 9000),
        ]
        for bad in bad_urls:
            with self.subTest(url=bad):
                with self.assertRaises(SchemaError) as ctx:
                    http.validate_https_url(bad, allowed_hosts=allowed)  # type: ignore[arg-type]
                self.assertNotIn("user:pass", ctx.exception.detail or "")
                self.assertNotIn("\r", ctx.exception.detail or "")
                self.assertNotIn("\n", ctx.exception.detail or "")

    def test_request_follows_allowlisted_redirect_and_blocks_cross_origin_or_http(
        self,
    ):
        allowed = frozenset({"www.ebi.ac.uk"})
        redir = _make_response(
            status_code=302,
            headers={"Location": "/gwas/rest/api/v2/associations?page=1"},
        )
        ok = _make_response(status_code=200, content=b'{"ok": true}')

        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.side_effect = [redir, ok]
            resp = http.request(
                "GET",
                "https://www.ebi.ac.uk/gwas/rest/api/v2/associations",
                qps=0,
                allowed_hosts=allowed,
            )
            self.assertEqual(resp._content, b'{"ok": true}')
            self.assertEqual(mock_lib.request.call_count, 2)
            # Each hop disables automatic redirects in requests.
            for c in mock_lib.request.call_args_list:
                self.assertIs(c.kwargs.get("allow_redirects"), False)
            self.assertEqual(
                mock_lib.request.call_args_list[1].args[1],
                "https://www.ebi.ac.uk/gwas/rest/api/v2/associations?page=1",
            )

        # Cross-origin, HTTP-downgrade, and malformed redirects must raise SchemaError
        # immediately without retrying and close the streamed redirect response cleanly.
        for bad_loc in (
            "https://evil.example/steal",
            "http://www.ebi.ac.uk/downgraded",
            "http://169.254.169.254/latest/meta-data/",
            "//evil.example/proto-rel",
            "///user:demo_pw@evil.example/triple-slash",
            "https://[bad",
            "//[bad",
            "https://www.ebi.ac.uk/tab\tpath",
            "https://www.ebi.ac.uk/nl\npath",
            "https://evil.example[www.ebi.ac.uk]/smuggled",
        ):
            with self.subTest(location=bad_loc), patch.object(http, "requests") as m:
                bad_resp = _make_response(
                    status_code=302, headers={"Location": bad_loc}
                )
                m.request.return_value = bad_resp
                with self.assertRaises(SchemaError):
                    http.request(
                        "GET",
                        "https://www.ebi.ac.uk/start",
                        qps=0,
                        max_attempts=3,
                        allowed_hosts=allowed,
                    )
                # SchemaError must fail immediately on attempt 1 (no retry, no hop).
                self.assertEqual(m.request.call_count, 1)
                bad_resp.close.assert_called_once()

        # Non-GET redirect and >5 redirects must also fail closed with SchemaError.
        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.return_value = _make_response(
                status_code=302, headers={"Location": "/next"}
            )
            with self.assertRaises(SchemaError):
                http.request(
                    "POST",
                    "https://www.ebi.ac.uk/submit",
                    qps=0,
                    allowed_hosts=allowed,
                )
            self.assertEqual(mock_lib.request.call_count, 1)

        with patch.object(http, "requests") as mock_lib:
            mock_lib.request.side_effect = [
                _make_response(status_code=302, headers={"Location": f"/hop/{i}"})
                for i in range(10)
            ]
            with self.assertRaises(SchemaError):
                http.request(
                    "GET",
                    "https://www.ebi.ac.uk/hop/0",
                    qps=0,
                    allowed_hosts=allowed,
                )
            self.assertEqual(
                mock_lib.request.call_count, http._MAX_ALLOWED_REDIRECTS + 1
            )

    def test_allowed_hosts_rejects_bare_strings_and_invalid_collections(self):
        for bad_hosts in (
            "www.ebi.ac.uk",
            b"www.ebi.ac.uk",
            {"www.ebi.ac.uk": True},
            [123],
            42,
        ):
            with self.subTest(allowed_hosts=bad_hosts):
                with self.assertRaises(TypeError):
                    http.validate_https_url(
                        "https://www.ebi.ac.uk/api",
                        allowed_hosts=bad_hosts,  # type: ignore[arg-type]
                    )
                with patch.object(http, "requests") as mock_lib:
                    with self.assertRaises(TypeError):
                        http.request(
                            "GET",
                            "https://www.ebi.ac.uk/api",
                            qps=0,
                            allowed_hosts=bad_hosts,  # type: ignore[arg-type]
                        )
                    mock_lib.request.assert_not_called()

    def test_validate_https_url_and_request_redact_secrets_on_rejection(self):
        dummy_val = "demo/aaa+aaa"
        allowed = frozenset({"www.ebi.ac.uk"})

        # 1. Rejected initial URL (scheme + secret in path/query)
        with patch.object(http, "requests") as mock_lib:
            with self.assertRaises(SchemaError) as ctx_init:
                http.request(
                    "GET",
                    f"http://www.ebi.ac.uk/p/{dummy_val}?custom={dummy_val}",
                    qps=0,
                    secrets=(dummy_val,),
                    allowed_hosts=allowed,
                )
            mock_lib.request.assert_not_called()
        self.assertNotIn(dummy_val, ctx_init.exception.detail or "")
        self.assertIn("<REDACTED>", ctx_init.exception.detail or "")

        # 2. Malformed port ValueError containing secret
        with self.assertRaises(SchemaError) as ctx_port:
            http.validate_https_url(
                f"https://www.ebi.ac.uk:{dummy_val}/path",
                allowed_hosts=allowed,
                secrets=(dummy_val,),
            )
        self.assertNotIn(dummy_val, ctx_port.exception.detail or "")
        self.assertIn("<REDACTED>", ctx_port.exception.detail or "")

        # 3. Rejected redirect Location carrying secret
        with patch.object(http, "requests") as mock_lib:
            redir = _make_response(
                status_code=302,
                headers={"Location": f"https://evil.example/leak/{dummy_val}"},
            )
            mock_lib.request.return_value = redir
            with self.assertRaises(SchemaError) as ctx_redir:
                http.request(
                    "GET",
                    "https://www.ebi.ac.uk/start",
                    qps=0,
                    secrets=(dummy_val,),
                    allowed_hosts=allowed,
                )
            redir.close.assert_called_once()
        self.assertNotIn(dummy_val, ctx_redir.exception.detail or "")

        # 4. Non-HTTP(S) schemes, protocol-relative URLs, multi-slash authority
        # prefixes, and userinfo with spaces/quotes must strip credentials.
        for bad_cred_url in (
            "ftp://user:demo_pw@www.ebi.ac.uk/file",
            "//user:demo_pw@www.ebi.ac.uk/path",
            "/\\user:demo_pw@www.ebi.ac.uk/path",
            "http:///user:demo_pw@www.ebi.ac.uk/path",
            "http:/user:demo_pw@www.ebi.ac.uk/path",
            "https:\\user:demo_pw@www.ebi.ac.uk/path",
            "http:user:demo_pw@www.ebi.ac.uk/path",
            "///user:demo_pw@www.ebi.ac.uk/path",
            "/\\/user:demo_pw@www.ebi.ac.uk/path",
            "https://\t/user:demo_pw@www.ebi.ac.uk/path",
            "https://user:my demo_pw@www.ebi.ac.uk/path",
            'https://user:p"demo_pw@www.ebi.ac.uk/path',
            "data:text/plain,demo_pw",
        ):
            with self.subTest(url=bad_cred_url):
                with self.assertRaises(SchemaError) as ctx_cred:
                    http.validate_https_url(bad_cred_url, allowed_hosts=allowed)
                detail = ctx_cred.exception.detail or ""
                self.assertNotIn("demo_pw", detail)
                self.assertNotIn("user:", detail)

        # 5. Uppercase secrets echoed in a rejected DNS hostname (any case) must be redacted.
        mixed_secret = "DemoSecretToken"
        for host_case in (
            f"https://{mixed_secret}.evil.example/path",
            f"https://{mixed_secret.upper()}.evil.example/path",
            f"https://{mixed_secret.lower()}.evil.example/path",
        ):
            with self.subTest(host_case=host_case):
                with self.assertRaises(SchemaError) as ctx_host:
                    http.validate_https_url(
                        host_case,
                        allowed_hosts=allowed,
                        secrets=(mixed_secret,),
                    )
                detail = ctx_host.exception.detail or ""
                self.assertNotIn(mixed_secret.lower(), detail.lower())
                self.assertIn("<REDACTED>", detail)

    def test_redirect_drops_params_and_strips_cross_host_auth_and_preserves_retry_kwargs(
        self,
    ):
        allowed = frozenset({"a.ebi.ac.uk", "b.ebi.ac.uk"})
        redir_cross = _make_response(
            status_code=302,
            headers={"Location": "https://b.ebi.ac.uk/target?page=2"},
        )
        ok = _make_response(status_code=200, content=b'{"done": true}')

        with patch.object(http, "requests") as mock_lib, patch("time.sleep"):
            # Attempt 1: redirects cross-host, then hop 2 fails with 503.
            # Attempt 2: starts fresh with original params/headers/auth, then succeeds.
            hop2_503 = _make_response(status_code=503, content=b"busy")
            mock_lib.request.side_effect = [redir_cross, hop2_503, ok]
            resp = http.request(
                "GET",
                "https://a.ebi.ac.uk/start",
                qps=0,
                max_attempts=2,
                allowed_hosts=allowed,
                params={"api_key": "demo_key"},
                auth=("user", "demo_pw"),
                cookies={"sid": "demo_cookie"},
                cert=("/tmp/client.pem", "/tmp/client.key"),
                headers={
                    "Accept": "application/json",
                    "Authorization": "Bearer demo_hdr",
                    "X-API-Key": "demo_xkey",
                    "X-Api-Secret": "demo_apisec",
                    "X-Client-Secret": "demo_clisec",
                    "X-Token": "demo_xtok",
                    "X-Amz-Security-Token": "demo_amz",
                    "X-Vault-Token": "demo_vault",
                    "Private-Token": "demo_priv",
                    "X-XSRF-Token": "demo_xsrf",
                    "Host": "a.ebi.ac.uk",
                    "Cookie": "sid=demo_c",
                },
            )
            self.assertEqual(resp._content, b'{"done": true}')
            self.assertEqual(mock_lib.request.call_count, 3)

            call1_kw = mock_lib.request.call_args_list[0].kwargs
            call2_kw = mock_lib.request.call_args_list[1].kwargs
            call3_kw = mock_lib.request.call_args_list[2].kwargs

            # Hop 1 had original params/auth/cookies/cert/headers.
            self.assertEqual(call1_kw["params"], {"api_key": "demo_key"})
            self.assertEqual(call1_kw["auth"], ("user", "demo_pw"))
            self.assertEqual(call1_kw["cert"], ("/tmp/client.pem", "/tmp/client.key"))
            self.assertIn("Authorization", call1_kw["headers"])

            # Cross-host hop 2 dropped params/auth/cookies/cert and all non-allowlisted
            # headers, while keeping Accept and User-Agent.
            self.assertNotIn("params", call2_kw)
            self.assertNotIn("auth", call2_kw)
            self.assertNotIn("cookies", call2_kw)
            self.assertNotIn("cert", call2_kw)
            for stripped_hdr in (
                "Authorization",
                "X-API-Key",
                "X-Api-Secret",
                "X-Client-Secret",
                "X-Token",
                "X-Amz-Security-Token",
                "X-Vault-Token",
                "Private-Token",
                "X-XSRF-Token",
                "Host",
                "Cookie",
            ):
                self.assertNotIn(stripped_hdr, call2_kw["headers"])
            self.assertEqual(call2_kw["headers"].get("Accept"), "application/json")
            self.assertIn("User-Agent", call2_kw["headers"])

            # Retry attempt 2 restored original params/auth/cookies/cert/headers.
            self.assertEqual(call3_kw["params"], {"api_key": "demo_key"})
            self.assertEqual(call3_kw["auth"], ("user", "demo_pw"))
            self.assertEqual(call3_kw["cookies"], {"sid": "demo_cookie"})
            self.assertEqual(call3_kw["cert"], ("/tmp/client.pem", "/tmp/client.key"))
            self.assertEqual(
                call3_kw["headers"].get("Authorization"), "Bearer demo_hdr"
            )


if __name__ == "__main__":
    unittest.main()
