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

"""Security regression tests for disignatlas verbatim captures and oase site bundling/export."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from oase.cli import cli
from oase.commands import disignatlas as disignatlas_mod
from oase.commands import site as site_mod
from oase.core import http as oase_http
from oase.core import provenance as oase_provenance
from oase.core.controlstore import ensure_control_dirs, write_record


def _make_symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    """Create a symlink or skip on unprivileged Windows hosts lacking symlink privilege."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows host lacks symlink creation privilege (WinError 1314)")
        raise


def _make_fake_katex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools_home = tmp_path / "tools_home"
    katex_dist = tools_home / "npm" / "node_modules" / "katex" / "dist"
    (katex_dist / "contrib").mkdir(parents=True, exist_ok=True)
    (katex_dist / "fonts").mkdir(parents=True, exist_ok=True)
    fake_files = {
        "katex.min.css": b"/* katex */\n",
        "katex.min.js": b"// katex\n",
        "contrib/auto-render.min.js": b"// auto-render\n",
        "fonts/KaTeX_Main-Regular.woff2": b"wOF2fake-font-bytes",
    }
    fake_hashes: dict[str, str] = {}
    for rel, content in fake_files.items():
        (katex_dist / rel).write_bytes(content)
        fake_hashes[rel] = hashlib.sha256(content).hexdigest()
    monkeypatch.setattr(site_mod, "KATEX_ASSET_SHA256", fake_hashes)
    monkeypatch.setenv("OASE_TOOLS_HOME", str(tools_home))
    return katex_dist


