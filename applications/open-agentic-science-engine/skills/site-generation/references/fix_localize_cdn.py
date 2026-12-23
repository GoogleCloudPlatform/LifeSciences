#!/usr/bin/env python3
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

"""
Post-build fix: localize CDN resources for offline use.

Downloads external CSS and JS assets referenced by <link> and <script> tags
in the built site, stores them in a ``vendor/`` directory, and rewrites HTML
references to use local paths.  Handles transitive references such as
Google Fonts CSS that pulls ``.woff2`` files from ``fonts.gstatic.com``.

Run after ``oase site build`` and before verification::

    oase site build
    python3 fix_localize_cdn.py _site/
    # verify and serve

Idempotent: skips resources that have already been downloaded.  Re-running
after a rebuild is safe and will only download newly-added CDN references.

Follows the post-build fix pattern from ``references/postbuild-template.py``.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

# ---------------------------------------------------------------------------
# Configuration — CDN domains to localize
# ---------------------------------------------------------------------------

CDN_DOMAINS: set[str] = {
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "cdn.jsdelivr.net",
}

# Google Fonts CSS expects a browser User-Agent to serve woff2.
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_MAX_ASSET_BYTES = 20 * 1024 * 1024  # 20 MiB per localized CDN asset
_MAX_URL_LENGTH = 8192
_DOWNLOAD_CHUNK_BYTES = 65536
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_FORBIDDEN_URL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\s\\]")
_LOG_AUTH_PREFIX_RE = re.compile(
    r"\A[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.\t\r\n-]*:[\t\r\n]*[/\\](?:[\t\r\n]*[/\\])+|[/\\](?:[\t\r\n]*[/\\])+)"
)
_LOG_OPAQUE_SCHEME_RE = re.compile(r"\A[\x00-\x20]*([A-Za-z][A-Za-z0-9+.\t\r\n-]*):")
_LOG_EMBEDDED_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
_SAFE_REDIRECT_HEADERS = frozenset(
    {"user-agent", "accept", "accept-encoding", "accept-language"}
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_display(text: str, limit: int = 200) -> str:
    """Strip control characters and bound untrusted strings before logging."""
    return _CONTROL_RE.sub(" ", text)[:limit]


def _sanitize_url_for_log(url: str, limit: int = 200) -> str:
    """Strip authority credentials, query strings, fragments, and control chars for logs."""
    text = str(url)
    truncated = len(text) > 4096
    raw = text[:4096]
    # Strip query parameters and fragments so tokens/keys are never logged.
    cut = min(
        (i for ch in "?#" if (i := raw.find(ch)) != -1),
        default=len(raw),
    )
    raw = raw[:cut]
    prefix = _LOG_AUTH_PREFIX_RE.match(raw)
    if prefix is not None:
        auth_start = prefix.end()
        slash_idx = raw.find("/", auth_start)
        if slash_idx == -1 and truncated:
            raw = f"{raw[:auth_start]}<REDACTED>"
        else:
            auth_end = len(raw) if slash_idx == -1 else slash_idx
            at = raw.rfind("@", auth_start, auth_end)
            if at != -1:
                raw = raw[:auth_start] + raw[at + 1 :]
    else:
        opaque = _LOG_OPAQUE_SCHEME_RE.match(raw)
        if opaque is not None:
            raw = f"{opaque.group(1)}:<REDACTED>"
    return _safe_display(raw, limit=limit)


def _sanitize_text_for_log(text: str, limit: int = 200) -> str:
    """Sanitize embedded URLs, query parameters, and control characters in log text."""
    cleaned = _LOG_EMBEDDED_URL_RE.sub(
        lambda m: _sanitize_url_for_log(m.group(0), limit=limit), str(text)[:4096]
    )
    return _safe_display(cleaned, limit=limit)


def _is_link_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or a Windows NTFS junction."""
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    return bool(callable(is_junc) and is_junc())


def _split_vendor_anchor(path: Path) -> tuple[Path, tuple[str, ...]] | None:
    """Split *path* at its outermost ``vendor/<cdn_domain>`` pair into ``(anchor, rel_parts)``."""
    parts = path.parts
    for idx in range(len(parts) - 1):
        if parts[idx] == "vendor" and parts[idx + 1] in CDN_DOMAINS:
            anchor = Path(*parts[:idx]) if idx > 0 else Path(".")
            return anchor, parts[idx:]
    return None


def _resolve_confinement_root(dest: Path, site_dir: Path | None) -> Path | None:
    """Return the trusted confinement root for *dest*, or None if it cannot be verified."""
    if site_dir is not None:
        return site_dir
    anchored = _split_vendor_anchor(dest.parent)
    if anchored is None:
        return None
    anchor = anchored[0]
    if _is_link_or_junction(anchor) or not anchor.is_dir():
        return None
    return anchor


