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

"""Unit tests for static pickle opcode auditing and restricted AF2 feature unpickling."""

from __future__ import annotations

import collections
import importlib.util
import io
import os
import pickle
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

from batch_runner.pickle_audit import (
    validate_features_pickle_blob,
    validate_features_pickle_stream,
)


class _Exploit:
    def __reduce__(self):
        return (os.system, ("echo pwned",))


class TestStaticPickleAudit:
    """Direct tests for ``batch_runner.pickle_audit`` (CPython stack+metastack VM)."""

    @pytest.mark.parametrize("protocol", [2, 3, 4, 5])
    def test_allows_real_af2_numpy_feature_dict_across_protocols(self, protocol):
        """Genuine AF2 feature dicts with NumPy arrays and safe builtins pass all protocols."""
        sample: dict = {
            "aatype": np.zeros((10, 21), dtype=np.float32),
            "residue_index": np.arange(10, dtype=np.int32),
            "domain_name": np.array([b"crambin"], dtype=object),
            "template_domain_names": np.array([b"1crn_A"], dtype=object),
            "ordered": collections.OrderedDict([("k", 1)]),
        }
        if protocol >= 3:
            # Protocol 2 emits legacy Python 2 '__builtin__' globals which stay intentionally blocked.
            sample["flags"] = frozenset({"a", "b"})
            sample["raw"] = bytearray(b"abc")
        payload = pickle.dumps(sample, protocol=protocol)
        validate_features_pickle_stream(io.BytesIO(payload), "gs://bucket/features.pkl")

    def test_blocks_global_and_stack_global_gadgets(self):
        """Both protocol-0 GLOBAL and protocol-4 STACK_GLOBAL RCE payloads are rejected."""
        for proto in (0, 3, 4, 5):
            evil = pickle.dumps(_Exploit(), protocol=proto)
            with pytest.raises(ValueError, match="Forbidden pickle"):
                validate_features_pickle_stream(io.BytesIO(evil), f"proto-{proto}")

    def test_blocks_mark_stack_desync_bypasses(self):
        """MARK+TUPLE+POP+STACK_GLOBAL and MARK+POP+STACK_GLOBAL bypasses fail closed."""
        # Crafted payload 1: MARK + TUPLE + POP + STACK_GLOBAL ('os', 'system')
        # A validator that fails to pop to MARK leaves strings misaligned and could allow STACK_GLOBAL.
        bypass_tuple = (
            b"\x80\x04"  # PROTO 4
            b"\x8c\x02os"  # SHORT_BINUNICODE 'os'
            b"\x8c\x06system"  # SHORT_BINUNICODE 'system'
            b"("  # MARK
            b"\x8c\x05numpy"  # SHORT_BINUNICODE 'numpy'
            b"\x8c\x07ndarray"  # SHORT_BINUNICODE 'ndarray'
            b"t"  # TUPLE (pops down to MARK, pushes 1 tuple)
            b"0"  # POP (pops the tuple -> top of stack is 'os', 'system'!)
            b"\x93"  # STACK_GLOBAL -> os.system
            b"\x8c\x02id"  # SHORT_BINUNICODE 'id'
            b"\x85"  # TUPLE1
            b"R"  # REDUCE
            b"."  # STOP
        )
        with pytest.raises(ValueError, match="Forbidden pickle STACK_GLOBAL"):
            validate_features_pickle_stream(io.BytesIO(bypass_tuple), "bypass-tuple")

        # Crafted payload 2: MARK + POP (pops metastack when frame empty) + STACK_GLOBAL ('os', 'system')
        bypass_mark_pop = (
            b"\x80\x04"
            b"\x8c\x02os"
            b"\x8c\x06system"
            b"("  # MARK (pushes empty frame)
            b"0"  # POP (CPython load_pop pops metastack when frame is empty!)
            b"\x93"  # STACK_GLOBAL -> os.system
            b"."
        )
        with pytest.raises(ValueError, match="Forbidden pickle STACK_GLOBAL"):
            validate_features_pickle_stream(io.BytesIO(bypass_mark_pop), "bypass-mark-pop")

        # Crafted payload 3: MARK + LIST + POP + STACK_GLOBAL
        bypass_list = (
            b"\x80\x04"
            b"\x8c\x02os"
            b"\x8c\x06system"
            b"("
            b"\x8c\x05numpy"
            b"\x8c\x07ndarray"
            b"l"  # LIST
            b"0"  # POP
            b"\x93"  # STACK_GLOBAL
            b"."
        )
        with pytest.raises(ValueError, match="Forbidden pickle STACK_GLOBAL"):
            validate_features_pickle_stream(io.BytesIO(bypass_list), "bypass-list")

    @pytest.mark.parametrize(
        "payload,pattern",
        [
            # Forbidden INST opcode
            (b"(i__main__\nEvil\n.", "Forbidden pickle opcode"),
            # Forbidden PERSID opcode
            (b"P123\n.", "Forbidden pickle opcode"),
            # TUPLE without matching MARK
            (b"\x80\x04t.", "without matching MARK"),
            # POP_MARK without matching MARK
            (b"\x80\x041.", "without matching MARK"),
            # DUP on empty stack
            (b"\x80\x042.", "empty stack"),
            # MEMOIZE on empty stack
            (b"\x80\x04\x94.", "empty stack"),
            # BINGET missing memo key
            (b"\x80\x04h\x09.", "missing memo key"),
            # Unbalanced STOP (extra item on stack)
            (b"\x80\x04K\x01K\x02.", "unbalanced stack/metastack"),
            # Unbalanced STOP (unclosed MARK)
            (b"\x80\x04(K\x01.", "unbalanced stack/metastack"),
            # Truncated stream without STOP
            (b"\x80\x04}", "pickle exhausted before seeing STOP|missing STOP opcode"),
            # Non-pickle garbage
            (b"not a pickle at all", "unknown|Malformed or non-pickle"),
        ],
    )
    def test_rejects_malformed_forbidden_and_truncated_streams(self, payload, pattern):
        with pytest.raises(ValueError, match=pattern):
            validate_features_pickle_stream(io.BytesIO(payload), "bad-stream")

    def test_validate_features_pickle_blob_supports_streaming_and_download_fallback(self):
        good_bytes = pickle.dumps({"a": np.array([1, 2, 3])}, protocol=4)
        evil_bytes = pickle.dumps(_Exploit(), protocol=4)

        class _StreamBlob:
            def __init__(self, data: bytes):
                self._data = data

            def open(self, mode="rb"):
                return io.BytesIO(self._data)

        class _BytesBlob:
            def __init__(self, data: bytes):
                self._data = data

            def download_as_bytes(self):
                return self._data

        validate_features_pickle_blob(_StreamBlob(good_bytes), "stream-good")
        validate_features_pickle_blob(_BytesBlob(good_bytes), "bytes-good")

        with pytest.raises(ValueError, match="Forbidden pickle"):
            validate_features_pickle_blob(_StreamBlob(evil_bytes), "stream-evil")
        with pytest.raises(ValueError, match="Forbidden pickle"):
            validate_features_pickle_blob(_BytesBlob(evil_bytes), "bytes-evil")

    def test_enforces_size_opcode_stack_metastack_memo_and_string_bounds(self):
        """Resource exhaustion bounds reject oversized streams, opcode floods, and deep stacks/memos."""
        # 1. Byte-size limit via stream and pre-read blob.size
        valid_small = pickle.dumps({"k": 1}, protocol=4)
        with pytest.raises(ValueError, match="exceeds safety size limit"):
            validate_features_pickle_stream(
                io.BytesIO(valid_small), "oversized-stream", max_bytes=4
            )

        class _OversizedBlob:
            size = 1024

            def open(self, mode="rb"):
                raise AssertionError("open() should not be called when blob.size exceeds max_bytes")

        with pytest.raises(ValueError, match="exceeds safety limit"):
            validate_features_pickle_blob(_OversizedBlob(), "oversized-blob", max_bytes=128)

        # 2. Opcode count cap
        with pytest.raises(ValueError, match="exceeds safety opcode limit"):
            validate_features_pickle_stream(
                io.BytesIO(pickle.dumps([1, 2, 3, 4, 5], protocol=4)),
                "too-many-opcodes",
                max_opcodes=3,
            )

        # 3. Stack depth cap (K\x01 repeated pushes ints onto stack)
        deep_stack = b"\x80\x04" + (b"K\x01" * 12) + b"."
        with pytest.raises(ValueError, match="stack depth"):
            validate_features_pickle_stream(io.BytesIO(deep_stack), "deep-stack", max_stack_depth=5)

        # 4. Metastack depth cap (nested MARK opcodes)
        deep_marks = b"\x80\x04" + (b"(" * 8) + b"."
        with pytest.raises(ValueError, match="metastack depth"):
            validate_features_pickle_stream(
                io.BytesIO(deep_marks), "deep-marks", max_metastack_depth=4
            )

        # 5. Memo entry cap
        many_memos = b"\x80\x04" + (b"K\x01\x940" * 10) + b"N."
        with pytest.raises(ValueError, match="memo entry limit"):
            validate_features_pickle_stream(
                io.BytesIO(many_memos), "many-memos", max_memo_entries=5
            )

        # 6. Long string (>256 chars) is dropped from stack retention (cannot masquerade as STACK_GLOBAL)
        long_str_payload = pickle.dumps({"blob": "A" * 10_000}, protocol=4)
        validate_features_pickle_stream(io.BytesIO(long_str_payload), "long-str")