def _make_site_project(base: Path) -> Path:
    project = base / "proj"
    project.mkdir(parents=True, exist_ok=True)
    (project / ".oase").mkdir(exist_ok=True)
    ensure_control_dirs(project)
    write_record(
        project,
        "work-order",
        "WO-001-r1",
        {
            "id": "WO-001",
            "revision": 1,
            "state": "scientifically_accepted",
            "decision_question": "Assess target expression",
            "requested_role": "computational-biologist",
            "stage": "target-validation",
            "cycle": 1,
            "context": {"summary": "test"},
            "dependencies": [],
            "capabilities": ["transcriptomics"],
            "deliverables": {
                "layer_1": ["findings/expr.md"],
                "layer_0_classes": ["transcriptomics"],
            },
            "acceptance_criteria": "passes",
            "alert_policy": {"on_failure": "notify"},
            "priority": "normal",
            "resource_class": "standard",
            "report_to": "science-program-lead",
            "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    findings = project / "findings"
    findings.mkdir(exist_ok=True)
    (findings / "expr.md").write_text("# Expression\n\nSummary.\n", encoding="utf-8")
    (project / "raw" / "transcriptomics").mkdir(parents=True, exist_ok=True)
    return project


def test_disignatlas_slugify_blocks_dot_and_traversal_names() -> None:
    assert disignatlas_mod._slugify("TP53") == "tp53"
    assert disignatlas_mod._slugify("..") == "disignatlas-search"
    assert disignatlas_mod._slugify(".") == "disignatlas-search"
    assert disignatlas_mod._slugify(".hidden") == "hidden"
    assert disignatlas_mod._slugify("...") == "disignatlas-search"


def test_disignatlas_search_writes_non_executable_txt_and_refuses_escape(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    (project / ".oase").mkdir(parents=True)
    (project / "raw" / "transcriptomics").mkdir(parents=True)

    sample_html = (
        "<html><body><script>"
        "var result_information = ["
        '["GSE123", "Asthma", "Lung", "GEO", "RNA-seq", "Homo sapiens", '
        '"up", "7157", "2.1", "0.001", "TP53"]'
        "];"
        "</script></body></html>"
    )
    fake_resp = SimpleNamespace(
        content=sample_html.encode("utf-8"),
        text=sample_html,
    )

    runner = CliRunner()
    with patch.object(disignatlas_mod.http, "request", return_value=fake_resp):
        res = runner.invoke(
            cli,
            ["--project", str(project), "disignatlas", "search", "TP53"],
            catch_exceptions=False,
        )
    assert res.exit_code == 0, res.output

    tx_dir = project / "raw" / "transcriptomics"
    verbatim_txt = tx_dir / "tp53.disignatlas.html.txt"
    active_html = tx_dir / "tp53.disignatlas.html"
    artifact_json = tx_dir / "tp53.disignatlas.artifact.json"
    meta_json = tx_dir / "tp53.disignatlas.meta.json"

    assert verbatim_txt.is_file()
    assert not active_html.exists()
    assert verbatim_txt.read_text(encoding="utf-8") == sample_html
    assert artifact_json.is_file()
    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    output_paths = [
        o["path"] if isinstance(o, dict) else str(o) for o in meta.get("outputs", [])
    ]
    assert any(p.endswith("tp53.disignatlas.html.txt") for p in output_paths)
    assert not any(p.endswith(".html") for p in output_paths)

    # Phase 2 analyze works and process-global latches are restored cleanly.
    try:
        analyze_res = runner.invoke(
            cli,
            ["--project", str(project), "disignatlas", "analyze", "TP53"],
            catch_exceptions=False,
        )
        assert analyze_res.exit_code == 0, analyze_res.output
    finally:
        oase_http._network_forbidden = None
        oase_provenance.allow_overwrite(False)
        oase_provenance.allow_overwrite_cross_wo(False)

    # --out escaping project root must fail BEFORE mkdir or HTTP fetch.
    outside_dir = tmp_path / "escaped_out"
    with patch.object(
        disignatlas_mod.http,
        "request",
        side_effect=AssertionError("HTTP should not be called for escaped --out"),
    ):
        esc_res = runner.invoke(
            cli,
            [
                "--project",
                str(project),
                "disignatlas",
                "search",
                "TP53",
                "--out",
                "../escaped_out",
            ],
        )
    assert esc_res.exit_code != 0
    assert not outside_dir.exists()


def test_disignatlas_search_blocks_leaf_and_ancestor_symlinks_before_network(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    (project / ".oase").mkdir(parents=True)
    tx_dir = project / "raw" / "transcriptomics"
    tx_dir.mkdir(parents=True)

    runner = CliRunner()
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("original", encoding="utf-8")

    # Leaf symlink on verbatim_path refused before network call.
    verbatim_txt = tx_dir / "tp53.disignatlas.html.txt"
    _make_symlink(verbatim_txt, outside_secret)
    with patch.object(
        disignatlas_mod.http,
        "request",
        side_effect=AssertionError("HTTP should not run when target is a symlink"),
    ):
        sym_res = runner.invoke(
            cli,
            ["--project", str(project), "disignatlas", "search", "TP53"],
        )
    assert sym_res.exit_code != 0
    assert outside_secret.read_text(encoding="utf-8") == "original"
    verbatim_txt.unlink()

    # Leaf symlink on artifact_path refused before network call.
    outside_artifact = tmp_path / "outside_artifact.json"
    outside_artifact.write_text('{"keep": true}', encoding="utf-8")
    artifact_json = tx_dir / "tp53.disignatlas.artifact.json"
    _make_symlink(artifact_json, outside_artifact)
    with patch.object(
        disignatlas_mod.http,
        "request",
        side_effect=AssertionError("HTTP should not run when artifact is a symlink"),
    ):
        sym_art_res = runner.invoke(
            cli,
            ["--project", str(project), "disignatlas", "search", "TP53"],
        )
    assert sym_art_res.exit_code != 0
    assert outside_artifact.read_text(encoding="utf-8") == '{"keep": true}'
    assert not verbatim_txt.exists()

    # Ancestor symlink (project2/raw -> outside_raw) refused before mkdir or HTTP call.
    project2 = tmp_path / "proj2"
    (project2 / ".oase").mkdir(parents=True)
    outside_raw = tmp_path / "outside_raw"
    outside_raw.mkdir()
    _make_symlink(project2 / "raw", outside_raw, is_dir=True)
    with patch.object(
        disignatlas_mod.http,
        "request",
        side_effect=AssertionError("HTTP should not run when raw/ is a symlink"),
    ):
        anc_res = runner.invoke(
            cli,
            ["--project", str(project2), "disignatlas", "search", "TP53"],
        )
    assert anc_res.exit_code != 0
    assert not (outside_raw / "transcriptomics").exists()


def test_site_build_and_export_exclude_active_content_and_preserve_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs on all OSes (including unprivileged Windows without symlink privilege)."""
    _make_fake_katex(tmp_path, monkeypatch)
    project = _make_site_project(tmp_path)
    tx_dir = project / "raw" / "transcriptomics"

    # Safe raw artifacts that MUST be bundled, listed, and exported intact (including binary 0x1A/CRLF).
    (tx_dir / "tp53.disignatlas.html.txt").write_text(
        "<html><script>alert(1)</script></html>", encoding="utf-8"
    )
    (tx_dir / "tp53.disignatlas.artifact.json").write_text(
        '{"schema": "oase.disignatlas-search.v1"}\n', encoding="utf-8"
    )
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x1a\r\nEND"
    (tx_dir / "figure.png").write_bytes(png_bytes)

    # Active web-executable files in raw/ that MUST NOT be listed, bundled, or exported.
    active_names = (
        "legacy.disignatlas.html",
        "UPPER.HTML",
        "snippet.htm",
        "doc.xhtml",
        "alias.xht",
        "page.shtml",
        "plot.svg",
        "feed.efetch.xml",
        "style.xsl",
        "transform.xslt",
        "graph.rdf",
        "formula.mml",
        "payload.js",
        "mod.mjs",
    )
    for bad_name in active_names:
        (tx_dir / bad_name).write_text(
            "<script>alert('xss')</script>", encoding="utf-8"
        )
    (tx_dir / ".hidden.json").write_text('{"hidden": true}\n', encoding="utf-8")

    runner = CliRunner()
    build_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build"],
        catch_exceptions=False,
    )
    assert build_res.exit_code == 0, build_res.output

    site_raw_tx = project / "_site" / "raw" / "transcriptomics"
    assert (site_raw_tx / "tp53.disignatlas.html.txt").is_file()
    assert (site_raw_tx / "tp53.disignatlas.artifact.json").is_file()
    assert (site_raw_tx / "figure.png").read_bytes() == png_bytes

    for bad_name in (*active_names, ".hidden.json"):
        candidate = site_raw_tx / bad_name
        assert not candidate.exists(), (
            f"unsafe entry should not be bundled: {candidate}"
        )

    # Collector/bundler parity: artifact_transcriptomics.html must not list dropped entries.
    artifact_page = (project / "_site" / "artifact_transcriptomics.html").read_text(
        encoding="utf-8"
    )
    assert "tp53.disignatlas.artifact.json" in artifact_page
    for bad_name in (
        "legacy.disignatlas.html",
        "feed.efetch.xml",
        "plot.svg",
        ".hidden.json",
    ):
        assert bad_name not in artifact_page

    # Plant an active .html file and __pycache__ under _site/raw/ post-build to test export_cmd defense-in-depth.
    (site_raw_tx / "postbuild_injected.html").write_text(
        "<script>1</script>", encoding="utf-8"
    )
    pycache = site_raw_tx / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.pyc").write_bytes(b"pyc")

    zip_path = project / "export.zip"
    export_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "export", "-o", str(zip_path)],
        catch_exceptions=False,
    )
    assert export_res.exit_code == 0, export_res.output

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "index.html" in names
        assert "raw/transcriptomics/tp53.disignatlas.html.txt" in names
        assert "raw/transcriptomics/tp53.disignatlas.artifact.json" in names
        assert zf.read("raw/transcriptomics/figure.png") == png_bytes
        assert "raw/transcriptomics/postbuild_injected.html" not in names
        assert not any("__pycache__" in n for n in names)
        for ext in (".html", ".htm", ".xhtml", ".xht", ".svg", ".xml", ".xsl", ".js"):
            assert not any(
                n.startswith("raw/") and n.lower().endswith(ext) for n in names
            )


def test_site_build_nested_output_dir_under_raw_preserves_sibling_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Building with --output-dir raw/transcriptomics/_site must still bundle sibling raw/transcriptomics/ files."""
    _make_fake_katex(tmp_path, monkeypatch)
    project = _make_site_project(tmp_path)
    tx_dir = project / "raw" / "transcriptomics"
    (tx_dir / "tp53.disignatlas.artifact.json").write_text(
        '{"schema": "oase.disignatlas-search.v1"}\n', encoding="utf-8"
    )

    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "--project",
            str(project),
            "site",
            "build",
            "--output-dir",
            "raw/transcriptomics/_site",
        ],
        catch_exceptions=False,
    )
    assert res.exit_code == 0, res.output

    nested_site = tx_dir / "_site"
    assert (
        nested_site / "raw" / "transcriptomics" / "tp53.disignatlas.artifact.json"
    ).is_file()
    # Must NOT recursively copy _site into itself.
    assert not (nested_site / "raw" / "transcriptomics" / "_site").exists()


def test_site_build_and_export_exclude_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_fake_katex(tmp_path, monkeypatch)
    project = _make_site_project(tmp_path)
    tx_dir = project / "raw" / "transcriptomics"
    (tx_dir / "tp53.disignatlas.artifact.json").write_text(
        '{"schema": "oase.disignatlas-search.v1"}\n', encoding="utf-8"
    )

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP_SECRET_CONTENT", encoding="utf-8")
    _make_symlink(tx_dir / "leak.txt", secret)
    _make_symlink(tx_dir / "leak_dir", outside, is_dir=True)
    _make_symlink(tx_dir / "dangling.json", outside / "nonexistent.json")

    runner = CliRunner()
    build_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build"],
        catch_exceptions=False,
    )
    assert build_res.exit_code == 0, build_res.output

    site_raw_tx = project / "_site" / "raw" / "transcriptomics"
    for bad_name in ("leak.txt", "leak_dir", "dangling.json"):
        candidate = site_raw_tx / bad_name
        assert not candidate.exists() and not candidate.is_symlink()

    artifact_page = (project / "_site" / "artifact_transcriptomics.html").read_text(
        encoding="utf-8"
    )
    assert "leak.txt" not in artifact_page

    # Plant symlinks inside _site/ post-build and at the export zip destination.
    _make_symlink(project / "_site" / "planted_symlink.txt", secret)
    _make_symlink(project / "_site" / "planted_dir", outside, is_dir=True)

    victim_zip_target = tmp_path / "victim.dat"
    victim_zip_target.write_text("KEEP_ME", encoding="utf-8")
    symlink_zip = project / "evil-export.zip"
    _make_symlink(symlink_zip, victim_zip_target)
    sym_export = runner.invoke(
        cli,
        ["--project", str(project), "site", "export", "-o", str(symlink_zip)],
    )
    assert sym_export.exit_code != 0
    assert victim_zip_target.read_text(encoding="utf-8") == "KEEP_ME"

    zip_path = project / "export.zip"
    export_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "export", "-o", str(zip_path)],
        catch_exceptions=False,
    )
    assert export_res.exit_code == 0, export_res.output

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "planted_symlink.txt" not in names
        assert not any(n.startswith("planted_dir/") for n in names)
        for name in names:
            assert b"TOP_SECRET_CONTENT" not in zf.read(name)


