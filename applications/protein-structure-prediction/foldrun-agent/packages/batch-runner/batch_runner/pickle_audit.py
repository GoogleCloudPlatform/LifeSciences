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

"""Static pickle opcode/global auditor for the cross-SA AF2 features trust boundary.

Validates AlphaFold 2 ``features.pkl`` artifacts using ``pickletools.genops`` with
zero code execution and zero NumPy dependency, modeling CPython's
``pickle._Unpickler`` ``stack`` and ``metastack`` transitions so ``MARK``-consuming
opcodes cannot desynchronize the ``STACK_GLOBAL`` allowlist.

Maintains Python 3.11-3.14 runtime compatibility.
"""

from __future__ import annotations

import io
import pickletools
from typing import Any

__all__ = [
    "ALLOWED_PICKLE_GLOBALS",
    "FORBIDDEN_PICKLE_OPS",
    "MAX_FEATURES_PICKLE_BYTES",
    "MAX_MEMO_ENTRIES",
    "MAX_METASTACK_DEPTH",
    "MAX_PICKLE_OPCODES",
    "MAX_RETAINED_STRING_LEN",
    "MAX_STACK_DEPTH",
    "validate_features_pickle_blob",
    "validate_features_pickle_stream",
]

MAX_FEATURES_PICKLE_BYTES: int = 4 * 1024 * 1024 * 1024  # 4 GiB hard ceiling
MAX_PICKLE_OPCODES: int = 5_000_000
MAX_STACK_DEPTH: int = 10_000
MAX_METASTACK_DEPTH: int = 1_024
MAX_MEMO_ENTRIES: int = 500_000
MAX_RETAINED_STRING_LEN: int = 256

ALLOWED_PICKLE_GLOBALS: frozenset[tuple[str, str]] = frozenset(
    {
        ("numpy", "ndarray"),
        ("numpy", "dtype"),
        ("numpy.core.multiarray", "_reconstruct"),
        ("numpy.core.multiarray", "scalar"),
        ("numpy._core.multiarray", "_reconstruct"),
        ("numpy._core.multiarray", "scalar"),
        ("numpy.core.numeric", "_frombuffer"),
        ("numpy._core.numeric", "_frombuffer"),
        ("_codecs", "encode"),
        ("builtins", "bytearray"),
        ("builtins", "bytes"),
        ("builtins", "complex"),
        ("builtins", "frozenset"),
        ("builtins", "set"),
        ("builtins", "slice"),
        ("collections", "OrderedDict"),
    }
)

FORBIDDEN_PICKLE_OPS: frozenset[str] = frozenset(
    {"INST", "OBJ", "EXT1", "EXT2", "EXT4", "PERSID", "BINPERSID"}
)

_STRING_PUSH_OPS: frozenset[str] = frozenset(
    {
        "SHORT_BINUNICODE",
        "BINUNICODE",
        "BINUNICODE8",
        "UNICODE",
        "STRING",
        "BINSTRING",
        "SHORT_BINSTRING",
    }
)


