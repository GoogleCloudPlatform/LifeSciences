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

"""One way to read and write durable program state.

A drug discovery campaign runs three to six years. The scientist who opens
``program-state/`` in 2030 will not be the one who wrote it, will not have the
conversation that produced it, and cannot ask. Everything they need has to be
*in the file*:

* ``schema_version`` -- so a 2030 reader can tell whether it understands the
  shape, and migrate if it does not.
* ``written_by``     -- so a surprising value can be traced to the code that
  produced it, four years after that code was rewritten.
* ``written_at``     -- so two disagreeing files can be ordered.

None of the fifteen files in ``program-state/`` carried any of this before this
module, against the explicit promise in Part VIII of the philosophy.

Corruption is not silently repaired
-----------------------------------
Two existing modules do this::

    try:
        data = json.load(f)
    except Exception:
        pass          # core/dormant_vault.py -- then seeds defaults
        ...
    except Exception:
        file_history = []   # core/evolution_manager.py -- then appends

Both silently replace a damaged durable store with an empty one and carry on. In
a store whose entire purpose is to outlive the people using it, that is the
worst available behaviour: the data is gone and nothing says so.

``read_state`` raises on corruption by default. Where a caller genuinely must
continue, ``on_corrupt="quarantine"`` moves the damaged file aside with a
timestamp and *then* raises, so the bytes survive for forensics. There is no
option that discards data quietly.

Envelope shapes
---------------
Two, because the existing files are a mix of JSON objects and JSON arrays.

*Object payload* -- metadata goes in a reserved ``_meta`` key alongside the
existing keys::

    {"_meta": {...}, "session_id": "...", ...}

This is deliberately impure. A separate wrapper would be cleaner, but it would
break every ``json.load(f)["session_id"]`` in the codebase, and a foundation
unit that breaks the world does not get merged. The purity can be recovered
later; the metadata cannot be retrofitted once the 2026 files are the archive.

*Array payload* -- there is nowhere to put a key, so it is wrapped::

    {"_meta": {...}, "items": [...]}

This one does change the read path, so array files are migrated by the unit that
owns their writer rather than here. ``scripts/check_schema_versions.py`` tracks
which, and refuses to let the list grow.

``read_state`` accepts all four shapes -- wrapped, ``_meta``, bare object, bare
array -- and reports which it found. That is the migration harness: a v0 file
written in 2026 still loads in 2030 without anyone having converted it.

Concurrent writers and write scope (U26b)
-----------------------------------------
A stage spans several simultaneous humans, so a store with more than one
writer cannot be read, modified and rewritten without a lock: the second
writer silently discards the first writer's update. ``update_state`` now holds
an exclusive advisory lock on a ``<file>.lock`` sidecar for the whole
read-modify-write. Event-shaped stores use ``append_jsonl``, where each writer
appends one line under a lock and nothing is rewritten.

Every write also passes :func:`check_write_scope`. An agent declares its scope
in ``SCICORE_AGENT_SCOPE`` (``franchise``, ``campaign``, ``stage`` or
``task``). A task-scope agent may write only inside its scratch directory
(``SCICORE_TASK_SCRATCH``); getting anything out of scratch is a promotion,
done by a wider scope (``scicore.state_layout.promote``). A campaign-scope or stage-scope agent may not write into another campaign's
namespace. No declared scope means a human or a CLI, and is unrestricted. An
unknown scope raises.

Note on the word "version"
--------------------------
``core/evolution_manager.py`` already writes a ``schema_version`` into
``project_manifest.json``, but that is a semver string describing the *workspace
directory layout* (``"2.6.0"``), not the shape of a file's contents. This module
uses a monotonically increasing integer per file. Same word, different
quantity -- see the ledger.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import functools
import json
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Literal

try:  # POSIX advisory locks; absent on Windows, where locking is not provided.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "AGENT_SCOPES",
    "ITEMS_KEY",
    "META_KEY",
    "STATE_IO_VERSION",
    "Meta",
    "StateCorruptionError",
    "StateDocument",
    "WriteScopeViolation",
    "append_jsonl",
    "check_write_scope",
    "exclusive_lock",
    "holds_store_lock",
    "is_versioned",
    "peek_meta",
    "read_jsonl",
    "read_state",
    "update_state",
    "utc_now",
    "write_state",
]

# Version of the *envelope*, not of any payload. Bumped only if the envelope
# layout itself changes, which should be approximately never.
STATE_IO_VERSION = 1

META_KEY = "_meta"
ITEMS_KEY = "items"

# What read_state reports about the shape it found on disk.
Shape = Literal["wrapped", "meta_object", "bare_object", "bare_array"]

# Payload schema version assigned to a file that predates this module. Zero
# means "nobody declared a version", which is different from version 1.
UNVERSIONED = 0


def utc_now() -> str:
    """ISO 8601, UTC, second precision."""
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


class StateCorruptionError(RuntimeError):
    """A durable state file could not be parsed.

    Deliberately not a subclass of anything a caller is likely to be catching
    broadly. The whole point is that it propagates.
    """


class WriteScopeViolation(PermissionError):
    """An agent tried to write outside the scope it is allowed to write to."""


#: Narrowest last. A task agent's memory is its scratch; nothing it writes
#: outlives it without a promotion by a wider scope.
AGENT_SCOPES = ("franchise", "campaign", "stage", "task")
SCOPE_ENV = "SCICORE_AGENT_SCOPE"
SCRATCH_ENV = "SCICORE_TASK_SCRATCH"
CAMPAIGN_ENV = "SCICORE_CAMPAIGN_ID"
CAMPAIGNS_DIRNAME = "campaigns"


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def check_write_scope(path: str | os.PathLike[str]) -> None:
    """Raise :class:`WriteScopeViolation` if the declared scope may not write *path*."""
    scope = os.environ.get(SCOPE_ENV, "").strip()
    if not scope:
        return
    if scope not in AGENT_SCOPES:
        raise WriteScopeViolation(
            f"{SCOPE_ENV}={scope!r} is not one of {AGENT_SCOPES}; refusing to "
            "guess what an unknown scope may write"
        )
    p = Path(path)
    if scope == "task":
        scratch = os.environ.get(SCRATCH_ENV, "").strip()
        if not scratch:
            raise WriteScopeViolation(
                f"task-scope agent has no {SCRATCH_ENV}; it may write nowhere "
                "until a scratch directory is declared"
            )
        if not _is_within(p, Path(scratch)):
            raise WriteScopeViolation(
                f"task-scope agent may write only inside {scratch}, not {p}. "
                "Anything that must outlive the task is promoted by its stage "
                "manager (scicore.state_layout.promote)."
            )
        return
    if scope in ("campaign", "stage"):
        mine = (
            os.environ.get("OASE_CAMPAIGN_ID", "").strip()
            or os.environ.get(CAMPAIGN_ENV, "").strip()
        )
        parts = p.resolve().parts
        for i, part in enumerate(parts[:-1]):
            if part == CAMPAIGNS_DIRNAME and i + 1 < len(parts):
                other = parts[i + 1]
                if other != mine:
                    raise WriteScopeViolation(
                        f"{scope}-scope agent for {mine or '(undeclared)'} may "
                        f"not write into campaign {other!r}'s namespace ({p})"
                    )


_HELD = threading.local()


@contextlib.contextmanager
def exclusive_lock(path: str | os.PathLike[str]) -> Iterator[None]:
    """Hold an exclusive advisory lock on ``<path>.lock`` for the block.

    Re-entrant within a thread, so a method holding a store's lock may call
    ``update_state`` or ``append_jsonl`` on the same store. Across threads and
    processes it excludes.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    key = str(p.resolve())
    held = getattr(_HELD, "locks", None)
    if held is None:
        held = _HELD.locks = {}
    if key in held:
        held[key][1] += 1
        try:
            yield
        finally:
            held[key][1] -= 1
        return
    lock_path = p.with_name(p.name + ".lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        held[key] = [fh, 1]
        try:
            yield
        finally:
            del held[key]
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


_exclusive = exclusive_lock


def holds_store_lock(
    path_attr: str,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Method decorator: hold the lock on ``getattr(self, path_attr)`` for the call.

    For stores whose writer reads, computes and writes back across one method
    (compute drift from history, then append), so the whole method is the
    critical section rather than only the final write.
    """

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def inner(self: Any, *args: Any, **kwargs: Any) -> Any:
            with exclusive_lock(getattr(self, path_attr)):
                return fn(self, *args, **kwargs)

        return inner

    return wrap


@dataclasses.dataclass(frozen=True)
class Meta:
    """What every durable file must be able to tell a stranger about itself."""

    schema_version: int
    written_by: str
    written_at: str
    state_io_version: int = STATE_IO_VERSION
    # Set when the file was read in a pre-state_io shape. Records the fact of
    # the migration so it is visible rather than inferred.
    migrated_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "schema_version": self.schema_version,
            "written_by": self.written_by,
            "written_at": self.written_at,
            "state_io_version": self.state_io_version,
        }
        if self.migrated_from:
            out["migrated_from"] = self.migrated_from
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Meta:
        return cls(
            schema_version=int(raw.get("schema_version", UNVERSIONED)),
            written_by=str(raw.get("written_by", "unknown")),
            written_at=str(raw.get("written_at", "")),
            state_io_version=int(raw.get("state_io_version", STATE_IO_VERSION)),
            migrated_from=raw.get("migrated_from"),
        )


@dataclasses.dataclass(frozen=True)
class StateDocument:
    """A payload plus the provenance that travelled with it."""

    payload: Any
    meta: Meta
    shape: Shape
    path: Path

    @property
    def was_migrated(self) -> bool:
        """True when the file on disk predates the schema contract."""
        return self.shape in ("bare_object", "bare_array")

    @property
    def is_declared(self) -> bool:
        return self.meta.schema_version > UNVERSIONED


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


def _quarantine(path: Path) -> Path:
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    target = path.with_suffix(path.suffix + f".corrupt-{stamp}")
    shutil.copy2(path, target)
    return target


def read_state(
    path: str | os.PathLike[str],
    *,
    default: Any = None,
    on_corrupt: Literal["raise", "quarantine"] = "raise",
) -> StateDocument:
    """Read a durable state file in any of the four recognised shapes.

    Args:
        path: file to read.
        default: payload to return when the file does not exist. A missing file
            is a legitimate first-run condition; a *damaged* one is not, and the
            two are never conflated here.
        on_corrupt: ``"raise"`` (default) or ``"quarantine"``, which copies the
            bytes aside before raising. Neither discards data.

    Raises:
        StateCorruptionError: the file exists and is not parseable JSON, or is
            neither an object nor an array at the top level.
    """
    p = Path(path)

    if not p.exists():
        return StateDocument(
            payload=default,
            meta=Meta(schema_version=UNVERSIONED, written_by="(absent)", written_at=""),
            shape="bare_object",
            path=p,
        )

    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        detail = ""
        if on_corrupt == "quarantine":
            saved = _quarantine(p)
            detail = f" Bytes preserved at {saved.name}."
        raise StateCorruptionError(
            f"{p} is not parseable JSON: {exc}.{detail} "
            "This file is durable program state -- it is not regenerated and "
            "must not be silently replaced."
        ) from exc

    # Shape 1: an array wrapped for versioning.
    if isinstance(raw, dict) and META_KEY in raw and ITEMS_KEY in raw and len(raw) == 2:
        if not isinstance(raw[META_KEY], dict):
            raise StateCorruptionError(
                f"{p} has non-object {META_KEY!r} field: {type(raw[META_KEY]).__name__}"
            )
        return StateDocument(
            payload=raw[ITEMS_KEY],
            meta=Meta.from_dict(raw[META_KEY]),
            shape="wrapped",
            path=p,
        )

    # Shape 2: an object carrying metadata alongside its own keys.
    if isinstance(raw, dict) and META_KEY in raw:
        if not isinstance(raw[META_KEY], dict):
            raise StateCorruptionError(
                f"{p} has non-object {META_KEY!r} field: {type(raw[META_KEY]).__name__}"
            )
        payload = {k: v for k, v in raw.items() if k != META_KEY}
        return StateDocument(
            payload=payload,
            meta=Meta.from_dict(raw[META_KEY]),
            shape="meta_object",
            path=p,
        )

    # Shapes 3 and 4: written before the schema contract existed. This branch is
    # the migration harness, and it is why a 2026 file still opens in 2030.
    if isinstance(raw, dict):
        return StateDocument(
            payload=raw,
            meta=Meta(
                schema_version=UNVERSIONED,
                written_by="(pre-schema-contract)",
                written_at="",
                migrated_from="bare_object",
            ),
            shape="bare_object",
            path=p,
        )

    if isinstance(raw, list):
        return StateDocument(
            payload=raw,
            meta=Meta(
                schema_version=UNVERSIONED,
                written_by="(pre-schema-contract)",
                written_at="",
                migrated_from="bare_array",
            ),
            shape="bare_array",
            path=p,
        )

    raise StateCorruptionError(
        f"{p} holds a bare {type(raw).__name__} at the top level. Durable state "
        "must be a JSON object or array so that provenance can travel with it."
    )


# ---------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------


def write_state(
    path: str | os.PathLike[str],
    payload: Any,
    *,
    schema_version: int,
    written_by: str,
    migrated_from: str | None = None,
    indent: int = 2,
) -> Path:
    """Write durable state atomically, with its provenance embedded.

    ``written_by`` is required and must be non-empty. A file that cannot say
    what produced it is the failure mode Part VIII exists to prevent, and a
    default value here would be taken by every caller that did not think about
    it.

    The write goes to a temporary file in the same directory and is then
    ``os.replace``d into position, so a crash or a full disk cannot leave a
    half-written multi-year store behind. That costs three lines and removes an
    entire class of 3am problem.
    """
    if not written_by or not written_by.strip():
        raise ValueError(
            "written_by is required: durable state must name the code that "
            "produced it, because the person who can answer will have moved on."
        )
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        raise TypeError("schema_version must be an int")
    if schema_version < 1:
        raise ValueError(
            "schema_version starts at 1; 0 is reserved for files that predate "
            "the schema contract and must not be written deliberately."
        )

    p = Path(path)
    check_write_scope(p)
    p.parent.mkdir(parents=True, exist_ok=True)

    meta = Meta(
        schema_version=schema_version,
        written_by=written_by,
        written_at=utc_now(),
        migrated_from=migrated_from,
    )

    if isinstance(payload, dict):
        if META_KEY in payload:
            raise ValueError(f"payload already contains the reserved key {META_KEY!r}")
        document: Any = {META_KEY: meta.to_dict(), **payload}
    elif isinstance(payload, list):
        document = {META_KEY: meta.to_dict(), ITEMS_KEY: payload}
    else:
        raise TypeError(
            f"payload must be a dict or a list, not {type(payload).__name__} -- "
            "durable state needs somewhere to carry its provenance."
        )

    text = (
        json.dumps(document, indent=indent, sort_keys=False, ensure_ascii=False) + "\n"
    )

    fd, tmp_name = tempfile.mkstemp(
        dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, p)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    return p


def update_state(
    path: str | os.PathLike[str],
    mutate: Callable[[Any], Any],
    *,
    schema_version: int,
    written_by: str,
    default: Any = None,
) -> Path:
    """Read, transform, write back, under an exclusive lock.

    Two writers calling this at once both land: the second reads what the
    first wrote. Writers that bypass it (a bare ``write_state`` of a
    read-then-modified payload) are not protected, which is why every
    multi-writer store in ``scicore.state_layout.STORES`` goes through here or
    through ``append_jsonl``.
    """
    p = Path(path)
    check_write_scope(p)
    with _exclusive(p):
        document = read_state(p, default=default)
        payload = mutate(document.payload)
        return write_state(
            p,
            payload,
            schema_version=schema_version,
            written_by=written_by,
            migrated_from=document.meta.migrated_from,
        )


def atomic_write_text(path: str | os.PathLike[str], text: str) -> Path:
    """Write *text* to *path* atomically via a same-directory temp file, fsync, and os.replace."""
    p = Path(path)
    check_write_scope(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, p)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return p


def atomic_write_json(
    path: str | os.PathLike[str], document: Any, *, indent: int = 2
) -> Path:
    """Serialize *document* as JSON and write to *path* atomically via :func:`atomic_write_text`."""
    text = json.dumps(document, indent=indent, ensure_ascii=False) + "\n"
    return atomic_write_text(path, text)


def write_export(
    path: str | os.PathLike[str], document: Any, *, indent: int = 2
) -> Path:
    """Write a document in an *external* format verbatim, atomically, scope-checked.

    For files whose format belongs to someone else -- an RO-Crate
    ``ro-crate-metadata.json``, a manifest copied into an archive -- where a
    ``_meta`` key would make the file non-conformant. Not for durable state:
    anything the platform reads back as its own record goes through
    :func:`write_state`.
    """
    return atomic_write_json(path, document, indent=indent)


_ABSENT = object()


def changed_keys(
    before: dict[str, Any] | None, after: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Top-level keys *after* sets or changes relative to *before*, and keys it dropped.

    A writer that loaded a document, edited it for a while, and wants to save
    should write only this delta, so that keys another writer changed in the
    meantime are not reverted to the stale values it loaded.
    """
    base = before or {}
    changes = {k: v for k, v in after.items() if base.get(k, _ABSENT) != v}
    removed = [k for k in base if k not in after]
    return changes, removed


def merge_keys(
    path: str | os.PathLike[str],
    changes: dict[str, Any],
    *,
    removed: Iterable[str] = (),
    schema_version: int,
    written_by: str,
) -> dict[str, Any]:
    """Apply top-level key *changes* (and *removed*) to an object store, locked.

    Returns the merged document as written. Two writers merging disjoint keys
    at once both land; on the same key the later writer wins, which is the
    most a key-level merge can promise and is stated rather than hidden.
    """
    if not isinstance(changes, dict):
        raise TypeError("changes must be a dict")
    drop = list(removed)
    merged: dict[str, Any] = {}

    def _apply(current: Any) -> dict[str, Any]:
        if current is None:
            current = {}
        if not isinstance(current, dict):
            raise StateCorruptionError(
                f"{path} holds a {type(current).__name__}; merge_keys needs an object"
            )
        out = dict(current)
        for k in drop:
            out.pop(k, None)
        out.update(changes)
        merged.clear()
        merged.update(out)
        return out

    update_state(
        path, _apply, schema_version=schema_version, written_by=written_by, default=None
    )
    return dict(merged)


def append_jsonl(
    path: str | os.PathLike[str],
    record: dict[str, Any],
    *,
    schema_version: int,
    written_by: str,
) -> Path:
    """Append one record as one line, under an exclusive lock, and fsync.

    Nothing already written is rewritten, so concurrent appenders cannot
    discard each other's entries. Each line carries its own ``_meta``.
    """
    if not isinstance(record, dict):
        raise TypeError("append_jsonl takes a dict record")
    if META_KEY in record:
        raise ValueError(f"record already contains the reserved key {META_KEY!r}")
    if not written_by or not written_by.strip():
        raise ValueError("written_by is required")
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version < 1
    ):
        raise ValueError("schema_version must be an int >= 1")
    p = Path(path)
    check_write_scope(p)
    meta = Meta(
        schema_version=schema_version, written_by=written_by, written_at=utc_now()
    )
    line = (
        json.dumps(
            {META_KEY: meta.to_dict(), **record}, ensure_ascii=False, sort_keys=False
        )
        + "\n"
    )
    with _exclusive(p):
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return p


def read_jsonl(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Every record in an ``append_jsonl`` file, ``_meta`` stripped, in order.

    A missing file is an empty log. A line that does not parse raises,
    including a torn final line: a crash mid-append is reported, not skipped.
    """
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(p, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            if not raw.endswith("\n"):
                raise StateCorruptionError(
                    f"{p}:{lineno}: torn final line (no newline)"
                )
            try:
                row = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise StateCorruptionError(f"{p}:{lineno}: not JSON: {exc}") from exc
            if not isinstance(row, dict) or META_KEY not in row:
                raise StateCorruptionError(f"{p}:{lineno}: not an append_jsonl record")
            out.append({k: v for k, v in row.items() if k != META_KEY})
    return out


# ---------------------------------------------------------------------------
# inspection -- used by scripts/check_schema_versions.py
# ---------------------------------------------------------------------------


def peek_meta(path: str | os.PathLike[str]) -> Meta | None:
    """Metadata of a file, or None if it carries none. Never raises on shape."""
    try:
        return read_state(path).meta
    except StateCorruptionError:
        return None


def is_versioned(path: str | os.PathLike[str]) -> bool:
    meta = peek_meta(path)
    return bool(meta and meta.schema_version > UNVERSIONED)
