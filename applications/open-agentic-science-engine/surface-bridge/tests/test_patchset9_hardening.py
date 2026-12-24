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

"""Patchset 9 security, correctness, reliability, and packaging regression tests."""

from __future__ import annotations

import http.client
import io
import json
import os
import stat
import sys
import tarfile
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scicore import (  # noqa: E402
    a2ui,
    decision_record,
    draft_staging,
    hub_transport,
    oase_collab,
    oase_reads,
    platform_config,
    portable_archive,
    sciarchitect_bundle,
    state_io,
    surface_envelope,
)
from scripts import install_oase, surface_install  # noqa: E402
from tools import oase_cli  # noqa: E402
from tools.mcp_server import (  # noqa: E402
    hub_dav,
    inbound_relay,
    mission_actions,
    project_bootstrap,
    session_store,
    tool_schemas,
    transport,
)

PROJ_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PROJ_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


@pytest.fixture
def isolated_surface_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an isolated HOME, XDG_CONFIG_HOME, and session state dir."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.chmod(0o700)
    state_dir = tmp_path / "session_state"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir.chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(state_dir))
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.delenv("OASE_ALLOWED_LOCAL_ROOT", raising=False)
    monkeypatch.delenv("OASE_ALLOWED_LOCAL_ROOTS", raising=False)
    monkeypatch.delenv("OASE_MISSION_EXPORT_DIR", raising=False)
    session_store.reset_session_bindings()
    yield home
    session_store.reset_session_bindings()


# =============================================================================
# Section 1.1: Local path-confinement escape & JSON credential scanning
# =============================================================================


class TestSection11PathConfinementAndSecrets:
    def test_export_bench_package_blocks_parent_dir_escape_into_scion_credentials(
        self, isolated_surface_home: Path
    ) -> None:
        scion_dir = isolated_surface_home / ".scion"
        mcp_projects = scion_dir / "mcp-projects"
        mcp_projects.mkdir(parents=True)
        (mcp_projects / "notes.md").write_text("# Notes\n", encoding="utf-8")

        creds_file = scion_dir / "credentials.json"
        creds_payload = json.dumps(
            {
                "access" + "Token": "tok_" + "x" * 24,
                "refresh" + "Token": "ref_" + "y" * 24,
            }
        )
        creds_file.write_text(creds_payload, encoding="utf-8")

        # Attack 1: campaign_dir="~/.scion/mcp-projects", out_path="~/.scion/credentials.json"
        with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
            mission_actions._action_export_bench_package(
                {
                    "campaign_dir": str(mcp_projects),
                    "out_path": str(creds_file),
                },
                "export_bench_package",
            )
        assert creds_file.read_text(encoding="utf-8") == creds_payload

        # Attack 2: audit_dir="~/.scion" attempting to archive credentials.json
        with pytest.raises(ValueError, match="LOCAL_PATH_OUTSIDE_ALLOWED_ROOT"):
            mission_actions._action_export_bench_package(
                {
                    "campaign_dir": str(mcp_projects),
                    "audit_dir": str(scion_dir),
                },
                "export_bench_package",
            )

        # Legitimate call with omitted out_path writes inside ~/.local/share/oase-mission-pane/exports
        res = mission_actions._action_export_bench_package(
            {"campaign_dir": str(mcp_projects)},
            "export_bench_package",
        )
        out_path = Path(res["structuredContent"]["export"]["archive_path"]).resolve()
        expected_root = (
            isolated_surface_home / ".local" / "share" / "oase-mission-pane" / "exports"
        ).resolve()
        assert out_path.is_relative_to(expected_root)
        assert out_path.is_file()

    def test_portable_archive_detects_oauth_json_fields_and_nul_smuggling(self) -> None:
        # JSON credential fields detected even when NUL bytes are prepended in a .json file
        payload = b"\x00\x00" + (
            '{\n  "access'
            + 'Token": "tok_'
            + "a" * 20
            + '",\n  "client_'
            + 'secret": "sec_'
            + "b" * 20
            + '"\n}'
        ).encode("utf-8")
        findings = portable_archive.scan_bytes_for_secrets("credentials.json", payload)
        assert any(f.rule_name == "oauth_credential_json_field" for f in findings)
        assert len(findings) >= 2


# =============================================================================
# Section 1.2: SciArchitect citation_lock.effective_source containment
# =============================================================================


class TestSection12CitationLockContainment:
    def _minimal_result(self, eff_src: str) -> dict[str, Any]:
        return {
            "indication": "Lupus",
            "research_goal": "Modulate JAK1 signaling",
            "metadata": {"citation_lock": {"effective_source": eff_src}},
            "phase1_ideation": {
                "tournament_id": "t-sec-1",
                "top_ideas": [
                    {
                        "id": "I1",
                        "title": "JAK1 inhibitor",
                        "target_gene": "JAK1",
                        "elo_rating": 1520,
                    },
                    {
                        "id": "I2",
                        "title": "TYK2 allosteric modulator",
                        "target_gene": "TYK2",
                        "elo_rating": 1490,
                    },
                ],
            },
        }

    def test_effective_source_outside_run_dir_is_rejected(self, tmp_path: Path) -> None:
        secret_file = tmp_path / "outside_creds.json"
        secret_file.write_text(
            json.dumps({"corpus_seed_literature": [{"pmid": "99999999"}]}),
            encoding="utf-8",
        )
        run_dir = tmp_path / "run_1"
        run_dir.mkdir()
        result_file = run_dir / "result.json"
        result_file.write_text(
            json.dumps(self._minimal_result(str(secret_file))), encoding="utf-8"
        )

        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            result_file
        )
        ent_json = json.dumps(
            bundle["companion_files"].get("verification/entity-support.json", {})
        )
        assert "99999999" not in ent_json
        assert "99999999" not in [
            c["pmid"] for c in bundle["campaign_seed"]["corpus_references"]
        ]

    def test_effective_source_symlink_inside_run_dir_is_rejected(
        self, tmp_path: Path
    ) -> None:
        secret_file = tmp_path / "outside_secret.json"
        secret_file.write_text(
            json.dumps({"corpus_seed_literature": [{"pmid": "88888888"}]}),
            encoding="utf-8",
        )
        run_dir = tmp_path / "run_sym"
        run_dir.mkdir()
        link_path = run_dir / "lock_link.json"
        link_path.symlink_to(secret_file)
        result_file = run_dir / "result.json"
        result_file.write_text(
            json.dumps(self._minimal_result(str(link_path))), encoding="utf-8"
        )

        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            result_file
        )
        ent_json = json.dumps(
            bundle["companion_files"].get("verification/entity-support.json", {})
        )
        assert "88888888" not in ent_json

    def test_effective_source_ignored_when_run_dir_is_none(
        self, tmp_path: Path
    ) -> None:
        secret_file = tmp_path / "creds.json"
        secret_file.write_text(json.dumps({"secret": "nope"}), encoding="utf-8")
        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            self._minimal_result(str(secret_file))
        )
        ent_json = json.dumps(
            bundle["companion_files"].get("verification/entity-support.json", {})
        )
        assert "nope" not in ent_json


# =============================================================================
# Section 1.3: Bounded tar/dir decompression, duplicate paths, safe overwrite
# =============================================================================


