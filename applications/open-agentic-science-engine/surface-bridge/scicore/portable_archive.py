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

"""Portable campaign, skill, and audit-log archive exporter & verifier.

Implements the vendor-neutral `oase.portable-archive.v1` contract (GitHub #347):
- Exports campaign artifacts, open Agent Skills (`SKILL.md` + manifests/scripts),
  and audit/evidence/economics records into a deterministic, self-verifying
  `.tar.gz` archive (or directory with `--format dir`) with zero vendor lock-in.
- Enforces a fail-closed secret & private-hostname scanner on both export and
  verification; any match aborts with `SecretDetectedError` (exit code 2) without
  writing a partial archive and without ever printing raw secret values.
- Enforces strict path-traversal, symlink, manifest-integrity, per-file SHA-256,
  and unlisted-file tamper checks during `--verify-archive`.

Engineering Integrity Guarantees:
- Stdlib-only (`packages/scicore` zero-third-party-dependency contract).
- Capability state: `LOCAL_DETERMINISTIC` (no network, no cloud SDK required).
- Always refers to `oase` (lowercase) and `Gemini` in generated documentation.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

PORTABLE_ARCHIVE_SCHEMA = "oase.portable-archive.v1"
VERIFICATION_REPORT_SCHEMA = "oase.portable-archive-verification.v1"
MANIFEST_FILENAME = "ARCHIVE_MANIFEST.json"
README_FILENAME = "README.md"
CAPABILITY_LOCAL_DETERMINISTIC = "LOCAL_DETERMINISTIC"

STATUS_EXPORTED = "EXPORTED"
STATUS_VERIFIED = "VERIFIED"
STATUS_FAILED = "FAILED"

EXIT_OK = 0
EXIT_FAILED = 2

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_SKIP_DIR_NAMES = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_SKIP_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})
_SKIP_FILE_SUFFIXES = frozenset({".pyc", ".pyo"})

_AUDIT_FILENAME_HINTS = (
    "evidence",
    "audit",
    "economics",
    "decision-log",
    "decision_log",
    "receipt",
    "envelope",
    "provenance",
)


@dataclass(frozen=True)
class SecretRule:
    """High-confidence credential, token, or private-hostname detection rule."""

    rule_name: str
    description: str
    pattern: re.Pattern[str]
    allow_left_context_start: bool = False


SECRET_RULES: tuple[SecretRule, ...] = (
    SecretRule(
        rule_name="google_api_key",
        description="Google API key (AIza...)",
        pattern=re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    ),
    SecretRule(
        rule_name="github_classic_pat",
        description="GitHub classic personal access token (ghp_...)",
        pattern=re.compile(r"\bghp_[0-9A-Za-z]{36}\b"),
    ),
    SecretRule(
        rule_name="github_fine_grained_pat",
        description="GitHub fine-grained personal access token (github_pat_...)",
        pattern=re.compile(r"\bgithub_pat_[0-9A-Za-z_]{10,}\b"),
    ),
    SecretRule(
        rule_name="sk_api_key",
        description="Secret API key (sk-...)",
        pattern=re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    SecretRule(
        rule_name="private_key_block",
        description="PEM private key header",
        pattern=re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"
        ),
    ),
    SecretRule(
        rule_name="session_cookie_header",
        description="Session cookie credential header (__Host-...=)",
        pattern=re.compile(r"__Host-[A-Za-z0-9_]+="),
        allow_left_context_start=True,
    ),
    SecretRule(
        rule_name="google_oauth_access_token",
        description="Google OAuth2 access token (ya29....)",
        pattern=re.compile(r"\bya29\.[0-9A-Za-z._-]{8,}"),
    ),
    SecretRule(
        rule_name="http_bearer_token",
        description="HTTP Authorization Bearer token",
        pattern=re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    ),
    SecretRule(
        rule_name="aws_access_key_id",
        description="AWS Access Key ID (AKIA...)",
        pattern=re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    SecretRule(
        rule_name="slack_token",
        description="Slack API token (xox...)",
        pattern=re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ),
    SecretRule(
        rule_name="oauth_credential_json_field",
        description="OAuth or ADC JSON credential token/secret field",
        pattern=re.compile(
            r'"(?:accessToken|access_token|refreshToken|refresh_token|idToken|id_token|client_secret)"\s*:\s*"(?:[^"\s]{16,}"|[^"\s]{64,})'
        ),
    ),
    SecretRule(
        rule_name="private_corp_hostname",
        description="Private internal corporate hostname",
        pattern=re.compile(
            r"(?<![A-Za-z0-9.-])[.-]*[A-Za-z0-9][A-Za-z0-9.-]*\.(?:corp|internal|local|intranet)\b"
        ),
        allow_left_context_start=True,
    ),
)

MAX_ARCHIVE_MEMBERS = 4096
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class SecretFinding:
    """Redacted secret detection record (never stores raw secret material)."""

    path: str
    line_number: int
    rule_name: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "line_number": self.line_number,
            "rule_name": self.rule_name,
            "description": self.description,
        }


class PortableArchiveError(RuntimeError):
    """Base fail-closed error for portable archive export and verification."""


class SecretDetectedError(PortableArchiveError):
    """Raised when the fail-closed secret scanner detects credential or private-host data."""

    def __init__(self, findings: Sequence[SecretFinding]) -> None:
        self.findings: tuple[SecretFinding, ...] = tuple(findings)
        summary = "; ".join(
            f"{f.path}:{f.line_number} [{f.rule_name}]" for f in self.findings
        )
        super().__init__(
            f"Secret scanner refused archive ({len(self.findings)} finding(s)): {summary}"
        )


class ArchiveIntegrityError(PortableArchiveError):
    """Raised when path safety, manifest integrity, or SHA-256 verification fails."""


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_COMBINED_SECRET_RE = re.compile(
    "|".join(f"(?:{rule.pattern.pattern})" for rule in SECRET_RULES)
)
_SCAN_CHUNK_BYTES = 1024 * 1024
_SCAN_LOOKAHEAD_BYTES = 65536
_SCAN_OVERLAP_BYTES = 512
_SCAN_END_TOKEN_SLOP = 256
_TOKEN_CONT_RAW = (
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-+/=~"
)
_TOKEN_CONT_BYTES = frozenset(_TOKEN_CONT_RAW)
_WS_ONLY_RAW = b" \t\r\n\x0b\x0c\x1c\x1d\x1e\x1f\x00"
_WS_ONLY_BYTES = frozenset(_WS_ONLY_RAW)
_WS_NUL_SEP_RAW = _WS_ONLY_RAW + b':"'
_WS_NUL_SEP_BYTES = frozenset(_WS_NUL_SEP_RAW)
_BACKSCAN_BLOCK_BYTES = 8192


def _align_back_utf8(data: bytes, pos: int, limit: int) -> int:
    """Step *pos* back at most 3 bytes to a UTF-8 character start boundary."""
    utf8_lim = max(limit, pos - 3)
    while pos > utf8_lim and (data[pos] & 0xC0) == 0x80:
        pos -= 1
    return pos


def _prev_utf8_char_start(data: bytes, pos: int, limit: int) -> int:
    """Return the start byte of the UTF-8 character ending at *pos* (at most 4 bytes back)."""
    c = pos - 1
    utf8_lim = max(limit, pos - 4)
    while c > utf8_lim and (data[c] & 0xC0) == 0x80:
        c -= 1
    return c


def _scan_back_charset(
    data: bytes, pos: int, limit: int, byte_set: frozenset[int], raw_set: bytes
) -> int:
    """Walk *pos* backward down to *limit* across *byte_set* ASCII bytes and UTF-8 whitespace."""
    i = _align_back_utf8(data, pos, limit) if pos < len(data) else pos
    while i > limit:
        b = data[i - 1]
        if b < 0x80:
            if b not in byte_set:
                break
            win_start = max(limit, i - _BACKSCAN_BLOCK_BYTES)
            stripped = len(data[win_start:i].rstrip(raw_set))
            if stripped > 0:
                i = win_start + stripped
                if data[i - 1] < 0x80:
                    break
                continue
            i = win_start
            continue
        cp_start = _prev_utf8_char_start(data, i, limit)
        try:
            ch = data[cp_start:i].decode("utf-8")
        except UnicodeDecodeError:
            break
        if len(ch) == 1 and ch.isspace():
            i = cp_start
            continue
        break
    return i


def _scan_back_separators(data: bytes, pos: int, limit: int) -> int:
    """Walk *pos* backward down to *limit* across ASCII/UTF-8 whitespace, NUL, ``:``, and ``"``."""
    return _scan_back_charset(data, pos, limit, _WS_NUL_SEP_BYTES, _WS_NUL_SEP_RAW)


