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

"""Security regression tests for SSRF allowlists, CDN localization, viewers, and install.sh."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from oase.cli import cli
from oase.commands import alphafold as alphafold_mod
from oase.commands import gwas as gwas_mod
from oase.commands import similar as similar_mod
from oase.commands import site as site_mod
from oase.core import http as http_mod
from oase.core.errors import SchemaError

OASE_ROOT = Path(__file__).resolve().parents[2]
CDN_SCRIPT = (
    OASE_ROOT / "skills" / "site-generation" / "references" / "fix_localize_cdn.py"
)
INSTALL_SCRIPT = OASE_ROOT / "tools" / "install.sh"
XSS_JS_TEST = OASE_ROOT / "tests" / "test_xss_escape.js"


def _load_cdn_module() -> Any:
    spec = importlib.util.spec_from_file_location("fix_localize_cdn_sec", CDN_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _gwas_response(payload: dict[str, Any]) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.content = json.dumps(payload).encode("utf-8")
    return resp


def _make_symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows host lacks symlink creation privilege")
        raise


# ---------------------------------------------------------------------------
# 1. GWAS Catalog pagination SSRF & bounds checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_next",
    [
        "https://evil.example/associations?page=1",
        "http://www.ebi.ac.uk/gwas/rest/api/v2/associations?page=1",
        "http://169.254.169.254/latest/meta-data/",
        "https://user:pass@www.ebi.ac.uk/gwas/rest/api/v2/associations?page=1",
        "https://www.ebi.ac.uk:8443/gwas/rest/api/v2/associations?page=1",
        "https://www.ebi.ac.uk.evil.example/gwas/rest/api/v2/associations?page=1",
        123,
        ["https://www.ebi.ac.uk/gwas/rest/api/v2/associations?page=1"],
    ],
)
def test_gwas_pagination_rejects_untrusted_next_links(bad_next: Any) -> None:
    page1 = {
        "_embedded": {"associations": []},
        "_links": {"next": {"href": bad_next}},
    }
    calls: list[tuple[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> MagicMock:
        calls.append((url, kwargs.get("allowed_hosts")))
        return _gwas_response(page1)

    with patch.object(http_mod, "request", side_effect=fake_request):
        with pytest.raises(SchemaError):
            gwas_mod._fetch_gwas_catalog("HBB")

    assert len(calls) == 1
    assert set(calls[0][1]) == {"www.ebi.ac.uk"}


def test_gwas_pagination_rejects_repeated_link_and_excess_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same_url = (
        "https://www.ebi.ac.uk/gwas/rest/api/v2/associations"
        "?mapped_gene=HBB&extended_geneset=true&page=0&size=500"
    )
    loop_page = {
        "_embedded": {"associations": []},
        "_links": {"next": {"href": same_url}},
    }
    with patch.object(http_mod, "request", return_value=_gwas_response(loop_page)):
        with pytest.raises(SchemaError, match="repeated"):
            gwas_mod._fetch_gwas_catalog("HBB")

    monkeypatch.setattr(gwas_mod, "_GWAS_MAX_PAGES", 2)
    counter = 0

    def infinite_pages(method: str, url: str, **kwargs: Any) -> MagicMock:
        nonlocal counter
        counter += 1
        return _gwas_response(
            {
                "_embedded": {"associations": []},
                "_links": {
                    "next": {
                        "href": f"https://www.ebi.ac.uk/gwas/rest/api/v2/associations?page={counter}"
                    }
                },
            }
        )

    with patch.object(http_mod, "request", side_effect=infinite_pages):
        with pytest.raises(SchemaError, match="exceeded"):
            gwas_mod._fetch_gwas_catalog("HBB")
    assert counter == 2


# ---------------------------------------------------------------------------
# 2. ChEMBL pagination SSRF, protocol-relative, and bounds checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_next",
    [
        "//evil.example/chembl/page2.json",
        "/\\evil.example/chembl/page2.json",
        "https://evil.example/chembl/page2.json",
        "http://www.ebi.ac.uk/chembl/api/data/similarity/page2.json",
        "http://169.254.169.254/latest/meta-data/",
        "https://user:pass@www.ebi.ac.uk/chembl/api/data/similarity/page2.json",
        "https://www.ebi.ac.uk:8443/chembl/api/data/similarity/page2.json",
        42,
        ["/chembl/api/data/similarity/page2.json"],
    ],
)
def test_chembl_paginate_rejects_untrusted_next_links(bad_next: Any) -> None:
    page1 = {
        "molecules": [{"molecule_chembl_id": "CHEMBL1"}],
        "page_meta": {"next": bad_next},
    }
    calls: list[tuple[str, Any]] = []

    def fake_get_json(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((url, kwargs.get("allowed_hosts")))
        return page1

    with patch.object(similar_mod.http, "get_json", side_effect=fake_get_json):
        with pytest.raises(SchemaError):
            similar_mod._chembl_paginate(
                "https://www.ebi.ac.uk/chembl/api/data/similarity/CCO/85.json", 20
            )

    assert len(calls) == 1
    assert set(calls[0][1]) == {"www.ebi.ac.uk"}


@pytest.mark.parametrize(
    "bad_proto_rel",
    [
        "//user:demo_pw@evil.example/chembl/page2.json?token=demo_tok",
        "/\\user:demo_pw@evil.example/chembl/page2.json?token=demo_tok",
    ],
)
def test_chembl_paginate_redacts_protocol_relative_credentials(
    bad_proto_rel: str,
) -> None:
    page1 = {
        "molecules": [{"molecule_chembl_id": "CHEMBL1"}],
        "page_meta": {"next": bad_proto_rel},
    }
    with patch.object(similar_mod.http, "get_json", return_value=page1):
        with pytest.raises(SchemaError) as exc_info:
            similar_mod._chembl_paginate(
                "https://www.ebi.ac.uk/chembl/api/data/similarity/CCO/85.json", 20
            )
    detail = exc_info.value.detail or ""
    assert "demo_pw" not in detail
    assert "demo_tok" not in detail
    assert "user:" not in detail


def test_chembl_paginate_rejects_untrusted_initial_url_loops_and_max_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with patch.object(
        similar_mod.http,
        "get_json",
        side_effect=AssertionError("should not call network"),
    ):
        with pytest.raises(SchemaError):
            similar_mod._chembl_paginate("http://www.ebi.ac.uk/chembl/a.json", 10)
        with pytest.raises(SchemaError):
            similar_mod._chembl_paginate("https://evil.example/chembl/a.json", 10)

    # Repeated next link loop
    loop_resp = {
        "molecules": [{"molecule_chembl_id": "CHEMBL1"}],
        "page_meta": {"next": "/chembl/api/data/similarity/CCO/85.json"},
    }
    with patch.object(similar_mod.http, "get_json", return_value=loop_resp):
        with pytest.raises(SchemaError, match="repeated"):
            similar_mod._chembl_paginate(
                "https://www.ebi.ac.uk/chembl/api/data/similarity/CCO/85.json", 10
            )

    # Exceeding _CHEMBL_MAX_PAGES
    monkeypatch.setattr(similar_mod, "_CHEMBL_MAX_PAGES", 2)
    page_num = 0

    def many_pages(url: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal page_num
        page_num += 1
        return {
            "molecules": [{"molecule_chembl_id": f"CHEMBL{page_num}"}],
            "page_meta": {"next": f"/chembl/api/data/similarity/page{page_num}.json"},
        }

    with patch.object(similar_mod.http, "get_json", side_effect=many_pages):
        with pytest.raises(SchemaError, match="exceeded"):
            similar_mod._chembl_paginate(
                "https://www.ebi.ac.uk/chembl/api/data/similarity/page0.json", 100
            )
    assert page_num == 2


# ---------------------------------------------------------------------------
# 3. AlphaFold DB fetch: accession traversal + cifUrl / paeDocUrl SSRF checks
# ---------------------------------------------------------------------------


def _make_oase_project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / ".oase").mkdir(parents=True)
    (proj / "raw" / "structures").mkdir(parents=True)
    return proj


@pytest.mark.parametrize(
    "bad_entry",
    [
        {
            "uniprotAccession": "../../evil",
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": "P04637/../../escape",
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": "P04637-" + ("9" * 20),
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": 12345,
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": "P04637",
            "cifUrl": "http://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": "P04637",
            "cifUrl": "https://evil.example/AF-P04637-F1-model_v4.cif",
        },
        {
            "uniprotAccession": "P04637",
            "cifUrl": "http://169.254.169.254/latest/meta-data/",
        },
        {
            "uniprotAccession": "P04637",
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
            "paeDocUrl": "https://evil.example/pae.json",
        },
        {
            "uniprotAccession": "P04637",
            "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
            "paeDocUrl": "http://alphafold.ebi.ac.uk/files/pae.json",
        },
    ],
)
def test_alphafold_fetch_rejects_bad_accession_and_untrusted_asset_urls(
    tmp_path: Path,
    bad_entry: dict[str, Any],
) -> None:
    project = _make_oase_project(tmp_path)
    runner = CliRunner()

    with (
        patch.object(alphafold_mod.http, "get_json", return_value=[bad_entry]),
        patch.object(alphafold_mod, "_canonical_length", return_value=(393, "TP53")),
        patch.object(
            alphafold_mod.http,
            "get_bytes",
            side_effect=AssertionError("get_bytes must not run on untrusted URLs"),
        ),
    ):
        res = runner.invoke(
            cli,
            ["--project", str(project), "alphafold", "fetch", "P04637"],
        )

    assert res.exit_code != 0
    assert list((project / "raw" / "structures").iterdir()) == []
    assert not (tmp_path / "AF-evil-F1.afdb.json").exists()


def test_alphafold_fetch_valid_urls_pass_allowed_hosts(tmp_path: Path) -> None:
    project = _make_oase_project(tmp_path)
    runner = CliRunner()
    entry = {
        "uniprotAccession": "P04637",
        "sequenceEnd": 393,
        "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-model_v4.cif",
        "paeDocUrl": "https://alphafold.ebi.ac.uk/files/AF-P04637-F1-predicted_aligned_error_v4.json",
    }
    json_calls: list[Any] = []
    byte_calls: list[tuple[str, Any]] = []

    def fake_get_json(url: str, **kwargs: Any) -> list[dict[str, Any]]:
        json_calls.append((url, kwargs.get("allowed_hosts")))
        return [entry]

    def fake_get_bytes(url: str, **kwargs: Any) -> bytes:
        byte_calls.append((url, kwargs.get("allowed_hosts")))
        if url.endswith(".cif"):
            return b"data_AF-P04637-F1\n"
        return b'[{"predicted_aligned_error": [[0.1]]}]'

    with (
        patch.object(alphafold_mod.http, "get_json", side_effect=fake_get_json),
        patch.object(alphafold_mod.http, "get_bytes", side_effect=fake_get_bytes),
        patch.object(alphafold_mod, "_canonical_length", return_value=(393, "TP53")),
    ):
        res = runner.invoke(
            cli,
            ["--project", str(project), "alphafold", "fetch", "P04637"],
            catch_exceptions=False,
        )

    assert res.exit_code == 0, res.output
    expected_hosts = {"alphafold.ebi.ac.uk"}
    assert len(json_calls) == 1
    assert json_calls[0][0] == "https://alphafold.ebi.ac.uk/api/prediction/P04637"
    assert set(json_calls[0][1]) == expected_hosts
    assert [(u, set(h)) for u, h in byte_calls] == [
        (entry["cifUrl"], expected_hosts),
        (entry["paeDocUrl"], expected_hosts),
    ]
    assert (project / "raw" / "structures" / "AF-P04637-F1.cif").is_file()
    assert (project / "raw" / "structures" / "AF-P04637-F1.pae.json").is_file()


def test_alphafold_fetch_accepts_valid_uniprot_isoform_accession(
    tmp_path: Path,
) -> None:
    project = _make_oase_project(tmp_path)
    runner = CliRunner()
    isoform_entry = {
        "uniprotAccession": "Q8NF91-6",
        "sequenceEnd": 1200,
        "cifUrl": "https://alphafold.ebi.ac.uk/files/AF-Q8NF91-6-F1-model_v4.cif",
        "paeDocUrl": "https://alphafold.ebi.ac.uk/files/AF-Q8NF91-6-F1-pae_v4.json",
    }

    with (
        patch.object(alphafold_mod.http, "get_json", return_value=[isoform_entry]),
        patch.object(
            alphafold_mod.http,
            "get_bytes",
            side_effect=[
                b"data_AF-Q8NF91-6-F1\n",
                b'[{"predicted_aligned_error": [[0.2]]}]',
            ],
        ),
        patch.object(alphafold_mod, "_canonical_length", return_value=(8797, "SYNE1")),
    ):
        res = runner.invoke(
            cli,
            ["--project", str(project), "alphafold", "fetch", "Q8NF91"],
            catch_exceptions=False,
        )

    assert res.exit_code == 0, res.output
    assert (project / "raw" / "structures" / "AF-Q8NF91-6-F1.afdb.json").is_file()
    assert (project / "raw" / "structures" / "AF-Q8NF91-6-F1.cif").is_file()


# ---------------------------------------------------------------------------
# 4. fix_localize_cdn.py: HTTPS-only, validated redirects, symlink & size cap
# ---------------------------------------------------------------------------


def test_fix_localize_cdn_is_cdn_url_requires_https_and_exact_host() -> None:
    cdn = _load_cdn_module()
    assert cdn._is_cdn_url("https://cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol.js")
    assert cdn._is_cdn_url("https://fonts.googleapis.com:443/css2?family=Inter")
    assert cdn._is_cdn_url("https://fonts.gstatic.com/s/inter/v1/font.woff2")

    for bad in (
        "http://cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol.js",
        "http://fonts.googleapis.com/css2?family=Inter",
        "https://evil.example/script.js",
        "https://cdn.jsdelivr.net.evil.example/script.js",
        "https://user:pass@cdn.jsdelivr.net/script.js",
        "https://cdn.jsdelivr.net:8443/script.js",
        "https://cdn.jsdelivr.net\\@evil.example/script.js",
        "https://cdn.jsdelivr.net/script.js\r\n",
        " https://cdn.jsdelivr.net/script.js",
        "https://evil.example[cdn.jsdelivr.net]/payload.js",
        "https://evil.example:8443[cdn.jsdelivr.net]/payload.js",
        "https://[cdn.jsdelivr.net]evil.example:443/payload.js",
        "https://cdn.jsdelivr.net:/script.js",
        "https://cdn.jsdelivr.net:0443/script.js",
        "https://cdn.jsdelivr.net/" + ("a" * 9000),
        "javascript:alert(1)",
        "",
    ):
        assert not cdn._is_cdn_url(bad), f"expected False for {bad!r}"


def test_fix_localize_cdn_redirect_handler_blocks_downgrade_and_off_host() -> None:
    cdn = _load_cdn_module()
    handler = cdn._AllowlistedHTTPSRedirectHandler()
    req = urllib.request.Request("https://fonts.googleapis.com/css2?family=Inter")

    # Allowlisted HTTPS redirect succeeds.
    ok_req = handler.redirect_request(
        req,
        io.BytesIO(b""),
        302,
        "Found",
        {},
        "https://fonts.gstatic.com/s/inter/v1/font.woff2",
    )
    assert ok_req is not None
    assert ok_req.full_url == "https://fonts.gstatic.com/s/inter/v1/font.woff2"

    # HTTP downgrade, cross-origin, bracket-smuggled, control-char, multi-slash cred,
    # non-http scheme, and malformed redirects raise URLError and close fp.
    for bad_target in (
        "http://fonts.gstatic.com/s/inter/v1/font.woff2",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example/payload.js",
        "//evil.example/payload.js",
        "https://evil.example[cdn.jsdelivr.net]/payload.js",
        "https://[cdn.jsdelivr.net]evil.example:443/payload.js",
        "https://[bad",
        "//[bad",
        "https://cdn.jsdelivr.net/a\tb.js",
        "https://cdn.jsdelivr.net/a\x1b[31m\r\nb.js",
        "https://user:demo_pw@evil.example/payload.js?token=demo_tok",
        "//user:demo_pw@evil.example/payload.js?token=demo_tok",
        "http:///user:demo_pw@evil.example/payload.js",
        "///user:demo_pw@evil.example/payload.js",
        "/\\/user:demo_pw@evil.example/payload.js",
        "https://\t/user:demo_pw@evil.example/payload.js",
        "data:text/plain,demo_pw",
    ):
        fp = io.BytesIO(b"")
        with pytest.raises(urllib.error.URLError) as exc_info:
            handler.redirect_request(req, fp, 302, "Found", {}, bad_target)
        assert fp.closed, f"expected fp closed for blocked redirect {bad_target!r}"
        msg = str(exc_info.value)
        assert "\x1b" not in msg
        assert "\r" not in msg
        assert "\n" not in msg
        assert "demo_pw" not in msg
        assert "demo_tok" not in msg
        assert "user:" not in msg


def test_fix_localize_cdn_http_error_302_skips_unbounded_read_and_blocks_raw_locations() -> (
    None
):
    cdn = _load_cdn_module()
    handler = cdn._AllowlistedHTTPSRedirectHandler()
    opened: list[urllib.request.Request] = []

    class _FakeParent:
        def open(self, new_req: urllib.request.Request, timeout: Any = None) -> Any:
            opened.append(new_req)
            return _FakeCdnResp(b"ok", url=new_req.full_url)

    handler.add_parent(_FakeParent())  # type: ignore[arg-type]

    class _NoReadFp:
        def __init__(self) -> None:
            self.closed = False

        def read(self, *args: object, **kwargs: object) -> bytes:
            raise AssertionError("http_error_302 must not call unbounded fp.read()")

        def close(self) -> None:
            self.closed = True

    req = urllib.request.Request(
        "https://fonts.googleapis.com/css2?family=Inter",
        headers={"User-Agent": "oase-test", "Authorization": "Bearer demo_tok"},
    )
    fp_ok = _NoReadFp()
    resp = handler.http_error_302(
        req,
        fp_ok,
        302,
        "Found",
        {"Location": "https://fonts.gstatic.com/s/inter/v1/font.woff2"},
    )
    assert fp_ok.closed
    assert resp.geturl() == "https://fonts.gstatic.com/s/inter/v1/font.woff2"
    assert len(opened) == 1
    assert "Authorization" not in opened[0].headers

    # Raw Location headers with tabs, spaces, escapes, or data: URIs must be blocked
    # before any urlparse/quote normalization, closing fp without reading it.
    for raw_loc in (
        "https://cdn.jsdelivr.net/a\tb.js",
        "https://cdn.jsdelivr.net/a b.js",
        "https://cdn.jsdelivr.net/a\x1b[31mb.js",
        "data:text/html,demo_pw",
        "https://cdn.jsdelivr.net/" + ("a" * 9000),
    ):
        fp_bad = _NoReadFp()
        with pytest.raises(urllib.error.URLError) as exc_info:
            handler.http_error_302(req, fp_bad, 302, "Found", {"Location": raw_loc})
        assert fp_bad.closed
        assert "demo_pw" not in str(exc_info.value)
        assert "\x1b" not in str(exc_info.value)

    # Multi-slash authority prefixes are stripped by _sanitize_url_for_log directly.
    for raw_cred in (
        "http:///user:demo_pw@evil.example/a.js?token=demo_tok",
        "///user:demo_pw@evil.example/a.js?token=demo_tok",
        "/\\/user:demo_pw@evil.example/a.js?token=demo_tok",
        "https://\t/user:demo_pw@evil.example/a.js?token=demo_tok",
    ):
        cleaned = cdn._sanitize_url_for_log(raw_cred)
        assert "demo_pw" not in cleaned
        assert "demo_tok" not in cleaned
        assert "user:" not in cleaned

    # Exceeding max_redirections closes fp without reading it.
    req._oase_redirect_hops = handler.max_redirections
    fp_loop = _NoReadFp()
    with pytest.raises(urllib.error.URLError, match="max redirections"):
        handler.http_error_302(
            req,
            fp_loop,
            302,
            "Found",
            {"Location": "https://fonts.gstatic.com/s/inter/v1/font.woff2"},
        )
    assert fp_loop.closed


class _FakeCdnResp:
    def __init__(
        self,
        payload: bytes,
        *,
        url: str = "https://cdn.jsdelivr.net/pkg.js",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._buf = io.BytesIO(payload)
        self._url = url
        self.headers = headers or {}

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeCdnResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeCdnOpener:
    def __init__(self, resp: _FakeCdnResp) -> None:
        self._resp = resp

    def open(self, req: Any, timeout: int = 30) -> _FakeCdnResp:
        return self._resp


def test_fix_localize_cdn_download_rejects_unsafe_paths_and_urls(
    tmp_path: Path,
) -> None:
    cdn = _load_cdn_module()
    dest = tmp_path / "vendor" / "cdn.jsdelivr.net" / "pkg.js"

    # Rejects non-HTTPS before opening network.
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download("http://cdn.jsdelivr.net/pkg.js", dest)

    # Rejects symlink destination before opening network.
    dest.parent.mkdir(parents=True)
    outside = tmp_path / "outside.js"
    outside.write_text("original", encoding="utf-8")
    _make_symlink(dest, outside)
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download("https://cdn.jsdelivr.net/pkg.js", dest)
    assert outside.read_text(encoding="utf-8") == "original"

    # Rejects directory collision at dest (must NOT treat existing dir as cached file).
    dir_dest = tmp_path / "vendor" / "cdn.jsdelivr.net" / "collide_dir"
    dir_dest.mkdir(parents=True)
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/collide_dir", dir_dest, site_dir=tmp_path
        )

    # Rejects symlinked ancestor directory under site_dir before network or write.
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    sym_parent = tmp_path / "vendor" / "symlinked_host"
    _make_symlink(sym_parent, outside_dir, is_dir=True)
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/other.js",
            sym_parent / "other.js",
            site_dir=tmp_path,
        )
    assert not (outside_dir / "other.js").exists()

    # Rejects lexical ".." traversal even when passed directly to _download.
    traversal_dest = tmp_path / "vendor" / ".." / ".." / "escaped_direct.js"
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/pkg.js", traversal_dest, site_dir=tmp_path
        )
    assert not (tmp_path.parent / "escaped_direct.js").exists()

    # Rejects dest == site_dir cleanly (no unhandled ValueError).
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/pkg.js", tmp_path, site_dir=tmp_path
        )


@pytest.mark.parametrize("posix_dir_fd", [True, False])
def test_fix_localize_cdn_download_blocks_nested_vendor_and_unanchored_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    posix_dir_fd: bool,
) -> None:
    cdn = _load_cdn_module()
    if posix_dir_fd and not cdn._POSIX_DIR_FD_SUPPORTED:
        pytest.skip("POSIX dir_fd not supported on this host")
    monkeypatch.setattr(cdn, "_POSIX_DIR_FD_SUPPORTED", posix_dir_fd)

    # 1. Nested `vendor` segment with symlinked outer `vendor/` and site_dir=None.
    site_nested = tmp_path / "site_nested"
    site_nested.mkdir()
    outside = tmp_path / "outside_nested"
    outside.mkdir()
    _make_symlink(site_nested / "vendor", outside, is_dir=True)
    nested_dest = (
        site_nested
        / "vendor"
        / "cdn.jsdelivr.net"
        / "npm"
        / "pkg"
        / "vendor"
        / "lib.js"
    )
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/npm/pkg/vendor/lib.js", nested_dest
        )
    assert list(outside.iterdir()) == []

    # 2. Non-vendor destination with symlinked parent and site_dir=None must fail closed.
    outside_non_vendor = tmp_path / "outside_non_vendor"
    outside_non_vendor.mkdir()
    sym_dir = tmp_path / "symlink_parent"
    _make_symlink(sym_dir, outside_non_vendor, is_dir=True)
    with patch.object(
        cdn, "_build_cdn_opener", side_effect=AssertionError("should not open")
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/pkg.js", sym_dir / "sub" / "pkg.js"
        )
    assert list(outside_non_vendor.iterdir()) == []


def test_fix_localize_cdn_accepts_relative_site_dir_with_parent_segments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cdn = _load_cdn_module()
    site_dir = tmp_path / "_site"
    work_dir = tmp_path / "sub"
    site_dir.mkdir()
    work_dir.mkdir()
    html = site_dir / "index.html"
    html.write_text(
        '<script src="https://cdn.jsdelivr.net/npm/pkg.js"></script>\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(work_dir)
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(
            _FakeCdnResp(
                b"console.log(42);\n", url="https://cdn.jsdelivr.net/npm/pkg.js"
            )
        ),
    ):
        status = cdn.fix_localize_cdn(Path("../_site"))

    assert status.startswith("applied"), status
    localized = site_dir / "vendor" / "cdn.jsdelivr.net" / "npm" / "pkg.js"
    assert localized.read_bytes() == b"console.log(42);\n"
    assert "vendor/cdn.jsdelivr.net/npm/pkg.js" in html.read_text(encoding="utf-8")


def test_fix_localize_cdn_download_enforces_size_cap_and_atomic_mode(
    tmp_path: Path,
) -> None:
    cdn = _load_cdn_module()
    dest = tmp_path / "vendor" / "cdn.jsdelivr.net" / "pkg.js"

    # Rejects oversized Content-Length cleanly.
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(
            _FakeCdnResp(b"small", headers={"Content-Length": "999"})
        ),
    ):
        assert not cdn._download("https://cdn.jsdelivr.net/pkg.js", dest, max_bytes=10)
    assert not dest.exists()

    # Rejects oversized streamed payload and leaves no temp file behind.
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(_FakeCdnResp(b"x" * 25)),
    ):
        assert not cdn._download("https://cdn.jsdelivr.net/pkg.js", dest, max_bytes=10)
    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []

    # Valid download succeeds atomically with world-readable 0644 permissions.
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(_FakeCdnResp(b"console.log(1);\n")),
    ):
        assert cdn._download(
            "https://cdn.jsdelivr.net/pkg.js", dest, max_bytes=100, site_dir=tmp_path
        )
    assert dest.read_bytes() == b"console.log(1);\n"
    if os.name == "posix":
        assert (dest.stat().st_mode & 0o777) == 0o644


def test_fix_localize_cdn_download_fails_closed_on_empty_url_valueerror_and_redacts_logs(
    tmp_path: Path,
) -> None:
    cdn = _load_cdn_module()

    # Fails closed when resp.geturl() returns empty string.
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(_FakeCdnResp(b"console.log(1);\n", url="")),
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/empty_final.js",
            tmp_path / "vendor" / "cdn.jsdelivr.net" / "empty_final.js",
            site_dir=tmp_path,
        )

    # Sanitizes authority credentials and query strings before printing warnings.
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        assert not cdn._download(
            "https://user:demo_pw@cdn.jsdelivr.net/x.js?token=demo_tok",
            tmp_path / "vendor" / "cdn.jsdelivr.net" / "x.js",
            site_dir=tmp_path,
        )
    logged = buf.getvalue()
    assert "demo_pw" not in logged
    assert "demo_tok" not in logged
    assert "user:" not in logged

    # Degrades cleanly (returns False) if opener raises ValueError on malformed redirect.
    class _ValueErrorOpener:
        def open(self, req: Any, timeout: int = 30) -> Any:
            raise ValueError("Invalid IPv6 URL")

    with patch.object(cdn, "_build_cdn_opener", return_value=_ValueErrorOpener()):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/bad_redir.js",
            tmp_path / "vendor" / "cdn.jsdelivr.net" / "bad_redir.js",
            site_dir=tmp_path,
        )

    # Degrades cleanly (returns False) and removes temp file on http.client.IncompleteRead.
    class _IncompleteReadResp(_FakeCdnResp):
        def read(self, n: int = -1) -> bytes:
            raise http.client.IncompleteRead(b"partial", expected=100)

    inc_dest = tmp_path / "vendor" / "cdn.jsdelivr.net" / "incomplete.js"
    with patch.object(
        cdn,
        "_build_cdn_opener",
        return_value=_FakeCdnOpener(
            _IncompleteReadResp(b"", url="https://cdn.jsdelivr.net/incomplete.js")
        ),
    ):
        assert not cdn._download(
            "https://cdn.jsdelivr.net/incomplete.js", inc_dest, site_dir=tmp_path
        )
    assert not inc_dest.exists()
    assert not any(p.name.startswith(".cdn_") for p in inc_dest.parent.iterdir())


# ---------------------------------------------------------------------------
# 5. install.sh supply-chain verification & syntax check
# ---------------------------------------------------------------------------


def test_install_sh_pins_katex_and_rate4site_tarballs_with_sha256() -> None:
    text = INSTALL_SCRIPT.read_text(encoding="utf-8")

    # Syntax-check with bash -n when bash is available.
    bash = shutil.which("bash")
    if bash:
        proc = subprocess.run(
            [bash, "-n", str(INSTALL_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    # Cross-file consistency: install.sh KATEX_VERSION must match site.KATEX_VERSION.
    assert f'KATEX_VERSION="{site_mod.KATEX_VERSION}"' in text
    assert re.search(r'KATEX_SHA256="[0-9a-f]{64}"', text)
    assert re.search(r'RATE4SITE_SHA="[0-9a-f]{40}"', text)
    assert re.search(r'RATE4SITE_SHA256="[0-9a-f]{64}"', text)
    assert "npm install" not in text
    assert "git clone" not in text

    # Verified tarball helper enforces HTTPS-only TLS 1.2+ curl and sha256sum,
    # and both KaTeX and rate4site provision through it.
    assert "download_verified_tarball()" in text
    assert "--proto '=https' --proto-redir '=https' --tlsv1.2" in text
    assert "sha256sum" in text
    assert text.count("download_verified_tarball ") >= 2

    # KaTeX staging avoids symlinks, strips archive ownership/write bits, sets
    # non-group/world-writable permissions, swaps with mv -T, and exits non-zero
    # when NPM_STATUS="failed".
    assert "reject_symlink_paths" in text
    assert "--no-same-owner --no-same-permissions" in text
    assert "mktemp -d" in text
    assert "chmod 0755" in text and "chmod -R u=rwX,go=rX" in text
    assert "mv -T" in text
    assert '[ "$NPM_STATUS" = "failed" ]' in text


def test_viewer_safe_fetch_js_packaged_in_pyproject_toml() -> None:
    pyproject = (OASE_ROOT / "tools" / "pyproject.toml").read_text(encoding="utf-8")
    assert '"site_templates/**/*.js"' in pyproject
    helper = (
        OASE_ROOT
        / "tools"
        / "oase"
        / "site_templates"
        / "viewers"
        / "viewer-safe-fetch.js"
    )
    assert helper.is_file()


def _extract_katex_shell_helpers() -> str:
    text = INSTALL_SCRIPT.read_text(encoding="utf-8")
    start = text.index("reject_symlink_paths()")
    end = text.index("NPM_STATUS=")
    return text[start:end]


def _make_katex_tarball(tar_path: Path, js_body: bytes) -> str:
    with tarfile.open(tar_path, "w:gz") as tf:
        for rel, data, mode in (
            ("package/dist/katex.min.js", js_body, 0o666),
            ("package/dist/fonts/test.woff2", b"woff2", 0o666),
        ):
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return hashlib.sha256(tar_path.read_bytes()).hexdigest()


def test_install_sh_katex_helpers_behavioral(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if not (bash and shutil.which("tar") and shutil.which("sha256sum")):
        pytest.skip("bash, tar, or sha256sum not available")

    helpers = _extract_katex_shell_helpers()
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    curl_stub = stub_bin / "curl"
    curl_stub.write_text(
        "#!/usr/bin/env bash\n"
        'dest=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "-o" ]; then dest="$2"; shift 2; else shift; fi\n'
        "done\n"
        'cp "$STUB_TARBALL" "$dest"\n',
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    def run_katex(
        tools_home: Path, tarball: Path, expected_sha: str
    ) -> subprocess.CompletedProcess[str]:
        script = (
            "set -euo pipefail\n"
            "log() { :; }\n"
            'warn() { printf "%s\\n" "$*" >&2; }\n'
            f'TOOLS_HOME_DIR="{tools_home}"\n'
            'KATEX_VERSION="0.16.21"\n'
            'KATEX_URL="https://registry.npmjs.org/katex/-/katex-0.16.21.tgz"\n'
            f'KATEX_SHA256="{expected_sha}"\n'
            f"{helpers}\n"
            "install_katex\n"
        )
        env = dict(os.environ)
        env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
        env["STUB_TARBALL"] = str(tarball)
        return subprocess.run(
            [bash, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Valid tarball installs with 0755 dir and non-group/world-writable 0644 files.
    tools_home = tmp_path / "tools_home"
    tar_v1 = tmp_path / "katex_v1.tgz"
    sha_v1 = _make_katex_tarball(tar_v1, b"// katex v1\n")
    res1 = run_katex(tools_home, tar_v1, sha_v1)
    assert res1.returncode == 0, res1.stderr
    katex_dist = tools_home / "npm" / "node_modules" / "katex" / "dist"
    assert (katex_dist / "katex.min.js").read_bytes() == b"// katex v1\n"
    assert (katex_dist.stat().st_mode & 0o777) == 0o755
    assert ((katex_dist / "fonts").stat().st_mode & 0o022) == 0
    assert ((katex_dist / "katex.min.js").stat().st_mode & 0o777) == 0o644

    # 2. SHA-256 mismatch fails closed without modifying existing katex/dist.
    res_bad = run_katex(tools_home, tar_v1, "0" * 64)
    assert res_bad.returncode != 0
    assert "checksum mismatch" in res_bad.stderr
    assert (katex_dist / "katex.min.js").read_bytes() == b"// katex v1\n"

    # 3. Re-running with a new valid tarball atomically replaces katex/dist via mv -T
    #    and cleans up staging/backup directories.
    tar_v2 = tmp_path / "katex_v2.tgz"
    sha_v2 = _make_katex_tarball(tar_v2, b"// katex v2\n")
    res2 = run_katex(tools_home, tar_v2, sha_v2)
    assert res2.returncode == 0, res2.stderr
    assert (katex_dist / "katex.min.js").read_bytes() == b"// katex v2\n"
    leftovers = [p.name for p in katex_dist.parent.iterdir() if p.name != "dist"]
    assert leftovers == []

    # 4. Symlink at npm/ is rejected before touching the symlink target.
    sym_home = tmp_path / "sym_home"
    sym_home.mkdir()
    outside = tmp_path / "outside_target"
    outside.mkdir()
    _make_symlink(sym_home / "npm", outside, is_dir=True)
    res_sym = run_katex(sym_home, tar_v1, sha_v1)
    assert res_sym.returncode != 0
    assert "symlink" in res_sym.stderr
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------
# 6. Viewer JS security test execution
# ---------------------------------------------------------------------------


def test_viewer_xss_and_safe_path_js_suite() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    proc = subprocess.run(
        [node, str(XSS_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