class TestSection13ArchiveHardening:
    def _build_tar_gz(self, dest: Path, files: list[tuple[str, bytes]]) -> Path:
        with tarfile.open(dest, "w:gz") as tar:
            for name, data in files:
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return dest

    def test_gzip_bomb_and_member_limits_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) Member byte size cap exceeded
        big_tar = self._build_tar_gz(
            tmp_path / "big_member.tar.gz",
            [("campaign/big.txt", b"A" * 2048)],
        )
        with monkeypatch.context() as mp:
            mp.setattr(portable_archive, "MAX_MEMBER_BYTES", 512)
            rep = portable_archive.verify_portable_archive(big_tar)
            assert rep["valid"] is False
            assert any("exceeds" in e.lower() for e in rep["errors"])

        # 2) Total archive decompressed byte cap exceeded (simulating gzip bomb)
        bomb_tar = self._build_tar_gz(
            tmp_path / "bomb.tar.gz",
            [
                ("campaign/p1.txt", b"\x00" * 400),
                ("campaign/p2.txt", b"\x00" * 400),
                ("campaign/p3.txt", b"\x00" * 400),
            ],
        )
        with monkeypatch.context() as mp:
            mp.setattr(portable_archive, "MAX_ARCHIVE_TOTAL_BYTES", 700)
            rep = portable_archive.verify_portable_archive(bomb_tar)
            assert rep["valid"] is False
            assert any("exceeds" in e.lower() for e in rep["errors"])

        # 3) Excess member count cap exceeded
        many_tar = self._build_tar_gz(
            tmp_path / "many.tar.gz",
            [(f"campaign/f{i}.txt", b"x") for i in range(6)],
        )
        with monkeypatch.context() as mp:
            mp.setattr(portable_archive, "MAX_ARCHIVE_MEMBERS", 3)
            rep = portable_archive.verify_portable_archive(many_tar)
            assert rep["valid"] is False
            assert any("exceeds" in e.lower() for e in rep["errors"])

        # 4) Directory archive enforces the same member/size limits
        big_dir = tmp_path / "big_dir"
        big_dir.mkdir()
        (big_dir / "payload.txt").write_bytes(b"Z" * 1024)
        with monkeypatch.context() as mp:
            mp.setattr(portable_archive, "MAX_MEMBER_BYTES", 256)
            rep = portable_archive.verify_portable_archive(big_dir)
            assert rep["valid"] is False
            assert any("exceeds" in e.lower() for e in rep["errors"])

    def test_duplicate_manifest_paths_and_backup_swap_dir_overwrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Duplicate path in ARCHIVE_MANIFEST.json rejected
        dup_dir = tmp_path / "dup_arch"
        (dup_dir / "campaign").mkdir(parents=True)
        (dup_dir / "campaign" / "a.txt").write_text("ok\n", encoding="utf-8")
        (dup_dir / "README.md").write_text("# README\n", encoding="utf-8")
        entry = {
            "path": "campaign/a.txt",
            "category": "campaign",
            "size_bytes": 3,
            "sha256": portable_archive._sha256_hex(b"ok\n"),
        }
        (dup_dir / "ARCHIVE_MANIFEST.json").write_text(
            json.dumps(
                {
                    "schema": portable_archive.PORTABLE_ARCHIVE_SCHEMA,
                    "campaign_id": "dup-test",
                    "files": [entry, dict(entry)],
                }
            ),
            encoding="utf-8",
        )
        rep = portable_archive.verify_portable_archive(dup_dir)
        assert rep["valid"] is False
        assert any("duplicate" in e.lower() for e in rep["errors"])

        # Backup-and-swap preserves existing destination directory if write fails
        src_camp = tmp_path / "camp_src"
        src_camp.mkdir()
        (src_camp / "doc.md").write_text("# Safe\n", encoding="utf-8")
        existing_out = tmp_path / "existing_export_dir"
        existing_out.mkdir()
        (existing_out / portable_archive.MANIFEST_FILENAME).write_text(
            json.dumps({"schema": portable_archive.PORTABLE_ARCHIVE_SCHEMA}),
            encoding="utf-8",
        )
        sentinel = existing_out / "keep_me.txt"
        sentinel.write_text("original", encoding="utf-8")

        orig_replace = os.replace

        def fail_on_swap(src: Any, dst: Any) -> None:
            if Path(dst) == existing_out and ".portable_archive_dir_" in str(src):
                raise OSError("simulated swap failure")
            orig_replace(src, dst)

        monkeypatch.setattr(portable_archive.os, "replace", fail_on_swap)
        with pytest.raises(OSError, match="simulated swap failure"):
            portable_archive.export_portable_archive(
                out_path=existing_out,
                campaign_dir=src_camp,
                archive_format="dir",
                skills=(),
            )
        assert sentinel.read_text(encoding="utf-8") == "original"


# =============================================================================
# Section 1.4: Symlink rejection in build_skill_zip & GCP segment validation
# =============================================================================