def _scan_fwd_ws(data: bytes, pos: int, limit: int) -> int:
    """Walk *pos* forward up to *limit* across ASCII/UTF-8 whitespace and NUL bytes."""
    i = pos
    while i < limit:
        b = data[i]
        if b < 0x80:
            if b not in _WS_ONLY_BYTES:
                break
            win_end = min(limit, i + _BACKSCAN_BLOCK_BYTES)
            rem = len(data[i:win_end].lstrip(_WS_ONLY_RAW))
            if rem > 0:
                i = win_end - rem
                if data[i] < 0x80:
                    break
                continue
            i = win_end
            continue
        cp_end = i + 1
        while cp_end < limit and (data[cp_end] & 0xC0) == 0x80 and (cp_end - i) < 4:
            cp_end += 1
        try:
            ch = data[i:cp_end].decode("utf-8")
        except UnicodeDecodeError:
            break
        if len(ch) == 1 and ch.isspace():
            i = cp_end
            continue
        break
    return i


def _find_chunk_end(data: bytes, start: int) -> int:
    """Choose a bounded chunk end near ``start + _SCAN_CHUNK_BYTES``, preferring newline/token boundaries."""
    total = len(data)
    raw_end = min(start + _SCAN_CHUNK_BYTES, total)
    if raw_end >= total:
        return total
    nl = data.find(b"\n", raw_end, min(raw_end + _SCAN_LOOKAHEAD_BYTES, total))
    if nl != -1:
        return nl + 1
    end = raw_end
    slop_limit = min(end + _SCAN_END_TOKEN_SLOP, total)
    while end < slop_limit and (
        (data[end] & 0xC0) == 0x80
        or (
            end > start
            and data[end - 1] in _TOKEN_CONT_BYTES
            and data[end] in _TOKEN_CONT_BYTES
        )
    ):
        end += 1
    return end


def _align_back_token(data: bytes, pos: int, min_next: int) -> int:
    """Walk *pos* backward to the start of the current/immediately preceding token run."""
    cand = _align_back_utf8(data, pos, min_next)
    if cand > min_next and (
        data[cand] in _TOKEN_CONT_BYTES or data[cand - 1] in _TOKEN_CONT_BYTES
    ):
        while cand > min_next and data[cand - 1] in _TOKEN_CONT_BYTES:
            win_start = max(min_next, cand - _BACKSCAN_BLOCK_BYTES)
            stripped = len(data[win_start:cand].rstrip(_TOKEN_CONT_RAW))
            if stripped > 0:
                cand = win_start + stripped
                break
            cand = win_start
    return cand


def _fallback_left_context(
    data: bytes, overlap_target: int, min_next: int
) -> tuple[int, int]:
    """Keep overlap at a UTF-8 boundary with 1 non-NUL/non-newline char of left context."""
    next_start = _align_back_utf8(data, overlap_target, min_next)
    if next_start > 0:
        ctx_start = _prev_utf8_char_start(data, next_start, 0)
        ctx_slice = data[ctx_start:next_start]
        # Exclude '\n' (would shift line_offset) and '\x00' (would diverge on NUL-stripped view).
        if b"\x00" not in ctx_slice and b"\n" not in ctx_slice:
            return next_start, ctx_start
    return next_start, next_start


