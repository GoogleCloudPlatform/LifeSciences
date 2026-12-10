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

"""Unit tests for ``batch_runner.gcs_cache``, Python 3.11 syntax, and worker import isolation."""

from __future__ import annotations

import ast
import importlib
import io
import os
import sys
import tarfile
import types
from pathlib import Path
from unittest import mock

import pytest

from batch_runner import gcs_cache
from foldrun_app.core import gcs_cache as core_gcs_cache
from tests.unit.helpers.fake_gcp import InMemoryGCSClient


class TestGcsCache:
    """Tests for canonical GCS URI validation, atomic uploads, prefix downloads, and safe tar extraction."""

    def test_core_reexport_matches_batch_runner_gcs_cache(self):
        for name in gcs_cache.__all__:
            assert getattr(core_gcs_cache, name) is getattr(gcs_cache, name)

    def test_parse_gcs_uri_valid_and_rejections(self):
        assert gcs_cache.parse_gcs_uri("gs://my-bucket/a/b/c.sto") == ("my-bucket", "a/b/c.sto")
        assert gcs_cache.parse_gcs_uri("gs://my.bucket_1/file") == ("my.bucket_1", "file")

        for bad in (
            "",
            "http://bucket/path",
            "/local/path",
            "gs://",
            "gs://bucket",
            "gs://bucket/",
            "gs://bucket/a/../b",
            "gs://bucket/./b",
            "gs://bad..bucket/a",
            "gs://UPPER/a",
            "gs://bucket/a\x00b",
            None,
        ):
            with pytest.raises(ValueError):
                gcs_cache.parse_gcs_uri(bad)  # type: ignore[arg-type]

    def test_cache_uri_builders_and_validation(self):
        h = gcs_cache.chain_sequence_hash("  acdef \n")
        assert h == gcs_cache.chain_sequence_hash("ACDEF")
        assert (
            gcs_cache.protein_msa_cache_uri("my-bkt", h, "combined.a3m")
            == f"gs://my-bkt/caches/shared_msas_cache/protein_{h}/combined.a3m"
        )
        assert (
            gcs_cache.rna_msa_cache_uri("my-bkt", h, "rfam_hits.sto")
            == f"gs://my-bkt/caches/of3_msas_cache/rna_{h}/rfam_hits.sto"
        )
        assert (
            gcs_cache.af2_features_cache_prefix("my-bkt", f"monomer_{h}")
            == f"gs://my-bkt/caches/af2_features_cache/monomer_{h}"
        )

        with pytest.raises(ValueError):
            gcs_cache.protein_msa_cache_uri("my-bkt", "not-hex!", "a.sto")
        with pytest.raises(ValueError):
            gcs_cache.protein_msa_cache_uri("my-bkt", h, "../escape.sto")
        with pytest.raises(ValueError):
            gcs_cache.af2_features_cache_prefix("my-bkt", "../escape")

    def test_upload_file_atomic_if_generation_match_and_412_race(self, tmp_path):
        client = InMemoryGCSClient()
        src = tmp_path / "hits.sto"
        src.write_text("# STOCKHOLM 1.0\n//\n")
        uri = "gs://test-bucket/caches/shared_msas_cache/protein_abcd/uniref90_hits.sto"

        assert (
            gcs_cache.upload_file_atomic(str(src), uri, client=client, if_not_exists=True) is True
        )
        assert client.upload_log[-1]["if_generation_match"] == 0

        # Concurrent writer already populated -> benign HTTP 412 returns False
        assert (
            gcs_cache.upload_file_atomic(str(src), uri, client=client, if_not_exists=True) is False
        )
        # Overwrite allowed when if_not_exists=False
        assert (
            gcs_cache.upload_file_atomic(str(src), uri, client=client, if_not_exists=False) is True
        )
        assert client.upload_log[-1]["if_generation_match"] is None

    def test_upload_file_atomic_rejects_missing_and_zero_byte_files(self, tmp_path):
        client = InMemoryGCSClient()
        empty = tmp_path / "empty.sto"
        empty.write_bytes(b"")
        with pytest.raises(ValueError, match="does not exist"):
            gcs_cache.upload_file_atomic(str(tmp_path / "missing.sto"), "gs://bkt/x", client=client)
        with pytest.raises(ValueError, match="empty"):
            gcs_cache.upload_file_atomic(str(empty), "gs://bkt/x", client=client)

    def test_gcs_blob_exists_rejects_missing_zero_byte_and_bool_size(self):
        client = InMemoryGCSClient()
        assert gcs_cache.gcs_blob_exists("gs://bkt/missing", client=client) is False
        client.put_bytes("gs://bkt/zero", b"")
        assert gcs_cache.gcs_blob_exists("gs://bkt/zero", client=client) is False
        client.put_bytes("gs://bkt/ok", b"x")
        assert gcs_cache.gcs_blob_exists("gs://bkt/ok", client=client) is True

        # Reject bool size (isinstance(True, int) is True in Python!)
        bool_client = mock.MagicMock()
        bool_client.bucket.return_value.get_blob.return_value = types.SimpleNamespace(size=True)
        assert gcs_cache.gcs_blob_exists("gs://bkt/boolsize", client=bool_client) is False

    def test_download_file_and_copy_blob(self, tmp_path):
        client = InMemoryGCSClient()
        client.put_text("gs://bkt/src/a.txt", "hello")
        dst = tmp_path / "nested" / "a.txt"
        gcs_cache.download_file("gs://bkt/src/a.txt", str(dst), client=client)
        assert dst.read_text() == "hello"

        gcs_cache.copy_blob("gs://bkt/src/a.txt", "gs://bkt/dst/b.txt", client=client)
        assert client.get_text("gs://bkt/dst/b.txt") == "hello"

        with pytest.raises(ValueError):
            gcs_cache.download_file(
                "gs://bkt/src/a.txt", str(tmp_path / ".." / "bad"), client=client
            )

    def test_download_prefix_strips_prefix_without_double_nesting_and_rejects_traversal(
        self, tmp_path
    ):
        client = InMemoryGCSClient()
        client.put_text("gs://bkt/weights/config.json", "{}")
        client.put_text("gs://bkt/weights/sub/model.bin", "data")
        dest = tmp_path / "out"

        files = gcs_cache.download_prefix("gs://bkt/weights", str(dest), client=client)
        assert len(files) == 2
        assert (dest / "config.json").read_text() == "{}"
        assert (dest / "sub" / "model.bin").read_text() == "data"
        assert not (dest / "weights").exists()

        # Reject traversal blob name
        bad_client = mock.MagicMock()
        bad_client.bucket.return_value.list_blobs.return_value = [
            types.SimpleNamespace(name="weights/../../etc/passwd")
        ]
        with pytest.raises(ValueError, match="Path traversal"):
            gcs_cache.download_prefix("gs://bkt/weights", str(tmp_path / "bad"), client=bad_client)

    def test_safe_extract_tar_valid_security_rejections_and_limits(self, tmp_path):
        # 1. Valid archive
        valid_tar = tmp_path / "valid.tar"
        with tarfile.open(valid_tar, "w") as tf:
            info = tarfile.TarInfo("mols/ATP.pkl")
            data = b"mol-bytes"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        dest = tmp_path / "extracted"
        out = gcs_cache.safe_extract_tar(str(valid_tar), str(dest))
        assert len(out) == 1
        assert (dest / "mols" / "ATP.pkl").read_bytes() == b"mol-bytes"

        # 2. Rejections: traversal, absolute, symlink, hardlink, FIFO, "." file member
        def _make_tar(name: str, member: tarfile.TarInfo, payload: bytes = b"") -> Path:
            p = tmp_path / name
            with tarfile.open(p, "w") as tf:
                if member.isfile():
                    member.size = len(payload)
                    tf.addfile(member, io.BytesIO(payload))
                else:
                    tf.addfile(member)
            return p

        sym = tarfile.TarInfo("link.cif")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        lnk = tarfile.TarInfo("hard.cif")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "target.cif"
        fifo = tarfile.TarInfo("pipe")
        fifo.type = tarfile.FIFOTYPE
        dot_file = tarfile.TarInfo(".")
        dot_file.type = tarfile.REGTYPE

        bad_cases = [
            (_make_tar("trav.tar", tarfile.TarInfo("../escape.cif"), b"x"), "Path traversal"),
            (_make_tar("abs.tar", tarfile.TarInfo("/etc/evil.cif"), b"x"), "Absolute path"),
            (_make_tar("sym.tar", sym), "Symlink/hardlink"),
            (_make_tar("lnk.tar", lnk), "Symlink/hardlink"),
            (_make_tar("fifo.tar", fifo), "Device/FIFO"),
            (_make_tar("dot.tar", dot_file, b"x"), "destination root"),
        ]
        for tar_p, pattern in bad_cases:
            with pytest.raises(ValueError, match=pattern):
                gcs_cache.safe_extract_tar(str(tar_p), str(tmp_path / f"out_{tar_p.stem}"))

        # 3. Member count and total-byte decompression bomb limits
        bomb_tar = tmp_path / "bomb.tar"
        with tarfile.open(bomb_tar, "w") as tf:
            for idx in range(5):
                ti = tarfile.TarInfo(f"f{idx}.txt")
                ti.size = 100
                tf.addfile(ti, io.BytesIO(b"a" * 100))
        with pytest.raises(ValueError, match="member count"):
            gcs_cache.safe_extract_tar(str(bomb_tar), str(tmp_path / "b1"), max_members=3)
        assert not (tmp_path / "b1" / "f0.txt").exists()
        with pytest.raises(ValueError, match="uncompressed size"):
            gcs_cache.safe_extract_tar(str(bomb_tar), str(tmp_path / "b2"), max_total_bytes=250)
        assert not (tmp_path / "b2" / "f0.txt").exists()

        # 4. Compressed archives (.tar.gz) are rejected by default (allow_compression=False)
        #    and allowed only when allow_compression=True.
        gz_tar = tmp_path / "compressed.tar.gz"
        with tarfile.open(gz_tar, "w:gz") as tf:
            ti = tarfile.TarInfo("ok.cif")
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"data"))
        with pytest.raises(tarfile.ReadError):
            gcs_cache.safe_extract_tar(str(gz_tar), str(tmp_path / "gz_blocked"))
        gz_out = tmp_path / "gz_allowed"
        extracted_gz = gcs_cache.safe_extract_tar(str(gz_tar), str(gz_out), allow_compression=True)
        assert len(extracted_gz) == 1
        assert (gz_out / "ok.cif").read_bytes() == b"data"

    def test_safe_extract_tar_python_311_fallback_without_data_filter(self, tmp_path, monkeypatch):
        tar_p = tmp_path / "py311.tar"
        with tarfile.open(tar_p, "w") as tf:
            d = tarfile.TarInfo("sub")
            d.type = tarfile.DIRTYPE
            tf.addfile(d)
            ti = tarfile.TarInfo("sub/file.cif")
            ti.mode = 0o777
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"data"))

        monkeypatch.delattr(tarfile, "data_filter", raising=False)
        dest = tmp_path / "py311_out"
        extracted = gcs_cache.safe_extract_tar(str(tar_p), str(dest))
        assert len(extracted) == 1
        out_file = dest / "sub" / "file.cif"
        assert out_file.read_bytes() == b"data"
        assert (os.stat(out_file).st_mode & 0o777) == 0o644