class TestSection14SkillZipAndRegistryValidation:
    def test_build_skill_zip_rejects_symlinks(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("secret", encoding="utf-8")

        # 1) Symlinked file inside skill directory
        skill_dir = tmp_path / "skill_file_sym"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (skill_dir / "leak.txt").symlink_to(outside)
        with pytest.raises(ValueError, match="symlink"):
            surface_install.build_skill_zip("my-skill", skill_dir)

        # 2) Symlinked subdirectory inside skill directory (prevents cycles & traversal)
        skill_dir2 = tmp_path / "skill_dir_sym"
        skill_dir2.mkdir()
        (skill_dir2 / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (skill_dir2 / "loop").symlink_to(skill_dir2)
        with pytest.raises(ValueError, match="symlink"):
            surface_install.build_skill_zip("my-skill", skill_dir2)

        # 3) Symlinked root skill directory itself
        root_sym = tmp_path / "root_sym"
        real_skill = tmp_path / "real_skill"
        real_skill.mkdir()
        (real_skill / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        root_sym.symlink_to(real_skill)
        with pytest.raises(ValueError, match="symlink"):
            surface_install.build_skill_zip("my-skill", root_sym)

    def test_publish_agent_registry_rejects_traversal_project_and_location(
        self, tmp_path: Path
    ) -> None:
        stage_root = tmp_path / "stage"
        skill_dir = stage_root / "scion"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        http_called = False

        def fail_http(*_a: Any, **_kw: Any) -> tuple[int, dict]:
            nonlocal http_called
            http_called = True
            return 200, {}

        for bad_proj, bad_loc in (
            ("../evil", "global"),
            ("good-proj", "../us-central1"),
            ("bad/slash", "global"),
            ("good-proj", "bad?query=1"),
        ):
            res = surface_install.publish_agent_registry(
                bad_proj,
                stage_root,
                location=bad_loc,
                http_fn=fail_http,
                token_fn=lambda: "tok",
                manifest_path=tmp_path / "manifest.json",
            )
            assert res.status == surface_install.STATUS_FAILED
            assert any("invalid" in e.lower() for e in res.errors)
            assert not http_called
            assert not (tmp_path / "manifest.json").exists()

        # Wrapper install_oase.publish_oase_skill_registry forwards manifest_path
        custom_manifest = tmp_path / "nested" / "custom_manifest.json"
        res2 = install_oase.publish_oase_skill_registry(
            "../escape",
            REPO_ROOT,
            location="global",
            manifest_path=custom_manifest,
            http_fn=fail_http,
            token_fn=lambda: "tok",
        )
        assert res2.status == surface_install.STATUS_FAILED
        assert not custom_manifest.exists()


# =============================================================================
# Section 1.5: HTTP/1.1 keep-alive close, Origin, Transfer-Encoding, batch cap
# =============================================================================


class TestSection15HttpTransportHardening:
    def test_refuses_non_loopback_host_unless_allow_remote(
        self, isolated_surface_home: Path
    ) -> None:
        tok_file = str(isolated_surface_home / "mcp_tok")
        with pytest.raises(ValueError, match="loopback"):
            transport.create_mcp_http_server(
                host="0.0.0.0", port=0, token_file=tok_file
            )
        srv, _tok, _tpath = transport.create_mcp_http_server(
            host="127.0.0.1", port=0, token_file=tok_file
        )
        try:
            assert srv.daemon_threads is True
        finally:
            srv.server_close()

    def test_ensure_http_bearer_token_rejects_symlink_and_sets_0700_dir(
        self, isolated_surface_home: Path
    ) -> None:
        target = isolated_surface_home / "victim.txt"
        target.write_text("original", encoding="utf-8")
        sym_tok = isolated_surface_home / "tok_dir" / "http_token"
        sym_tok.parent.mkdir(parents=True)
        sym_tok.symlink_to(target)
        with pytest.raises(PermissionError, match="symlink"):
            transport.ensure_http_bearer_token(str(sym_tok))
        assert target.read_text(encoding="utf-8") == "original"

        fresh_tok = isolated_surface_home / "fresh_tok_dir" / "mcp_token"
        tok, tok_path = transport.ensure_http_bearer_token(str(fresh_tok))
        assert len(tok) >= 32
        assert Path(tok_path) == fresh_tok
        assert stat.S_IMODE(fresh_tok.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(fresh_tok.stat().st_mode) == 0o600

    def test_live_http_error_close_origin_te_content_length_and_batch_cap(
        self, isolated_surface_home: Path
    ) -> None:
        tok_file = str(isolated_surface_home / "live_tok")
        srv, token, _tpath = transport.create_mcp_http_server(
            host="127.0.0.1", port=0, token_file=tok_file
        )
        port = srv.server_address[1]
        t = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()
        try:

            def raw_req(
                method: str,
                path: str,
                body: bytes = b"",
                headers: dict[str, str] | None = None,
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    hdrs = {"Authorization": f"Bearer {token}"}
                    if headers is not None:
                        hdrs.update(headers)
                    conn.request(method, path, body=body, headers=hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    return (
                        resp.status,
                        {k.lower(): v for k, v in resp.getheaders()},
                        data,
                    )
                finally:
                    conn.close()

            # 1) Non-loopback Origin rejected with 403 + Connection: close
            st, hdrs, _ = raw_req(
                "POST",
                "/mcp",
                body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={"Origin": "https://evil.example"},
            )
            assert st == 403 and hdrs.get("connection", "").lower() == "close"

            # 2) Loopback Origin allowed
            st, _hdrs, data = raw_req(
                "POST",
                "/mcp",
                body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={"Origin": "http://localhost:3000"},
            )
            assert st == 200 and json.loads(data)["id"] == 1

            # 3) Transfer-Encoding rejected with 501 + Connection: close
            st, hdrs, _ = raw_req(
                "POST",
                "/mcp",
                body=b"0\r\n\r\n",
                headers={"Transfer-Encoding": "chunked"},
            )
            assert st == 501 and hdrs.get("connection", "").lower() == "close"

            # 4) Invalid Content-Length rejected with 400 + Connection: close
            st, hdrs, _ = raw_req(
                "POST",
                "/mcp",
                body=b"{}",
                headers={"Content-Length": "not-an-int"},
            )
            assert st == 400 and hdrs.get("connection", "").lower() == "close"

            # 5) Batch > MAX_MCP_BATCH_ITEMS rejected with 400 + Connection: close
            big_batch = [
                {"jsonrpc": "2.0", "id": i, "method": "ping"}
                for i in range(transport.MAX_MCP_BATCH_ITEMS + 1)
            ]
            st, hdrs, _ = raw_req(
                "POST",
                "/mcp",
                body=json.dumps(big_batch).encode("utf-8"),
            )
            assert st == 400 and hdrs.get("connection", "").lower() == "close"

            # 6) 401/404/405 also emit Connection: close
            st, hdrs, _ = raw_req(
                "POST",
                "/mcp",
                body=b"{}",
                headers={"Authorization": "Bearer wrong"},
            )
            assert st == 401 and hdrs.get("connection", "").lower() == "close"
            st, hdrs, _ = raw_req("POST", "/nope", body=b"{}")
            assert st == 404 and hdrs.get("connection", "").lower() == "close"
            st, hdrs, _ = raw_req("GET", "/mcp")
            assert st == 405 and hdrs.get("connection", "").lower() == "close"
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)


# =============================================================================
# Section 1.6: Shell quoting in a2ui & private atomic dav_etag_store
# =============================================================================


class TestSection16A2UIShellQuoteAndEtagStore:
    def test_a2ui_shell_quotes_metacharacters_and_validator_v2(self) -> None:
        tricky_indication = 'Alzheimer\'s $(whoami) "quoted"'
        card = a2ui.A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug="prog-slug",
            program_directive="Discover JAK1 inhibitors",
            project_name="proj'$(id)",
            indication=tricky_indication,
        )
        html = a2ui.A2UIRenderer.render_html(card)
        assert "const shQuote = (s) =>" in html
        # Emitted JS must contain an escaped backslash so JS evaluates "'\\''" to '\''
        assert """.replace(/'/g, "'\\\\''")""" in html
        assert """.replace(/'/g, "'\\''")""" not in html
        # Python shlex.quote uses single-quote escaping in the CLI command
        assert (
            "Alzheimer&#x27;&quot;&#x27;&quot;&#x27;s $(whoami) &quot;quoted&quot;"
            in html
        )
        # JS validator parity: accepts v2 with version 1 or 2 and 0 PMIDs
        assert "oase.campaign-seed.v2" in a2ui.CAMPAIGN_SEED_JS_VALIDATOR
        assert "[1, 2]" in a2ui.CAMPAIGN_SEED_JS_VALIDATOR
        assert "--role baseline" not in html

    def test_dav_etag_store_atomic_and_private_permissions(
        self, tmp_path: Path
    ) -> None:
        # 1) XDG_CACHE_HOME is honored strictly under tmp_path (never writes to host ~/.cache)
        xdg_root = tmp_path / "xdg_cache"
        env = {"XDG_CACHE_HOME": str(xdg_root)}
        large_body = "# Decision Log\n" + ("entry\n" * 200)
        hub_transport._SHARED_DAV_LRU.clear()
        hub_transport.dav_etag_store(
            PROJ_A,
            "prog/decision-log.md",
            large_body,
            etag='"v1"',
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
            env=env,
        )
        meta_path_s, body_path_s = hub_transport.dav_cache_paths(
            PROJ_A, "prog/decision-log.md", env=env
        )
        meta_path, body_path = Path(meta_path_s), Path(body_path_s)
        assert body_path.resolve().is_relative_to(xdg_root.resolve())
        assert stat.S_IMODE(body_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(body_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(meta_path.stat().st_mode) == 0o600
        assert body_path.read_text(encoding="utf-8") == large_body
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["etag"] == '"v1"'
        # _SHARED_DAV_LRU retains only 64-char SHA-256 hex digest, not full body bytes
        lru_entry = hub_transport._SHARED_DAV_LRU[(PROJ_A, "prog/decision-log.md")]
        assert len(lru_entry[1]) == 64 and lru_entry[1] == meta["sha256"]

        # 2) Pre-existing 0o755 cache dir is tightened to 0o700
        pre_dir = tmp_path / "preexisting_dav"
        pre_dir.mkdir(mode=0o755)
        pre_dir.chmod(0o755)
        hub_transport.dav_etag_store(
            PROJ_A,
            "prog/other.md",
            "hello",
            etag='"v2"',
            last_modified=None,
            env={"OASE_DAV_CACHE_DIR": str(pre_dir)},
        )
        assert stat.S_IMODE(pre_dir.stat().st_mode) == 0o700


# =============================================================================
# Section 2.1 & 2.2: Relay ledger isolation, thread-safe lock, DM & surface fix
# =============================================================================


class TestSection21And22SessionLockAndRelayIsolation:
    def test_bind_session_does_not_clobber_relay_ledger(
        self, isolated_surface_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_store.bind_session_project(
            "session_cross", PROJ_A, project_name="proj-a"
        )
        session_store._SESSION_BINDINGS["session_cross"]["last_inbound_cursor_at"] = (
            "2026-05-01T12:00:00Z"
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, **_kw: (
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "m-once",
                                "projectId": PROJ_A,
                                "sender": "agent:ctrl",
                                "recipient": "user:u1",
                                "createdAt": "2026-05-01T12:05:00Z",
                                "msg": "Deliver once only",
                            }
                        ]
                    }
                )
                if "/messages" in url
                else json.dumps([])
            ),
        )
        monkeypatch.setattr(
            hub_dav, "_impl_sso_http_status", lambda *_a, **_kw: (200, "")
        )

        delivered: list[str] = []
        ev1 = inbound_relay.poll_inbound_oase_messages(
            session_id="session_cross",
            gateway_poster=lambda _p, b: delivered.append(b["text"]),
        )
        assert [e["message_id"] for e in ev1] == ["m-once"]

        # Simulate MCP server rewriting <sid>.json (adding program_slug) with stale in-memory state
        session_store.bind_session_project(
            "session_cross", PROJ_A, project_name="proj-a", program_slug="prog-a"
        )

        # Relay poll MUST still remember m-once and cursor from <sid>.relay.json
        ev2 = inbound_relay.poll_inbound_oase_messages(
            session_id="session_cross",
            gateway_poster=lambda _p, b: delivered.append(b["text"]),
        )
        assert ev2 == []
        assert len(delivered) == 1

    def test_concurrent_bind_session_project_enforces_lock(
        self, isolated_surface_home: Path
    ) -> None:
        barrier = threading.Barrier(2)
        results: list[tuple[str, str]] = []
        lock = threading.Lock()

        def worker(pid: str) -> None:
            barrier.wait()
            try:
                session_store.bind_session_project(
                    "session_race", pid, project_name=pid
                )
                with lock:
                    results.append(("ok", pid))
            except ValueError as exc:
                with lock:
                    results.append(("err", str(exc)))

        t1 = threading.Thread(target=worker, args=(PROJ_A,))
        t2 = threading.Thread(target=worker, args=(PROJ_B,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        assert len(oks) == 1
        assert len(errs) == 1 and "SESSION_PROJECT_LOCKED" in errs[0][1]

    def test_dm_isolation_and_antigravity_never_starves_gemini_agent(
        self, isolated_surface_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Older active Gemini Agent session for PROJ_A
        Path(
            session_store._session_state_file("session_ga", create_dir=True) or ""
        ).write_text(
            json.dumps(
                {
                    "session_id": "session_ga",
                    "project_id": PROJ_A,
                    "project_name": "proj-a",
                    "surface": "gemini_agent",
                    "active": True,
                    "updated_at": "2026-05-01T12:00:00Z",
                    "last_inbound_cursor_at": "2026-05-01T12:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        # Newer Antigravity session on the SAME project must NOT starve session_ga
        Path(
            session_store._session_state_file("session_agy", create_dir=True) or ""
        ).write_text(
            json.dumps(
                {
                    "session_id": "session_agy",
                    "project_id": PROJ_A,
                    "project_name": "proj-a",
                    "surface": "antigravity",
                    "active": True,
                    "updated_at": "2026-05-01T12:30:00Z",
                    "last_inbound_cursor_at": "2026-05-01T12:00:00Z",
                }
            ),
            encoding="utf-8",
        )

        uuid_a = "11111111-1111-4111-8111-111111111111"
        uuid_b = "22222222-2222-4222-8222-222222222222"

        def fake_http(url: str, **_kw: Any) -> str:
            if "/messages?all=true" in url:
                return json.dumps(
                    {
                        "items": [
                            # Same-second message as cursor (different ID) MUST be delivered
                            {
                                "id": "m-same-sec",
                                "projectId": PROJ_A,
                                "sender": "agent:controller",
                                "recipient": "user:u1",
                                "createdAt": "2026-05-01T12:00:00Z",
                                "msg": "Same second new msg",
                            }
                        ]
                    }
                )
            if url.endswith("/conversations"):
                return json.dumps(
                    {
                        "conversations": [
                            {
                                "id": "c-generic-slug",
                                "externalRef": "dm:user:u1:agent:controller",
                                "lastActivityAt": "2026-05-01T12:05:00Z",
                            },
                            {
                                "id": "c-proj-b-uuid",
                                "externalRef": f"dm:user:u1:agent:{uuid_b}",
                                "lastActivityAt": "2026-05-01T12:05:00Z",
                            },
                            {
                                "id": "c-proj-a-uuid",
                                "externalRef": f"dm:user:u1:agent:{uuid_a}",
                                "lastActivityAt": "2026-05-01T12:05:00Z",
                            },
                        ]
                    }
                )
            if f"/projects/{PROJ_A}/agents" in url:
                return json.dumps({"agents": [{"slug": "controller", "id": uuid_a}]})
            if "/conversations/c-proj-a-uuid/messages" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": "m-dm-a",
                                "sender": f"agent:{uuid_a}",
                                "recipient": "user:u1",
                                "createdAt": "2026-05-01T12:05:00Z",
                                "msg": "Project A DM",
                            }
                        ]
                    }
                )
            raise AssertionError(f"Unexpected cross-project DM fetch: {url}")

        monkeypatch.setattr(hub_dav, "_impl_sso_http", fake_http)
        monkeypatch.setattr(
            hub_dav, "_impl_sso_http_status", lambda *_a, **_kw: (200, "")
        )

        ev = inbound_relay.poll_inbound_oase_messages(
            gateway_poster=lambda _p, _b: None
        )
        assert [e["message_id"] for e in ev] == ["m-same-sec", "m-dm-a"]
        assert all(e["session_id"] == "session_ga" for e in ev)


# =============================================================================
# Section 2.3: Wet-lab submission sha256 attestation integrity
# =============================================================================


class TestSection23WetlabAttestation:
    def test_submit_wetlab_result_sha256_matches_final_record(
        self, isolated_surface_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_store.bind_session_project(
            "session_wl", PROJ_A, project_name="proj-a", program_slug="my-prog"
        )
        appended: list[dict[str, Any]] = []
        monkeypatch.setattr(
            mission_actions, "_dav_mkcol_recursive", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            mission_actions, "_dav_put", lambda *_a, **_kw: (201, "created")
        )
        monkeypatch.setattr(
            mission_actions,
            "_dav_append_ndjson",
            lambda _pid, _slug, rel, rec: appended.append(dict(rec)) or rel,
        )
        monkeypatch.setattr(
            mission_actions,
            "_resolve_collab_context",
            lambda _args: (
                PROJ_A,
                "session_wl",
                oase_collab,
                "user:alice@example.org",
                "my-prog",
            ),
        )

        res = mission_actions._action_submit_wetlab_result(
            {
                "filename": "ic50_curve.csv",
                "payload_text": "compound,ic50_nm\nCMP-1,12.4\n",
                "assay_name": "SPR Binding",
                "resume_agents": False,
            },
            "submit_wetlab_result",
        )
        rec = res["structuredContent"]["record"]
        assert rec["artifact_dav_path"].startswith("my-prog/wetlab-uploads/")
        expected_hash = oase_collab._canonical_sha256(
            {k: v for k, v in rec.items() if k != "sha256"}
        )
        assert rec["sha256"] == expected_hash
        assert appended[0]["sha256"] == expected_hash


# =============================================================================
# Section 2.4: TOML section preservation & validation
# =============================================================================


class TestSection24TomlPreservation:
    def test_replace_toml_section_preserves_array_tables_subtables_and_comments(
        self, tmp_path: Path
    ) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            (
                "[ oase ] # inline comment\n"
                'hub_url = "https://old.example.org"\n'
                'extra_inline = { retry = 3, mode = "fast" }\n'
                "\n"
                "[oase.extra]\n"
                'note = "keep-subtable"\n'
                "\n"
                "[[profiles]]\n"
                'name = "alpha"\n'
                "\n"
                "[ cost_gates ] # gate comment\n"
                "enabled = true\n"
                "\n"
                "[[profiles]]\n"
                'name = "beta"\n'
            ),
            encoding="utf-8",
        )

        oase_cli.upsert_oase_config(
            hub_url="https://new.example.org",
            gcp_project="my-proj",
            force=True,
            config_file=cfg,
        )
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["oase"]["hub_url"] == "https://new.example.org"
        assert parsed["oase"]["default_gcp_project"] == "my-proj"
        assert parsed["oase"]["extra_inline"] == {"retry": 3, "mode": "fast"}
        assert parsed["oase"]["extra"] == {"note": "keep-subtable"}
        assert [p["name"] for p in parsed["profiles"]] == ["alpha", "beta"]

        platform_config.set_cost_gates_enabled(
            False, env={platform_config.ENV_CONFIG_PATH: str(cfg)}
        )
        parsed2 = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed2["cost_gates"]["enabled"] is False
        assert [p["name"] for p in parsed2["profiles"]] == ["alpha", "beta"]


# =============================================================================
# Section 2.5: Wheel asset bundling & non-mutating local bin wrappers
# =============================================================================


class TestSection25WheelPackagingAndBinWrappers:
    def test_asset_resolution_fallback_and_non_mutating_local_bin_wrappers(
        self, tmp_path: Path
    ) -> None:
        # install_local_bin_links must NOT chmod non-executable source scripts
        fake_root = tmp_path / "site_pkg"
        (fake_root / "tools").mkdir(parents=True)
        cli_src = fake_root / "tools" / "oase_cli.py"
        mcp_src = fake_root / "tools" / "scion_mcp_server.py"
        for src in (cli_src, mcp_src):
            src.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            src.chmod(0o644)

        local_bin = tmp_path / "local_bin"
        written, errors = install_oase.install_local_bin_links(
            fake_root, local_bin=local_bin
        )
        assert not errors
        assert set(written) == {"oase-bridge", "scion-mcp-server"}
        # Source permissions untouched (still 0o644, not mutated to 0o700)
        assert stat.S_IMODE(cli_src.stat().st_mode) == 0o644
        assert stat.S_IMODE(mcp_src.stat().st_mode) == 0o644
        # Installed wrappers are executable POSIX exec wrappers
        for name in ("oase-bridge", "scion-mcp-server"):
            dst = local_bin / name
            assert not dst.is_symlink()
            assert stat.S_IMODE(dst.stat().st_mode) == 0o700
            assert "exec " in dst.read_text(encoding="utf-8")

        # Empty checkout root resolves bundled assets when scicore/_bundled_* exists
        empty_root = tmp_path / "empty_checkout"
        empty_root.mkdir()
        bundled_skills = install_oase._resolve_surface_asset_dir(empty_root, "skills")
        assert isinstance(bundled_skills, Path)


# =============================================================================
# Sections 3 & 4: Correctness, schema, UI, state_io, collab, and surface fixes
# =============================================================================


class TestSections3And4Hardening:
    def test_oase_collab_sign_supersedes_dissent_and_handoff_recency_order(
        self,
    ) -> None:
        gates = oase_collab.aggregate_cosign_gates(
            [
                {
                    "stage_id": "stage_1",
                    "action": "REQUEST",
                    "actor": "user:lead@example.org",
                    "quorum_min": 2,
                    "timestamp_utc": "2026-05-01T10:00:00Z",
                },
                {
                    "stage_id": "stage_1",
                    "action": "DISSENT",
                    "actor": "user:bob@example.org",
                    "actor_role": "DMPK Lead",
                    "rationale": "Need assay",
                    "timestamp_utc": "2026-05-01T11:00:00Z",
                },
                {
                    "stage_id": "stage_1",
                    "action": "SIGN",
                    "actor": "user:bob@example.org",
                    "actor_role": "DMPK Lead",
                    "rationale": "Assay verified",
                    "timestamp_utc": "2026-05-01T12:00:00Z",
                },
                {
                    "stage_id": "stage_1",
                    "action": "SIGN",
                    "actor": "user:alice@example.org",
                    "actor_role": "MedChem Lead",
                    "rationale": "Confirmed",
                    "timestamp_utc": "2026-05-01T12:05:00Z",
                },
            ]
        )
        assert gates["stage_1"]["quorum_met"] is True
        assert gates["stage_1"]["dissents"] == []

        handoffs = oase_collab.collapse_scientist_handoffs(
            [
                {
                    "handoff_id": "H-OLD",
                    "status": "OPEN",
                    "priority": "high",
                    "timestamp_utc": "2026-05-01T08:00:00Z",
                },
                {
                    "handoff_id": "H-NEW",
                    "status": "OPEN",
                    "priority": "high",
                    "timestamp_utc": "2026-05-01T12:00:00Z",
                },
            ]
        )
        assert [h["handoff_id"] for h in handoffs] == ["H-NEW", "H-OLD"]

    def test_state_io_and_decision_record_and_oase_reads_edge_cases(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # OASE_CAMPAIGN_ID takes precedence in check_write_scope
        monkeypatch.setenv("SCICORE_AGENT_SCOPE", "campaign")
        monkeypatch.setenv("OASE_CAMPAIGN_ID", "camp-oase")
        monkeypatch.delenv("SCICORE_CAMPAIGN_ID", raising=False)
        with pytest.raises(state_io.WriteScopeViolation, match="camp-oase"):
            state_io.check_write_scope(
                tmp_path / "campaigns" / "other-camp" / "state.json"
            )

        # Non-dict _meta raises StateCorruptionError
        bad_state = tmp_path / "bad_state.json"
        bad_state.write_text(
            json.dumps({state_io.META_KEY: ["not-a-dict"]}), encoding="utf-8"
        )
        with pytest.raises(state_io.StateCorruptionError):
            state_io.read_state(bad_state)

        # Non-dict line in decision_record raises CorruptDecisionRecordError
        bad_dr = tmp_path / "bad_decisions.jsonl"
        bad_dr.write_text('["not-an-object"]\n', encoding="utf-8")
        with pytest.raises(decision_record.CorruptDecisionRecordError):
            decision_record.DecisionRecord(bad_dr).entries()

        # Giant single-line tail in oase_reads does not emit inverted "2..1"
        giant = "# Heading\n" + "x" * 10000
        out = oase_reads.large_file_summary(
            giant, path="huge.md", cap=2000, cap_source="test"
        )
        assert "2..1" not in out["omitted"]["statement"]
        assert out["tail"]["start_line"] == 0 and out["tail"]["end_line"] == 0

    def test_surface_envelope_word_boundary_gate_fields_and_artifact_path_audit(
        self,
    ) -> None:
        env = surface_envelope.build_oase_surface_envelope(
            agent="science-program-lead",
            verbatim_raw="Work order WO-001 completed with IC50 = 12 nM.",
            work_order_id="WO-001",
            project_id=PROJ_A,
            program_slug="prog-a",
        )
        # Bare "1" must NOT falsely ground against "WO-001"
        env["human_view"]["metrics"] = [{"label": "Hits", "value": "1"}]
        # Ungrounded gate_fields and ungrounded artifact_path must be stripped
        env["human_view"]["gate_fields"] = [{"label": "Budget", "value": "999999 USD"}]
        env["human_view"]["provenance_chips"].append(
            {
                "kind": "artifact",
                "label": "Fake",
                "ref": "WO-001",
                "artifact_path": "fabricated/secret.pdf",
            }
        )
        sanitized_env = surface_envelope.sanitize_human_view(env)
        sanitized_hv = sanitized_env["human_view"]
        # Bare "1" must NOT falsely ground against "WO-001"
        assert sanitized_hv["metrics"][0]["verified"] is False
        assert (
            next(
                c
                for c in sanitized_hv["provenance_chips"]
                if c.get("artifact_path") == "fabricated/secret.pdf"
            )["verified"]
            is False
        )
        assert sanitized_env["verification"]["status"] == "UNVERIFIED_CLAIMS"
        unverified_kinds = {
            item["kind"] for item in sanitized_env["verification"]["unverified_items"]
        }
        assert {"metric", "gate_field", "provenance_chip"} <= unverified_kinds

    def test_draft_staging_audit_status_match_and_symlink_rejection(
        self, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        src1 = tmp_path / "doc1.md"
        src1.write_text("# Draft 1\n", encoding="utf-8")
        _receipt, rpath = draft_staging.stage_draft(
            src1,
            target_system="benchling",
            target_path_or_uri="exp/doc1.md",
            staging_dir=staging_root,
            actor="user:alice@example.org",
        )
        # Tamper receipt status without appending matching audit trail entry
        raw = json.loads(rpath.read_text(encoding="utf-8"))
        raw["status"] = draft_staging.STATUS_APPROVED
        rpath.write_text(json.dumps(raw), encoding="utf-8")
        rep = draft_staging.verify_receipt(rpath)
        assert rep["valid"] is False
        assert any("contradicts receipt status" in e for e in rep["errors"])

        # Symlink at dest_file rejected by promote_draft
        src2 = tmp_path / "doc2.md"
        src2.write_text("# Draft 2\n", encoding="utf-8")
        _r2, r2_path = draft_staging.stage_draft(
            src2,
            target_system="benchling",
            target_path_or_uri="exp/doc2.md",
            staging_dir=staging_root,
            actor="user:alice@example.org",
        )
        draft_staging.record_sign_off(
            r2_path,
            decision="APPROVE",
            reviewer="user:bob@example.org",
            rationale="Verified for promotion",
        )
        dest_root = tmp_path / "dest"
        dest_root.mkdir()
        victim = tmp_path / "victim.md"
        victim.write_text("do not overwrite", encoding="utf-8")
        staged_name = Path(
            draft_staging.load_receipt(r2_path).staged_artifact_path
        ).name
        (dest_root / staged_name).symlink_to(victim)
        with pytest.raises(draft_staging.DraftIntegrityError, match="symlink"):
            draft_staging.promote_draft(
                r2_path,
                destination_dir=dest_root,
                actor="user:bob@example.org",
            )
        assert victim.read_text(encoding="utf-8") == "do not overwrite"

    def test_hub_dav_rest_validates_identifiers_and_bootstrap_quotes_yaml(
        self,
        isolated_surface_home: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(hub_dav, "_use_scion_cli", lambda: False)
        with pytest.raises(ValueError, match="recipient"):
            hub_dav._tool_send_message(
                {
                    "project_id": PROJ_A,
                    "recipient": "../evil",
                    "message": "hello",
                }
            )
        with pytest.raises(ValueError, match="conversation_id"):
            hub_dav._tool_get_messages(
                {"project_id": PROJ_A, "conversation_id": "../evil"}
            )
        with pytest.raises(ValueError, match="agent_name"):
            hub_dav._tool_agent_logs({"project_id": PROJ_A, "agent_name": "../evil"})

        # project_bootstrap symlink guard & safe YAML quoting in _tool_create_project
        monkeypatch.setattr(
            project_bootstrap,
            "_sso_http",
            lambda url, method="GET", **_kw: json.dumps(
                {"id": PROJ_A, "name": "safe-proj", "slug": "safe-proj"}
                if method == "POST"
                else {"projects": []}
            ),
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_sso_http_status",
            lambda url, method="GET", **_kw: (
                201,
                json.dumps({"id": PROJ_A, "name": "safe-proj", "slug": "safe-proj"}),
            ),
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_configure_project_service_account",
            lambda *_a, **_kw: {"configured": False, "skipped": True},
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_ensure_project_shared_dirs",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_ensure_project_oase_templates",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_ensure_project_members",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(tmp_path))

        # Symlinked .scion dir rejected
        shadow = tmp_path / "shadow"
        shadow.mkdir()
        (shadow / ".scion").symlink_to(tmp_path)
        with pytest.raises(ValueError, match="symlink"):
            project_bootstrap._tool_create_project(
                {
                    "name": "safe-proj",
                    "service_account_email": "oase@my-proj.iam.gserviceaccount.com",
                    "local_shadow_dir": str(shadow),
                    "session_id": "sess_boot_1",
                }
            )

        # Clean shadow dir writes 0o600 settings.yaml with JSON-quoted YAML values
        clean_shadow = tmp_path / "clean_shadow"
        project_bootstrap._tool_create_project(
            {
                "name": "safe-proj",
                "service_account_email": "oase@my-proj.iam.gserviceaccount.com",
                "local_shadow_dir": str(clean_shadow),
                "session_id": "sess_boot_2",
            }
        )
        settings_yaml = clean_shadow / ".scion" / "settings.yaml"
        assert settings_yaml.is_file()
        assert stat.S_IMODE(settings_yaml.stat().st_mode) == 0o600
        yaml_text = settings_yaml.read_text(encoding="utf-8")
        assert f'project_id: "{PROJ_A}"' in yaml_text
        assert 'endpoint: "https://hub.example.org"' in yaml_text

    def test_surface_install_env_overrides_mission_html_and_tool_schemas(
        self,
        isolated_surface_home: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Explicit OASE_GEMINI_AGENT_WORKSPACE honored even before .gemini-agent exists
        custom_ws = tmp_path / "new_ga_ws"
        custom_ws.mkdir()
        monkeypatch.setenv("OASE_GEMINI_AGENT_WORKSPACE", str(custom_ws))
        assert surface_install.gemini_agent_workspace() == custom_ws.resolve()

        # Mission Control HTML enforces ev.source === window.parent & hostOrigin & fence escaping
        mc_html = (REPO_ROOT / "scicore" / "assets" / "mission_control.html").read_text(
            encoding="utf-8"
        )
        assert "ev.source!==window.parent" in mc_html
        assert "hostOrigin" in mc_html
        assert "\\u200b" in mc_html

        # Tool schemas expose collaboration, agent_logs (tail), and bootstrap_campaign args
        by_name = {t["name"]: t for t in tool_schemas.TOOLS}
        assert (
            "sciarchitect_run_dir"
            in by_name["bootstrap_campaign"]["inputSchema"]["properties"]
        )
        assert (
            "companion_files"
            in by_name["bootstrap_campaign"]["inputSchema"]["properties"]
        )
        assert "tail" in by_name["agent_logs"]["inputSchema"]["properties"]
        mission_props = by_name["oase_mission_action"]["inputSchema"]["properties"]
        for key in (
            "stage_id",
            "required_roles",
            "handoff_id",
            "payload_text",
            "assay_name",
        ):
            assert key in mission_props
        full_schema_text = json.dumps(tool_schemas.TOOLS)
        assert "--role baseline" not in full_schema_text
        assert "DDE Program Lead" not in full_schema_text


# =============================================================================
# Patchset 10: Fresh Review Regression Tests
# =============================================================================


class TestPatchset10Hardening:
    def test_toml_array_subtables_dotted_keys_multiline_arrays_and_invalid_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            (
                "[oase]\n"
                'hub_url = "https://old.example.org"\n'
                "extra.top = 1\n"
                "\n"
                "[oase.extra.sub]\n"
                'nested = "kept"\n'
                "\n"
                "[[oase.items]]\n"
                'name = "item-1"\n'
                "\n"
                "[other]\n"
                "matrix = [\n"
                "  [1, 2],\n"
                "  [3, 4]\n"
                "]\n"
            ),
            encoding="utf-8",
        )
        oase_cli.upsert_oase_config(
            hub_url="https://new.example.org",
            force=True,
            config_file=cfg,
        )
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["oase"]["hub_url"] == "https://new.example.org"
        assert parsed["oase"]["extra"]["top"] == 1
        assert parsed["oase"]["extra"]["sub"] == {"nested": "kept"}
        assert parsed["oase"]["items"] == [{"name": "item-1"}]
        assert parsed["other"]["matrix"] == [[1, 2], [3, 4]]

        # Multiline array continuation line is NOT classified as a TOML section header
        assert platform_config._parse_toml_section_header("  [3, 4]") == (False, None)
        assert platform_config._parse_toml_header_info("[[oase.items]]") == (
            True,
            ("oase", "items"),
            True,
        )

        # Invalid rendered TOML raises OaseHubConfigInvalid cleanly (never TypeError)
        monkeypatch.setattr(
            platform_config,
            "_replace_toml_section",
            lambda *_a, **_kw: "[oase\nbroken ===",
        )
        with pytest.raises(
            platform_config.OaseHubConfigInvalid, match=r"Rendered config\.toml"
        ):
            oase_cli.upsert_oase_config(
                hub_url="https://broken.example.org",
                force=True,
                config_file=cfg,
            )

    def test_multiday_relay_session_stays_alive_and_does_not_pin_in_memory(
        self, isolated_surface_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        now_dt = datetime.now(UTC)
        old_48h = (now_dt - timedelta(hours=48)).isoformat().replace("+00:00", "Z")
        recent_1h = (now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        msg_ts = (now_dt - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

        # Binding file updated_at is 48h old (frozen because binding metadata didn't change)
        bind_path = Path(
            session_store._session_state_file("session_multiday", create_dir=True) or ""
        )
        bind_path.write_text(
            json.dumps(
                {
                    "session_id": "session_multiday",
                    "project_id": PROJ_A,
                    "project_name": "proj-a",
                    "surface": "gemini_agent",
                    "bound_at": old_48h,
                    "updated_at": old_48h,
                    "last_inbound_cursor_at": old_48h,
                }
            ),
            encoding="utf-8",
        )
        # Relay ledger was updated 1h ago -> session is active and MUST receive wakeups
        relay_path = Path(
            session_store._session_relay_file("session_multiday", create_dir=True) or ""
        )
        relay_path.write_text(
            json.dumps(
                {
                    "session_id": "session_multiday",
                    "project_id": PROJ_A,
                    "last_inbound_cursor_at": recent_1h,
                    "delivered_message_ids": [],
                    "updated_at": recent_1h,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, **_kw: (
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "m-day3",
                                "projectId": PROJ_A,
                                "sender": "agent:ctrl",
                                "recipient": "user:u1",
                                "createdAt": msg_ts,
                                "msg": "Day 3 milestone",
                            }
                        ]
                    }
                )
                if "/messages" in url
                else json.dumps([])
            ),
        )
        monkeypatch.setattr(
            hub_dav, "_impl_sso_http_status", lambda *_a, **_kw: (200, "")
        )

        ev = inbound_relay.poll_inbound_oase_messages(
            gateway_poster=lambda _p, _b: None
        )
        assert [e["message_id"] for e in ev] == ["m-day3"]
        # Disk-discovered session MUST NOT be pinned into in-process _SESSION_BINDINGS
        assert "session_multiday" not in session_store._SESSION_BINDINGS

    def test_tool_schemas_match_real_handlers_without_phantom_params(self) -> None:
        mission_props = next(
            t for t in tool_schemas.TOOLS if t["name"] == "oase_mission_action"
        )["inputSchema"]["properties"]
        for real_param in (
            "target_kind",
            "target_id",
            "decision_id",
            "stance",
            "notify_agent",
            "stage_name",
            "scientist",
            "gcp_project_id",
            "stage_entry_point",
            "campaign_seed",
            "seed_file",
        ):
            assert real_param in mission_props
        for phantom_param in ("verdict", "section_ref", "format", "from_scientist"):
            assert phantom_param not in mission_props
        assert set(mission_props["stance"]["enum"]) == set(
            oase_collab.VALID_REVIEW_STANCES
        )
        assert set(mission_props["cosign_action"]["enum"]) == set(
            oase_collab.VALID_COSIGN_ACTIONS
        )
        assert set(mission_props["priority"]["enum"]) == set(
            oase_collab.VALID_HANDOFF_PRIORITIES
        )
        assert set(mission_props["status"]["enum"]) == set(
            oase_collab.VALID_HANDOFF_RESOLUTION_STATUSES
        )

    def test_surface_envelope_blocks_sign_flip_and_multitoken_substring_bypass(
        self,
    ) -> None:
        env = surface_envelope.build_oase_surface_envelope(
            agent="science-program-lead",
            verbatim_raw="Work order WO-001: deltaG = -8.5 kcal/mol, IC50 = 12 nM, yield 21%.",
            work_order_id="WO-001",
            project_id=PROJ_A,
            program_slug="prog-a",
        )
        env["human_view"]["metrics"] = [
            {"label": "deltaG", "value": "8.5"},
            {"label": "WO", "value": "001"},
            {"label": "IC50", "value": "2 nM"},
            {"label": "yield", "value": "1%"},
            {"label": "IC50", "value": "12 nM"},
            {"label": "deltaG", "value": "-8.5"},
        ]
        sanitized = surface_envelope.sanitize_human_view(env)
        by_val = {m["value"]: m["verified"] for m in sanitized["human_view"]["metrics"]}
        assert by_val["8.5"] is False
        assert by_val["001"] is False
        assert by_val["2 nM"] is False
        assert by_val["1%"] is False
        assert by_val["12 nM"] is True
        assert by_val["-8.5"] is True

    def test_portable_archive_early_tar_cap_and_dotfile_pem_oauth_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) Oversized invalid-path member (../bomb) breaks immediately before scanning later members
        tar_path = tmp_path / "bomb_first.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            for name, payload in (
                ("../bomb", b"X" * 2048),
                ("campaign/after.txt", b"ok"),
            ):
                ti = tarfile.TarInfo(name=name)
                ti.size = len(payload)
                tar.addfile(ti, io.BytesIO(payload))
        with monkeypatch.context() as mp:
            mp.setattr(portable_archive, "MAX_MEMBER_BYTES", 512)
            files, errors = portable_archive._read_tar_archive_safely(tar_path)
            assert files == {}
            assert any("exceeds maximum per-file size" in e for e in errors)

        # 2) NUL-prepended .env, .pem, and extensionless credentials are still scanned
        api_key = "AI" + "za" + "A" * 35
        pem_hdr = "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"
        snake_json = (
            '{"access_'
            + 'token": "tok_'
            + "a" * 20
            + '", "id_'
            + 'token": "idt_'
            + "b" * 20
            + '"}'
        )
        assert portable_archive.scan_bytes_for_secrets(
            ".env", b"\x00KEY=" + api_key.encode()
        )
        assert portable_archive.scan_bytes_for_secrets(
            "id_rsa.pem", b"\x00" + pem_hdr.encode()
        )
        assert portable_archive.scan_bytes_for_secrets(
            "credentials", b"\x00" + snake_json.encode()
        )
        findings = portable_archive.scan_bytes_for_secrets(
            "tokens.json",
            (
                '{"access_'
                + 'token": "tok_'
                + "a" * 20
                + '"\n"id'
                + 'Token": "idt_'
                + "b" * 20
                + '"}'
            ).encode(),
        )
        assert len(findings) >= 2

    def test_sciarchitect_rejects_intermediate_symlink_dir_inside_run_dir(
        self, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run_sym_sub"
        real_sub = run_dir / "real_sub"
        real_sub.mkdir(parents=True)
        (real_sub / "manifest.json").write_text(
            json.dumps({"corpus_seed_literature": [{"pmid": "77777777"}]}),
            encoding="utf-8",
        )
        (run_dir / "sym_sub").symlink_to(real_sub)
        result_file = run_dir / "result.json"
        result_file.write_text(
            json.dumps(
                {
                    "indication": "Lupus",
                    "research_goal": "Modulate JAK1",
                    "metadata": {
                        "citation_lock": {
                            "effective_source": str(
                                run_dir / "sym_sub" / "manifest.json"
                            )
                        }
                    },
                    "phase1_ideation": {
                        "tournament_id": "t-sym-sub",
                        "top_ideas": [
                            {"id": "I1", "title": "JAK1 inh", "target_gene": "JAK1"},
                            {"id": "I2", "title": "TYK2 mod", "target_gene": "TYK2"},
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        bundle = sciarchitect_bundle.build_seed_bundle_from_sciarchitect_run(
            result_file
        )
        assert "77777777" not in json.dumps(bundle["companion_files"])

    def test_concurrent_create_project_tmp_settings_no_collision(
        self,
        isolated_surface_home: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            project_bootstrap,
            "_sso_http",
            lambda url, method="GET", **_kw: json.dumps(
                {"id": PROJ_A, "name": "conc-proj", "slug": "conc-proj"}
                if method == "POST"
                else {"projects": []}
            ),
        )
        monkeypatch.setattr(
            project_bootstrap,
            "_configure_project_service_account",
            lambda *_a, **_kw: {"configured": False, "skipped": True},
        )
        monkeypatch.setattr(
            project_bootstrap, "_ensure_project_shared_dirs", lambda *_a, **_kw: []
        )
        monkeypatch.setattr(
            project_bootstrap, "_ensure_project_oase_templates", lambda *_a, **_kw: []
        )
        monkeypatch.setattr(
            project_bootstrap, "_ensure_project_members", lambda *_a, **_kw: []
        )
        monkeypatch.setenv("OASE_ALLOWED_LOCAL_ROOT", str(tmp_path))
        shadow = tmp_path / "shared_shadow"
        barrier = threading.Barrier(4)
        errs: list[Exception] = []

        def worker(i: int) -> None:
            barrier.wait()
            try:
                project_bootstrap._tool_create_project(
                    {
                        "name": "conc-proj",
                        "service_account_email": "oase@my-proj.iam.gserviceaccount.com",
                        "local_shadow_dir": str(shadow),
                        "session_id": f"sess_conc_{i}",
                    }
                )
            except Exception as exc:
                errs.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5)
        assert errs == []
        assert (shadow / ".scion" / "settings.yaml").is_file()

    def test_low_polish_export_dir_ipv6_origin_gateway_url_eviction_and_html(
        self,
        isolated_surface_home: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1) OASE_MISSION_EXPORT_DIR outside default roots is accepted automatically
        mcp_projects = isolated_surface_home / ".scion" / "mcp-projects"
        mcp_projects.mkdir(parents=True)
        (mcp_projects / "notes.md").write_text("# Notes\n", encoding="utf-8")
        custom_export_dir = tmp_path / "custom_exports"
        monkeypatch.setenv("OASE_MISSION_EXPORT_DIR", str(custom_export_dir))
        res = mission_actions._action_export_bench_package(
            {"campaign_dir": str(mcp_projects)}, "export_bench_package"
        )
        assert (
            Path(res["structuredContent"]["export"]["archive_path"])
            .resolve()
            .is_relative_to(custom_export_dir.resolve())
        )

        # 2) Malformed IPv6 Origin returns HTTP 403 + Connection: close (no unhandled ValueError)
        tok_file = str(isolated_surface_home / "ipv6_tok")
        srv, token, _ = transport.create_mcp_http_server(
            host="127.0.0.1", port=0, token_file=tok_file
        )
        port = srv.server_address[1]
        t = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/mcp",
                    body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Origin": "http://[::1",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 403
                assert (resp.getheader("Connection") or "").lower() == "close"
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

        # 3) _validate_gateway_url rejects empty ?/#/@ delimiters
        for bad_gw in (
            "http://127.0.0.1:8080?",
            "http://127.0.0.1:8080#",
            "http://@127.0.0.1:8080",
        ):
            with pytest.raises(ValueError):
                session_store._validate_gateway_url(bad_gw)

        # 4) Deleting <sid>.json on disk evicts cached entry from get_session_binding
        session_store.bind_session_project("sess_evict", PROJ_A, project_name="proj-a")
        sfile = session_store._session_state_file("sess_evict")
        assert sfile and os.path.exists(sfile)
        os.remove(sfile)
        assert session_store.get_session_binding("sess_evict") is None

        # 5) OASE_ANTIGRAVITY_COPY strips whitespace
        monkeypatch.setenv("OASE_ANTIGRAVITY_COPY", " 1 ")
        assert surface_install.resolve_target("antigravity").mode == "copy"

        # 6) mission_control.html uses hostOrigin when non-opaque in post()
        mc_html = (REPO_ROOT / "scicore" / "assets" / "mission_control.html").read_text(
            encoding="utf-8"
        )
        assert 'hostOrigin&&hostOrigin!=="null"' in mc_html

        # 7) hub_dav uses [OASE Surface Work-Order Request]
        hub_src = (REPO_ROOT / "tools" / "mcp_server" / "hub_dav.py").read_text(
            encoding="utf-8"
        )
        assert "[OASE Surface Work-Order Request]" in hub_src
        assert "[GE/Surface Work-Order Request]" not in hub_src