def _advance_chunk_start(
    data: bytes, start: int, end: int, max_overlap: int
) -> tuple[int, int]:
    """Return ``(next_start, left_ctx_start)`` for the next scan window after ``[start, end)``."""
    min_next = max(start + 1, end - max_overlap)
    overlap_target = max(min_next, end - _SCAN_OVERLAP_BYTES)
    scan_back = _scan_back_separators(data, overlap_target, min_next)
    if min_next < scan_back < overlap_target:
        overlap_target = max(min_next, scan_back - _SCAN_OVERLAP_BYTES)

    prev_nl = data.rfind(b"\n", start, overlap_target)
    if prev_nl != -1 and (prev_nl + 1) > start and (end - (prev_nl + 1)) <= max_overlap:
        next_start = prev_nl + 1
        return next_start, next_start

    # Prefer backing up to the start of the current token run (preserving >=512B overlap).
    cand = _align_back_token(data, overlap_target, min_next)
    if cand > min_next:
        # If the token starts right after a JSON/header separator (e.g. `"id_token":"` or
        # `Bearer `), step back across the separator + overlap so the prefix stays attached.
        sep_start = _scan_back_separators(data, cand, min_next)
        if min_next < sep_start < cand:
            prefix_target = max(min_next, sep_start - _SCAN_OVERLAP_BYTES)
            prev_nl2 = data.rfind(b"\n", start, prefix_target)
            if (
                prev_nl2 != -1
                and (prev_nl2 + 1) > start
                and (end - (prev_nl2 + 1)) <= max_overlap
            ):
                next_start = prev_nl2 + 1
                return next_start, next_start
            cand2 = _align_back_token(data, prefix_target, min_next)
            if cand2 > min_next:
                return cand2, cand2
            return _fallback_left_context(data, prefix_target, min_next)
        return cand, cand

    # Unbroken token run spans [min_next, overlap_target]: preserve overlap with safe left context.
    return _fallback_left_context(data, overlap_target, min_next)


def _iter_scan_chunks(data: bytes) -> Iterator[tuple[int, bytes, int]]:
    """Lazily yield ``(line_offset, chunk_bytes, left_context_chars)`` over ~1 MiB bounded overlapping windows."""
    start = 0
    left_ctx_start = 0
    line_offset = 1
    total = len(data)
    max_overlap = _SCAN_CHUNK_BYTES // 2
    while start < total:
        end = _find_chunk_end(data, start)
        left_context_chars = (
            len(data[left_ctx_start:start].decode("utf-8", errors="replace"))
            if left_ctx_start < start
            else 0
        )
        yield line_offset, data[left_ctx_start:end], left_context_chars
        if end >= total:
            break
        next_start, next_ctx_start = _advance_chunk_start(data, start, end, max_overlap)
        line_offset += data.count(b"\n", start, next_start)
        start = next_start
        left_ctx_start = next_ctx_start


def _scan_text_window(
    rel_path: str,
    base_lineno: int,
    text: str,
    left_context_chars: int,
    seen: set[tuple[int, str]],
    findings: list[SecretFinding],
    *,
    min_match_end: int = 0,
) -> None:
    if _COMBINED_SECRET_RE.search(text) is None:
        return
    for rule in SECRET_RULES:
        for match in rule.pattern.finditer(text):
            if min_match_end and match.end() <= min_match_end:
                continue
            if rule.allow_left_context_start:
                if match.end() <= left_context_chars:
                    continue
            elif match.start() < left_context_chars:
                continue
            lineno = base_lineno + text.count("\n", 0, match.start())
            key = (lineno, rule.rule_name)
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                SecretFinding(
                    path=rel_path,
                    line_number=lineno,
                    rule_name=rule.rule_name,
                    description=rule.description,
                )
            )


def _scan_stream_for_secrets(
    rel_path: str,
    data: bytes,
    seen: set[tuple[int, str]],
    findings: list[SecretFinding],
) -> None:
    """Scan *data* in ~1 MiB overlapping chunks, bridging >512 KiB whitespace runs via carried prefix."""
    carried_prefix = b""
    for base_lineno, chunk, left_context_chars in _iter_scan_chunks(data):
        text = chunk.decode("utf-8", errors="replace")
        _scan_text_window(
            rel_path, base_lineno, text, left_context_chars, seen, findings
        )

        # Bridge arbitrarily long (>512 KiB) whitespace runs separating a key/prefix from its value.
        first_non_ws = 0
        if carried_prefix:
            first_non_ws = _scan_fwd_ws(chunk, 0, len(chunk))
            if first_non_ws < len(chunk):
                bridge_head = chunk[first_non_ws : first_non_ws + _SCAN_OVERLAP_BYTES]
                prefix_str = carried_prefix.decode("utf-8", errors="replace")
                bridge_text = (
                    f"{prefix_str} {bridge_head.decode('utf-8', errors='replace')}"
                )
                bridge_lineno = base_lineno + chunk.count(b"\n", 0, first_non_ws)
                _scan_text_window(
                    rel_path,
                    bridge_lineno,
                    bridge_text,
                    0,
                    seen,
                    findings,
                    min_match_end=len(prefix_str) + 1,
                )

        tail_non_ws = _scan_back_charset(
            chunk, len(chunk), 0, _WS_ONLY_BYTES, _WS_ONLY_RAW
        )
        if (len(chunk) - tail_non_ws) >= _SCAN_OVERLAP_BYTES:
            if tail_non_ws > 0:
                if (
                    carried_prefix
                    and first_non_ws < tail_non_ws
                    and (tail_non_ws - first_non_ws) < _SCAN_OVERLAP_BYTES
                ):
                    carried_prefix = (
                        carried_prefix + b" " + chunk[first_non_ws:tail_non_ws]
                    )[-_SCAN_OVERLAP_BYTES:]
                else:
                    carried_prefix = chunk[
                        max(0, tail_non_ws - _SCAN_OVERLAP_BYTES) : tail_non_ws
                    ]
        else:
            carried_prefix = b""


def scan_bytes_for_secrets(rel_path: str, data: bytes) -> list[SecretFinding]:
    """Scans a file's bytes for high-confidence secrets; never returns matched raw values.

    Scans every payload regardless of file extension, embedded NUL bytes,
    multiline formatting, or non-UTF-8 sequences (and runs a dedicated NUL-stripped
    pass when NUL bytes are present to catch UTF-16LE / NUL-padded secret evasion
    with full token-boundary alignment and exact ``\\n`` line numbers).
    """
    if not data:
        return []
    findings: list[SecretFinding] = []
    seen: set[tuple[int, str]] = set()
    _scan_stream_for_secrets(rel_path, data, seen, findings)
    if b"\x00" in data:
        _scan_stream_for_secrets(rel_path, data.replace(b"\x00", b""), seen, findings)
    findings.sort(key=lambda f: (f.line_number, f.rule_name))
    return findings


def scan_file_for_secrets(
    file_path: Path | str, *, display_path: str | None = None
) -> list[SecretFinding]:
    """Scans a regular file on disk for high-confidence secrets."""
    p = Path(file_path)
    if not p.is_file():
        raise PortableArchiveError(f"Expected regular file for secret scan, got: {p}")
    return scan_bytes_for_secrets(display_path or p.as_posix(), p.read_bytes())