def _has_lexical_escape(dest: Path, root: Path) -> bool:
    """Return True if *dest* lacks a filename, traverses ``..`` beneath *root*, or leaves *root*."""
    if not dest.name:
        return True
    try:
        rel = dest.relative_to(root)
    except ValueError:
        return True
    return not rel.parts or ".." in rel.parts


def _has_link_or_junction_component(dest: Path, root: Path) -> bool:
    """Return True if *dest* escapes *root* or traverses a symlink/junction under *root*."""
    if (
        _has_lexical_escape(dest, root)
        or _is_link_or_junction(root)
        or _is_link_or_junction(dest)
    ):
        return True
    cur = root
    for part in dest.relative_to(root).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            return True
    try:
        if not dest.resolve().is_relative_to(root.resolve()):
            return True
    except (OSError, RuntimeError, ValueError):
        return True
    return False


_POSIX_DIR_FD_SUPPORTED = (
    os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    # os.replace delegates to renameat(2) like os.rename; CPython lists os.rename
    # in os.supports_dir_fd rather than os.replace.
    and (os.replace in os.supports_dir_fd or os.rename in os.supports_dir_fd)
    and os.unlink in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "fchmod")
)


def _open_confined_parent_fd(dest: Path, root: Path, *, create_root: bool) -> int:
    """Walk and create intermediate directories under *root* via O_NOFOLLOW."""
    rel_dirs = dest.parent.relative_to(root).parts
    if create_root:
        root.mkdir(parents=True, exist_ok=True)
    o_root = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    cur_fd = os.open(str(root), o_root)
    try:
        for part in rel_dirs:
            if not part or part in (".", ".."):
                raise OSError(errno.EINVAL, "Invalid directory component", part)
            try:
                next_fd = os.open(part, o_root, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, o_root, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _is_valid_raw_url(url: object) -> bool:
    """Return True if *url* is a bounded non-empty string with no whitespace, controls, or '\\'."""
    return (
        isinstance(url, str)
        and bool(url)
        and len(url) <= _MAX_URL_LENGTH
        and not _FORBIDDEN_URL_CHARS_RE.search(url)
    )


def _is_cdn_url(url: str) -> bool:
    """Return True if *url* is a valid ``https://`` URL on an allowlisted CDN domain."""
    if not _is_valid_raw_url(url):
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and host in CDN_DOMAINS
        and parsed.netloc.isascii()
        and parsed.netloc.lower() in (host, f"{host}:443")
    )


def _close_quietly(fp: object) -> None:
    close = getattr(fp, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _extract_redirect_location(headers: object) -> object:
    if headers is not None and hasattr(headers, "items"):
        for target_name in ("location", "uri"):
            for key, value in headers.items():
                if str(key).lower() == target_name:
                    return value
    return None


class _AllowlistedHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop against HTTPS + CDN_DOMAINS without unbounded reads."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        method = req.get_method()
        if method not in ("GET", "HEAD") or code not in (301, 302, 303, 307, 308):
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Blocked HTTP {code} redirect for method {_safe_display(str(method), limit=32)}"
            )
        if not _is_valid_raw_url(newurl) or newurl.startswith("///"):
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Blocked malformed redirect URL: {_sanitize_url_for_log(str(newurl))}"
            )
        try:
            resolved = urljoin(req.full_url, newurl)
        except ValueError as exc:
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Blocked malformed redirect URL: {_sanitize_url_for_log(newurl)} "
                f"({_sanitize_text_for_log(str(exc))})"
            ) from None
        if not _is_cdn_url(resolved):
            _close_quietly(fp)
            raise urllib.error.URLError(
                "Blocked redirect to non-HTTPS or non-allowlisted host: "
                f"{_sanitize_url_for_log(resolved)}"
            )
        safe_headers = {
            k: v for k, v in req.headers.items() if k.lower() in _SAFE_REDIRECT_HEADERS
        }
        return urllib.request.Request(
            resolved,
            method="HEAD" if method == "HEAD" else "GET",
            headers=safe_headers,
            origin_req_host=req.origin_req_host,
            unverifiable=True,
        )

    def http_error_302(self, req, fp, code, msg, headers):
        raw_location = _extract_redirect_location(headers)
        if raw_location is None:
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Blocked HTTP {code} redirect without Location header"
            )
        new = self.redirect_request(req, fp, code, msg, headers, raw_location)
        if new is None:
            _close_quietly(fp)
            return None
        hops = getattr(req, "_oase_redirect_hops", 0) + 1
        visited = dict(getattr(req, "redirect_dict", {}))
        if (
            hops > self.max_redirections
            or visited.get(new.full_url, 0) >= self.max_repeats
        ):
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Blocked redirect loop or exceeded max redirections ({self.max_redirections})"
            )
        visited[new.full_url] = visited.get(new.full_url, 0) + 1
        new.redirect_dict = visited  # type: ignore[attr-defined]
        new._oase_redirect_hops = hops  # type: ignore[attr-defined]
        # Close the 3xx response directly without calling an unbounded fp.read().
        _close_quietly(fp)
        timeout = getattr(req, "timeout", None)
        if timeout is None:
            return self.parent.open(new)
        return self.parent.open(new, timeout=timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_cdn_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_AllowlistedHTTPSRedirectHandler())


