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

"""Governed draft-stage write-back with `DraftStagingReceipt` and human sign-off.

Implements the canonical `oase.draft-staging-receipt.v1` contract (GitHub #345):
- Stages validated, ready-to-import draft payloads behind a tamper-resistant human
  sign-off gate with zero autonomous finalization or write-back.
- Cryptographically binds every staged artifact (SHA-256), optional evidence lock
  (SHA-256), human sign-off decision (`signature_sha256`), and append-only audit trail
  (`entry_sha256` hash chain).
- Fail-closed on every error condition: empty/missing payload, invalid target,
  unapproved promotion (`DraftNotApprovedError`), post-approval payload tampering
  (`DraftIntegrityError`), or attempting to re-decide an already-rejected receipt.

Engineering Integrity Guarantees:
- Stdlib-only (`packages/scicore` zero-third-party-dependency contract).
- Never fabricates external ELN/LIMS/CRO API responses or synthetic approvals.
- Strictly `LOGGED_NOT_GATED` for cost policy; `human_signoff_required` is always `True`.
- Capability state: `LOCAL_DETERMINISTIC` for local staging, cryptographic verification,
  and human-approved promotion into a local destination directory.
"""

from __future__ import annotations

import codecs
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from . import figure_waiver

DRAFT_STAGING_RECEIPT_SCHEMA = "oase.draft-staging-receipt.v1"
GATE_POLICY_LOGGED_NOT_GATED = "LOGGED_NOT_GATED"
CAPABILITY_LOCAL_DETERMINISTIC = "LOCAL_DETERMINISTIC"
CAPABILITY_LIVE_OPERATIONAL = "LIVE_OPERATIONAL"
CAPABILITY_UNAVAILABLE = "UNAVAILABLE"

STATUS_STAGED = "STAGED_AWAITING_SIGN_OFF"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_PROMOTED = "PROMOTED"