def validate_archive_member_path(member_name: str) -> str:
    """Validates and normalizes a tar/archive member path; fails closed on traversal."""
    if not isinstance(member_name, str) or not member_name:
        raise ArchiveIntegrityError("Empty archive member path")
    if "\x00" in member_name:
        raise ArchiveIntegrityError("Archive member path contains NUL byte")
    if "\\" in member_name:
        raise ArchiveIntegrityError(
            f"Path traversal / backslash rejected in archive member: {member_name!r}"
        )
    if member_name.startswith("/"):
        raise ArchiveIntegrityError(
            f"Absolute archive member path rejected: {member_name!r}"
        )
    # Reject ':' anywhere to block Windows drive letters (including after './'
    # stripping, e.g. './C:/...') and NTFS alternate data streams.
    if ":" in member_name:
        raise ArchiveIntegrityError(
            f"Colon / Windows drive syntax rejected in archive member: {member_name!r}"
        )

    raw_parts = member_name.split("/")
    if any(part == ".." for part in raw_parts):
        raise ArchiveIntegrityError(
            f"Path traversal ('..') rejected in archive member: {member_name!r}"
        )

    posix = PurePosixPath(member_name)
    if posix.is_absolute() or ".." in posix.parts:
        raise ArchiveIntegrityError(
            f"Unsafe archive member path rejected: {member_name!r}"
        )

    normalized = posix.as_posix()
    if normalized in ("", "."):
        raise ArchiveIntegrityError(
            f"Invalid root-only archive member path: {member_name!r}"
        )
    return normalized


def _infer_category(archive_rel_path: str) -> str:
    parts = PurePosixPath(archive_rel_path).parts
    if not parts:
        return "campaign"
    top = parts[0]
    if top == "skills":
        return "skills"
    if top == "audit":
        return "audit"
    if archive_rel_path == README_FILENAME:
        return "docs"
    if archive_rel_path.endswith(".toml"):
        return "config"
    lower_name = PurePosixPath(archive_rel_path).name.lower()
    if any(hint in lower_name for hint in _AUDIT_FILENAME_HINTS):
        return "audit"
    return "campaign"


def _compute_manifest_sha256(manifest_without_digest: Mapping[str, Any]) -> str:
    body = {k: v for k, v in manifest_without_digest.items() if k != "manifest_sha256"}
    return _sha256_hex(_canonical_json_bytes(body))


def _render_readme(
    *,
    campaign_id: str,
    created_at_utc: str,
    file_count: int,
    skills_included: Sequence[str],
) -> str:
    skills_line = ", ".join(skills_included) if skills_included else "(none)"
    return (
        "# oase Portable Archive\n\n"
        f"- **Schema**: `{PORTABLE_ARCHIVE_SCHEMA}`\n"
        f"- **Campaign ID**: `{campaign_id}`\n"
        f"- **Created (UTC)**: `{created_at_utc}`\n"
        f"- **Files**: `{file_count}`\n"
        f"- **Skills Included**: `{skills_line}`\n"
        f"- **Capability State**: `{CAPABILITY_LOCAL_DETERMINISTIC}`\n\n"
        "## Zero Lock-In Verification\n\n"
        "This archive uses standard `.tar.gz`, JSON, and Markdown formats. You can inspect\n"
        "and verify every file without Google Cloud, Gemini, or `oase` installed.\n\n"
        "### 1. Verify archive integrity (if available)\n\n"
        "```bash\n"
        "python3 -m scicore.portable_archive --verify <archive.tar.gz>\n"
        "```\n\n"
        "### 2. Verify with Python stdlib only (no third-party dependencies)\n\n"
        "```bash\n"
        "tar -xzf <archive.tar.gz> -C ./unpacked_archive\n"
        "python3 - <<'PY'\n"
        "import hashlib, json, pathlib, sys\n"
        "root = pathlib.Path('./unpacked_archive')\n"
        "manifest = json.loads((root / 'ARCHIVE_MANIFEST.json').read_text(encoding='utf-8'))\n"
        "for entry in manifest['files']:\n"
        "    p = root / entry['path']\n"
        "    actual = hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "    if actual != entry['sha256']:\n"
        "        print(f'MISMATCH: {entry[\"path\"]}', file=sys.stderr)\n"
        "        sys.exit(2)\n"
        "print(f'VERIFIED {len(manifest[\"files\"])} files')\n"
        "PY\n"
        "```\n\n"
        "### 3. Verify individual files with `sha256sum` / `shasum`\n\n"
        "Compare the digest of any unpacked file against its `sha256` field in\n"
        "`ARCHIVE_MANIFEST.json`:\n\n"
        "```bash\n"
        "sha256sum unpacked_archive/campaign/<file>\n"
        "```\n"
    )


def _iter_safe_files(root_dir: Path) -> list[tuple[str, Path]]:
    """Collects regular files under `root_dir` in deterministic sorted POSIX order.

    Fails closed if any symlink escapes `root_dir`.
    """
    resolved_root = root_dir.resolve()
    collected: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
        current_dir = Path(dirpath)
        for fname in sorted(filenames):
            if fname in _SKIP_FILE_NAMES:
                continue
            if Path(fname).suffix.lower() in _SKIP_FILE_SUFFIXES:
                continue
            fpath = current_dir / fname
            if fpath.is_symlink():
                target = fpath.resolve()
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise ArchiveIntegrityError(
                        f"Symlink escapes source root and is refused: {fpath}"
                    ) from exc
                if not target.is_file():
                    continue
                fpath = target
            elif not fpath.is_file():
                continue
            rel = (current_dir / fname).relative_to(resolved_root).as_posix()
            validate_archive_member_path(rel)
            collected.append((rel, fpath))
    collected.sort(key=lambda item: item[0])
    return collected