def _url_to_vendor_path(url: str) -> str:
    """Map a CDN URL to a deterministic relative path under ``vendor/``.

    Strategy: ``vendor/<domain>/<url-path-without-leading-slash>``.
    Query strings are hashed and appended to avoid collisions while
    keeping the directory structure readable.

    Examples
    --------
    >>> _url_to_vendor_path("https://cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol-min.js")
    'vendor/cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol-min.js'
    >>> _url_to_vendor_path("https://fonts.googleapis.com/css2?family=Roboto")
    'vendor/fonts.googleapis.com/css2_q_<hash>'
    """
    parsed = urlparse(url)
    domain = parsed.hostname or "unknown"
    # Sanitize domain to prevent traversal via crafted hostnames.
    domain = re.sub(r"[^a-zA-Z0-9._-]", "_", domain)
    path = parsed.path.lstrip("/")
    # Remove ".." segments to prevent directory traversal.
    segments = [s for s in path.split("/") if s and s != ".."]
    path = "/".join(segments)

    if parsed.query:
        qhash = hashlib.sha256(parsed.query.encode()).hexdigest()[:12]
        # Append a query-hash suffix so different query variants stay unique.
        path = f"{path}_q_{qhash}"

    return f"vendor/{domain}/{path}"


def _open_temp_in_dir_fd(parent_fd: int) -> tuple[int, str]:
    """Create a unique temporary file inside *parent_fd* with ``O_EXCL | O_NOFOLLOW``."""
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for _ in range(16):
        candidate = f".cdn_{secrets.token_hex(8)}"
        try:
            return os.open(candidate, open_flags, 0o644, dir_fd=parent_fd), candidate
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "Unable to allocate temp file")


def _stream_bounded_to_fd(
    resp,
    fd: int,
    max_bytes: int,
    url: str,
    *,
    fchmod_mode: int | None = None,
) -> bool:
    """Stream *resp* into *fd* up to *max_bytes*; returns False if limit exceeded."""
    total = 0
    with os.fdopen(fd, "wb") as out_fh:
        while True:
            chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                print(
                    f"  WARNING: asset {_sanitize_url_for_log(url)} "
                    f"exceeded max size ({max_bytes} bytes)"
                )
                return False
            out_fh.write(chunk)
        if fchmod_mode is not None:
            os.fchmod(out_fh.fileno(), fchmod_mode)
    return True