class TestRestrictedFeaturesUnpickler:
    """Verify ``alphafold_utils._load_features`` defense-in-depth unpickler."""

    def test_restricted_features_unpickler_allows_af2_numpy_and_blocks_arbitrary_globals(
        self, tmp_path
    ):
        from tests.unit.models.af2.test_alphafold_utils import _build_fake_alphafold_modules

        af_utils_path = (
            Path(__file__).resolve().parents[2]
            / "foldrun_app"
            / "models"
            / "af2"
            / "pipeline"
            / "components"
            / "alphafold_utils.py"
        )
        fake_af_mods = _build_fake_alphafold_modules()
        with mock.patch.dict(sys.modules, fake_af_mods):
            spec = importlib.util.spec_from_file_location("af2_utils_unpickler_test", af_utils_path)
            assert spec is not None and spec.loader is not None
            af_utils = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(af_utils)

        good_path = tmp_path / "good_features.pkl"
        with open(good_path, "wb") as f:
            pickle.dump(
                {
                    "aatype": np.zeros((4, 21), dtype=np.float32),
                    "domain_name": np.array([b"test"], dtype=object),
                    "num_alignments": np.array([10], dtype=np.int32),
                },
                f,
                protocol=4,
            )
        loaded = af_utils._load_features(str(good_path))
        assert loaded["aatype"].shape == (4, 21)
        assert loaded["domain_name"][0] == b"test"

        evil_path = tmp_path / "evil_features.pkl"
        with open(evil_path, "wb") as f:
            pickle.dump(_Exploit(), f, protocol=4)
        with pytest.raises(
            pickle.UnpicklingError, match="is forbidden when loading AlphaFold features"
        ):
            af_utils._load_features(str(evil_path))