DRAFT_STAGING_STATUSES: tuple[str, ...] = (
    STATUS_STAGED,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_PROMOTED,
)
SIGN_OFF_DECISIONS: tuple[str, ...] = (STATUS_APPROVED, STATUS_REJECTED)
KNOWN_DRAFT_FORMATS: tuple[str, ...] = (
    "allotrope_adf",
    "benchling_json",
    "benchling_sdf",
    "cro_order_manifest",
    "ecl_sll",
    "markdown_dossier",
    "json",
    "text",
    "binary",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TARGET_SYSTEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SIGN_OFF_HMAC_DOMAIN = b"oase.draft-signoff.hmac-sha256.v1\x00"
_AUDIT_HMAC_DOMAIN = b"oase.draft-audit.hmac-sha256.v1\x00"
SIGN_OFF_SIGNATURE_ALGORITHM = "hmac-sha256"
_MAX_SIGNING_KEY_BYTES = 4096
_MAX_RECEIPT_BYTES = 2 * 1024 * 1024
_EVENT_DRAFT_STAGED = "DRAFT_STAGED"
_EVENT_DRAFT_PROMOTED = "DRAFT_PROMOTED"
_EVENT_SIGN_OFF_PREFIX = "HUMAN_SIGN_OFF_"


class DraftStagingError(RuntimeError):
    """Base fail-closed error for governed draft-stage write-back operations."""


class DraftNotApprovedError(PermissionError, DraftStagingError):
    """Raised when promotion is attempted without a valid human `APPROVED` sign-off."""


class DraftIntegrityError(DraftStagingError):
    """Raised when SHA-256 payload, evidence lock, sign-off, or audit-chain checks fail."""


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _hmac_sha256_hex(key: bytes, domain: bytes, data: bytes) -> str:
    return hmac.new(key, domain + data, hashlib.sha256).hexdigest()


def _resolve_signing_key_path() -> Path:
    explicit = os.environ.get("OASE_SIGNING_KEY_FILE", "").strip()
    if explicit:
        return figure_waiver._abs_no_resolve(explicit)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return figure_waiver._abs_no_resolve(base / "oase" / "draft-signing.key")


def _validate_signing_key_bytes(raw_key: bytes) -> bytes:
    if not isinstance(raw_key, (bytes, bytearray)) or len(raw_key) < 16:
        raise DraftIntegrityError("Draft signing key must be at least 16 raw bytes.")
    return bytes(raw_key)


def _unlink_quietly(name: str | None, path: Path | None, dir_fd: int | None) -> None:
    try:
        if dir_fd is not None and name is not None:
            os.unlink(name, dir_fd=dir_fd)
        elif path is not None:
            path.unlink()
    except OSError:
        pass


def _read_private_signing_key_file(
    key_path: Path,
    *,
    dir_fd: int | None = None,
    dir_path: Path | None = None,
) -> bytes:
    """Open and validate an existing operator-local 0600 signing key without following symlinks."""
    abs_key = figure_waiver._abs_no_resolve(key_path)
    source = f"Draft signing key {abs_key}"
    try:
        if dir_fd is not None or dir_path is not None:
            raw = figure_waiver.read_private_file_bytes_from_pinned_dir(
                dir_fd,
                abs_key.name,
                dir_path=dir_path or abs_key.parent,
                max_bytes=_MAX_SIGNING_KEY_BYTES,
                source=source,
            )
        else:
            raw = figure_waiver.read_private_file_bytes(
                abs_key,
                max_bytes=_MAX_SIGNING_KEY_BYTES,
                source=source,
                migrate_legacy_oase_parent=True,
            )
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise DraftIntegrityError(f"Cannot load {source}: {exc}") from None
    try:
        return figure_waiver.decode_secret_key_bytes(raw, source=source)
    except ValueError as exc:
        raise DraftIntegrityError(str(exc)) from None


def _publish_key_via_link(
    tmp_name: str, tmp_path: Path, key_path: Path, dir_fd: int | None
) -> bool:
    """Try atomic non-clobbering publication via ``os.link``; returns False if hard links are unsupported."""
    if not hasattr(os, "link"):
        return False
    link_supports_dir_fd = dir_fd is not None and os.link in getattr(
        os, "supports_dir_fd", ()
    )
    try:
        if link_supports_dir_fd:
            os.link(tmp_name, key_path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.link(str(tmp_path), str(key_path))
        return True
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno in (
            errno.EPERM,
            errno.ENOTSUP,
            getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
            errno.EXDEV,
            errno.ENOSYS,
        ):
            return False
        raise DraftIntegrityError(
            f"Could not publish draft signing key {key_path}: {exc}"
        ) from None


def _publish_key_via_flock(
    tmp_name: str,
    tmp_path: Path,
    key_path: Path,
    dir_fd: int | None,
    dir_path: Path | None,
    new_key: bytes,
) -> tuple[bytes, bool]:
    """Serialize first-write publication on POSIX filesystems without hard links using ``fcntl.flock``."""
    assert fcntl is not None
    lock_name = f".{key_path.name}.lock"
    lock_path = key_path.parent / lock_name
    lock_flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    lock_fd = -1
    try:
        if dir_fd is not None:
            lock_fd = os.open(lock_name, lock_flags, 0o600, dir_fd=dir_fd)
        else:
            lock_fd = os.open(str(lock_path), lock_flags, 0o600)
        lst = os.fstat(lock_fd)
        if not stat.S_ISREG(lst.st_mode):
            raise OSError(f"Signing key lockfile is not a regular file: {lock_name}")
        if euid is not None and lst.st_uid not in (0, euid):
            raise OSError(f"Signing key lockfile has untrusted owner: {lock_name}")
        if os.name == "posix" and (lst.st_mode & 0o022):
            raise OSError(
                f"Signing key lockfile has overly permissive mode: {lock_name}"
            )
        if (
            os.name == "posix"
            and euid is not None
            and lst.st_uid == euid
            and (lst.st_mode & 0o077)
            and hasattr(os, "fchmod")
        ):
            os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            return _read_private_signing_key_file(
                key_path, dir_fd=dir_fd, dir_path=dir_path
            ), False
        except FileNotFoundError:
            pass
        if dir_fd is not None:
            os.replace(tmp_name, key_path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.replace(str(tmp_path), str(key_path))
        return new_key, True
    except OSError as exc:
        raise DraftIntegrityError(
            f"Could not publish draft signing key {key_path}: {exc}"
        ) from None
    finally:
        if lock_fd >= 0:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)


def _publish_key_direct(
    key_path: Path, payload: bytes, create_flags: int, new_key: bytes
) -> bytes:
    """Non-POSIX fallback without ``os.link`` or ``fcntl``: exclusive create with ``BaseException`` cleanup."""
    direct_fd = -1
    created_direct = False
    try:
        direct_fd = os.open(str(key_path), create_flags, 0o600)
        created_direct = True
    except FileExistsError:
        return _read_private_signing_key_file(key_path)
    except OSError as exc:
        raise DraftIntegrityError(
            f"Could not create draft signing key {key_path}: {exc}"
        ) from None
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(direct_fd, 0o600)
        with os.fdopen(direct_fd, "wb") as dfh:
            direct_fd = -1
            dfh.write(payload)
            dfh.flush()
        return new_key
    except BaseException:
        if direct_fd >= 0:
            os.close(direct_fd)
        if created_direct:
            _unlink_quietly(None, key_path, None)
        raise


def _load_signing_key(*, signing_key: bytes | None = None, create: bool) -> bytes:
    """Load the local HMAC signing key, optionally provisioning a 0600 key atomically on first write."""
    if signing_key is not None:
        return _validate_signing_key_bytes(signing_key)
    key_path = _resolve_signing_key_path()
    try:
        return _read_private_signing_key_file(key_path)
    except FileNotFoundError:
        if not create:
            raise DraftIntegrityError(
                f"Draft signing key not found at {key_path}; cannot verify HMAC signatures."
            ) from None

    try:
        dir_fd, pinned_parent = figure_waiver.open_pinned_dir(
            key_path.parent,
            create=True,
            mode=0o700,
            require_private_leaf=True,
            migrate_legacy_oase_parent=True,
        )
    except OSError as exc:
        raise DraftIntegrityError(
            f"Untrusted draft signing key directory {key_path.parent}: {exc}"
        ) from None

    fd = -1
    created_tmp = False
    tmp_name: str | None = None
    tmp_path: Path | None = None
    try:
        new_hex = secrets.token_hex(32)
        new_key = bytes.fromhex(new_hex)
        payload = (new_hex + "\n").encode("ascii")
        create_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        tmp_name = f".{key_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        tmp_path = pinned_parent / tmp_name
        try:
            if dir_fd is not None:
                fd = os.open(tmp_name, create_flags, 0o600, dir_fd=dir_fd)
            else:
                fd = os.open(str(tmp_path), create_flags, 0o600)
            created_tmp = True
        except OSError as exc:
            raise DraftIntegrityError(
                f"Could not create temporary draft signing key for {key_path}: {exc}"
            ) from None
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

        try:
            if _publish_key_via_link(tmp_name, tmp_path, key_path, dir_fd):
                return new_key
        except FileExistsError:
            return _read_private_signing_key_file(
                key_path, dir_fd=dir_fd, dir_path=pinned_parent
            )

        if fcntl is not None:
            resolved_key, replaced_tmp = _publish_key_via_flock(
                tmp_name, tmp_path, key_path, dir_fd, pinned_parent, new_key
            )
            if replaced_tmp:
                created_tmp = False
            return resolved_key

        return _publish_key_direct(key_path, payload, create_flags, new_key)
    finally:
        if fd >= 0:
            os.close(fd)
        if created_tmp:
            _unlink_quietly(tmp_name, tmp_path, dir_fd)
        if dir_fd is not None:
            os.close(dir_fd)


_OPEN_RO_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_LEGACY_STAGING_DIR_NAMES: frozenset[str] = frozenset(
    {"oase-mission-pane", "staged_drafts"}
)


def _open_pinned_regular_fd(
    path: Path,
    *,
    symlink_msg: str,
    untrusted_msg: str,
    missing_msg: str,
    non_regular_exc: type[Exception] = DraftStagingError,
    non_regular_msg: str | None = None,
    open_exc: type[Exception] = DraftStagingError,
    open_msg_prefix: str = "Cannot open file",
) -> int:
    """Open *path* via a pinned parent directory with ``O_NOFOLLOW`` and verify ``S_ISREG``."""
    if path.is_symlink():
        raise DraftIntegrityError(symlink_msg)
    try:
        parent_fd, pinned_parent = figure_waiver.open_pinned_dir(
            path.parent,
            create=False,
            require_private_leaf=False,
            allow_group_writable=True,
        )
    except FileNotFoundError:
        raise FileNotFoundError(missing_msg) from None
    except OSError as exc:
        raise DraftIntegrityError(f"{untrusted_msg}: {exc}") from None

    fd = -1
    try:
        try:
            if parent_fd is not None:
                fd = os.open(path.name, _OPEN_RO_FLAGS, dir_fd=parent_fd)
            else:
                fd = os.open(str(pinned_parent / path.name), _OPEN_RO_FLAGS)
        except FileNotFoundError:
            raise FileNotFoundError(missing_msg) from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DraftIntegrityError(symlink_msg) from None
            if exc.errno == errno.EISDIR:
                raise non_regular_exc(
                    non_regular_msg or f"Expected a regular file, got: {path}"
                ) from None
            raise open_exc(f"{open_msg_prefix} {path}: {exc}") from None
    finally:
        if parent_fd is not None:
            os.close(parent_fd)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise non_regular_exc(
                non_regular_msg or f"Expected a regular file, got: {path}"
            )
        out_fd = fd
        fd = -1
        return out_fd
    finally:
        if fd >= 0:
            os.close(fd)


def compute_file_sha256(
    path: Path | str, *, pin_parent: bool = False
) -> tuple[str, int]:
    """Computes lowercase 64-hex SHA-256 digest and byte size of a regular non-symlink file."""
    p = figure_waiver._abs_no_resolve(path) if pin_parent else Path(path)
    if pin_parent:
        fd = _open_pinned_regular_fd(
            p,
            symlink_msg=f"Refusing to hash symlink path: {p}",
            untrusted_msg=f"Refusing untrusted or symlinked path {p}",
            missing_msg=f"File does not exist: {p}",
        )
    else:
        if p.is_symlink():
            raise DraftIntegrityError(f"Refusing to hash symlink path: {p}")
        try:
            fd = os.open(str(p), _OPEN_RO_FLAGS)
        except FileNotFoundError:
            raise FileNotFoundError(f"File does not exist: {p}") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DraftIntegrityError(
                    f"Refusing to hash symlink path: {p}"
                ) from None
            if exc.errno == errno.EISDIR:
                raise DraftStagingError(f"Expected a regular file, got: {p}") from None
            raise DraftStagingError(f"Cannot open file {p}: {exc}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DraftStagingError(f"Expected a regular file, got: {p}")
        h = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
        return h.hexdigest(), total
    finally:
        if fd >= 0:
            os.close(fd)


def compute_sign_off_signature(
    *,
    receipt_id: str,
    payload_sha256: str,
    decision: str,
    reviewer: str,
    decided_at_utc: str,
    rationale: str,
    target_system: str | None = None,
    target_path_or_uri: str | None = None,
    draft_format: str | None = None,
    evidence_lock_sha256: str | None = None,
    signing_key: bytes | None = None,
) -> str:
    """Computes the keyed HMAC-SHA256 digest binding a human sign-off decision and promotion target."""
    key = _load_signing_key(signing_key=signing_key, create=True)
    canonical = _canonical_json_bytes(
        {
            "receipt_id": str(receipt_id),
            "payload_sha256": str(payload_sha256),
            "decision": str(decision),
            "reviewer": str(reviewer),
            "decided_at_utc": str(decided_at_utc),
            "rationale": str(rationale),
            "target_system": str(target_system or ""),
            "target_path_or_uri": target_path_or_uri,
            "draft_format": str(draft_format or ""),
            "evidence_lock_sha256": evidence_lock_sha256,
        }
    )
    return _hmac_sha256_hex(key, _SIGN_OFF_HMAC_DOMAIN, canonical)


def _compute_audit_entry_hash(
    entry_without_hash: Mapping[str, Any], *, signing_key: bytes
) -> str:
    return _hmac_sha256_hex(
        signing_key, _AUDIT_HMAC_DOMAIN, _canonical_json_bytes(dict(entry_without_hash))
    )


def _make_audit_entry(
    *,
    seq: int,
    event: str,
    from_status: str | None,
    to_status: str,
    timestamp_utc: str,
    actor: str,
    details: dict[str, Any],
    prev_entry_sha256: str | None,
    signing_key: bytes,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "seq": int(seq),
        "event": str(event),
        "from_status": from_status,
        "to_status": str(to_status),
        "timestamp_utc": str(timestamp_utc),
        "actor": str(actor),
        "details": dict(details),
        "prev_entry_sha256": prev_entry_sha256,
    }
    body["entry_sha256"] = _compute_audit_entry_hash(body, signing_key=signing_key)
    return body


def infer_draft_format(path: Path, target_system: str) -> str:
    """Infers a canonical `draft_format` from file extension and target system."""
    suffix = path.suffix.lower()
    target_lc = target_system.lower()
    if suffix == ".adf" or "allotrope" in target_lc:
        return "allotrope_adf"
    if suffix == ".sdf":
        return "benchling_sdf"
    if suffix in (".sll", ".wl", ".m") or "ecl" in target_lc:
        return "ecl_sll"
    if suffix == ".json":
        if "benchling" in target_lc:
            return "benchling_json"
        if "cro" in target_lc:
            return "cro_order_manifest"
        return "json"
    if suffix in (".md", ".markdown"):
        return "markdown_dossier"
    if suffix in (".txt", ".csv", ".tsv", ".yaml", ".yml", ".xml"):
        return "text"
    return "binary"


def _digest_equal(untrusted: str, expected: str) -> bool:
    """Constant-time hex SHA-256 comparison that fails closed on non-ASCII/non-hex inputs."""
    if not _SHA256_HEX_RE.match(untrusted) or not _SHA256_HEX_RE.match(expected):
        return False
    return hmac.compare_digest(untrusted, expected)


_LINE_BREAK_CHARS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
_PREVIEW_MAX_LINES = 5
_PREVIEW_MAX_LINE_CHARS = 200


class _IncrementalTextSummary:
    """Bounded-memory UTF-8 text/binary detector, line counter, and 5-line preview accumulator."""

    def __init__(self) -> None:
        self.is_binary = False
        self._line_count = 0
        self._preview_lines: list[str] = []
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._cur_parts: list[str] = []
        self._cur_len = 0
        self._in_line = False
        self._pending_cr = False

    def _commit_line(self) -> None:
        self._line_count += 1
        if len(self._preview_lines) < _PREVIEW_MAX_LINES:
            self._preview_lines.append("".join(self._cur_parts))
            self._cur_parts.clear()
            self._cur_len = 0
        self._in_line = False

    def _feed_text(self, piece: str) -> None:
        if self._pending_cr:
            self._pending_cr = False
            if piece.startswith("\n"):
                piece = piece[1:]
                if not piece:
                    return
        if len(self._preview_lines) >= _PREVIEW_MAX_LINES:
            ends_with_eol = piece[-1] in _LINE_BREAK_CHARS
            self._line_count += len(piece.splitlines()) - (0 if ends_with_eol else 1)
            self._pending_cr = piece[-1] == "\r"
            self._in_line = not ends_with_eol
            return

        lines = piece.splitlines(keepends=True)
        for idx, seg in enumerate(lines):
            has_eol = seg[-1] in _LINE_BREAK_CHARS
            if seg.endswith("\r\n"):
                content = seg[:-2]
            elif has_eol:
                content = seg[:-1]
            else:
                content = seg
            if content and self._cur_len < _PREVIEW_MAX_LINE_CHARS:
                take = content[: _PREVIEW_MAX_LINE_CHARS - self._cur_len]
                self._cur_parts.append(take)
                self._cur_len += len(take)
            if not has_eol:
                self._in_line = True
                self._pending_cr = False
                continue
            self._commit_line()
            self._pending_cr = seg.endswith("\r")
            if len(self._preview_lines) >= _PREVIEW_MAX_LINES:
                rem = len(lines) - (idx + 1)
                if rem > 0:
                    last_seg = lines[-1]
                    last_has_eol = last_seg[-1] in _LINE_BREAK_CHARS
                    self._line_count += rem - (0 if last_has_eol else 1)
                    self._in_line = not last_has_eol
                    self._pending_cr = last_seg[-1] == "\r"
                break

    def feed(self, chunk: bytes) -> None:
        if self.is_binary or not chunk:
            return
        if b"\x00" in chunk:
            self.is_binary = True
            return
        try:
            piece = self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError:
            self.is_binary = True
            return
        if piece:
            self._feed_text(piece)

    def finish(self) -> tuple[bool, int | None, list[str]]:
        if self.is_binary:
            return True, None, []
        try:
            tail = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            self.is_binary = True
            return True, None, []
        if tail:
            self._feed_text(tail)
        if self._in_line:
            self._commit_line()
        return False, self._line_count, list(self._preview_lines)


def _hash_open_fd(fd: int) -> tuple[str, int]:
    """Compute SHA-256 hex digest and byte length of an open regular file descriptor."""
    os.lseek(fd, 0, os.SEEK_SET)
    h = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        h.update(chunk)
        total += len(chunk)
    return h.hexdigest(), total


def _build_diff_summary(
    *,
    source_path: Path,
    payload_bytes: int,
    target_system: str,
    target_path_or_uri: str,
    draft_format: str,
    text_summary: tuple[bool, int | None, list[str]],
) -> dict[str, Any]:
    """Computes deterministic, non-fabricated payload metadata for human review."""
    is_binary, line_count, preview_lines = text_summary
    return {
        "source_filename": source_path.name,
        "payload_bytes": int(payload_bytes),
        "is_binary": is_binary,
        "line_count": line_count,
        "preview_lines": preview_lines,
        "target_system": target_system,
        "target_path_or_uri": target_path_or_uri,
        "draft_format": draft_format,
    }


def _build_readonly_review_fields(
    *,
    receipt_id: str,
    target_system: str,
    target_path_or_uri: str,
    draft_format: str,
    payload_sha256: str,
    payload_bytes: int,
    evidence_lock_sha256: str | None,
    capability_state: str,
) -> tuple[dict[str, Any], ...]:
    fields: list[dict[str, Any]] = [
        {
            "key": "receipt_id",
            "label": "Draft Receipt ID",
            "value": receipt_id,
            "readonly": True,
        },
        {
            "key": "target_system",
            "label": "Target System",
            "value": target_system,
            "readonly": True,
        },
        {
            "key": "draft_format",
            "label": "Draft Format",
            "value": draft_format,
            "readonly": True,
        },
        {
            "key": "target_path_or_uri",
            "label": "Target Path / URI",
            "value": target_path_or_uri,
            "readonly": True,
        },
        {
            "key": "payload_sha256",
            "label": "Payload SHA-256",
            "value": payload_sha256,
            "readonly": True,
        },
        {
            "key": "payload_bytes",
            "label": "Payload Bytes",
            "value": str(payload_bytes),
            "readonly": True,
        },
        {
            "key": "human_signoff_required",
            "label": "Human Sign-Off Required",
            "value": "true",
            "readonly": True,
        },
        {
            "key": "capability_state",
            "label": "Capability State",
            "value": capability_state,
            "readonly": True,
        },
    ]
    if evidence_lock_sha256:
        fields.append(
            {
                "key": "evidence_lock_sha256",
                "label": "Evidence Lock SHA-256",
                "value": evidence_lock_sha256,
                "readonly": True,
            }
        )
    return tuple(fields)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    figure_waiver.write_private_json(path, payload)


@dataclass(frozen=True)
class DraftStagingReceipt:
    """Immutable governed draft-stage write-back receipt (`oase.draft-staging-receipt.v1`)."""

    schema: str
    receipt_id: str
    created_at_utc: str
    status: str
    target_system: str
    target_path_or_uri: str
    draft_format: str
    human_signoff_required: bool
    payload_sha256: str
    payload_bytes: int
    evidence_lock_sha256: str | None
    evidence_lock_path: str | None
    staged_artifact_path: str
    source_path: str
    diff_summary: dict[str, Any]
    readonly_review_fields: tuple[dict[str, Any], ...]
    capability_state: str
    gate_policy: str
    sign_off: dict[str, Any] | None
    promoted_artifact_path: str | None
    promoted_at_utc: str | None
    audit_trail: tuple[dict[str, Any], ...]

    @property
    def sha256_payload(self) -> str:
        """Canonical alias for `payload_sha256`."""
        return self.payload_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "created_at_utc": self.created_at_utc,
            "status": self.status,
            "target_system": self.target_system,
            "target_path_or_uri": self.target_path_or_uri,
            "draft_format": self.draft_format,
            "human_signoff_required": self.human_signoff_required,
            "payload_sha256": self.payload_sha256,
            "sha256_payload": self.payload_sha256,
            "payload_bytes": self.payload_bytes,
            "evidence_lock_sha256": self.evidence_lock_sha256,
            "evidence_lock_path": self.evidence_lock_path,
            "staged_artifact_path": self.staged_artifact_path,
            "source_path": self.source_path,
            "diff_summary": json.loads(json.dumps(self.diff_summary)),
            "readonly_review_fields": [dict(f) for f in self.readonly_review_fields],
            "capability_state": self.capability_state,
            "gate_policy": self.gate_policy,
            "sign_off": dict(self.sign_off)
            if isinstance(self.sign_off, dict)
            else None,
            "promoted_artifact_path": self.promoted_artifact_path,
            "promoted_at_utc": self.promoted_at_utc,
            "audit_trail": [json.loads(json.dumps(e)) for e in self.audit_trail],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DraftStagingReceipt:
        if not isinstance(raw, Mapping):
            raise DraftStagingError(
                f"Receipt payload must be a JSON object, got {type(raw).__name__}"
            )
        schema = str(raw.get("schema") or "").strip()
        if schema != DRAFT_STAGING_RECEIPT_SCHEMA:
            raise DraftStagingError(
                f"Invalid receipt schema {schema!r}; expected {DRAFT_STAGING_RECEIPT_SCHEMA!r}."
            )
        receipt_id = str(raw.get("receipt_id") or "").strip()
        if not receipt_id:
            raise DraftStagingError("Receipt missing required non-empty `receipt_id`.")
        created_at_utc = str(raw.get("created_at_utc") or "").strip()
        if not created_at_utc:
            raise DraftStagingError("Receipt missing required `created_at_utc`.")
        status = str(raw.get("status") or "").strip()
        if status not in DRAFT_STAGING_STATUSES:
            raise DraftStagingError(
                f"Invalid receipt status {status!r}; expected one of {DRAFT_STAGING_STATUSES}."
            )
        target_system = str(raw.get("target_system") or "").strip()
        if not target_system or not _TARGET_SYSTEM_RE.match(target_system):
            raise DraftStagingError(
                f"Invalid or empty `target_system`: {target_system!r}."
            )
        target_path_or_uri = str(raw.get("target_path_or_uri") or "").strip()
        if not target_path_or_uri:
            raise DraftStagingError(
                "Receipt missing required non-empty `target_path_or_uri`."
            )
        draft_format = str(raw.get("draft_format") or "").strip()
        if not draft_format:
            raise DraftStagingError(
                "Receipt missing required non-empty `draft_format`."
            )

        if raw.get("human_signoff_required") is not True:
            raise DraftIntegrityError(
                "Fail-closed: `human_signoff_required` must strictly be `true` on every DraftStagingReceipt."
            )

        payload_sha256 = (
            str(raw.get("payload_sha256") or raw.get("sha256_payload") or "")
            .strip()
            .lower()
        )
        if not _SHA256_HEX_RE.match(payload_sha256):
            raise DraftIntegrityError(f"Invalid `payload_sha256`: {payload_sha256!r}.")
        if raw.get("sha256_payload") is not None:
            alias_sha = str(raw.get("sha256_payload") or "").strip().lower()
            if alias_sha != payload_sha256:
                raise DraftIntegrityError(
                    f"Mismatched `payload_sha256` ({payload_sha256}) vs `sha256_payload` ({alias_sha})."
                )

        payload_bytes_raw = raw.get("payload_bytes")
        if (
            isinstance(payload_bytes_raw, bool)
            or not isinstance(payload_bytes_raw, int)
            or payload_bytes_raw <= 0
        ):
            raise DraftStagingError(
                f"`payload_bytes` must be a positive integer, got {payload_bytes_raw!r}."
            )

        ev_sha_raw = raw.get("evidence_lock_sha256")
        ev_sha: str | None = None
        if ev_sha_raw is not None:
            ev_sha = str(ev_sha_raw).strip().lower()
            if not _SHA256_HEX_RE.match(ev_sha):
                raise DraftIntegrityError(
                    f"Invalid `evidence_lock_sha256`: {ev_sha_raw!r}."
                )
        ev_path = (
            str(raw.get("evidence_lock_path")).strip()
            if raw.get("evidence_lock_path")
            else None
        )

        staged_artifact_path = str(raw.get("staged_artifact_path") or "").strip()
        if not staged_artifact_path:
            raise DraftStagingError("Receipt missing required `staged_artifact_path`.")
        source_path = str(raw.get("source_path") or "").strip()

        diff_summary = raw.get("diff_summary")
        if not isinstance(diff_summary, dict):
            raise DraftStagingError("Receipt missing required object `diff_summary`.")

        raw_fields = raw.get("readonly_review_fields")
        if not isinstance(raw_fields, list):
            readonly_fields = _build_readonly_review_fields(
                receipt_id=receipt_id,
                target_system=target_system,
                target_path_or_uri=target_path_or_uri,
                draft_format=draft_format,
                payload_sha256=payload_sha256,
                payload_bytes=payload_bytes_raw,
                evidence_lock_sha256=ev_sha,
                capability_state=str(
                    raw.get("capability_state") or CAPABILITY_LOCAL_DETERMINISTIC
                ),
            )
        else:
            if not all(isinstance(f, dict) for f in raw_fields):
                raise DraftIntegrityError(
                    "Receipt `readonly_review_fields` must contain only JSON object entries."
                )
            readonly_fields = tuple(dict(f) for f in raw_fields)

        capability_state = str(
            raw.get("capability_state") or CAPABILITY_LOCAL_DETERMINISTIC
        ).strip()
        gate_policy = str(
            raw.get("gate_policy") or GATE_POLICY_LOGGED_NOT_GATED
        ).strip()

        sign_off_raw = raw.get("sign_off")
        sign_off: dict[str, Any] | None = (
            dict(sign_off_raw) if isinstance(sign_off_raw, dict) else None
        )

        promoted_artifact_path = (
            str(raw.get("promoted_artifact_path")).strip()
            if raw.get("promoted_artifact_path")
            else None
        )
        promoted_at_utc = (
            str(raw.get("promoted_at_utc")).strip()
            if raw.get("promoted_at_utc")
            else None
        )

        raw_trail = raw.get("audit_trail")
        if not isinstance(raw_trail, list) or not raw_trail:
            raise DraftIntegrityError(
                "Receipt missing required non-empty `audit_trail`."
            )
        if not all(isinstance(e, dict) for e in raw_trail):
            raise DraftIntegrityError(
                "Receipt `audit_trail` must contain only JSON object entries."
            )
        audit_trail = tuple(dict(e) for e in raw_trail)

        return cls(
            schema=schema,
            receipt_id=receipt_id,
            created_at_utc=created_at_utc,
            status=status,
            target_system=target_system,
            target_path_or_uri=target_path_or_uri,
            draft_format=draft_format,
            human_signoff_required=True,
            payload_sha256=payload_sha256,
            payload_bytes=payload_bytes_raw,
            evidence_lock_sha256=ev_sha,
            evidence_lock_path=ev_path,
            staged_artifact_path=staged_artifact_path,
            source_path=source_path,
            diff_summary=json.loads(json.dumps(diff_summary)),
            readonly_review_fields=readonly_fields,
            capability_state=capability_state,
            gate_policy=gate_policy,
            sign_off=sign_off,
            promoted_artifact_path=promoted_artifact_path,
            promoted_at_utc=promoted_at_utc,
            audit_trail=audit_trail,
        )


def load_receipt(receipt_path: Path | str) -> DraftStagingReceipt:
    """Loads and validates a `DraftStagingReceipt` JSON file fail-closed without following symlinks."""
    p = figure_waiver._abs_no_resolve(receipt_path)
    if p.is_symlink():
        raise DraftIntegrityError(f"Refusing symlinked DraftStagingReceipt path: {p}")
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    parent_fd: int | None = None
    fd = -1
    try:
        try:
            parent_fd, pinned_parent = figure_waiver.open_pinned_dir(
                p.parent,
                create=False,
                require_private_leaf=False,
                allow_group_writable=True,
            )
        except FileNotFoundError:
            raise FileNotFoundError(f"DraftStagingReceipt not found: {p}") from None
        except OSError as exc:
            raise DraftIntegrityError(
                f"Refusing untrusted or symlinked DraftStagingReceipt path {p}: {exc}"
            ) from None
        if parent_fd is not None:
            fd = os.open(p.name, open_flags, dir_fd=parent_fd)
        else:
            fd = os.open(str(pinned_parent / p.name), open_flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DraftIntegrityError(
                f"DraftStagingReceipt path is not a regular file: {p}"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(_MAX_RECEIPT_BYTES + 1)
    except FileNotFoundError:
        raise FileNotFoundError(f"DraftStagingReceipt not found: {p}") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DraftIntegrityError(
                f"Refusing symlinked DraftStagingReceipt path: {p}"
            ) from None
        raise DraftStagingError(
            f"Cannot open DraftStagingReceipt at {p}: {exc}"
        ) from None
    finally:
        if fd >= 0:
            os.close(fd)
        if parent_fd is not None:
            os.close(parent_fd)
    if len(raw_bytes) > _MAX_RECEIPT_BYTES:
        raise DraftIntegrityError(
            f"DraftStagingReceipt at {p} exceeds maximum size of {_MAX_RECEIPT_BYTES} bytes."
        )
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DraftIntegrityError(
            f"Malformed DraftStagingReceipt JSON at {p}: {exc}"
        ) from exc
    return DraftStagingReceipt.from_dict(parsed)


def _load_evidence_lock(evidence_lock_path: Path | str) -> tuple[str, str]:
    """Pin, stream-hash, and (for JSON) bounded-validate an evidence lock file."""
    ev_p = figure_waiver._abs_no_resolve(evidence_lock_path)
    ev_fd = _open_pinned_regular_fd(
        ev_p,
        symlink_msg=f"Refusing symlinked evidence lock path: {ev_p}",
        untrusted_msg=f"Refusing untrusted or symlinked evidence lock path {ev_p}",
        missing_msg=f"Evidence lock file does not exist: {ev_p}",
        non_regular_exc=FileNotFoundError,
        non_regular_msg=f"Evidence lock file does not exist: {ev_p}",
        open_exc=DraftIntegrityError,
        open_msg_prefix="Cannot open evidence lock file",
    )
    is_json_ev = ev_p.suffix.lower() == ".json"
    ev_h = hashlib.sha256()
    ev_bytes = 0
    ev_json_chunks: list[bytes] = []
    with os.fdopen(ev_fd, "rb") as ev_fh:
        while True:
            chunk = ev_fh.read(65536)
            if not chunk:
                break
            ev_h.update(chunk)
            ev_bytes += len(chunk)
            if is_json_ev:
                if ev_bytes > _MAX_RECEIPT_BYTES:
                    raise DraftIntegrityError(
                        f"Evidence lock JSON at {ev_p} exceeds maximum size of {_MAX_RECEIPT_BYTES} bytes."
                    )
                ev_json_chunks.append(chunk)
    if ev_bytes <= 0:
        raise DraftIntegrityError(f"Evidence lock file is empty (0 bytes): {ev_p}")
    if is_json_ev:
        try:
            json.loads(b"".join(ev_json_chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DraftIntegrityError(
                f"Evidence lock JSON at {ev_p} is malformed: {exc}"
            ) from exc
    return ev_h.hexdigest(), str(ev_p)


def _stream_copy_staged_artifact(
    src_fd: int,
    *,
    receipt_dir: Path,
    safe_name: str,
    expected_sha256: str,
    expected_bytes: int,
) -> tuple[Path, Path, tuple[bool, int | None, list[str]]]:
    """Create ``receipt_dir`` (0700) and stream ``src_fd`` into a verified 0600 staged file."""
    open_create = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        dir_fd, pinned_receipt_dir = figure_waiver.open_pinned_dir(
            receipt_dir,
            create=True,
            mode=0o700,
            require_private_leaf=True,
            migrate_legacy_dir_names=_LEGACY_STAGING_DIR_NAMES,
        )
    except OSError as exc:
        raise DraftIntegrityError(
            f"Refusing untrusted or symlinked staging directory {receipt_dir}: {exc}"
        ) from exc

    staged_artifact = pinned_receipt_dir / safe_name
    dst_fd = -1
    created_staged = False
    try:
        if dir_fd is not None:
            dst_fd = os.open(safe_name, open_create, 0o600, dir_fd=dir_fd)
        else:
            dst_fd = os.open(str(staged_artifact), open_create, 0o600)
        created_staged = True
        if hasattr(os, "fchmod"):
            os.fchmod(dst_fd, 0o600)

        os.lseek(src_fd, 0, os.SEEK_SET)
        h = hashlib.sha256()
        copied_bytes = 0
        summary_acc = _IncrementalTextSummary()
        with os.fdopen(src_fd, "rb", closefd=False) as src_fh:
            with os.fdopen(dst_fd, "wb") as dst_fh:
                dst_fd = -1
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                    copied_bytes += len(chunk)
                    dst_fh.write(chunk)
                    summary_acc.feed(chunk)
        copied_sha = h.hexdigest()
        if copied_sha != expected_sha256 or copied_bytes != expected_bytes:
            raise DraftIntegrityError(
                f"Staged copy hash mismatch: source={expected_sha256} ({expected_bytes} B) "
                f"!= staged={copied_sha} ({copied_bytes} B)"
            )
        created_staged = False
        return pinned_receipt_dir, staged_artifact, summary_acc.finish()
    except BaseException:
        # Close dst_fd before unlink so Windows can remove partially written staged files.
        if dst_fd >= 0:
            os.close(dst_fd)
            dst_fd = -1
        if created_staged:
            _unlink_quietly(safe_name, staged_artifact, dir_fd)
        raise
    finally:
        if dst_fd >= 0:
            os.close(dst_fd)
        if dir_fd is not None:
            os.close(dir_fd)


def stage_draft(
    input_path: Path | str,
    *,
    target_system: str,
    target_path_or_uri: str | None = None,
    draft_format: str | None = None,
    evidence_lock_path: Path | str | None = None,
    staging_dir: Path | str | None = None,
    campaign_dir: Path | str | None = None,
    actor: str | None = None,
    signing_key: bytes | None = None,
) -> tuple[DraftStagingReceipt, Path]:
    """Stages a validated draft payload into a governed staging directory with a SHA-256 receipt.

    Never promotes or writes to an external system; initial status is strictly
    `STAGED_AWAITING_SIGN_OFF` with `human_signoff_required=True`.
    """
    src = figure_waiver._abs_no_resolve(input_path)
    src_fd = _open_pinned_regular_fd(
        src,
        symlink_msg=f"Refusing to stage symlinked draft input: {src}",
        untrusted_msg=f"Refusing untrusted or symlinked draft input {src}",
        missing_msg=f"File does not exist: {src}",
        open_msg_prefix="Cannot open draft input",
    )
    try:
        payload_sha256, payload_bytes = _hash_open_fd(src_fd)
        if payload_bytes <= 0:
            raise DraftStagingError(
                f"Refusing to stage empty (0-byte) draft payload: {src}"
            )

        norm_target = str(target_system or "").strip()
        if not norm_target or not _TARGET_SYSTEM_RE.match(norm_target):
            raise ValueError(
                f"Invalid `target_system` {target_system!r}; must be non-empty alphanumeric/._:/- identifier."
            )

        safe_name = (
            _SAFE_FILENAME_RE.sub("_", src.name).strip("._") or "staged_draft.dat"
        )
        if not Path(safe_name).suffix and src.suffix:
            safe_name = f"{safe_name}{src.suffix}"

        norm_target_path = (
            str(target_path_or_uri or "").strip()
            or f"{norm_target}://drafts/{safe_name}"
        )
        norm_format = str(draft_format or "").strip() or infer_draft_format(
            src, norm_target
        )
        if not norm_format:
            raise ValueError("`draft_format` must be non-empty.")

        ev_sha: str | None = None
        ev_resolved_str: str | None = None
        if evidence_lock_path is not None and str(evidence_lock_path).strip():
            ev_sha, ev_resolved_str = _load_evidence_lock(evidence_lock_path)

        # Load/validate signing key BEFORE creating staging directories or artifacts.
        key = _load_signing_key(signing_key=signing_key, create=True)

        now_utc = _now_utc_iso()
        ts_compact = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        receipt_id = f"draft-{ts_compact}-{payload_sha256[:12]}-{secrets.token_hex(3)}"

        if staging_dir is not None and str(staging_dir).strip():
            base_staging = figure_waiver._abs_no_resolve(staging_dir)
        elif campaign_dir is not None and str(campaign_dir).strip():
            base_staging = figure_waiver._abs_no_resolve(campaign_dir) / "staged_drafts"
        else:
            base_staging = figure_waiver._abs_no_resolve(Path.cwd() / "staged_drafts")

        receipt_dir, staged_artifact, text_summary = _stream_copy_staged_artifact(
            src_fd,
            receipt_dir=base_staging / receipt_id,
            safe_name=safe_name,
            expected_sha256=payload_sha256,
            expected_bytes=payload_bytes,
        )
    finally:
        os.close(src_fd)

    diff_summary = _build_diff_summary(
        source_path=src,
        payload_bytes=payload_bytes,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
        text_summary=text_summary,
    )
    readonly_fields = _build_readonly_review_fields(
        receipt_id=receipt_id,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
        payload_sha256=payload_sha256,
        payload_bytes=payload_bytes,
        evidence_lock_sha256=ev_sha,
        capability_state=CAPABILITY_LOCAL_DETERMINISTIC,
    )
    first_entry = _make_audit_entry(
        seq=1,
        event=_EVENT_DRAFT_STAGED,
        from_status=None,
        to_status=STATUS_STAGED,
        timestamp_utc=now_utc,
        actor=str(actor or os.environ.get("USER") or "oase-staging"),
        details={
            "receipt_id": receipt_id,
            "target_system": norm_target,
            "target_path_or_uri": norm_target_path,
            "draft_format": norm_format,
            "source_path": str(src),
            "staged_artifact_path": str(staged_artifact),
            "payload_sha256": payload_sha256,
            "payload_bytes": payload_bytes,
            "evidence_lock_path": ev_resolved_str,
            "evidence_lock_sha256": ev_sha,
            "diff_summary_sha256": _canonical_sha256(diff_summary),
            "readonly_review_fields_sha256": _canonical_sha256(readonly_fields),
            "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
            "gate_policy": GATE_POLICY_LOGGED_NOT_GATED,
        },
        prev_entry_sha256=None,
        signing_key=key,
    )

    receipt = DraftStagingReceipt(
        schema=DRAFT_STAGING_RECEIPT_SCHEMA,
        receipt_id=receipt_id,
        created_at_utc=now_utc,
        status=STATUS_STAGED,
        target_system=norm_target,
        target_path_or_uri=norm_target_path,
        draft_format=norm_format,
        human_signoff_required=True,
        payload_sha256=payload_sha256,
        payload_bytes=payload_bytes,
        evidence_lock_sha256=ev_sha,
        evidence_lock_path=ev_resolved_str,
        staged_artifact_path=str(staged_artifact),
        source_path=str(src),
        diff_summary=diff_summary,
        readonly_review_fields=readonly_fields,
        capability_state=CAPABILITY_LOCAL_DETERMINISTIC,
        gate_policy=GATE_POLICY_LOGGED_NOT_GATED,
        sign_off=None,
        promoted_artifact_path=None,
        promoted_at_utc=None,
        audit_trail=(first_entry,),
    )

    receipt_path = receipt_dir / f"{receipt_id}.receipt.json"
    _atomic_write_json(receipt_path, receipt.to_dict())
    return receipt, receipt_path


def _normalize_decision(decision: str) -> str:
    raw = str(decision or "").strip().upper()
    if raw in ("APPROVE", "APPROVED"):
        return STATUS_APPROVED
    if raw in ("REJECT", "REJECTED"):
        return STATUS_REJECTED
    raise ValueError(
        f"Invalid sign-off decision {decision!r}; expected 'approve'/'APPROVED' or 'reject'/'REJECTED'."
    )


def _verify_staged_artifact_hash(receipt: DraftStagingReceipt) -> None:
    staged = figure_waiver._abs_no_resolve(receipt.staged_artifact_path)
    try:
        actual_sha, actual_bytes = compute_file_sha256(staged, pin_parent=True)
    except FileNotFoundError:
        raise DraftIntegrityError(f"Staged artifact missing: {staged}") from None
    if actual_sha != receipt.payload_sha256 or actual_bytes != receipt.payload_bytes:
        raise DraftIntegrityError(
            f"Staged artifact tampered: expected sha256={receipt.payload_sha256} ({receipt.payload_bytes} B), "
            f"observed sha256={actual_sha} ({actual_bytes} B) at {staged}"
        )


def _verify_evidence_lock_hash(receipt: DraftStagingReceipt) -> None:
    if receipt.evidence_lock_sha256 is None:
        return
    if not receipt.evidence_lock_path:
        raise DraftIntegrityError(
            "Receipt binds `evidence_lock_sha256` without `evidence_lock_path`."
        )
    ev_p = figure_waiver._abs_no_resolve(receipt.evidence_lock_path)
    try:
        actual_sha, _ = compute_file_sha256(ev_p, pin_parent=True)
    except FileNotFoundError:
        raise DraftIntegrityError(f"Bound evidence lock file missing: {ev_p}") from None
    if actual_sha != receipt.evidence_lock_sha256:
        raise DraftIntegrityError(
            f"Evidence lock hash mismatch: expected {receipt.evidence_lock_sha256}, observed {actual_sha}"
        )


def _verify_sign_off_signature(
    receipt: DraftStagingReceipt,
    *,
    check_status_consistency: bool = True,
    signing_key: bytes,
) -> None:
    if receipt.status == STATUS_STAGED and receipt.sign_off is not None:
        raise DraftIntegrityError(
            f"Receipt in status {STATUS_STAGED!r} must not carry a `sign_off` block."
        )
    if receipt.sign_off is None:
        raise DraftIntegrityError("Receipt missing required `sign_off` block.")
    so = receipt.sign_off
    reviewer = str(so.get("reviewer") or "").strip()
    rationale = str(so.get("rationale") or "").strip()
    decision = str(so.get("decision") or "").strip().upper()
    decided_at = str(so.get("decided_at_utc") or "").strip()
    sig = str(so.get("signature_sha256") or "").strip().lower()
    if (
        not reviewer
        or not rationale
        or decision not in SIGN_OFF_DECISIONS
        or not decided_at
    ):
        raise DraftIntegrityError("Incomplete `sign_off` block on DraftStagingReceipt.")
    alg = so.get("signature_algorithm")
    if alg is not None and str(alg).strip().lower() != SIGN_OFF_SIGNATURE_ALGORITHM:
        raise DraftIntegrityError(
            f"Unsupported sign-off signature algorithm: {alg!r}; expected {SIGN_OFF_SIGNATURE_ALGORITHM!r}."
        )
    expected_sig = compute_sign_off_signature(
        receipt_id=receipt.receipt_id,
        payload_sha256=receipt.payload_sha256,
        decision=decision,
        reviewer=reviewer,
        decided_at_utc=decided_at,
        rationale=rationale,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        signing_key=signing_key,
    )
    if not _digest_equal(sig, expected_sig):
        raise DraftIntegrityError("Sign-off signature verification failed.")
    if check_status_consistency and (
        (
            receipt.status in (STATUS_APPROVED, STATUS_PROMOTED)
            and decision != STATUS_APPROVED
        )
        or (receipt.status == STATUS_REJECTED and decision != STATUS_REJECTED)
    ):
        raise DraftIntegrityError(
            f"Sign-off decision {decision!r} contradicts receipt status {receipt.status!r}."
        )


_VALID_AUDIT_TRANSITIONS: dict[tuple[str | None, str], str] = {
    (None, STATUS_STAGED): _EVENT_DRAFT_STAGED,
    (STATUS_STAGED, STATUS_APPROVED): f"{_EVENT_SIGN_OFF_PREFIX}{STATUS_APPROVED}",
    (STATUS_STAGED, STATUS_REJECTED): f"{_EVENT_SIGN_OFF_PREFIX}{STATUS_REJECTED}",
    (STATUS_APPROVED, STATUS_PROMOTED): _EVENT_DRAFT_PROMOTED,
}


def _verify_staging_audit_entry(
    entry: Mapping[str, Any],
    details: Mapping[str, Any],
    receipt: DraftStagingReceipt,
) -> None:
    expected = (
        (entry.get("timestamp_utc"), receipt.created_at_utc),
        (details.get("receipt_id"), receipt.receipt_id),
        (details.get("target_system"), receipt.target_system),
        (details.get("target_path_or_uri"), receipt.target_path_or_uri),
        (details.get("draft_format"), receipt.draft_format),
        (details.get("source_path"), receipt.source_path),
        (details.get("staged_artifact_path"), receipt.staged_artifact_path),
        (details.get("payload_sha256"), receipt.payload_sha256),
        (details.get("payload_bytes"), receipt.payload_bytes),
        (details.get("evidence_lock_path"), receipt.evidence_lock_path),
        (details.get("evidence_lock_sha256"), receipt.evidence_lock_sha256),
        (details.get("diff_summary_sha256"), _canonical_sha256(receipt.diff_summary)),
        (
            details.get("readonly_review_fields_sha256"),
            _canonical_sha256(receipt.readonly_review_fields),
        ),
        (details.get("capability_state"), receipt.capability_state),
        (details.get("gate_policy"), receipt.gate_policy),
    )
    if any(actual != want for actual, want in expected):
        raise DraftIntegrityError(
            "Audit trail staging entry contradicts receipt payload/artifact metadata."
        )


def _verify_signoff_audit_entry(se: Mapping[str, Any], so: Mapping[str, Any]) -> None:
    se_details = se.get("details") or {}
    if (
        str(se.get("actor") or "").strip() != str(so.get("reviewer") or "").strip()
        or str(se.get("timestamp_utc") or "").strip()
        != str(so.get("decided_at_utc") or "").strip()
        or str(se_details.get("decision") or "").strip().upper()
        != str(so.get("decision") or "").strip().upper()
        or str(se_details.get("rationale") or "").strip()
        != str(so.get("rationale") or "").strip()
        or not _digest_equal(
            str(se_details.get("signature_sha256") or "").strip().lower(),
            str(so.get("signature_sha256") or "").strip().lower(),
        )
    ):
        raise DraftIntegrityError(
            "Audit trail HUMAN_SIGN_OFF entry contradicts receipt `sign_off` block."
        )


def _verify_audit_chain(receipt: DraftStagingReceipt, *, signing_key: bytes) -> None:
    if not receipt.audit_trail:
        raise DraftIntegrityError("Receipt missing required non-empty `audit_trail`.")
    prev_hash: str | None = None
    prev_status: str | None = None
    signoff_entries: list[dict[str, Any]] = []
    for idx, entry in enumerate(receipt.audit_trail, start=1):
        if entry.get("seq") != idx:
            raise DraftIntegrityError(
                f"Audit trail sequence gap at index {idx}: got seq={entry.get('seq')!r}"
            )
        if entry.get("prev_entry_sha256") != prev_hash:
            raise DraftIntegrityError(
                f"Audit trail chain broken at seq={idx}: prev={entry.get('prev_entry_sha256')!r} != {prev_hash!r}"
            )
        recorded_hash = str(entry.get("entry_sha256") or "").strip().lower()
        body = {k: v for k, v in entry.items() if k != "entry_sha256"}
        expected_hash = _compute_audit_entry_hash(body, signing_key=signing_key)
        if not _digest_equal(recorded_hash, expected_hash):
            raise DraftIntegrityError(
                f"Audit trail entry tampered at seq={idx}: HMAC verification failed."
            )

        from_status = entry.get("from_status")
        to_status = str(entry.get("to_status") or "").strip().upper()
        event = str(entry.get("event") or "").strip()
        if from_status != prev_status:
            raise DraftIntegrityError(
                f"Audit trail transition discontinuity at seq={idx}: "
                f"from_status={from_status!r} != prior to_status={prev_status!r}."
            )
        expected_event = _VALID_AUDIT_TRANSITIONS.get((from_status, to_status))
        if expected_event is None or event != expected_event:
            raise DraftIntegrityError(
                f"Audit trail invalid transition/event at seq={idx}: "
                f"event={event!r} ({from_status!r} -> {to_status!r})."
            )
        details = entry.get("details")
        if not isinstance(details, Mapping):
            raise DraftIntegrityError(
                f"Audit trail entry at seq={idx} missing object `details`."
            )
        if idx == 1:
            _verify_staging_audit_entry(entry, details, receipt)
        if event.startswith(_EVENT_SIGN_OFF_PREFIX):
            signoff_entries.append(dict(entry))
        if event == _EVENT_DRAFT_PROMOTED:
            if (
                entry.get("timestamp_utc") != receipt.promoted_at_utc
                or details.get("payload_sha256") != receipt.payload_sha256
                or details.get("payload_bytes") != receipt.payload_bytes
                or details.get("promoted_artifact_path")
                != receipt.promoted_artifact_path
            ):
                raise DraftIntegrityError(
                    "Audit trail promotion entry contradicts receipt promoted payload metadata."
                )
        prev_hash = recorded_hash
        prev_status = to_status

    if receipt.status != STATUS_PROMOTED and (
        receipt.promoted_artifact_path is not None
        or receipt.promoted_at_utc is not None
    ):
        raise DraftIntegrityError(
            f"Unpromoted receipt in status {receipt.status!r} must not carry "
            "`promoted_artifact_path` or `promoted_at_utc`."
        )

    last_to = str(receipt.audit_trail[-1].get("to_status") or "").strip().upper()
    if last_to != receipt.status:
        raise DraftIntegrityError(
            f"Audit trail final to_status {last_to!r} contradicts receipt status {receipt.status!r}."
        )
    if receipt.status == STATUS_STAGED:
        if len(receipt.audit_trail) != 1 or signoff_entries:
            raise DraftIntegrityError(
                "STAGED receipt audit trail must contain only the initial DRAFT_STAGED entry."
            )
        return
    if len(signoff_entries) != 1 or receipt.sign_off is None:
        raise DraftIntegrityError(
            f"Receipt in status {receipt.status!r} must have exactly one matching HUMAN_SIGN_OFF audit entry."
        )
    _verify_signoff_audit_entry(signoff_entries[0], receipt.sign_off)


def _assert_regular_or_absent_target(
    dest_name: str, dest_file: Path, dest_dir_fd: int | None
) -> None:
    if dest_dir_fd is not None:
        try:
            existing_st = os.stat(dest_name, dir_fd=dest_dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(existing_st.st_mode):
            raise DraftIntegrityError(
                f"Refusing to overwrite symlinked or non-regular promotion target: {dest_file}"
            )
        return
    if dest_file.is_symlink():
        raise DraftIntegrityError(
            f"Refusing to overwrite symlinked promotion target: {dest_file}"
        )


def _create_promote_temp_file(
    pinned_dest_dir: Path, dest_dir_fd: int | None
) -> tuple[int, str | None, Path | None]:
    open_tmp = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    for _ in range(16):
        cand = f".promote_{secrets.token_hex(8)}.tmp"
        try:
            if dest_dir_fd is not None:
                return os.open(cand, open_tmp, 0o600, dir_fd=dest_dir_fd), cand, None
            cand_path = pinned_dest_dir / cand
            return os.open(str(cand_path), open_tmp, 0o600), None, cand_path
        except FileExistsError:
            continue
    raise DraftStagingError(f"Unable to allocate temporary file in {pinned_dest_dir}")


def _atomic_promote_verified_file(
    staged_file: Path,
    dest_dir: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
) -> tuple[Path, str, int]:
    """Stream *staged_file* once (O_NOFOLLOW), verify SHA-256 before commit, and atomically replace via pinned dir_fd."""
    abs_staged = figure_waiver._abs_no_resolve(staged_file)
    if abs_staged.is_symlink():
        raise DraftIntegrityError(
            f"Refusing to promote symlinked staged artifact: {abs_staged}"
        )
    abs_dest_dir = figure_waiver._abs_no_resolve(dest_dir)
    if abs_dest_dir.is_symlink():
        raise DraftIntegrityError(
            f"Refusing to promote into symlinked destination directory: {abs_dest_dir}"
        )

    dest_name = abs_staged.name
    open_ro = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    staged_dir_fd: int | None = None
    try:
        try:
            staged_dir_fd, pinned_staged_dir = figure_waiver.open_pinned_dir(
                abs_staged.parent, create=False, require_private_leaf=False
            )
        except OSError as exc:
            raise DraftIntegrityError(
                f"Refusing untrusted or symlinked staged artifact path {abs_staged}: {exc}"
            ) from None
        try:
            if staged_dir_fd is not None:
                src_fd = os.open(abs_staged.name, open_ro, dir_fd=staged_dir_fd)
            else:
                src_fd = os.open(str(pinned_staged_dir / abs_staged.name), open_ro)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DraftIntegrityError(
                    f"Refusing to promote symlinked staged artifact: {abs_staged}"
                ) from None
            raise DraftIntegrityError(
                f"Cannot open staged artifact {abs_staged}: {exc}"
            ) from None
    finally:
        if staged_dir_fd is not None:
            os.close(staged_dir_fd)

    dest_dir_fd: int | None = None
    tmp_name: str | None = None
    tmp_path: Path | None = None
    tmp_fd = -1
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise DraftIntegrityError(
                f"Staged artifact is not a regular file: {staged_file}"
            )

        try:
            dest_dir_fd, pinned_dest_dir = figure_waiver.open_pinned_dir(
                abs_dest_dir, create=True, mode=0o700, require_private_leaf=True
            )
        except OSError as exc:
            raise DraftIntegrityError(
                f"Refusing untrusted or symlinked promotion destination {abs_dest_dir}: {exc}"
            ) from None
        dest_file = pinned_dest_dir / dest_name

        _assert_regular_or_absent_target(dest_name, dest_file, dest_dir_fd)
        tmp_fd, tmp_name, tmp_path = _create_promote_temp_file(
            pinned_dest_dir, dest_dir_fd
        )

        h = hashlib.sha256()
        total = 0
        with os.fdopen(src_fd, "rb") as src_fh:
            src_fd = -1
            with os.fdopen(tmp_fd, "wb") as dst_fh:
                tmp_fd = -1
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
                    total += len(chunk)
                    dst_fh.write(chunk)
                if hasattr(os, "fchmod"):
                    os.fchmod(dst_fh.fileno(), 0o600)

        promoted_sha = h.hexdigest()
        if not hmac.compare_digest(promoted_sha, expected_sha256) or (
            total != expected_bytes
        ):
            raise DraftIntegrityError(
                f"Staged artifact tampered during promotion at {staged_file}: "
                f"expected sha256={expected_sha256} ({expected_bytes} B), "
                f"observed sha256={promoted_sha} ({total} B)"
            )

        _assert_regular_or_absent_target(dest_name, dest_file, dest_dir_fd)
        if dest_dir_fd is not None and tmp_name is not None:
            os.replace(
                tmp_name,
                dest_name,
                src_dir_fd=dest_dir_fd,
                dst_dir_fd=dest_dir_fd,
            )
            tmp_name = None
        else:
            assert tmp_path is not None
            os.replace(tmp_path, dest_file)
            tmp_path = None
        return dest_file, promoted_sha, total
    finally:
        if src_fd >= 0:
            os.close(src_fd)
        if tmp_fd >= 0:
            os.close(tmp_fd)
        _unlink_quietly(tmp_name, tmp_path, dest_dir_fd)
        if dest_dir_fd is not None:
            os.close(dest_dir_fd)


def record_sign_off(
    receipt_path: Path | str,
    *,
    decision: str,
    reviewer: str,
    rationale: str,
    signing_key: bytes | None = None,
) -> DraftStagingReceipt:
    """Records an auditable human sign-off (`APPROVED` or `REJECTED`) on a staged draft receipt."""
    norm_decision = _normalize_decision(decision)
    norm_reviewer = str(reviewer or "").strip()
    norm_rationale = str(rationale or "").strip()
    if not norm_reviewer:
        raise ValueError("Human sign-off requires a non-empty `reviewer`.")
    if not norm_rationale:
        raise ValueError("Human sign-off requires a non-empty `rationale`.")

    rpath = figure_waiver._abs_no_resolve(receipt_path)
    receipt = load_receipt(rpath)

    if receipt.status == STATUS_REJECTED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already REJECTED; cannot transition to {norm_decision}."
        )
    if receipt.status == STATUS_PROMOTED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already PROMOTED; sign-off is immutable."
        )
    if receipt.status == STATUS_APPROVED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is already APPROVED; cannot re-sign."
        )
    if receipt.status != STATUS_STAGED:
        raise DraftStagingError(
            f"Receipt {receipt.receipt_id} is in status {receipt.status!r}; expected {STATUS_STAGED!r}."
        )

    key = _load_signing_key(signing_key=signing_key, create=False)
    # Verify staged payload & audit chain integrity BEFORE accepting a human sign-off
    _verify_staged_artifact_hash(receipt)
    _verify_evidence_lock_hash(receipt)
    _verify_audit_chain(receipt, signing_key=key)

    decided_at = _now_utc_iso()
    sig_sha256 = compute_sign_off_signature(
        receipt_id=receipt.receipt_id,
        payload_sha256=receipt.payload_sha256,
        decision=norm_decision,
        reviewer=norm_reviewer,
        decided_at_utc=decided_at,
        rationale=norm_rationale,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        signing_key=key,
    )
    sign_off_block: dict[str, Any] = {
        "reviewer": norm_reviewer,
        "decision": norm_decision,
        "decided_at_utc": decided_at,
        "rationale": norm_rationale,
        "signature_algorithm": SIGN_OFF_SIGNATURE_ALGORITHM,
        "signature_sha256": sig_sha256,
    }
    prev_hash = receipt.audit_trail[-1]["entry_sha256"]
    new_entry = _make_audit_entry(
        seq=len(receipt.audit_trail) + 1,
        event=f"{_EVENT_SIGN_OFF_PREFIX}{norm_decision}",
        from_status=receipt.status,
        to_status=norm_decision,
        timestamp_utc=decided_at,
        actor=norm_reviewer,
        details={
            "decision": norm_decision,
            "rationale": norm_rationale,
            "signature_sha256": sig_sha256,
        },
        prev_entry_sha256=prev_hash,
        signing_key=key,
    )

    updated = DraftStagingReceipt(
        schema=receipt.schema,
        receipt_id=receipt.receipt_id,
        created_at_utc=receipt.created_at_utc,
        status=norm_decision,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        human_signoff_required=True,
        payload_sha256=receipt.payload_sha256,
        payload_bytes=receipt.payload_bytes,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        evidence_lock_path=receipt.evidence_lock_path,
        staged_artifact_path=receipt.staged_artifact_path,
        source_path=receipt.source_path,
        diff_summary=receipt.diff_summary,
        readonly_review_fields=receipt.readonly_review_fields,
        capability_state=receipt.capability_state,
        gate_policy=receipt.gate_policy,
        sign_off=sign_off_block,
        promoted_artifact_path=None,
        promoted_at_utc=None,
        audit_trail=(*receipt.audit_trail, new_entry),
    )
    _atomic_write_json(rpath, updated.to_dict())
    return updated


def promote_draft(
    receipt_path: Path | str,
    *,
    destination_dir: Path | str,
    actor: str | None = None,
    signing_key: bytes | None = None,
) -> DraftStagingReceipt:
    """Promotes an `APPROVED` draft to `destination_dir` after full cryptographic verification.

    Fail-closed:
    - Refuses with `DraftNotApprovedError` (subclass of `PermissionError`) if status != `APPROVED`.
    - Refuses with `DraftIntegrityError` if staged file hash, evidence lock hash, sign-off
      HMAC signature, or audit chain has been tampered with.
    - Streams the staged artifact once via `O_NOFOLLOW`, verifies its SHA-256 before
      atomically committing via `os.replace`, preventing TOCTOU swaps.
    """
    rpath = figure_waiver._abs_no_resolve(receipt_path)
    receipt = load_receipt(rpath)

    if receipt.status != STATUS_APPROVED:
        raise DraftNotApprovedError(
            f"Fail-closed: cannot promote draft {receipt.receipt_id} in status {receipt.status!r}; "
            f"explicit human sign-off (`{STATUS_APPROVED}`) is required first."
        )

    key = _load_signing_key(signing_key=signing_key, create=False)
    _verify_sign_off_signature(receipt, check_status_consistency=False, signing_key=key)
    if str((receipt.sign_off or {}).get("decision") or "").upper() != STATUS_APPROVED:
        raise DraftNotApprovedError(
            f"Fail-closed: receipt {receipt.receipt_id} sign_off.decision is not {STATUS_APPROVED}."
        )
    _verify_evidence_lock_hash(receipt)
    _verify_audit_chain(receipt, signing_key=key)

    # Validate receipt parent dir before committing promoted artifact so we fail closed with no side effects.
    try:
        rcpt_dir_fd, _ = figure_waiver.open_pinned_dir(
            rpath.parent, create=False, require_private_leaf=True
        )
    except OSError as exc:
        raise DraftIntegrityError(
            f"Refusing promotion for receipt in untrusted or symlinked directory {rpath.parent}: {exc}"
        ) from exc
    if rcpt_dir_fd is not None:
        os.close(rcpt_dir_fd)

    dest_file, promoted_sha, promoted_bytes = _atomic_promote_verified_file(
        Path(receipt.staged_artifact_path),
        Path(destination_dir),
        expected_sha256=receipt.payload_sha256,
        expected_bytes=receipt.payload_bytes,
    )
    dest_dir = dest_file.parent

    promoted_at = _now_utc_iso()
    prev_hash = receipt.audit_trail[-1]["entry_sha256"]
    promo_entry = _make_audit_entry(
        seq=len(receipt.audit_trail) + 1,
        event=_EVENT_DRAFT_PROMOTED,
        from_status=receipt.status,
        to_status=STATUS_PROMOTED,
        timestamp_utc=promoted_at,
        actor=str(
            actor
            or (receipt.sign_off or {}).get("reviewer")
            or os.environ.get("USER")
            or "oase-promote"
        ),
        details={
            "destination_dir": str(dest_dir),
            "promoted_artifact_path": str(dest_file),
            "payload_sha256": promoted_sha,
            "payload_bytes": promoted_bytes,
        },
        prev_entry_sha256=prev_hash,
        signing_key=key,
    )

    updated = DraftStagingReceipt(
        schema=receipt.schema,
        receipt_id=receipt.receipt_id,
        created_at_utc=receipt.created_at_utc,
        status=STATUS_PROMOTED,
        target_system=receipt.target_system,
        target_path_or_uri=receipt.target_path_or_uri,
        draft_format=receipt.draft_format,
        human_signoff_required=True,
        payload_sha256=receipt.payload_sha256,
        payload_bytes=receipt.payload_bytes,
        evidence_lock_sha256=receipt.evidence_lock_sha256,
        evidence_lock_path=receipt.evidence_lock_path,
        staged_artifact_path=receipt.staged_artifact_path,
        source_path=receipt.source_path,
        diff_summary=receipt.diff_summary,
        readonly_review_fields=receipt.readonly_review_fields,
        capability_state=receipt.capability_state,
        gate_policy=receipt.gate_policy,
        sign_off=receipt.sign_off,
        promoted_artifact_path=str(dest_file),
        promoted_at_utc=promoted_at,
        audit_trail=(*receipt.audit_trail, promo_entry),
    )
    _atomic_write_json(rpath, updated.to_dict())
    return updated


def _verify_promoted_artifact_hash(receipt: DraftStagingReceipt) -> None:
    if not receipt.promoted_artifact_path:
        raise DraftIntegrityError(
            "status is PROMOTED but `promoted_artifact_path` is empty."
        )
    psha, pbytes = compute_file_sha256(
        Path(receipt.promoted_artifact_path), pin_parent=True
    )
    if psha != receipt.payload_sha256 or pbytes != receipt.payload_bytes:
        raise DraftIntegrityError(
            f"expected {receipt.payload_sha256} ({receipt.payload_bytes} B), "
            f"observed {psha} ({pbytes} B)"
        )


def verify_receipt(
    receipt_path: Path | str,
    *,
    signing_key: bytes | None = None,
) -> dict[str, Any]:
    """Audits a `DraftStagingReceipt` and its staged/promoted artifacts end-to-end."""
    rpath = figure_waiver._abs_no_resolve(receipt_path)
    errors: list[str] = []
    checks: dict[str, str] = {
        "schema": "FAIL",
        "staged_payload_sha256": "NOT_ASSESSED",
        "evidence_lock_sha256": "NOT_ASSESSED",
        "sign_off_signature": "NOT_ASSESSED",
        "audit_chain": "NOT_ASSESSED",
        "promoted_payload_sha256": "NOT_ASSESSED",
    }

    try:
        receipt = load_receipt(rpath)
        checks["schema"] = "PASS"
    except (FileNotFoundError, DraftStagingError, ValueError) as exc:
        errors.append(f"schema: {exc}")
        return {
            "valid": False,
            "receipt_path": str(rpath),
            "receipt_id": None,
            "status": None,
            "checks": checks,
            "errors": errors,
            "capability_state": CAPABILITY_LOCAL_DETERMINISTIC,
            "gate_policy": GATE_POLICY_LOGGED_NOT_GATED,
        }

    try:
        _verify_staged_artifact_hash(receipt)
        checks["staged_payload_sha256"] = "PASS"
    except (DraftStagingError, FileNotFoundError, OSError) as exc:
        checks["staged_payload_sha256"] = "FAIL"
        errors.append(f"staged_payload_sha256: {exc}")

    if receipt.evidence_lock_sha256 is not None:
        try:
            _verify_evidence_lock_hash(receipt)
            checks["evidence_lock_sha256"] = "PASS"
        except (DraftStagingError, FileNotFoundError, OSError) as exc:
            checks["evidence_lock_sha256"] = "FAIL"
            errors.append(f"evidence_lock_sha256: {exc}")

    key: bytes | None = None
    key_err: str | None = None
    try:
        key = _load_signing_key(signing_key=signing_key, create=False)
    except DraftIntegrityError as exc:
        key_err = str(exc)

    if (
        receipt.status in (STATUS_APPROVED, STATUS_REJECTED, STATUS_PROMOTED)
        or receipt.sign_off is not None
    ):
        if key is None:
            checks["sign_off_signature"] = "FAIL"
            errors.append(f"sign_off_signature: {key_err}")
        else:
            try:
                _verify_sign_off_signature(receipt, signing_key=key)
                checks["sign_off_signature"] = "PASS"
            except DraftIntegrityError as exc:
                checks["sign_off_signature"] = "FAIL"
                errors.append(f"sign_off_signature: {exc}")

    if key is None:
        checks["audit_chain"] = "FAIL"
        errors.append(f"audit_chain: {key_err}")
    else:
        try:
            _verify_audit_chain(receipt, signing_key=key)
            checks["audit_chain"] = "PASS"
        except DraftIntegrityError as exc:
            checks["audit_chain"] = "FAIL"
            errors.append(f"audit_chain: {exc}")

    if receipt.status == STATUS_PROMOTED:
        try:
            _verify_promoted_artifact_hash(receipt)
            checks["promoted_payload_sha256"] = "PASS"
        except (DraftStagingError, FileNotFoundError, OSError) as exc:
            checks["promoted_payload_sha256"] = "FAIL"
            errors.append(f"promoted_payload_sha256: {exc}")

    return {
        "valid": len(errors) == 0,
        "receipt_path": str(rpath),
        "receipt_id": receipt.receipt_id,
        "status": receipt.status,
        "target_system": receipt.target_system,
        "draft_format": receipt.draft_format,
        "payload_sha256": receipt.payload_sha256,
        "human_signoff_required": receipt.human_signoff_required,
        "checks": checks,
        "errors": errors,
        "capability_state": receipt.capability_state,
        "gate_policy": receipt.gate_policy,
    }


def _lstat_entry(dir_fd: int | None, dir_path: Path, name: str) -> os.stat_result:
    if dir_fd is not None:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    return os.lstat(dir_path / name)


def _collect_subdir_receipts(sub_fd: int | None, sub_path: Path) -> list[Path]:
    """Lists non-symlink regular `*.receipt.json` children of a pinned subdirectory."""
    try:
        sub_names = sorted(
            os.listdir(sub_fd) if sub_fd is not None else os.listdir(sub_path)
        )
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DraftIntegrityError(
            f"Cannot inspect staging subdirectory {sub_path}: {exc}"
        ) from None

    found: list[Path] = []
    for child in sub_names:
        if not child.endswith(".receipt.json"):
            continue
        child_path = sub_path / child
        try:
            child_st = _lstat_entry(sub_fd, sub_path, child)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(child_st.st_mode):
            raise DraftIntegrityError(
                f"Refusing symlinked DraftStagingReceipt path: {child_path}"
            )
        if not stat.S_ISREG(child_st.st_mode):
            raise DraftIntegrityError(
                f"DraftStagingReceipt path is not a regular file: {child_path}"
            )
        found.append(child_path)
    return found


def _collect_staged_receipt_candidates(
    base_fd: int | None, pinned_base: Path
) -> list[Path]:
    """Enumerates top-level and one-level-nested `*.receipt.json` files without following symlinks."""
    use_fd = base_fd is not None and os.listdir in getattr(os, "supports_fd", ())
    fd_arg = base_fd if use_fd else None
    try:
        names = sorted(
            os.listdir(fd_arg) if fd_arg is not None else os.listdir(pinned_base)
        )
    except OSError as exc:
        raise DraftIntegrityError(
            f"Cannot inspect staging directory {pinned_base}: {exc}"
        ) from None

    dir_flags = (
        (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        if fd_arg is not None
        else 0
    )
    top_candidates: list[Path] = []
    sub_candidates: list[Path] = []
    for name in names:
        entry_path = pinned_base / name
        try:
            st = _lstat_entry(fd_arg, pinned_base, name)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            if name.endswith(".receipt.json"):
                raise DraftIntegrityError(
                    f"Refusing symlinked DraftStagingReceipt path: {entry_path}"
                )
            raise DraftIntegrityError(
                f"Refusing symlinked entry in staging directory: {entry_path}"
            )
        if name.endswith(".receipt.json"):
            if not stat.S_ISREG(st.st_mode):
                raise DraftIntegrityError(
                    f"DraftStagingReceipt path is not a regular file: {entry_path}"
                )
            top_candidates.append(entry_path)
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if fd_arg is not None:
            try:
                sub_fd = os.open(name, dir_flags, dir_fd=fd_arg)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno in (
                    errno.ELOOP,
                    errno.ENOTDIR,
                    getattr(errno, "EMLINK", -1),
                ):
                    raise DraftIntegrityError(
                        f"Refusing symlinked or non-directory staging subdirectory: {entry_path}"
                    ) from None
                raise DraftIntegrityError(
                    f"Cannot inspect staging subdirectory {entry_path}: {exc}"
                ) from None
            try:
                sub_candidates.extend(_collect_subdir_receipts(sub_fd, entry_path))
            finally:
                os.close(sub_fd)
        else:
            if entry_path.is_symlink():
                raise DraftIntegrityError(
                    f"Refusing symlinked staging subdirectory: {entry_path}"
                )
            sub_candidates.extend(_collect_subdir_receipts(None, entry_path))

    return top_candidates + sub_candidates


def list_staged_drafts(
    staging_dir: Path | str,
    *,
    status_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Lists all `DraftStagingReceipt` JSON files under `staging_dir` (newest first).

    Never fabricates drafts when `staging_dir` does not exist or is empty.
    Fails closed (`DraftIntegrityError`) if `staging_dir`, any traversed ancestor,
    any subdirectory entry, or any `*.receipt.json` candidate is a symlink.
    """
    base = figure_waiver._abs_no_resolve(staging_dir)
    if base.is_symlink():
        raise DraftIntegrityError(f"Refusing symlinked staging directory: {base}")

    try:
        with figure_waiver.pinned_dir(
            base,
            create=False,
            require_private_leaf=False,
            allow_group_writable=True,
        ) as (base_fd, pinned_base):
            norm_filter = str(status_filter or "").strip().upper() or None
            if norm_filter is not None and norm_filter not in DRAFT_STAGING_STATUSES:
                raise ValueError(
                    f"Invalid status_filter {status_filter!r}; expected one of {DRAFT_STAGING_STATUSES}."
                )
            candidates = _collect_staged_receipt_candidates(base_fd, pinned_base)
    except FileNotFoundError:
        return []
    except DraftStagingError:
        raise
    except OSError as exc:
        raise DraftIntegrityError(
            f"Refusing untrusted or symlinked staging directory {base}: {exc}"
        ) from None

    rows: list[dict[str, Any]] = []
    for rpath in candidates:
        receipt = load_receipt(rpath)
        if norm_filter is not None and receipt.status != norm_filter:
            continue
        entry = receipt.to_dict()
        entry["receipt_path"] = str(rpath)
        rows.append(entry)

    rows.sort(key=lambda r: str(r.get("created_at_utc") or ""), reverse=True)
    return rows