class TestPython311AndWorkerImportIsolation:
    """Ensure ``batch-runner`` stays Python 3.11 compatible and worker-safe."""

    def test_all_batch_runner_modules_parse_with_python_311_grammar(self):
        pkg_dir = Path(__file__).resolve().parents[2] / "packages" / "batch-runner" / "batch_runner"
        py_files = sorted(pkg_dir.glob("*.py"))
        assert len(py_files) >= 8
        for py_file in py_files:
            ast.parse(
                py_file.read_text(encoding="utf-8"),
                filename=str(py_file),
                feature_version=(3, 11),
            )

    def test_worker_modules_import_without_cloud_batch_or_logging_sdks(self, monkeypatch):
        """ML component containers do not install google-cloud-batch or google-cloud-logging."""
        blocked = {
            "google.cloud.batch_v1alpha": None,
            "google.cloud.batch": None,
            "google.cloud.logging": None,
        }
        worker_modules = [
            "batch_runner",
            "batch_runner.gcs_cache",
            "batch_runner._validation",
            "batch_runner.hmmer",
            "batch_runner.predict_staging",
            "batch_runner.pickle_audit",
            "batch_runner.msa_runner",
            "batch_runner.af2_runner",
            "batch_runner.cli",
            "batch_runner.batch_launcher",
        ]
        with mock.patch.dict(sys.modules, blocked):
            for mod_name in worker_modules:
                sys.modules.pop(mod_name, None)
            for mod_name in worker_modules:
                mod = importlib.import_module(mod_name)
                assert mod is not None