class _BoundedBinaryReader:
    """File-like wrapper that enforces a hard byte-read ceiling during static pickle auditing."""

    def __init__(self, fh: Any, max_bytes: int, source_desc: str) -> None:
        self._fh = fh
        self._max_bytes = max_bytes
        self._source_desc = source_desc
        self._bytes_read = 0

    def _account(self, data: bytes) -> bytes:
        self._bytes_read += len(data)
        if self._bytes_read > self._max_bytes:
            raise ValueError(
                f"AF2 features pickle {self._source_desc} exceeds safety size limit "
                f"({self._max_bytes} bytes)"
            )
        return data

    def read(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self._bytes_read
        if size is None or size < 0:
            chunk = self._fh.read(remaining + 1)
        else:
            chunk = self._fh.read(min(size, remaining + 1))
        return self._account(chunk)

    def readline(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self._bytes_read
        limit = remaining + 1 if (size is None or size < 0) else min(size, remaining + 1)
        chunk = self._fh.readline(limit)
        return self._account(chunk)


def validate_features_pickle_stream(
    fh: Any,
    source_desc: str,
    *,
    max_bytes: int = MAX_FEATURES_PICKLE_BYTES,
    max_opcodes: int = MAX_PICKLE_OPCODES,
    max_stack_depth: int = MAX_STACK_DEPTH,
    max_metastack_depth: int = MAX_METASTACK_DEPTH,
    max_memo_entries: int = MAX_MEMO_ENTRIES,
) -> None:
    """Statically audit pickle opcodes (zero code execution, zero NumPy dependency).

    Models CPython's ``pickle._Unpickler`` ``stack`` and ``metastack`` transitions so
    ``MARK``-consuming opcodes cannot desynchronize the static ``STACK_GLOBAL``
    allowlist, while bounding stream bytes, opcode count, stack/metastack depth,
    memo entries, and retained string lengths. Enforces the ``batch-msa-sa`` ->
    ``pipelines-sa`` trust boundary before ``PredictOp`` deserializes ``features.pkl``.
    """
    _unknown = object()
    stack: list[Any] = []
    metastack: list[list[Any]] = []
    memo: dict[Any, Any] = {}
    saw_stop = False
    opcode_count = 0
    bounded_fh = _BoundedBinaryReader(fh, max_bytes, source_desc)

    def _pop_mark(op_label: str) -> list[Any]:
        if not metastack:
            raise ValueError(
                f"Malformed pickle ({op_label} without matching MARK) in "
                f"AF2 features artifact {source_desc}"
            )
        return metastack.pop()

    try:
        for op, arg, _pos in pickletools.genops(bounded_fh):
            opcode_count += 1
            if opcode_count > max_opcodes:
                raise ValueError(
                    f"AF2 features pickle {source_desc} exceeds safety opcode limit ({max_opcodes})"
                )
            op_name = op.name
            if op_name in FORBIDDEN_PICKLE_OPS:
                raise ValueError(
                    f"Forbidden pickle opcode {op_name!r} in AF2 features artifact {source_desc}"
                )
            if op_name == "GLOBAL":
                parts = str(arg).split(" ", 1)
                if len(parts) != 2 or (parts[0], parts[1]) not in ALLOWED_PICKLE_GLOBALS:
                    raise ValueError(
                        f"Forbidden pickle global {arg!r} in AF2 features artifact {source_desc}"
                    )
                stack.append(_unknown)
            elif op_name == "STACK_GLOBAL":
                if len(stack) < 2:
                    raise ValueError(
                        f"Malformed STACK_GLOBAL in AF2 features artifact {source_desc}"
                    )
                g_name = stack.pop()
                g_mod = stack.pop()
                if not (
                    isinstance(g_mod, str)
                    and isinstance(g_name, str)
                    and (g_mod, g_name) in ALLOWED_PICKLE_GLOBALS
                ):
                    raise ValueError(
                        f"Forbidden pickle STACK_GLOBAL {g_mod!r}.{g_name!r} in "
                        f"AF2 features artifact {source_desc}"
                    )
                stack.append(_unknown)
            elif op_name in _STRING_PUSH_OPS:
                # Retain only compact strings needed for STACK_GLOBAL module/attribute names.
                if isinstance(arg, str) and len(arg) <= MAX_RETAINED_STRING_LEN:
                    stack.append(arg)
                else:
                    stack.append(_unknown)
            elif op_name == "MARK":
                if len(metastack) >= max_metastack_depth:
                    raise ValueError(
                        f"AF2 features pickle {source_desc} exceeds metastack depth limit "
                        f"({max_metastack_depth})"
                    )
                metastack.append(stack)
                stack = []
            elif op_name == "POP":
                if stack:
                    stack.pop()
                else:
                    stack = _pop_mark("POP")
            elif op_name == "POP_MARK":
                stack = _pop_mark("POP_MARK")
            elif op_name == "DUP":
                if not stack:
                    raise ValueError(
                        f"Malformed DUP (empty stack) in AF2 features artifact {source_desc}"
                    )
                stack.append(stack[-1])
            elif op_name in ("PUT", "BINPUT", "LONG_BINPUT"):
                if not stack:
                    raise ValueError(
                        f"Malformed {op_name} (empty stack) in AF2 features artifact {source_desc}"
                    )
                if arg not in memo and len(memo) >= max_memo_entries:
                    raise ValueError(
                        f"AF2 features pickle {source_desc} exceeds memo entry limit "
                        f"({max_memo_entries})"
                    )
                memo[arg] = stack[-1]
            elif op_name == "MEMOIZE":
                if not stack:
                    raise ValueError(
                        f"Malformed MEMOIZE (empty stack) in AF2 features artifact {source_desc}"
                    )
                if len(memo) >= max_memo_entries:
                    raise ValueError(
                        f"AF2 features pickle {source_desc} exceeds memo entry limit "
                        f"({max_memo_entries})"
                    )
                memo[len(memo)] = stack[-1]
            elif op_name in ("GET", "BINGET", "LONG_BINGET"):
                if arg not in memo:
                    raise ValueError(
                        f"Malformed {op_name} (missing memo key {arg!r}) in "
                        f"AF2 features artifact {source_desc}"
                    )
                stack.append(memo[arg])
            elif op_name == "STOP":
                if metastack or len(stack) != 1:
                    raise ValueError(
                        f"Malformed STOP (unbalanced stack/metastack) in "
                        f"AF2 features artifact {source_desc}"
                    )
                stack.pop()
                saw_stop = True
                break
            else:
                n_before_mark = 0
                saw_mark_spec = False
                for item in op.stack_before:
                    if item is pickletools.markobject or item.name == "mark":
                        saw_mark_spec = True
                        break
                    n_before_mark += 1
                if saw_mark_spec:
                    stack = _pop_mark(op_name)
                    pop_count = n_before_mark
                else:
                    pop_count = len(op.stack_before)
                if len(stack) < pop_count:
                    raise ValueError(
                        f"Malformed {op_name} (stack underflow) in "
                        f"AF2 features artifact {source_desc}"
                    )
                for _ in range(pop_count):
                    stack.pop()
                for _ in op.stack_after:
                    stack.append(_unknown)
            if len(stack) > max_stack_depth:
                raise ValueError(
                    f"AF2 features pickle {source_desc} exceeds stack depth limit "
                    f"({max_stack_depth})"
                )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            f"Malformed or non-pickle AF2 features artifact {source_desc}: {exc}"
        ) from exc
    if not saw_stop:
        raise ValueError(
            f"Truncated or invalid AF2 features pickle {source_desc} (missing STOP opcode)."
        )


def validate_features_pickle_blob(
    blob_obj: Any,
    source_desc: str,
    *,
    if_generation_match: int | None = None,
    max_bytes: int = MAX_FEATURES_PICKLE_BYTES,
) -> None:
    """Stream-validate a GCS Blob's pickle payload before PredictOp deserializes it.

    Enforces ``max_bytes`` on both GCS metadata size and actual streamed bytes. When
    ``if_generation_match`` is supplied, pins the read to that exact GCS object
    generation so concurrent overwrites fail closed with HTTP 412 rather than auditing
    a different generation than the one copied downstream.
    """
    blob_size = getattr(blob_obj, "size", None)
    if isinstance(blob_size, int) and blob_size > max_bytes:
        raise ValueError(
            f"AF2 features pickle {source_desc} size ({blob_size} bytes) exceeds "
            f"safety limit ({max_bytes} bytes)"
        )
    read_kwargs: dict[str, Any] = {}
    if if_generation_match is not None:
        read_kwargs["if_generation_match"] = if_generation_match
    open_fn = getattr(blob_obj, "open", None)
    if callable(open_fn):
        with open_fn("rb", **read_kwargs) as fh:
            validate_features_pickle_stream(fh, source_desc, max_bytes=max_bytes)
    else:
        raw_bytes = blob_obj.download_as_bytes(**read_kwargs)
        if len(raw_bytes) > max_bytes:
            raise ValueError(
                f"AF2 features pickle {source_desc} size ({len(raw_bytes)} bytes) exceeds "
                f"safety limit ({max_bytes} bytes)"
            )
        validate_features_pickle_stream(io.BytesIO(raw_bytes), source_desc, max_bytes=max_bytes)