def _download(
    url: str,
    dest: Path,
    *,
    max_bytes: int = _MAX_ASSET_BYTES,
    site_dir: Path | None = None,
) -> bool:
    """Download *url* to *dest* over HTTPS with validated redirects and size cap."""
    if not _is_cdn_url(url):
        print(
            "  WARNING: refusing non-HTTPS or non-allowlisted URL: "
            f"{_sanitize_url_for_log(url)}"
        )
        return False
    root = _resolve_confinement_root(dest, site_dir)
    if root is None:
        print(
            "  WARNING: refusing unanchored or unsafe destination path: "
            f"{_safe_display(str(dest))}"
        )
        return False
    if _POSIX_DIR_FD_SUPPORTED:
        if _has_lexical_escape(dest, root):
            print(
                "  WARNING: refusing escaping destination path: "
                f"{_safe_display(str(dest))}"
            )
            return False
    elif _has_link_or_junction_component(dest, root):
        print(
            "  WARNING: refusing to write through symlink, junction, or escaping path: "
            f"{_safe_display(str(dest))}"
        )
        return False

    parent_fd: int | None = None
    tmp_name: str | None = None
    tmp_path: str | None = None
    try:
        if _POSIX_DIR_FD_SUPPORTED:
            parent_fd = _open_confined_parent_fd(
                dest, root, create_root=site_dir is not None
            )
            try:
                st = os.stat(dest.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st is not None:
                if not stat.S_ISREG(st.st_mode):
                    print(
                        "  WARNING: refusing non-regular destination path: "
                        f"{_safe_display(str(dest))}"
                    )
                    return False
                if st.st_size > 0:
                    return True  # already downloaded — idempotent skip
        else:
            if dest.exists():
                if not dest.is_file():
                    print(
                        "  WARNING: refusing non-regular destination path: "
                        f"{_safe_display(str(dest))}"
                    )
                    return False
                if dest.stat().st_size > 0:
                    return True  # already downloaded — idempotent skip
            dest.parent.mkdir(parents=True, exist_ok=True)
            if _has_link_or_junction_component(dest, root) or not dest.parent.is_dir():
                print(
                    "  WARNING: refusing to write through unsafe parent directory: "
                    f"{_safe_display(str(dest.parent))}"
                )
                return False

        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        opener = _build_cdn_opener()
        with opener.open(req, timeout=30) as resp:
            final_url = resp.geturl()
            if not _is_cdn_url(final_url):
                print(
                    "  WARNING: refusing response from non-allowlisted URL: "
                    f"{_sanitize_url_for_log(str(final_url))}"
                )
                return False
            content_length = resp.headers.get("Content-Length")
            if content_length is not None:
                try:
                    if int(content_length) > max_bytes:
                        print(
                            f"  WARNING: asset {_sanitize_url_for_log(url)} "
                            f"exceeds max size ({max_bytes} bytes)"
                        )
                        return False
                except ValueError:
                    pass

            if parent_fd is not None:
                fd, tmp_name = _open_temp_in_dir_fd(parent_fd)
                if not _stream_bounded_to_fd(
                    resp, fd, max_bytes, url, fchmod_mode=0o644
                ):
                    return False
                os.replace(
                    tmp_name, dest.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd
                )
                tmp_name = None
            else:
                if _has_link_or_junction_component(dest, root):
                    print(
                        "  WARNING: destination became unsafe before write: "
                        f"{_safe_display(str(dest))}"
                    )
                    return False
                fd, tmp_path = tempfile.mkstemp(prefix=".cdn_", dir=str(dest.parent))
                if not _stream_bounded_to_fd(resp, fd, max_bytes, url):
                    return False
                if _has_link_or_junction_component(dest, root):
                    print(
                        "  WARNING: destination became unsafe before commit: "
                        f"{_safe_display(str(dest))}"
                    )
                    return False
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, dest)
                tmp_path = None
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        TimeoutError,
        ValueError,
    ) as exc:
        print(
            f"  WARNING: failed to download {_sanitize_url_for_log(url)}: "
            f"{_sanitize_text_for_log(str(exc))}"
        )
        return False
    finally:
        if tmp_name is not None and parent_fd is not None:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if parent_fd is not None:
            os.close(parent_fd)
    return True


def _relative_path(from_file: Path, to_file: Path) -> str:
    """Compute a relative path from *from_file* to *to_file*.

    Both paths must be relative to the same site root.
    """
    try:
        return str(to_file.relative_to(from_file.parent))
    except ValueError:
        # Different subtrees — walk via common ancestor.
        from os.path import relpath

        return relpath(to_file, from_file.parent)


# ---------------------------------------------------------------------------
# CSS transitive reference handling
# ---------------------------------------------------------------------------