def test_site_build_is_atomic_and_bundle_reraises_non_symlink_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_fake_katex(tmp_path, monkeypatch)
    project = _make_site_project(tmp_path)
    tx_dir = project / "raw" / "transcriptomics"
    (tx_dir / "data.json").write_text('{"ok": true}\n', encoding="utf-8")

    # Initial good build succeeds.
    runner = CliRunner()
    res1 = runner.invoke(
        cli, ["--project", str(project), "site", "build"], catch_exceptions=False
    )
    assert res1.exit_code == 0
    marker = project / "_site" / "SENTINEL_PRIOR_BUILD"
    marker.write_text("keep", encoding="utf-8")

    # Simulate an EACCES error during raw bundling: _bundle_raw_dir must propagate it
    # and build_cmd must preserve the previous _site untouched.
    real_open = os.open

    def deny_data_json(
        path: os.PathLike[str] | str, flags: int, *args: object, **kwargs: object
    ) -> int:
        if Path(path).name == "data.json":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(site_mod.os, "open", deny_data_json)
    res2 = runner.invoke(cli, ["--project", str(project), "site", "build"])
    assert res2.exit_code != 0
    assert marker.is_file() and marker.read_text(encoding="utf-8") == "keep"


def test_katex_pinned_manifest_is_complete_and_valid_sha256() -> None:
    install_sh = (Path(__file__).resolve().parents[1] / "install.sh").read_text(
        encoding="utf-8"
    )
    assert f'KATEX_VERSION="{site_mod.KATEX_VERSION}"' in install_sh
    manifest = site_mod.KATEX_ASSET_SHA256
    for required in (
        "katex.min.css",
        "katex.min.js",
        "contrib/auto-render.min.js",
    ):
        assert required in manifest
    font_entries = [k for k in manifest if k.startswith("fonts/")]
    assert len(font_entries) > 0
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    for rel, digest in manifest.items():
        assert not rel.startswith("/") and ".." not in rel.split("/")
        assert sha_re.match(digest), f"invalid sha256 for {rel}: {digest}"