def _resolve_skill_directories(
    *,
    skills: Sequence[str] | None,
    skills_dir: Path | str | None,
    repo_root: Path | str | None,
) -> list[tuple[str, Path]]:
    """Resolves `(skill_name, skill_dir)` pairs deterministically; fails closed if missing."""
    requested: list[str] = []
    if skills:
        for item in skills:
            for token in str(item).split(","):
                name = token.strip()
                if name and name not in requested:
                    requested.append(name)

    base_dir: Path | None = None
    if skills_dir is not None:
        base_dir = Path(skills_dir).resolve()
        if not base_dir.is_dir():
            raise PortableArchiveError(f"Skills directory does not exist: {base_dir}")
    elif requested:
        default_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else Path(__file__).resolve().parents[1]
        )
        candidate = default_root / "skills"
        if not candidate.is_dir():
            bundled_in_root = default_root / "scicore" / "_bundled_skills"
            if bundled_in_root.is_dir():
                candidate = bundled_in_root
            elif repo_root is None:
                bundled = Path(__file__).resolve().parent / "_bundled_skills"
                if bundled.is_dir():
                    candidate = bundled
        if not candidate.is_dir():
            raise PortableArchiveError(
                f"Default skills directory not found: {candidate}"
            )
        base_dir = candidate

    if base_dir is None:
        return []

    resolved: list[tuple[str, Path]] = []
    if requested:
        for name in sorted(requested):
            if "/" in name or "\\" in name or ".." in name:
                raise PortableArchiveError(f"Invalid skill name: {name!r}")
            sdir = base_dir / name
            if not sdir.is_dir() or not (sdir / "SKILL.md").is_file():
                raise PortableArchiveError(
                    f"Requested skill {name!r} not found (expected {sdir / 'SKILL.md'})"
                )
            resolved.append((name, sdir))
        return resolved

    # No explicit skill names -> include all skills under skills_dir (or skills_dir itself if it is a skill)
    if (base_dir / "SKILL.md").is_file():
        resolved.append((base_dir.name, base_dir))
        return resolved

    for child in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if (
            child.is_dir()
            and not child.name.startswith(".")
            and (child / "SKILL.md").is_file()
        ):
            resolved.append((child.name, child))
    if not resolved:
        raise PortableArchiveError(f"No skills containing SKILL.md found in {base_dir}")
    return resolved