_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(https?://[^)'"]+)\1\s*\)""")


def _localize_css_urls(
    css_text: str,
    css_vendor_path: Path,
    site_dir: Path,
    manifest: dict[str, str],
) -> str:
    """Download resources referenced by ``url()`` in CSS and rewrite paths.

    Handles transitive references such as ``.woff2`` files loaded by
    Google Fonts CSS.
    """

    def _replace_url(m: re.Match) -> str:
        quote = m.group(1)
        url = m.group(2)
        if not _is_cdn_url(url):
            return m.group(0)

        rel_vendor = _url_to_vendor_path(url)
        dest = site_dir / rel_vendor
        # Verify the destination stays within site_dir.
        resolved_dest = dest.resolve()
        if not resolved_dest.is_relative_to(site_dir.resolve()):
            return m.group(0)  # skip — path escapes site_dir
        if _download(url, dest, site_dir=site_dir):
            manifest[url] = rel_vendor
            # Relative path from the CSS file to the downloaded resource.
            local_rel = _relative_path(css_vendor_path, dest)
            return f"url({quote}{local_rel}{quote})"
        # Download failed — leave the original URL so the page still works
        # online even if offline is broken for this resource.
        return m.group(0)

    return _CSS_URL_RE.sub(_replace_url, css_text)


# ---------------------------------------------------------------------------
# HTML scanning and rewriting
# ---------------------------------------------------------------------------

# Matches <link ... href="https://..."> and <script ... src="https://...">.
_LINK_RE = re.compile(
    r"""(<link\b[^>]*\bhref\s*=\s*["'])(https?://[^"']+)(["'][^>]*>)""",
    re.IGNORECASE,
)
_SCRIPT_RE = re.compile(
    r"""(<script\b[^>]*\bsrc\s*=\s*["'])(https?://[^"']+)(["'][^>]*>)""",
    re.IGNORECASE,
)


def _localize_html(
    html_file: Path,
    site_dir: Path,
    manifest: dict[str, str],
) -> int:
    """Localize CDN references in a single HTML file.

    Returns the number of references rewritten.
    """
    text = html_file.read_text(encoding="utf-8")
    rewritten = 0

    def _rewrite_tag(m: re.Match) -> str:
        nonlocal rewritten
        prefix = m.group(1)
        url = m.group(2)
        suffix = m.group(3)

        if not _is_cdn_url(url):
            return m.group(0)

        rel_vendor = _url_to_vendor_path(url)
        dest = site_dir / rel_vendor
        # Verify the destination stays within site_dir.
        resolved_dest = dest.resolve()
        if not resolved_dest.is_relative_to(site_dir.resolve()):
            return m.group(0)  # skip — path escapes site_dir
        if not _download(url, dest, site_dir=site_dir):
            return m.group(0)  # keep original on failure

        manifest[url] = rel_vendor

        # If this is a CSS file, handle transitive url() references.
        if dest.suffix == ".css" or url.endswith(".css") or "css" in url:
            try:
                css_text = dest.read_text(encoding="utf-8")
                new_css = _localize_css_urls(css_text, dest, site_dir, manifest)
                if new_css != css_text:
                    dest.write_text(new_css, encoding="utf-8")
            except (UnicodeDecodeError, OSError) as exc:
                print(f"  WARNING: could not process CSS in {dest}: {exc}")

        local_rel = _relative_path(html_file, dest)
        rewritten += 1
        return f"{prefix}{local_rel}{suffix}"

    text = _LINK_RE.sub(_rewrite_tag, text)
    text = _SCRIPT_RE.sub(_rewrite_tag, text)

    if rewritten > 0:
        html_file.write_text(text, encoding="utf-8")

    return rewritten


# ---------------------------------------------------------------------------
# Public entry point (follows postbuild-template pattern)
# ---------------------------------------------------------------------------


def fix_localize_cdn(site_dir: Path) -> str:
    """Localize CDN resources in the built site.

    Scans all HTML files for external ``<link>`` and ``<script>`` references
    to known CDN domains, downloads them to ``vendor/``, and rewrites HTML
    tags to use local paths.

    Detection guard: skips if no CDN references are found in any HTML file.
    """
    manifest_path = site_dir / "vendor" / "manifest.json"

    # Load existing manifest for idempotency.
    manifest: dict[str, str] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            manifest = {}

    html_files = list(site_dir.rglob("*.html"))
    if not html_files:
        return "skipped — no HTML files found"

    # Detection guard: check whether any CDN references exist.
    has_cdn = False
    for html_file in html_files:
        text = html_file.read_text(encoding="utf-8")
        for pattern in (_LINK_RE, _SCRIPT_RE):
            for m in pattern.finditer(text):
                if _is_cdn_url(m.group(2)):
                    has_cdn = True
                    break
            if has_cdn:
                break
        if has_cdn:
            break

    if not has_cdn:
        return "skipped — no CDN references found"

    total_rewritten = 0
    files_changed = 0
    for html_file in html_files:
        count = _localize_html(html_file, site_dir, manifest)
        if count > 0:
            total_rewritten += count
            files_changed += 1

    # Write manifest.
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    if total_rewritten == 0:
        return "skipped — CDN references found but all downloads failed"
    return (
        f"applied — localized {total_rewritten} reference(s) "
        f"in {files_changed} file(s), manifest at vendor/manifest.json"
    )


# ---------------------------------------------------------------------------
# Standalone runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python3 fix_localize_cdn.py <site-dir>")
        sys.exit(2)

    site_path = Path(sys.argv[1])
    if not site_path.is_dir():
        print(f"Error: {site_path} is not a directory")
        sys.exit(2)

    print(f"fix_localize_cdn: processing {site_path}")
    result = fix_localize_cdn(site_path)
    print(f"  {result}")

    if result.startswith("error"):
        sys.exit(1)