@pytest.mark.parametrize("use_dir_fd", [True, False])
def test_site_build_rejects_tampered_missing_and_symlinked_katex_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_dir_fd: bool,
) -> None:
    if use_dir_fd and not site_mod._KATEX_DIR_FD_SUPPORTED:
        pytest.skip("POSIX dir_fd not supported on this host")
    monkeypatch.setattr(site_mod, "_KATEX_DIR_FD_SUPPORTED", use_dir_fd)
    katex_dist = _make_fake_katex(tmp_path, monkeypatch)
    # Unlisted rogue files inside the shared tools volume must NOT be copied.
    (katex_dist / "fonts" / "rogue.js").write_text("alert(1)", encoding="utf-8")
    (katex_dist / "contrib" / "extra.js").write_text("alert(1)", encoding="utf-8")

    project = _make_site_project(tmp_path)
    runner = CliRunner()
    ok_res = runner.invoke(
        cli, ["--project", str(project), "site", "build"], catch_exceptions=False
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert (project / "_site" / "katex" / "katex.min.js").is_file()
    assert (
        project / "_site" / "katex" / "fonts" / "KaTeX_Main-Regular.woff2"
    ).is_file()
    assert not (project / "_site" / "katex" / "fonts" / "rogue.js").exists()
    assert not (project / "_site" / "katex" / "contrib" / "extra.js").exists()

    # 1. Tampered KaTeX asset must fail closed and leave no partial build.
    js_path = katex_dist / "katex.min.js"
    orig_bytes = js_path.read_bytes()
    js_path.write_bytes(orig_bytes + b"// tampered\n")
    tampered_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_tampered"],
    )
    assert tampered_res.exit_code != 0
    assert not (project / "_site_tampered").exists()
    js_path.write_bytes(orig_bytes)

    # 2. Missing allowlisted asset must fail closed.
    font_path = katex_dist / "fonts" / "KaTeX_Main-Regular.woff2"
    orig_font = font_path.read_bytes()
    font_path.unlink()
    missing_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_missing"],
    )
    assert missing_res.exit_code != 0
    assert not (project / "_site_missing").exists()
    font_path.write_bytes(orig_font)

    # 3. Symlinked asset file (even with matching content) must be rejected.
    outside_js = tmp_path / "outside_katex.min.js"
    outside_js.write_bytes(orig_bytes)
    js_path.unlink()
    _make_symlink(js_path, outside_js)
    sym_file_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_symfile"],
    )
    assert sym_file_res.exit_code != 0
    assert not (project / "_site_symfile").exists()
    js_path.unlink()
    js_path.write_bytes(orig_bytes)

    # 4. Symlinked fonts subdirectory must be rejected.
    outside_fonts = tmp_path / "outside_fonts"
    outside_fonts.mkdir()
    (outside_fonts / "KaTeX_Main-Regular.woff2").write_bytes(orig_font)
    shutil.rmtree(katex_dist / "fonts")
    _make_symlink(katex_dist / "fonts", outside_fonts, is_dir=True)
    sym_dir_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_symdir"],
    )
    assert sym_dir_res.exit_code != 0
    assert not (project / "_site_symdir").exists()
    (katex_dist / "fonts").unlink()
    (katex_dist / "fonts").mkdir()
    (katex_dist / "fonts" / "KaTeX_Main-Regular.woff2").write_bytes(orig_font)

    # 5. Oversized asset must be rejected by the byte cap before hashing.
    monkeypatch.setattr(site_mod, "_MAX_KATEX_ASSET_BYTES", 8)
    big_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_big"],
    )
    assert big_res.exit_code != 0
    assert not (project / "_site_big").exists()
    monkeypatch.setattr(site_mod, "_MAX_KATEX_ASSET_BYTES", 1024 * 1024)

    # 6. Symlinked ancestor under OASE_TOOLS_HOME (npm/node_modules/katex) must be rejected.
    tools_home = Path(os.environ["OASE_TOOLS_HOME"])
    real_npm = tmp_path / "relocated_npm"
    shutil.move(str(tools_home / "npm"), str(real_npm))
    _make_symlink(tools_home / "npm", real_npm, is_dir=True)
    sym_anc_res = runner.invoke(
        cli,
        ["--project", str(project), "site", "build", "--output-dir", "_site_symanc"],
    )
    assert sym_anc_res.exit_code != 0
    assert not (project / "_site_symanc").exists()