def export_portable_archive(
    *,
    out_path: Path | str,
    campaign_dir: Path | str | None = None,
    audit_dir: Path | str | None = None,
    skills: Sequence[str] | None = None,
    skills_dir: Path | str | None = None,
    campaign_id: str | None = None,
    archive_format: str = "tar.gz",
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Exports a self-verifying, vendor-neutral portable archive.

    Fail-closed guarantees:
    - Refuses empty exports (must specify at least one of campaign_dir, audit_dir, skills, skills_dir).
    - Scans every candidate file with the secret scanner BEFORE writing any output artifact.
    - Writes atomically so a failed export never leaves a partial `.tar.gz` or directory behind.
    """
    fmt = (archive_format or "tar.gz").strip().lower()
    if fmt not in ("tar.gz", "dir"):
        raise PortableArchiveError(
            f"Unsupported archive format {archive_format!r} (expected 'tar.gz' or 'dir')"
        )

    if campaign_dir is None and audit_dir is None and not skills and skills_dir is None:
        raise PortableArchiveError(
            "Nothing to export: provide at least one of --campaign-dir, --audit-dir, --skills, or --skills-dir"
        )

    raw_out = Path(out_path)
    if raw_out.is_symlink():
        raise PortableArchiveError(
            f"Refusing to overwrite symlink output path: {raw_out}"
        )
    out = raw_out.resolve()
    # Map archive_rel_path -> (bytes, is_executable, category)
    staged: dict[str, tuple[bytes, bool, str]] = {}

    def _add_entry(
        arc_rel: str,
        payload: bytes,
        *,
        executable: bool = False,
        category: str | None = None,
    ) -> None:
        norm = validate_archive_member_path(arc_rel)
        if norm == MANIFEST_FILENAME:
            raise PortableArchiveError(
                f"Source file collides with reserved manifest path: {MANIFEST_FILENAME}"
            )
        if norm in staged:
            raise PortableArchiveError(f"Duplicate archive entry path: {norm}")
        staged[norm] = (payload, executable, category or _infer_category(norm))

    inferred_campaign_id = campaign_id
    if campaign_dir is not None:
        cdir = Path(campaign_dir).resolve()
        if not cdir.is_dir():
            raise FileNotFoundError(f"Campaign directory does not exist: {cdir}")
        if not inferred_campaign_id:
            inferred_campaign_id = cdir.name
        for rel, fpath in _iter_safe_files(cdir):
            if rel.startswith("audit/"):
                arc_rel = rel
                cat = "audit"
            else:
                arc_rel = f"campaign/{rel}"
                cat = _infer_category(arc_rel)
            data = fpath.read_bytes()
            is_exec = bool(os.access(fpath, os.X_OK)) or fpath.suffix.lower() == ".sh"
            _add_entry(arc_rel, data, executable=is_exec, category=cat)

    if audit_dir is not None:
        adir = Path(audit_dir).resolve()
        if not adir.is_dir():
            raise FileNotFoundError(f"Audit directory does not exist: {adir}")
        for rel, fpath in _iter_safe_files(adir):
            arc_rel = f"audit/{rel}"
            data = fpath.read_bytes()
            is_exec = bool(os.access(fpath, os.X_OK)) or fpath.suffix.lower() == ".sh"
            _add_entry(arc_rel, data, executable=is_exec, category="audit")

    skill_dirs = _resolve_skill_directories(
        skills=skills, skills_dir=skills_dir, repo_root=repo_root
    )
    skills_included = sorted(name for name, _ in skill_dirs)
    for skill_name, sdir in skill_dirs:
        for rel, fpath in _iter_safe_files(sdir):
            arc_rel = f"skills/{skill_name}/{rel}"
            data = fpath.read_bytes()
            is_exec = bool(os.access(fpath, os.X_OK)) or fpath.suffix.lower() == ".sh"
            _add_entry(arc_rel, data, executable=is_exec, category="skills")

    # Fail-closed secret scan over ALL collected payload files before writing anything.
    all_findings: list[SecretFinding] = []
    for arc_rel in sorted(staged.keys()):
        payload, _, _ = staged[arc_rel]
        all_findings.extend(scan_bytes_for_secrets(arc_rel, payload))
    if all_findings:
        raise SecretDetectedError(all_findings)

    created_at_utc = _now_utc_iso()
    final_campaign_id = inferred_campaign_id or "unspecified"

    # Add README.md (included in manifest so it is tamper-evident too).
    readme_bytes = _render_readme(
        campaign_id=final_campaign_id,
        created_at_utc=created_at_utc,
        file_count=len(staged) + 1,
        skills_included=skills_included,
    ).encode("utf-8")
    _add_entry(README_FILENAME, readme_bytes, executable=False, category="docs")

    manifest_files: list[dict[str, Any]] = []
    total_bytes = 0
    for arc_rel in sorted(staged.keys()):
        payload, _, cat = staged[arc_rel]
        size = len(payload)
        total_bytes += size
        manifest_files.append(
            {
                "path": arc_rel,
                "sha256": _sha256_hex(payload),
                "bytes": size,
                "category": cat,
            }
        )

    manifest_body: dict[str, Any] = {
        "schema": PORTABLE_ARCHIVE_SCHEMA,
        "created_at_utc": created_at_utc,
        "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
        "campaign_id": final_campaign_id,
        "skills_included": skills_included,
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "files": manifest_files,
    }
    manifest_sha256 = _compute_manifest_sha256(manifest_body)
    manifest_body["manifest_sha256"] = manifest_sha256
    manifest_bytes = (
        json.dumps(manifest_body, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    # Assemble complete entry map including manifest and scan generated files too
    # (export/verify scan parity).
    generated_findings: list[SecretFinding] = []
    generated_findings.extend(scan_bytes_for_secrets(README_FILENAME, readme_bytes))
    generated_findings.extend(scan_bytes_for_secrets(MANIFEST_FILENAME, manifest_bytes))
    if generated_findings:
        raise SecretDetectedError(generated_findings)

    all_entries: list[tuple[str, bytes, bool]] = [
        (MANIFEST_FILENAME, manifest_bytes, False)
    ]
    for arc_rel in sorted(staged.keys()):
        payload, is_exec, _ = staged[arc_rel]
        all_entries.append((arc_rel, payload, is_exec))
    all_entries.sort(key=lambda item: item[0])

    archive_sha256: str | None = None
    if fmt == "tar.gz":
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".portable_archive_", suffix=".tar.gz.tmp", dir=str(out.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as raw_fh:
                with gzip.GzipFile(
                    filename="", mode="wb", fileobj=raw_fh, mtime=0
                ) as gz_fh:
                    with tarfile.open(fileobj=gz_fh, mode="w") as tar:
                        for arc_rel, payload, is_exec in all_entries:
                            ti = tarfile.TarInfo(name=arc_rel)
                            ti.size = len(payload)
                            ti.mtime = 0
                            ti.uid = 0
                            ti.gid = 0
                            ti.uname = ""
                            ti.gname = ""
                            ti.mode = 0o755 if is_exec else 0o644
                            tar.addfile(ti, io.BytesIO(payload))
            archive_sha256 = _sha256_hex(tmp_path.read_bytes())
            os.replace(tmp_path, out)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
    else:
        if out.exists() and out.is_file():
            raise PortableArchiveError(
                f"Output path exists and is a regular file (expected dir): {out}"
            )
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(
            tempfile.mkdtemp(prefix=".portable_archive_dir_", dir=str(out.parent))
        )
        try:
            for arc_rel, payload, is_exec in all_entries:
                dest = tmp_dir / arc_rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(payload)
                os.chmod(dest, 0o700 if is_exec else 0o600)
            if out.exists():
                if not out.is_dir():
                    raise PortableArchiveError(
                        f"Refusing to overwrite existing non-directory path: {out}"
                    )
                existing_manifest = out / MANIFEST_FILENAME
                is_empty = not any(out.iterdir())
                is_managed_archive = False
                if existing_manifest.is_file() and not existing_manifest.is_symlink():
                    try:
                        parsed_m = json.loads(
                            existing_manifest.read_text(encoding="utf-8")
                        )
                        is_managed_archive = (
                            isinstance(parsed_m, dict)
                            and parsed_m.get("schema") == PORTABLE_ARCHIVE_SCHEMA
                        )
                    except (OSError, ValueError):
                        is_managed_archive = False
                if not is_empty and not is_managed_archive:
                    raise PortableArchiveError(
                        f"Refusing destructive overwrite of existing non-archive directory: {out}"
                    )
                backup_dir = Path(
                    tempfile.mkdtemp(
                        prefix=".portable_archive_bak_", dir=str(out.parent)
                    )
                )
                backup_dir.rmdir()
                os.replace(out, backup_dir)
                try:
                    os.replace(tmp_dir, out)
                except Exception:
                    if not out.exists() and backup_dir.exists():
                        os.replace(backup_dir, out)
                    raise
                shutil.rmtree(backup_dir, ignore_errors=True)
            else:
                os.replace(tmp_dir, out)
        except Exception:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    return {
        "status": STATUS_EXPORTED,
        "schema": PORTABLE_ARCHIVE_SCHEMA,
        "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
        "archive_path": str(out),
        "archive_format": fmt,
        "campaign_id": final_campaign_id,
        "skills_included": skills_included,
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "manifest_sha256": manifest_sha256,
        "archive_sha256": archive_sha256,
        "created_at_utc": created_at_utc,
    }


def _read_tar_archive_safely(archive_path: Path) -> tuple[dict[str, bytes], list[str]]:
    """Reads all regular files from a tar.gz archive in memory after strict member & size checks."""
    files: dict[str, bytes] = {}
    errors: list[str] = []
    member_count = 0
    total_bytes = 0
    try:
        with tarfile.open(archive_path, mode="r:*") as tar:
            for member in tar:
                member_count += 1
                if member_count > MAX_ARCHIVE_MEMBERS:
                    errors.append(
                        f"PATH_SAFETY: archive exceeds maximum member count ({MAX_ARCHIVE_MEMBERS})"
                    )
                    break
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    errors.append(
                        f"PATH_SAFETY: member {member.name!r} exceeds maximum per-file size ({MAX_MEMBER_BYTES} bytes)"
                    )
                    break
                remaining = MAX_ARCHIVE_TOTAL_BYTES - total_bytes
                if remaining < 0 or member.size > remaining:
                    errors.append(
                        f"PATH_SAFETY: archive exceeds maximum total decompressed size ({MAX_ARCHIVE_TOTAL_BYTES} bytes)"
                    )
                    break
                if member.issym() or member.islnk():
                    errors.append(
                        f"PATH_SAFETY: symlink/hardlink rejected: {member.name!r}"
                    )
                    continue
                if not (member.isfile() or member.isdir()):
                    errors.append(
                        f"PATH_SAFETY: special non-file member rejected: {member.name!r}"
                    )
                    continue
                try:
                    norm = validate_archive_member_path(member.name)
                except ArchiveIntegrityError as exc:
                    errors.append(f"PATH_SAFETY: {exc}")
                    continue
                if member.isdir():
                    continue
                if norm in files:
                    errors.append(
                        f"PATH_SAFETY: duplicate member path rejected: {norm!r}"
                    )
                    continue
                extracted = tar.extractfile(member)
                if extracted is None:
                    errors.append(
                        f"PATH_SAFETY: could not read member payload: {norm!r}"
                    )
                    continue
                read_limit = min(MAX_MEMBER_BYTES, remaining)
                chunk = extracted.read(read_limit + 1)
                if len(chunk) > read_limit:
                    errors.append(
                        f"PATH_SAFETY: member {norm!r} decompressed stream exceeds size limit ({read_limit} bytes)"
                    )
                    break
                total_bytes += len(chunk)
                files[norm] = chunk
    except (tarfile.TarError, EOFError, OSError) as exc:
        errors.append(f"ARCHIVE_UNREADABLE: failed to open tar archive: {exc}")
    return files, errors


def _read_dir_archive_safely(archive_dir: Path) -> tuple[dict[str, bytes], list[str]]:
    """Reads all regular files from an exported directory archive after safety & size checks."""
    files: dict[str, bytes] = {}
    errors: list[str] = []
    resolved_root = archive_dir.resolve()
    member_count = 0
    total_bytes = 0
    limit_hit = False
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        if limit_hit:
            break
        dirnames.sort()
        current = Path(dirpath)
        safe_dirnames: list[str] = []
        for dname in dirnames:
            dpath = current / dname
            if dpath.is_symlink():
                errors.append(
                    f"PATH_SAFETY: symlink directory rejected in directory archive: {dname!r}"
                )
            else:
                safe_dirnames.append(dname)
        dirnames[:] = safe_dirnames
        for fname in sorted(filenames):
            member_count += 1
            if member_count > MAX_ARCHIVE_MEMBERS:
                errors.append(
                    f"PATH_SAFETY: directory archive exceeds maximum member count ({MAX_ARCHIVE_MEMBERS})"
                )
                limit_hit = True
                break
            fpath = current / fname
            if fpath.is_symlink():
                errors.append(
                    f"PATH_SAFETY: symlink rejected in directory archive: {fpath.name!r}"
                )
                continue
            if not fpath.is_file():
                errors.append(f"PATH_SAFETY: non-regular file rejected: {fpath.name!r}")
                continue
            rel = fpath.relative_to(resolved_root).as_posix()
            try:
                norm = validate_archive_member_path(rel)
            except ArchiveIntegrityError as exc:
                errors.append(f"PATH_SAFETY: {exc}")
                continue
            fsize = fpath.stat().st_size
            if fsize > MAX_MEMBER_BYTES:
                errors.append(
                    f"PATH_SAFETY: file {norm!r} exceeds maximum per-file size ({MAX_MEMBER_BYTES} bytes)"
                )
                limit_hit = True
                break
            remaining = MAX_ARCHIVE_TOTAL_BYTES - total_bytes
            if fsize > remaining:
                errors.append(
                    f"PATH_SAFETY: directory archive exceeds maximum total size ({MAX_ARCHIVE_TOTAL_BYTES} bytes)"
                )
                limit_hit = True
                break
            data = fpath.read_bytes()
            total_bytes += len(data)
            files[norm] = data
    return files, errors


def verify_portable_archive(archive_path: Path | str) -> dict[str, Any]:
    """Verifies a portable `.tar.gz` or directory archive fail-closed.

    Checks performed:
    1. Path safety (no `..`, no absolute paths, no symlinks/hardlinks, no duplicate members).
    2. `ARCHIVE_MANIFEST.json` schema & required metadata.
    3. `manifest_sha256` canonical self-integrity digest.
    4. Exact per-file byte count & SHA-256 digest verification.
    5. Unlisted / unexpected file tamper detection.
    6. Fail-closed secret & private-hostname scan across all archive files.
    """
    target = Path(archive_path).resolve()
    checks: dict[str, str] = {
        "path_safety": "FAIL",
        "manifest_schema": "FAIL",
        "manifest_integrity": "FAIL",
        "file_digests": "FAIL",
        "unlisted_files": "FAIL",
        "secret_scan": "FAIL",
    }
    errors: list[str] = []
    secret_findings: list[dict[str, Any]] = []
    campaign_id: str | None = None
    skills_included: list[str] = []
    checked_files = 0

    if not target.exists():
        errors.append(f"ARCHIVE_NOT_FOUND: {target}")
        return {
            "schema": VERIFICATION_REPORT_SCHEMA,
            "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
            "archive_path": str(target),
            "archive_format": "unknown",
            "status": STATUS_FAILED,
            "valid": False,
            "campaign_id": None,
            "skills_included": [],
            "checked_files": 0,
            "checks": checks,
            "errors": errors,
            "secret_findings": [],
        }

    if target.is_dir():
        archive_format = "dir"
        files, safety_errors = _read_dir_archive_safely(target)
    else:
        archive_format = "tar.gz"
        files, safety_errors = _read_tar_archive_safely(target)

    if safety_errors:
        errors.extend(safety_errors)
    else:
        checks["path_safety"] = "PASS"

    # Parse and validate ARCHIVE_MANIFEST.json
    manifest: dict[str, Any] | None = None
    manifest_bytes = files.get(MANIFEST_FILENAME)
    if manifest_bytes is None:
        errors.append(f"MISSING_MANIFEST: {MANIFEST_FILENAME} not found in archive")
    else:
        try:
            parsed = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            errors.append(f"INVALID_MANIFEST_JSON: {exc}")
            parsed = None

        if isinstance(parsed, dict):
            manifest_schema_errors: list[str] = []
            if parsed.get("schema") != PORTABLE_ARCHIVE_SCHEMA:
                manifest_schema_errors.append(
                    f"INVALID_MANIFEST_SCHEMA: expected {PORTABLE_ARCHIVE_SCHEMA!r}, got {parsed.get('schema')!r}"
                )
            if parsed.get("capability_state") != CAPABILITY_LOCAL_DETERMINISTIC:
                manifest_schema_errors.append(
                    f"INVALID_CAPABILITY_STATE: expected {CAPABILITY_LOCAL_DETERMINISTIC!r}, got {parsed.get('capability_state')!r}"
                )
            entries = parsed.get("files")
            if not isinstance(entries, list) or not entries:
                manifest_schema_errors.append(
                    "INVALID_MANIFEST_FILES: `files` must be a non-empty list"
                )
            else:
                seen_manifest_paths: set[str] = set()
                for idx, entry in enumerate(entries):
                    if not isinstance(entry, dict):
                        manifest_schema_errors.append(
                            f"INVALID_MANIFEST_ENTRY[{idx}]: must be an object"
                        )
                        continue
                    epath = entry.get("path")
                    esha = entry.get("sha256")
                    ebytes = entry.get("bytes")
                    if not isinstance(epath, str) or not epath:
                        manifest_schema_errors.append(
                            f"INVALID_MANIFEST_ENTRY[{idx}]: missing path"
                        )
                    elif epath in seen_manifest_paths:
                        manifest_schema_errors.append(
                            f"INVALID_MANIFEST_ENTRY[{idx}]: duplicate path {epath!r}"
                        )
                    else:
                        seen_manifest_paths.add(epath)
                    if not isinstance(esha, str) or not _SHA256_HEX_RE.match(esha):
                        manifest_schema_errors.append(
                            f"INVALID_MANIFEST_ENTRY[{idx}]: invalid sha256"
                        )
                    if (
                        isinstance(ebytes, bool)
                        or not isinstance(ebytes, int)
                        or ebytes < 0
                    ):
                        manifest_schema_errors.append(
                            f"INVALID_MANIFEST_ENTRY[{idx}]: invalid bytes"
                        )
            if manifest_schema_errors:
                errors.extend(manifest_schema_errors)
            else:
                checks["manifest_schema"] = "PASS"
                manifest = parsed
                campaign_id = str(parsed.get("campaign_id") or "")
                raw_skills = parsed.get("skills_included")
                if isinstance(raw_skills, list):
                    skills_included = [str(s) for s in raw_skills]
        elif parsed is not None:
            errors.append("INVALID_MANIFEST_JSON: root must be a JSON object")

    if manifest is not None:
        # 3. Manifest self-integrity checksum
        recorded_manifest_sha = manifest.get("manifest_sha256")
        expected_manifest_sha = _compute_manifest_sha256(manifest)
        if recorded_manifest_sha != expected_manifest_sha:
            errors.append(
                f"MANIFEST_SHA256_MISMATCH: expected={expected_manifest_sha} recorded={recorded_manifest_sha!r}"
            )
        else:
            checks["manifest_integrity"] = "PASS"

        # 4. Per-file SHA-256 & byte-length checks
        listed_paths = set()
        digest_errors: list[str] = []
        declared_total_bytes = 0
        for entry in manifest["files"]:
            rel = entry["path"]
            exp_sha = entry["sha256"]
            exp_bytes = entry["bytes"]
            listed_paths.add(rel)
            declared_total_bytes += exp_bytes
            if rel not in files:
                digest_errors.append(f"MISSING_FILE: {rel}")
                continue
            payload = files[rel]
            checked_files += 1
            if len(payload) != exp_bytes:
                digest_errors.append(
                    f"SIZE_MISMATCH: {rel} actual={len(payload)} expected={exp_bytes}"
                )
            act_sha = _sha256_hex(payload)
            if act_sha != exp_sha:
                digest_errors.append(
                    f"SHA256_MISMATCH: {rel} actual={act_sha} expected={exp_sha}"
                )
        if manifest.get("file_count") != len(manifest["files"]):
            digest_errors.append(
                f"FILE_COUNT_MISMATCH: manifest={manifest.get('file_count')} listed={len(manifest['files'])}"
            )
        if manifest.get("total_bytes") != declared_total_bytes:
            digest_errors.append(
                f"TOTAL_BYTES_MISMATCH: manifest={manifest.get('total_bytes')} summed={declared_total_bytes}"
            )

        if digest_errors:
            errors.extend(digest_errors)
        else:
            checks["file_digests"] = "PASS"

        # 5. Unlisted / unexpected files tamper check
        actual_payload_paths = {p for p in files.keys() if p != MANIFEST_FILENAME}
        unexpected = sorted(actual_payload_paths - listed_paths)
        if unexpected:
            for u in unexpected:
                errors.append(f"UNLISTED_FILE: {u}")
        else:
            checks["unlisted_files"] = "PASS"

    # 6. Secret scan across all files in the archive
    all_findings: list[SecretFinding] = []
    for rel in sorted(files.keys()):
        all_findings.extend(scan_bytes_for_secrets(rel, files[rel]))
    if all_findings:
        for f in all_findings:
            secret_findings.append(f.to_dict())
            errors.append(f"SECRET_DETECTED: {f.path}:{f.line_number} [{f.rule_name}]")
    else:
        checks["secret_scan"] = "PASS"

    valid = len(errors) == 0 and all(v == "PASS" for v in checks.values())
    return {
        "schema": VERIFICATION_REPORT_SCHEMA,
        "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
        "archive_path": str(target),
        "archive_format": archive_format,
        "status": STATUS_VERIFIED if valid else STATUS_FAILED,
        "valid": valid,
        "campaign_id": campaign_id,
        "skills_included": skills_included,
        "checked_files": checked_files,
        "checks": checks,
        "errors": errors,
        "secret_findings": secret_findings,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint supporting ``python3 -m scicore.portable_archive --verify <archive>``."""
    parser = argparse.ArgumentParser(
        prog="python3 -m scicore.portable_archive",
        description="Verify an OASE portable archive (.tar.gz or directory).",
    )
    parser.add_argument(
        "--verify",
        required=True,
        metavar="ARCHIVE_PATH",
        help="Path to the exported .tar.gz archive or directory to verify.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = verify_portable_archive(args.verify)
    print(json.dumps(report, indent=2))
    return EXIT_OK if report.get("valid") else EXIT_FAILED


__all__ = [
    "CAPABILITY_LOCAL_DETERMINISTIC",
    "EXIT_FAILED",
    "EXIT_OK",
    "MANIFEST_FILENAME",
    "PORTABLE_ARCHIVE_SCHEMA",
    "README_FILENAME",
    "SECRET_RULES",
    "STATUS_EXPORTED",
    "STATUS_FAILED",
    "STATUS_VERIFIED",
    "VERIFICATION_REPORT_SCHEMA",
    "ArchiveIntegrityError",
    "PortableArchiveError",
    "SecretDetectedError",
    "SecretFinding",
    "SecretRule",
    "export_portable_archive",
    "main",
    "scan_bytes_for_secrets",
    "scan_file_for_secrets",
    "validate_archive_member_path",
    "verify_portable_archive",
]


if __name__ == "__main__":
    sys.exit(main())
