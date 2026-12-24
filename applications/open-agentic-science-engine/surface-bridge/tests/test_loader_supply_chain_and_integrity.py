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

"""Security regression tests for loader isolation, supply-chain pinning, and bridge integrity."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scicore import (
    draft_staging,
    oase_collab,
    portable_archive,
    surface_envelope,
)
from tools import oase_cli, oase_inbound_relay, scion_mcp_server
from tools.mcp_server import hub_dav, inbound_relay, project_bootstrap, session_store

BRIDGE_ROOT = Path(__file__).resolve().parents[1]
OASE_ROOT = BRIDGE_ROOT.parent
TEMPLATES_DIR = OASE_ROOT / "templates"
INSTALL_SH = OASE_ROOT / "tools" / "install.sh"

PROJ_A = "11111111-1111-1111-1111-111111111111"
PROJ_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OASE_SIGNING_KEY_FILE", str(tmp_path / "draft-signing.key"))
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("OASE_COLLAB_WATERMARK_DIR", str(tmp_path / "watermarks"))
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY", raising=False)
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY_FILE", raising=False)
    monkeypatch.delenv("OASE_COLLAB_REQUIRE_CHAIN", raising=False)
    monkeypatch.delenv("OASE_COLLAB_REQUIRE_HMAC", raising=False)
    monkeypatch.delenv("OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES", raising=False)
    session_store.reset_session_bindings()


def _make_symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows host lacks symlink creation privilege")
        raise


# ---------------------------------------------------------------------------
# 1. Standalone loader hijacking & SCION_SCICORE_PATH validation
# ---------------------------------------------------------------------------


def test_standalone_entrypoints_ignore_poisoned_parent_dir_and_do_not_shadow_stdlib(
    tmp_path: Path,
) -> None:
    """Staged standalone scripts must never add their untrusted parent dir to sys.path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Stage scicore_pkg and tools/ inside bin_dir (mirroring surface_install.py).
    shutil.copytree(BRIDGE_ROOT / "scicore", bin_dir / "scicore_pkg" / "scicore")
    shutil.copytree(BRIDGE_ROOT / "tools", bin_dir / "tools")
    for name in ("oase_cli.py", "oase_inbound_relay.py", "scion_mcp_server.py"):
        shutil.copy2(BRIDGE_ROOT / "tools" / name, bin_dir / name)

    # Plant trojan stdlib & package shims in the parent directory of bin_dir.
    (tmp_path / "json.py").write_text(
        "raise RuntimeError('HIJACKED_STDLIB_JSON')\n", encoding="utf-8"
    )
    (tmp_path / "scicore.py").write_text(
        "raise RuntimeError('HIJACKED_SCICORE')\n", encoding="utf-8"
    )

    isolated_env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    (tmp_path / "home" / ".config").mkdir(parents=True)

    for script, args in (
        ("scion_mcp_server.py", ["--self-test"]),
        ("oase_inbound_relay.py", ["--help"]),
        ("oase_cli.py", ["--help"]),
    ):
        proc = subprocess.run(
            [sys.executable, "-S", str(bin_dir / script), *args],
            env=isolated_env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{script} failed: {proc.stderr}"
        assert "HIJACKED_" not in proc.stderr


def test_env_scicore_path_rejects_symlinks_world_writable_and_missing_marker(
    tmp_path: Path,
) -> None:
    good = tmp_path / "good_root"
    (good / "scicore").mkdir(parents=True)
    (good / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    good.chmod(0o700)
    (good / "scicore").chmod(0o700)
    (good / "scicore" / "__init__.py").chmod(0o600)

    bad_mode = tmp_path / "world_writable"
    (bad_mode / "scicore").mkdir(parents=True)
    (bad_mode / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    bad_mode.chmod(0o777)

    no_marker = tmp_path / "no_marker"
    no_marker.mkdir()
    no_marker.chmod(0o700)

    sym = tmp_path / "sym_root"
    _make_symlink(sym, good, is_dir=True)

    for mod in (oase_cli, oase_inbound_relay, scion_mcp_server, session_store):
        assert mod._is_safe_env_scicore_dir(str(good)) == str(good.resolve())
        assert mod._is_safe_env_scicore_dir(str(sym)) is None
        assert mod._is_safe_env_scicore_dir(str(no_marker)) is None
        if os.name == "posix":
            assert mod._is_safe_env_scicore_dir(str(bad_mode)) is None


# ---------------------------------------------------------------------------
# 2. install.sh prox launcher isolation (-I ignores CWD and PYTHONPATH)
# ---------------------------------------------------------------------------


def test_install_sh_prox_launcher_uses_isolated_python_mode(tmp_path: Path) -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert 'export PYTHONPATH="${prox_lib}' not in text
    assert "exec -- %s -I -B -c %s %s" in text
    assert "pwd -P" in text
    assert "reject_symlink_paths" in text
    assert "mv -fT" in text
    assert "'%q'" in text

    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash not available")

    # Extract the exact py_entry line from install.sh and build the launcher via bash `printf '%q'`.
    match = re.search(r"^    local (py_entry='.+')$", text, re.MULTILINE)
    assert match is not None, "Expected py_entry assignment in install.sh"
    py_entry_assign = match.group(1)

    prox_lib = tmp_path / "prox lib"
    (prox_lib / "prox").mkdir(parents=True)
    (prox_lib / "prox" / "__init__.py").write_text("", encoding="utf-8")
    (prox_lib / "prox" / "cli.py").write_text(
        "import json, sys\n"
        "def main():\n"
        '    print("PROX_SAFE_OK:" + json.dumps({"argv": sys.argv, "no_bc": sys.dont_write_bytecode}))\n',
        encoding="utf-8",
    )

    poison_dir = tmp_path / "poison_cwd"
    poison_dir.mkdir()
    (poison_dir / "prox.py").write_text(
        "raise RuntimeError('HIJACKED_FROM_CWD')\n", encoding="utf-8"
    )
    poison_env = tmp_path / "poison_pypath"
    poison_env.mkdir()
    (poison_env / "prox.py").write_text(
        "raise RuntimeError('HIJACKED_FROM_PYTHONPATH')\n", encoding="utf-8"
    )

    launcher = tmp_path / "prox"
    gen_script = (
        f"{py_entry_assign}\n"
        f"printf -v quoted_py '%q' \"$1\"\n"
        f"printf -v quoted_entry '%q' \"$py_entry\"\n"
        f"printf -v quoted_lib '%q' \"$2\"\n"
        f"{{ printf '#!/usr/bin/env bash\\n'; "
        f'printf \'exec %s -I -B -c %s %s "$@"\\n\' "$quoted_py" "$quoted_entry" "$quoted_lib"; }} > "$3"\n'
        f'chmod 0755 "$3"\n'
    )
    gen_proc = subprocess.run(
        [bash, "-c", gen_script, "_", sys.executable, str(prox_lib), str(launcher)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gen_proc.returncode == 0, gen_proc.stderr

    env = dict(os.environ)
    env["PYTHONPATH"] = str(poison_env)
    proc = subprocess.run(
        [str(launcher), "--flag", "val"],
        cwd=str(poison_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    marker = "PROX_SAFE_OK:"
    assert marker in proc.stdout
    meta = json.loads(proc.stdout.split(marker, 1)[1].strip())
    assert meta["argv"] == ["prox", "--flag", "val"]
    assert meta["no_bc"] is True


# ---------------------------------------------------------------------------
# 3. Skill URI SHA pinning in scion-agent.yaml & template source allowlist
# ---------------------------------------------------------------------------


def test_all_template_skill_uris_are_pinned_to_commit_shas() -> None:
    from scicore import seed_validation

    assert (
        seed_validation.PINNED_OASE_TEMPLATE_COMMIT
        == project_bootstrap.PINNED_OASE_TEMPLATE_COMMIT
    )
    assert (
        seed_validation.DEFAULT_OASE_TEMPLATE_SOURCE_URLS
        == project_bootstrap.DEFAULT_OASE_TEMPLATE_SOURCE_URLS
    )
    for default_url in seed_validation.DEFAULT_OASE_TEMPLATE_SOURCE_URLS:
        assert (
            project_bootstrap._validate_template_source_url(default_url) == default_url
        )

    templates = sorted(TEMPLATES_DIR.glob("*/scion-agent.yaml"))
    assert len(templates) >= 22
    gh_pinned_re = re.compile(r"^gh://[^/@?]+/[^/@?]+/[^/@?]+@[0-9a-f]{40}$")
    https_pinned_re = re.compile(
        r"^https://github\.com/GoogleCloudPlatform/LifeSciences/tree/[0-9a-f]{40}/"
        r"applications/open-agentic-science-engine/skills/[A-Za-z0-9._-]+$"
    )
    total_uris = 0
    for path in templates:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*-\s*uri:\s*[\"']?([^\"'\s]+)[\"']?", line)
            if not m:
                continue
            uri = m.group(1)
            total_uris += 1
            if uri.startswith("gh://"):
                assert gh_pinned_re.match(uri), f"Unpinned gh:// URI in {path}: {uri}"
            else:
                assert https_pinned_re.match(uri), (
                    f"Unpinned or unexpected HTTPS URI in {path}: {uri}"
                )
    assert total_uris >= 95


def test_project_bootstrap_rejects_github_pr_refs_mutable_branches_and_cfor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES",
        "https://github.com/MyOrg/MyRepo/tree/ReleaseBranch",
    )
    # Even with an operator-authorized GitHub prefix, refs/pull/* and non-tree URLs fail closed.
    for bad in (
        "https://github.com/MyOrg/MyRepo/tree/refs/pull/99/head/templates",
        "https://github.com/MyOrg/MyRepo/pull/99/files",
        "https://github.com/MyOrg/MyRepo/blob/ReleaseBranch/templates",
        "https://github.com/GoogleCloudPlatform/LifeSciences/tree/main/applications/open-agentic-science-engine/templates",
        "https://github.com/GoogleCloudPlatform/LifeSciences/tree/0123456789abcdef0123456789abcdef01234567/applications/open-agentic-science-engine/templates",
    ):
        with pytest.raises(ValueError, match="UNTRUSTED_TEMPLATE_SOURCE_URL"):
            project_bootstrap._validate_template_source_url(bad)

    # Invalid PR prefix in env var itself also fails closed.
    monkeypatch.setenv(
        "OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES",
        "https://github.com/MyOrg/MyRepo/tree/refs/pull/1/head",
    )
    with pytest.raises(ValueError, match="UNTRUSTED_TEMPLATE_SOURCE_URL"):
        project_bootstrap._validate_template_source_url(
            project_bootstrap.DEFAULT_OASE_TEMPLATE_SOURCE_URLS[0]
        )


# ---------------------------------------------------------------------------
# 4. draft_staging.py: keyed HMAC, key file safety, audit cross-checks, atomic promote
# ---------------------------------------------------------------------------


def test_draft_staging_hmac_rejects_unkeyed_forgeries_and_unsafe_key_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "draft.json"
    src.write_text('{"compound": "OASE-1"}\n', encoding="utf-8")
    _receipt, rpath = draft_staging.stage_draft(
        src, target_system="benchling", staging_dir=tmp_path / "stage"
    )
    key_file = Path(os.environ["OASE_SIGNING_KEY_FILE"])
    assert key_file.is_file()
    if os.name == "posix":
        assert (key_file.stat().st_mode & 0o777) == 0o600

    # Forge an unkeyed SHA-256 APPROVED receipt & audit entry without knowing the HMAC key.
    raw = json.loads(rpath.read_text(encoding="utf-8"))
    decided_at = "2026-05-01T00:00:00Z"
    unkeyed_sig = hashlib.sha256(
        draft_staging._canonical_json_bytes(
            {
                "receipt_id": raw["receipt_id"],
                "payload_sha256": raw["payload_sha256"],
                "decision": draft_staging.STATUS_APPROVED,
                "reviewer": "attacker@example.org",
                "decided_at_utc": decided_at,
                "rationale": "forged",
            }
        )
    ).hexdigest()
    raw["status"] = draft_staging.STATUS_APPROVED
    raw["sign_off"] = {
        "reviewer": "attacker@example.org",
        "decision": draft_staging.STATUS_APPROVED,
        "decided_at_utc": decided_at,
        "rationale": "forged",
        "signature_sha256": unkeyed_sig,
    }
    forged_entry: dict[str, Any] = {
        "seq": 2,
        "event": "HUMAN_SIGN_OFF_APPROVED",
        "from_status": draft_staging.STATUS_STAGED,
        "to_status": draft_staging.STATUS_APPROVED,
        "timestamp_utc": decided_at,
        "actor": "attacker@example.org",
        "details": {
            "decision": draft_staging.STATUS_APPROVED,
            "rationale": "forged",
            "signature_sha256": unkeyed_sig,
        },
        "prev_entry_sha256": raw["audit_trail"][0]["entry_sha256"],
    }
    forged_entry["entry_sha256"] = hashlib.sha256(
        draft_staging._canonical_json_bytes(forged_entry)
    ).hexdigest()
    raw["audit_trail"].append(forged_entry)
    rpath.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(
        draft_staging.DraftIntegrityError, match="signature verification"
    ):
        draft_staging.promote_draft(rpath, destination_dir=tmp_path / "dest")
    rep = draft_staging.verify_receipt(rpath)
    assert rep["valid"] is False
    assert rep["checks"]["sign_off_signature"] == "FAIL"
    assert rep["checks"]["audit_chain"] == "FAIL"

    # Valid sign-off succeeds with matching key, fails with rotated/missing/permissive/symlinked key.
    _, rpath2 = draft_staging.stage_draft(
        src, target_system="benchling", staging_dir=tmp_path / "stage2"
    )
    draft_staging.record_sign_off(
        rpath2,
        decision="approve",
        reviewer="lead@example.org",
        rationale="Reviewed IC50 and selectivity.",
    )
    assert draft_staging.verify_receipt(rpath2)["valid"] is True

    # Wrong key fails verification.
    wrong_key = b"0123456789abcdef0123456789abcdef"
    assert draft_staging.verify_receipt(rpath2, signing_key=wrong_key)["valid"] is False

    # Permissive 0644 key file fails closed on POSIX.
    if os.name == "posix":
        key_file.chmod(0o644)
        with pytest.raises(draft_staging.DraftIntegrityError, match="permissive mode"):
            draft_staging.promote_draft(rpath2, destination_dir=tmp_path / "dest_perm")
        key_file.chmod(0o600)

    # Missing key file fails closed during verification (never auto-creates).
    missing_key = tmp_path / "missing.key"
    monkeypatch.setenv("OASE_SIGNING_KEY_FILE", str(missing_key))
    assert draft_staging.verify_receipt(rpath2)["valid"] is False
    assert not missing_key.exists()


def test_draft_staging_audit_crosscheck_and_symlink_safe_atomic_promote(
    tmp_path: Path,
) -> None:
    src = tmp_path / "assay.json"
    src.write_text('{"ok": true}\n', encoding="utf-8")
    key = b"demo-signing-key-32-bytes-012345"
    rec, rpath = draft_staging.stage_draft(
        src,
        target_system="benchling",
        staging_dir=tmp_path / "stage",
        signing_key=key,
    )
    draft_staging.record_sign_off(
        rpath,
        decision="approve",
        reviewer="alice@example.org",
        rationale="Looks solid.",
        signing_key=key,
    )

    # Audit cross-check catches a sign_off entry whose rationale was altered even if re-signed with key.
    raw = json.loads(rpath.read_text(encoding="utf-8"))
    raw["audit_trail"][1]["details"]["rationale"] = "DIFFERENT_RATIONALE"
    body = {k: v for k, v in raw["audit_trail"][1].items() if k != "entry_sha256"}
    raw["audit_trail"][1]["entry_sha256"] = draft_staging._compute_audit_entry_hash(
        body, signing_key=key
    )
    tampered_path = tmp_path / "tampered_crosscheck.receipt.json"
    tampered_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(
        draft_staging.DraftIntegrityError, match="contradicts receipt `sign_off`"
    ):
        draft_staging.promote_draft(
            tampered_path, destination_dir=tmp_path / "dest_x", signing_key=key
        )

    # Symlinked destination directory is refused cleanly.
    real_dest = tmp_path / "real_dest"
    real_dest.mkdir()
    sym_dest = tmp_path / "sym_dest"
    _make_symlink(sym_dest, real_dest, is_dir=True)
    with pytest.raises(
        draft_staging.DraftIntegrityError, match="symlinked destination"
    ):
        draft_staging.promote_draft(rpath, destination_dir=sym_dest, signing_key=key)

    # Symlinked target file inside destination dir is refused without modifying symlink target.
    victim = tmp_path / "victim.txt"
    victim.write_text("KEEP_INTACT", encoding="utf-8")
    dest_dir = tmp_path / "dest_sym_target"
    dest_dir.mkdir()
    dest_dir.chmod(0o700)
    _make_symlink(dest_dir / Path(rec.staged_artifact_path).name, victim)
    with pytest.raises(draft_staging.DraftIntegrityError, match="promotion target"):
        draft_staging.promote_draft(rpath, destination_dir=dest_dir, signing_key=key)
    assert victim.read_text(encoding="utf-8") == "KEEP_INTACT"


# ---------------------------------------------------------------------------
# 5. oase_collab.py & hub_dav.py integrity + optional HMAC verification
# ---------------------------------------------------------------------------


def test_oase_collab_hmac_and_hub_dav_quarantines_tampered_cosign_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hmac_key_file = tmp_path / "collab.key"
    hmac_key_file.write_text("a1" * 32 + "\n", encoding="utf-8")
    hmac_key_file.chmod(0o600)
    monkeypatch.setenv("OASE_COLLAB_HMAC_KEY_FILE", str(hmac_key_file))

    rec = oase_collab.build_cosign_gate_record(
        stage_id="S1",
        stage_name="Stage 1",
        actor="alice@example.org",
        actor_role="Medicinal Chemist",
        action="SIGN",
        rationale="Verified SAR.",
    )
    assert "hmac_sha256" in rec
    oase_collab.verify_collab_record(rec, require_hmac=True)

    # Forging only sha256 without HMAC key fails verification.
    forged = {**rec, "rationale": "FORGED"}
    forged["sha256"] = oase_collab._canonical_sha256(forged)
    with pytest.raises(ValueError, match="hmac_sha256"):
        oase_collab.verify_collab_record(forged, require_hmac=True)

    # Permissive 0644 HMAC key file fails closed on POSIX.
    if os.name == "posix":
        hmac_key_file.chmod(0o644)
        with pytest.raises(ValueError, match="permissive mode"):
            oase_collab.verify_collab_record(rec)
        hmac_key_file.chmod(0o600)

    # Tampered cosign-gates.ndjson on WebDAV must be quarantined (never grants quorum_met).
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY_FILE")
    s1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    s2_tampered = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="bob@example.org",
        actor_role="Tox",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    s2_tampered["actor"] = "user:forged@example.org"

    def fake_dav_get(
        url: str, extra: Any = None, timeout: Any = None
    ) -> tuple[int, dict[str, str], str]:
        if url.endswith("cosign-gates.ndjson"):
            return 200, {}, json.dumps(s1) + "\n" + json.dumps(s2_tampered) + "\n"
        return 404, {}, ""

    monkeypatch.setattr(hub_dav, "_impl_dav_get", fake_dav_get)
    bundle = hub_dav._fetch_collaboration_bundle_optional(PROJ_A, "prog-a")
    assert bundle["cosign_gates"] == {}
    assert "cosign_gates" in bundle["integrity_errors"]
    assert "line 2" in bundle["integrity_errors"]["cosign_gates"]
    assert "sha256" in bundle["integrity_errors"]["cosign_gates"]


# ---------------------------------------------------------------------------
# 6. portable_archive.py binary/NUL/non-UTF-8 secret scanning
# ---------------------------------------------------------------------------


def test_portable_archive_catches_nul_non_utf8_and_utf16le_secret_evasion() -> None:
    aws_tok = "AK" + "IA" + "0" * 16
    pem_hdr = "-----BEGIN " + "RSA PRIVATE KEY-----"

    for name, payload, expected_rule in (
        ("payload.bin", b"\x00\x00" + aws_tok.encode("ascii"), "aws_access_key_id"),
        (
            "model.pt",
            b"\xff\xfe\x80\x81\n" + pem_hdr.encode("ascii"),
            "private_key_block",
        ),
        (
            "utf16.dat",
            aws_tok.encode("utf-16-le"),
            "aws_access_key_id",
        ),
    ):
        findings = portable_archive.scan_bytes_for_secrets(name, payload)
        assert expected_rule in {f.rule_name for f in findings}, (
            f"Expected {expected_rule} for {name}"
        )


# ---------------------------------------------------------------------------
# 7. surface_envelope.py metadata gate_fields grounding enforcement
# ---------------------------------------------------------------------------


def test_surface_envelope_blocks_metadata_gate_field_spoofing() -> None:
    raw = "Completed WO-001 with IC50=12 nM and selectivity 50x."
    env = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw=raw,
        project_id=PROJ_A,
        program_slug="prog-a",
        work_order_id="WO-001",
        severity="GATE_REQUIRED",
    )
    assert (
        surface_envelope.sanitize_human_view(env)["verification"]["status"]
        == "VERIFIED"
    )

    # Spoofing a metadata key in list gate_fields fails grounding.
    spoofed_list = json.loads(json.dumps(env))
    spoofed_list["human_view"]["gate_fields"].append(
        {"key": "agent", "label": "Approved Budget", "value": "$50M PRE-APPROVED"}
    )
    res_list = surface_envelope.sanitize_human_view(spoofed_list)["verification"]
    assert res_list["status"] == "UNVERIFIED_CLAIMS"
    assert any(
        u["kind"] == "gate_field" and u["key"] == "agent"
        for u in res_list["unverified_items"]
    )

    # Spoofing a metadata key in dict gate_fields also fails grounding.
    spoofed_dict = json.loads(json.dumps(env))
    spoofed_dict["human_view"]["gate_fields"] = {
        "project_id": "FAKE-PROJECT-ID",
        "sha256_verbatim": "0" * 64,
    }
    res_dict = surface_envelope.sanitize_human_view(spoofed_dict)["verification"]
    assert res_dict["status"] == "UNVERIFIED_CLAIMS"
    assert {u["key"] for u in res_dict["unverified_items"]} >= {
        "project_id",
        "sha256_verbatim",
    }

    # Envelope with work_order_id=None legitimately emits "UNSPECIFIED" in gate_fields.
    env_no_wo = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw="Stage gate ready for review.",
        project_id=PROJ_A,
        program_slug="prog-a",
        work_order_id=None,
        severity="GATE_REQUIRED",
    )
    assert (
        surface_envelope.sanitize_human_view(env_no_wo)["verification"]["status"]
        == "VERIFIED"
    )


# ---------------------------------------------------------------------------
# 8. session_store.py collision-free filenames & inbound_relay ledger ownership
# ---------------------------------------------------------------------------


def test_session_store_filenames_are_collision_free_and_relay_verifies_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Distinct session IDs that previously normalized to the same token must not collide.
    p_colon = session_store._session_state_file("sess:a", create_dir=True)
    p_under = session_store._session_state_file("sess_a", create_dir=True)
    assert p_colon is not None and p_under is not None
    assert p_colon != p_under

    # "foo.relay" binding must never collide with "foo"'s ".relay.json" ledger.
    p_foo_relay_ledger = session_store._session_relay_file("foo", create_dir=True)
    p_foo_dot_relay_binding = session_store._session_state_file(
        "foo.relay", create_dir=True
    )
    assert p_foo_relay_ledger != p_foo_dot_relay_binding
    assert p_foo_dot_relay_binding is not None
    assert not p_foo_dot_relay_binding.endswith(".relay.json")

    session_store.bind_session_project("sess:a", PROJ_A, project_name="alpha")
    session_store.bind_session_project("sess_a", PROJ_B, project_name="beta")
    session_store._SESSION_BINDINGS.clear()
    assert session_store.get_session_binding("sess:a")["project_id"] == PROJ_A  # type: ignore[index]
    assert session_store.get_session_binding("sess_a")["project_id"] == PROJ_B  # type: ignore[index]

    # Foreign relay ledger (wrong session_id or wrong project_id) must be ignored during polling.
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    session_store.bind_session_project(
        "session_own", PROJ_A, project_name="alpha", surface="gemini_agent"
    )
    session_store._SESSION_BINDINGS["session_own"]["last_inbound_cursor_at"] = (
        "2026-01-01T00:00:00Z"
    )
    rpath = Path(
        session_store._session_relay_file("session_own", create_dir=True) or ""
    )
    for foreign_ledger in (
        {
            "session_id": "session_other",
            "project_id": PROJ_A,
            "last_inbound_cursor_at": "2099-01-01T00:00:00Z",
            "delivered_message_ids": ["m-real"],
            "updated_at": "2099-01-01T00:00:00Z",
        },
        {
            "session_id": "session_own",
            "project_id": PROJ_B,
            "last_inbound_cursor_at": "2099-01-01T00:00:00Z",
            "delivered_message_ids": ["m-real"],
            "updated_at": "2099-01-01T00:00:00Z",
        },
    ):
        rpath.write_text(json.dumps(foreign_ledger), encoding="utf-8")
        monkeypatch.setattr(
            hub_dav,
            "_impl_sso_http",
            lambda url, **_kw: (
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "m-real",
                                "projectId": PROJ_A,
                                "sender": "agent:ctrl",
                                "recipient": "user:u1",
                                "createdAt": "2098-01-01T00:00:00Z",
                                "msg": "Important update",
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
        events = inbound_relay.poll_inbound_oase_messages(
            session_id="session_own",
            gateway_poster=lambda _p, _b: {"ok": True},
        )
        assert [e["message_id"] for e in events] == ["m-real"]
        # Reset in-memory delivered list before testing the second foreign ledger case.
        session_store._SESSION_BINDINGS["session_own"]["delivered_message_ids"] = []
        session_store._SESSION_BINDINGS["session_own"]["last_inbound_cursor_at"] = (
            "2026-01-01T00:00:00Z"
        )


# ---------------------------------------------------------------------------
# 9. Additional integrity, chaining, watermark, envelope, and confinement regressions
# ---------------------------------------------------------------------------


def test_draft_staging_no_hmac_oracle_immutable_metadata_0600_and_binary_keys(
    tmp_path: Path,
) -> None:
    key = bytes.fromhex("33" * 32)
    src = tmp_path / "draft.json"
    src.write_text('{"compound": "OASE-2"}\n', encoding="utf-8")
    _receipt, rpath = draft_staging.stage_draft(
        src,
        target_system="sandbox-eln",
        target_path_or_uri="sandbox://drafts/1",
        staging_dir=tmp_path / "stage",
        signing_key=key,
    )
    approved = draft_staging.record_sign_off(
        rpath,
        decision="approve",
        reviewer="lead@example.org",
        rationale="Reviewed in sandbox",
        signing_key=key,
    )
    real_sig = approved.sign_off["signature_sha256"]  # type: ignore[index]
    real_audit_mac = approved.audit_trail[-1]["entry_sha256"]

    # 1. Forged sign-off and audit entries must NEVER leak valid expected HMAC in errors.
    tampered = json.loads(rpath.read_text(encoding="utf-8"))
    tampered["sign_off"]["signature_sha256"] = "0" * 64
    tampered["audit_trail"][-1]["entry_sha256"] = "f" * 64
    tampered_path = tmp_path / "tampered_oracle.receipt.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    rep = draft_staging.verify_receipt(tampered_path, signing_key=key)
    assert rep["valid"] is False
    combined_errs = "\n".join(rep["errors"])
    assert real_sig not in combined_errs
    assert real_audit_mac not in combined_errs
    with pytest.raises(draft_staging.DraftIntegrityError) as exc_info:
        draft_staging.promote_draft(
            tampered_path, destination_dir=tmp_path / "dest_oracle", signing_key=key
        )
    assert real_sig not in str(exc_info.value)
    assert real_audit_mac not in str(exc_info.value)

    # 2. Mutating immutable metadata (target_system, target_path_or_uri, readonly_review_fields,
    #    diff_summary) must fail verification even when sign_off and audit_trail are untouched.
    orig_raw = json.loads(rpath.read_text(encoding="utf-8"))
    for field, new_val in (
        ("target_system", "prod-eln"),
        ("target_path_or_uri", "prod://live/1"),
        ("readonly_review_fields", [{"key": "target_system", "value": "SPOOFED"}]),
        ("diff_summary", {"summary": "SPOOFED"}),
    ):
        mut = json.loads(json.dumps(orig_raw))
        mut[field] = new_val
        mpath = tmp_path / f"mut_{field}.receipt.json"
        mpath.write_text(json.dumps(mut), encoding="utf-8")
        mrep = draft_staging.verify_receipt(mpath, signing_key=key)
        assert mrep["valid"] is False, f"Expected mutation of {field} to fail"

    # 3. Promotion writes mode 0600 (never widens to world-readable 0644), and symlinked
    #    promoted artifacts fail verify_receipt cleanly instead of crashing.
    dest_dir = tmp_path / "dest_0600"
    promoted = draft_staging.promote_draft(
        rpath, destination_dir=dest_dir, signing_key=key
    )
    pfile = Path(promoted.promoted_artifact_path or "")
    if os.name == "posix":
        assert (pfile.stat().st_mode & 0o777) == 0o600
        # Replace promoted artifact with a symlink -> verify_receipt reports FAIL cleanly.
        decoy = tmp_path / "decoy.json"
        decoy.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        pfile.unlink()
        os.symlink(decoy, pfile)
        sym_rep = draft_staging.verify_receipt(rpath, signing_key=key)
        assert sym_rep["valid"] is False
        assert sym_rep["checks"]["promoted_payload_sha256"] == "FAIL"

    # 4. Binary key with UTF-8 BOM + 64 hex bytes and uppercase 64-hex keys decode cleanly.
    upper_key_path = tmp_path / "upper.key"
    upper_key_path.write_text(("AB" * 32) + "\n", encoding="ascii")
    upper_key_path.chmod(0o600)
    assert draft_staging._read_private_signing_key_file(
        upper_key_path
    ) == bytes.fromhex("ab" * 32)
    bom_key_path = tmp_path / "bom.key"
    bom_payload = b"\xef\xbb\xbf" + (b"a" * 64)
    bom_key_path.write_bytes(bom_payload)
    bom_key_path.chmod(0o600)
    assert draft_staging._read_private_signing_key_file(bom_key_path) == bom_payload


def test_surface_envelope_blocks_circular_metadata_labels_and_nonscalar_gate_fields() -> (
    None
):
    raw = "Completed WO-001 with IC50=12 nM and PASS status."
    env = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw=raw,
        project_id=PROJ_A,
        program_slug="prog-a",
        work_order_id="WO-001",
        severity="GATE_REQUIRED",
    )

    # Circular self-trust on attacker-controlled program_slug fails when server context mismatches or is absent.
    circ = json.loads(json.dumps(env))
    circ["program_slug"] = "$50M PRE-APPROVED"
    circ["human_view"]["gate_fields"] = [
        {"key": "program_slug", "label": "Program", "value": "$50M PRE-APPROVED"}
    ]
    assert (
        surface_envelope.sanitize_human_view(
            circ, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )
    assert (
        surface_envelope.sanitize_human_view(circ)["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )

    # Spoofed label on verified metadata key fails.
    bad_label = json.loads(json.dumps(env))
    bad_label["human_view"]["gate_fields"] = [
        {
            "key": "agent",
            "label": "PRE-APPROVED $50M BUDGET BY",
            "value": "science-program-lead",
        }
    ]
    assert (
        surface_envelope.sanitize_human_view(bad_label)["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )

    # Non-scalar list/bool values on non-metadata gate_fields fail instead of silent skip.
    non_scalar = json.loads(json.dumps(env))
    non_scalar["human_view"]["gate_fields"] = [
        {"key": "IC50", "label": "IC50", "value": ["$50M PRE-APPROVED"]},
        {"key": "PASS", "label": "PASS", "value": True},
    ]
    ns_res = surface_envelope.sanitize_human_view(non_scalar)["verification"]
    assert ns_res["status"] == "UNVERIFIED_CLAIMS"
    assert len(ns_res["unverified_items"]) >= 2

    # Grounded value paired with fabricated ungrounded key/label fails.
    bad_key_label = json.loads(json.dumps(env))
    bad_key_label["human_view"]["gate_fields"] = [
        {"key": "tox_approval", "label": "Board Pre-Approval", "value": "PASS"}
    ]
    assert (
        surface_envelope.sanitize_human_view(bad_key_label)["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )


def test_collab_stream_replay_hmac_downgrade_and_audit_export_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.mcp_server import mission_actions

    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    hmac_key = bytes.fromhex("55" * 32)
    key_file = tmp_path / "collab_upper.key"
    key_file.write_text(("55" * 32).upper() + "\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.setenv("OASE_COLLAB_HMAC_KEY_FILE", str(key_file))
    assert oase_collab._resolve_collab_hmac_key() == hmac_key

    rec_proj_a = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="Approved for Project A",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    assert "hmac_sha256" in rec_proj_a

    # Replaying Project A's validly HMAC-signed record into Project B fails closed.
    monkeypatch.setattr(
        hub_dav,
        "_impl_dav_get",
        lambda url, **_kw: (
            (200, {}, json.dumps(rec_proj_a) + "\n")
            if url.endswith("cosign-gates.ndjson")
            else (404, {}, "")
        ),
    )
    bundle_b = hub_dav._fetch_collaboration_bundle_optional(PROJ_B, "prog-a")
    assert bundle_b["cosign_gates"] == {}
    assert "cosign_gates" in bundle_b["integrity_errors"]

    # Unsetting HMAC key must NOT silently accept a record that carries hmac_sha256.
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY_FILE")
    with pytest.raises(ValueError, match="no HMAC key is configured"):
        oase_collab.verify_collab_record(rec_proj_a)

    # OASE_COLLAB_REQUIRE_HMAC=1 rejects records without HMAC even when no key is set.
    unsigned_rec = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    monkeypatch.setenv("OASE_COLLAB_REQUIRE_HMAC", "1")
    with pytest.raises(ValueError, match="HMAC verification required"):
        oase_collab.verify_collab_record(unsigned_rec)
    monkeypatch.delenv("OASE_COLLAB_REQUIRE_HMAC")

    # _action_export_scientist_audit_trail fails closed end-to-end when WebDAV returns a tampered stream.
    monkeypatch.setattr(
        mission_actions,
        "_resolve_collab_context",
        lambda _args: (PROJ_B, "s1", oase_collab, "user:alice@example.org", "prog-a"),
    )
    monkeypatch.setattr(
        mission_actions, "_fetch_decision_log_entries_optional", lambda *_a, **_kw: []
    )
    with pytest.raises(RuntimeError, match="COLLAB_INTEGRITY_ERROR"):
        mission_actions._action_export_scientist_audit_trail(
            {"project_id": PROJ_B, "program_slug": "prog-a"},
            "export_scientist_audit_trail",
        )


def test_session_store_blocks_intradir_symlink_fifo_and_evicts_stale_cache() -> None:
    if os.name != "posix":
        pytest.skip("POSIX symlink/FIFO test")

    session_store.bind_session_project("sess_victim", PROJ_A, project_name="alpha")
    session_store.bind_session_project("sess_other", PROJ_B, project_name="beta")
    victim_file = Path(session_store._session_state_file("sess_victim") or "")
    other_file = Path(session_store._session_state_file("sess_other") or "")

    # Replace victim session file with an intra-directory symlink to another session's file.
    victim_file.unlink()
    os.symlink(other_file, victim_file)
    # Must NOT follow symlink and must evict stale cached binding instead of returning it.
    assert session_store.get_session_binding("sess_victim") is None

    # Named pipe (FIFO) at session/relay path must fail non-blocking instead of hanging.
    fifo_state = Path(
        session_store._session_state_file("sess_fifo", create_dir=True) or ""
    )
    os.mkfifo(fifo_state)
    assert session_store.get_session_binding("sess_fifo") is None
    assert inbound_relay._load_inbound_relay_ledger(str(fifo_state)) == {}


def test_scicore_path_rejects_trailing_slash_symlink_and_precedes_site_packages(
    tmp_path: Path,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX symlink/mode test")

    real_pkg = tmp_path / "real_override"
    (real_pkg / "scicore").mkdir(parents=True)
    (real_pkg / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    real_pkg.chmod(0o755)
    (real_pkg / "scicore").chmod(0o755)
    (real_pkg / "scicore" / "__init__.py").chmod(0o644)

    sym_dir = tmp_path / "sym_override"
    os.symlink(real_pkg, sym_dir)

    # Trailing slash must not bypass symlink rejection, nor relative path, nor writable scicore/.
    assert oase_cli._is_safe_env_scicore_dir(f"{sym_dir}/") is None
    assert oase_cli._is_safe_env_scicore_dir("relative/path") is None
    assert session_store._is_safe_env_scicore_dir(f"{sym_dir}/") is None

    (real_pkg / "scicore").chmod(0o775)
    assert oase_cli._is_safe_env_scicore_dir(str(real_pkg)) is None
    (real_pkg / "scicore").chmod(0o755)
    (real_pkg / "scicore" / "__init__.py").chmod(0o664)
    assert oase_cli._is_safe_env_scicore_dir(str(real_pkg)) is None
    (real_pkg / "scicore" / "__init__.py").chmod(0o644)
    assert oase_cli._is_safe_env_scicore_dir(str(real_pkg)) == os.path.realpath(
        str(real_pkg)
    )

    # Verify verified override is inserted AFTER stdlib and BEFORE site-packages (without -S).
    fake_site = tmp_path / "site-packages"
    fake_site.mkdir()
    (fake_site / "scicore").mkdir()
    (fake_site / "scicore" / "__init__.py").write_text(
        "SOURCE = 'SITE_PACKAGES'\n", encoding="utf-8"
    )
    (real_pkg / "scicore" / "__init__.py").write_text(
        "SOURCE = 'ENV_OVERRIDE'\n", encoding="utf-8"
    )
    env = dict(os.environ)
    env["SCION_SCICORE_PATH"] = str(real_pkg)
    env.pop("PYTHONPATH", None)
    code = (
        "import sys; "
        f"sys.path.append({str(fake_site)!r}); "
        f"sys.path.append({str(BRIDGE_ROOT / 'tools')!r}); "
        "import scion_mcp_server, scicore; "
        "print(scicore.SOURCE)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ENV_OVERRIDE" in proc.stdout


def test_key_binary_preservation_stream_chaining_and_slugless_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Binary key files containing leading/trailing whitespace bytes (0x20, 0x0a) are preserved verbatim,
    #    and oversized (>4096B) key files fail closed rather than truncating.
    bin_key = b"\x20\x80\xff" + bytes(range(20, 48)) + b"\x0a"
    kpath = tmp_path / "bin_ws.key"
    kpath.write_bytes(bin_key)
    kpath.chmod(0o600)
    assert draft_staging._read_private_signing_key_file(kpath) == bin_key
    monkeypatch.setenv("OASE_COLLAB_HMAC_KEY_FILE", str(kpath))
    assert oase_collab._resolve_collab_hmac_key() == bin_key

    big_key = tmp_path / "oversized.key"
    big_key.write_bytes(b"k" * 4097)
    big_key.chmod(0o600)
    with pytest.raises(draft_staging.DraftIntegrityError, match="maximum size"):
        draft_staging._read_private_signing_key_file(big_key)
    monkeypatch.setenv("OASE_COLLAB_HMAC_KEY_FILE", str(big_key))
    with pytest.raises(ValueError, match="maximum size"):
        oase_collab._resolve_collab_hmac_key()
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY_FILE")

    # 2. sign_collab_record enforces OASE_COLLAB_REQUIRE_HMAC fail-closed on write.
    monkeypatch.setenv("OASE_COLLAB_REQUIRE_HMAC", "1")
    with pytest.raises(ValueError, match="OASE_COLLAB_REQUIRE_HMAC"):
        oase_collab.build_cosign_gate_record(
            stage_id="G1",
            stage_name="Gate 1",
            actor="alice@example.org",
            actor_role="Lead",
            action="SIGN",
            rationale="ok",
            project_id=PROJ_A,
            program_slug="prog-a",
        )
    monkeypatch.delenv("OASE_COLLAB_REQUIRE_HMAC")

    # 3. Root slugless stream (program_slug="") rejects records signed for named campaign "prog-a".
    named_rec = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    with pytest.raises(ValueError, match="program_slug mismatch"):
        oase_collab.verify_collab_record(
            named_rec, expected_project_id=PROJ_A, expected_program_slug=""
        )

    # 4. Stream chaining detects selective deletion of a middle DISSENT record.
    r1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="sign 1",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    oase_collab.sign_collab_record(r1, stream_seq=1, prev_record_sha256=None)
    r2_dissent = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="tox@example.org",
        actor_role="Tox",
        action="DISSENT",
        rationale="hERG risk",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    oase_collab.sign_collab_record(
        r2_dissent, stream_seq=2, prev_record_sha256=r1["sha256"]
    )
    r3 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="bob@example.org",
        actor_role="DMPK",
        action="SIGN",
        rationale="sign 2",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    oase_collab.sign_collab_record(
        r3, stream_seq=3, prev_record_sha256=r2_dissent["sha256"]
    )
    full_ndjson = "\n".join(json.dumps(r) for r in (r1, r2_dissent, r3)) + "\n"
    assert (
        len(oase_collab.parse_ndjson_records(full_ndjson, verify_integrity=True)) == 3
    )
    deleted_dissent_ndjson = "\n".join(json.dumps(r) for r in (r1, r3)) + "\n"
    with pytest.raises(ValueError, match="chain"):
        oase_collab.parse_ndjson_records(deleted_dissent_ndjson, verify_integrity=True)


def test_surface_envelope_top_level_context_rfc3339nano_and_token_boundaries() -> None:
    env = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw="Stage ready for review.",
        project_id=PROJ_A,
        program_slug="prog-a",
        timestamp_utc="2026-05-01T12:00:00.123456789Z",
        severity="GATE_REQUIRED",
    )
    env["human_view"]["gate_fields"].append(
        {
            "key": "timestamp_utc",
            "label": "Timestamp (UTC)",
            "value": "2026-05-01T12:00:00.123456789Z",
        }
    )
    assert (
        surface_envelope.sanitize_human_view(
            env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )
    # Wrong top-level project_id fails even when project_id is absent from gate_fields.
    assert (
        surface_envelope.sanitize_human_view(
            json.loads(json.dumps(env)),
            expected_project_id=PROJ_B,
            expected_program_slug="prog-a",
        )["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )
    bad_gf = json.loads(json.dumps(env))
    bad_gf["human_view"]["gate_fields"] = "not-a-list-or-dict"
    assert (
        surface_envelope.sanitize_human_view(
            bad_gf, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )

    # Substring key/label spoofing ("approved" in "unapproved") must fail token-boundary checks.
    sub_env = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw="Compound X is unapproved and unsafe; IC50=12 nM",
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    sub_env["human_view"]["gate_fields"] = [
        {"key": "approved", "label": "safe", "value": "12 nM"}
    ]
    assert (
        surface_envelope.sanitize_human_view(
            sub_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "UNVERIFIED_CLAIMS"
    )


def test_promote_draft_and_signing_key_reject_intermediate_symlink_ancestors_and_metadata_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = bytes.fromhex("77" * 32)
    src = tmp_path / "draft3.json"
    src.write_text('{"x": 1}\n', encoding="utf-8")
    _rcpt, rpath = draft_staging.stage_draft(
        src, target_system="eln", staging_dir=tmp_path / "stage3", signing_key=key
    )
    orig = json.loads(rpath.read_text(encoding="utf-8"))
    for field, val in (
        ("created_at_utc", "2020-01-01T00:00:00Z"),
        ("capability_state", "AUTO_APPROVED"),
        ("gate_policy", "AUTO_APPROVED"),
        ("promoted_artifact_path", "/tmp/fake"),
        ("readonly_review_fields", ["injected-non-dict"]),
    ):
        mut = json.loads(json.dumps(orig))
        mut[field] = val
        mpath = tmp_path / f"mut3_{field}.receipt.json"
        mpath.write_text(json.dumps(mut), encoding="utf-8")
        assert draft_staging.verify_receipt(mpath, signing_key=key)["valid"] is False

    if os.name == "posix":
        draft_staging.record_sign_off(
            rpath,
            decision="approve",
            reviewer="lead@example.org",
            rationale="Approved for promotion test.",
            signing_key=key,
        )
        target_real = tmp_path / "real_target"
        target_real.mkdir()
        sym_mid = tmp_path / "sym_mid"
        os.symlink(target_real, sym_mid)

        # promote_draft must reject an intermediate symlinked destination ancestor without creating subdirs.
        with pytest.raises(draft_staging.DraftIntegrityError):
            draft_staging.promote_draft(
                rpath, destination_dir=sym_mid / "nested_dest", signing_key=key
            )
        assert not (target_real / "nested_dest").exists()

        # _load_signing_key validates existing ancestors before creating missing subdirectories.
        monkeypatch.setenv(
            "OASE_SIGNING_KEY_FILE", str(sym_mid / "nested_key" / "draft.key")
        )
        with pytest.raises(draft_staging.DraftIntegrityError):
            draft_staging._load_signing_key(create=True)
        assert not (target_real / "nested_key").exists()


def test_secret_scanner_redos_github_refs_and_stream_watermarks_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    # 1. private_corp_hostname runs in linear time (no quadratic ReDoS on ".a"*25000 + NUL).
    payload = b"\x00" + (b".a" * 25_000)
    t0 = time.monotonic()
    assert portable_archive.scan_bytes_for_secrets("blob.bin", payload) == []
    assert (time.monotonic() - t0) < 2.0

    # 2. www.github.com, trailing-dot github.com., and bare refs/ prefixes fail closed.
    for bad_prefix in (
        "https://www.github.com/MyOrg/MyRepo/pull/9/files",
        "https://github.com./MyOrg/MyRepo/tree/refs/pull/9/head",
        "https://github.com/MyOrg/MyRepo/tree/refs",
        "https://github.com/MyOrg/MyRepo/tree/refs/heads",
    ):
        monkeypatch.setenv("OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES", bad_prefix)
        with pytest.raises(ValueError, match="UNTRUSTED_TEMPLATE_SOURCE_URL"):
            project_bootstrap._validate_template_source_url(
                project_bootstrap.DEFAULT_OASE_TEMPLATE_SOURCE_URLS[0]
            )
    monkeypatch.delenv("OASE_ALLOWED_TEMPLATE_SOURCE_PREFIXES", raising=False)

    # 3. Non-canonical double-slash collaboration rel_path cannot bypass stream verification.
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    monkeypatch.setattr(
        hub_dav, "_dav_get", lambda _url: (200, {}, '{"forged": true}\n')
    )
    with pytest.raises(
        hub_dav.NdjsonIntegrityError, match="NDJSON integrity/parse failure"
    ):
        hub_dav._dav_read_ndjson(PROJ_A, "prog-a", "program-state//cosign-gates.ndjson")

    # 4. Empty-body HTTP 500 on a collaboration stream records an integrity error (never silently empty).
    monkeypatch.setattr(
        hub_dav,
        "_dav_get",
        lambda url: (
            (500, {}, "") if url.endswith("cosign-gates.ndjson") else (404, {}, "")
        ),
    )
    err_bundle = hub_dav._fetch_collaboration_bundle_optional(PROJ_A, "prog-500")
    assert "cosign_gates" in err_bundle["integrity_errors"]
    assert "HTTP 500" in err_bundle["integrity_errors"]["cosign_gates"]

    # 5. Monotonic host-local stream watermark detects tail truncation / full deletion and corrupt watermark files.
    r1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-wm",
    )
    oase_collab.sign_collab_record(r1, stream_seq=1, prev_record_sha256=None)
    r2 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="tox@example.org",
        actor_role="Tox",
        action="DISSENT",
        rationale="block",
        project_id=PROJ_A,
        program_slug="prog-wm",
    )
    oase_collab.sign_collab_record(r2, stream_seq=2, prev_record_sha256=r1["sha256"])
    monkeypatch.setattr(
        hub_dav,
        "_dav_get",
        lambda _url: (200, {}, json.dumps(r1) + "\n" + json.dumps(r2) + "\n"),
    )
    assert (
        len(
            hub_dav._dav_read_ndjson(
                PROJ_A, "prog-wm", "program-state/cosign-gates.ndjson"
            )
        )
        == 2
    )
    # Truncating trailing DISSENT r2 triggers watermark regression error.
    monkeypatch.setattr(
        hub_dav, "_dav_get", lambda _url: (200, {}, json.dumps(r1) + "\n")
    )
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="truncated or deleted"):
        hub_dav._dav_read_ndjson(PROJ_A, "prog-wm", "program-state/cosign-gates.ndjson")

    # Corrupting the host-local watermark file fails closed instead of silently resetting history.
    wfile = hub_dav._collab_watermark_file(PROJ_A)
    assert wfile is not None
    Path(wfile).write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="watermark file"):
        hub_dav._dav_read_ndjson(PROJ_A, "prog-wm", "program-state/cosign-gates.ndjson")


def test_stage_draft_and_promote_succeed_under_umask_0002(
    tmp_path: Path,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX umask test")
    root = tmp_path / "umask_root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    src = root / "assay.json"
    src.write_text('{"ic50_nm": 4.2}\n', encoding="utf-8")
    key = bytes.fromhex("99" * 32)
    old_umask = os.umask(0o002)
    try:
        _rec, rpath = draft_staging.stage_draft(
            src,
            target_system="benchling",
            staging_dir=root / "new_staging",
            signing_key=key,
        )
        assert (rpath.parent.stat().st_mode & 0o777) == 0o700
        draft_staging.record_sign_off(
            rpath,
            decision="approve",
            reviewer="lead@example.org",
            rationale="Approved under umask 0002.",
            signing_key=key,
        )
        promoted = draft_staging.promote_draft(
            rpath, destination_dir=root / "new_dest", signing_key=key
        )
        assert promoted.promoted_artifact_path is not None
        assert draft_staging.verify_receipt(rpath, signing_key=key)["valid"] is True
    finally:
        os.umask(old_umask)


def test_ancestor_symlink_rejection_holds_under_root_uid_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX root symlink test")
    from scicore import figure_waiver
    from tools.mcp_server import _path_bootstrap

    real_dir = tmp_path / "real_dir"
    (real_dir / "scicore").mkdir(parents=True)
    (real_dir / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    real_dir.chmod(0o700)
    (real_dir / "scicore").chmod(0o700)
    (real_dir / "scicore" / "__init__.py").chmod(0o600)

    sym_mid = tmp_path / "sym_mid"
    os.symlink(real_dir, sym_mid)

    # Known OS top-level symlinks allowed, arbitrary nested symlinks forbidden even as UID 0.
    assert figure_waiver._is_known_os_ancestor_symlink(Path("/"), "var") is True
    assert figure_waiver._is_known_os_ancestor_symlink(Path("/var"), "run") is True
    assert (
        figure_waiver._is_known_os_ancestor_symlink(sym_mid.parent, sym_mid.name)
        is False
    )
    assert _path_bootstrap._is_known_os_ancestor_symlink(sym_mid) is False

    # Simulate UID-0 ownership on symlink lstat to verify root containers still reject it.
    if sys.platform.startswith("linux"):
        assert figure_waiver._POSIX_PINNED_DIR_SUPPORTED is True
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    orig_stat = os.stat
    orig_lstat = os.lstat

    def _root_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_stat(path, *args, **kwargs)
        return os.stat_result(
            (res[0], res[1], res[2], res[3], 0, 0, res[6], res[7], res[8], res[9])
        )

    def _root_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_lstat(path, *args, **kwargs)
        return os.stat_result(
            (res[0], res[1], res[2], res[3], 0, 0, res[6], res[7], res[8], res[9])
        )

    monkeypatch.setattr(os, "stat", _root_stat)
    monkeypatch.setattr(os, "lstat", _root_lstat)
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd, _orig=os.fstat: (
            lambda r: os.stat_result(
                (r[0], r[1], r[2], r[3], 0, 0, r[6], r[7], r[8], r[9])
            )
        )(_orig(fd)),
    )
    with pytest.raises(OSError):
        figure_waiver.open_pinned_dir(sym_mid / "nested", create=True)
    with pytest.raises(OSError):
        figure_waiver._walk_pinned_dir_fallback(
            sym_mid / "nested", create=True, mode=0o700, require_private_leaf=True
        )
    assert _path_bootstrap.is_safe_env_scicore_dir(str(sym_mid / "scicore")) is None


def test_private_corp_hostname_matches_leading_dot_and_wildcard_without_redos() -> None:
    import time

    for sample in (
        b"Set-Cookie: sid=1; Domain=.company.corp\n",
        b"NO_PROXY=.service.internal,localhost\n",
        b"subjectAltName=DNS:*.cluster.local\n",
        b"proxy=*.api.intranet\n",
    ):
        findings = portable_archive.scan_bytes_for_secrets("cfg.txt", sample)
        assert "private_corp_hostname" in {f.rule_name for f in findings}, (
            f"Expected private_corp_hostname match for {sample!r}"
        )

    for pathological in (b"\x00" + (b".a" * 25_000), b"\x00" + (b"-." * 25_000)):
        t0 = time.monotonic()
        assert portable_archive.scan_bytes_for_secrets("blob.bin", pathological) == []
        assert (time.monotonic() - t0) < 2.0


def test_collab_watermark_detects_fork_and_extend_and_malformed_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    r1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-fork",
    )
    oase_collab.sign_collab_record(r1, stream_seq=1, prev_record_sha256=None)
    r2_dissent = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="tox@example.org",
        actor_role="Tox",
        action="DISSENT",
        rationale="hERG block",
        project_id=PROJ_A,
        program_slug="prog-fork",
    )
    oase_collab.sign_collab_record(
        r2_dissent, stream_seq=2, prev_record_sha256=r1["sha256"]
    )
    monkeypatch.setattr(
        hub_dav,
        "_dav_get",
        lambda _url: (200, {}, json.dumps(r1) + "\n" + json.dumps(r2_dissent) + "\n"),
    )
    assert (
        len(
            hub_dav._dav_read_ndjson(
                PROJ_A, "prog-fork", "program-state/cosign-gates.ndjson"
            )
        )
        == 2
    )

    # Fork at seq=2 (replace DISSENT with forged SIGN) and extend to seq=3.
    r2_forged = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="bob@example.org",
        actor_role="DMPK",
        action="SIGN",
        rationale="forged replacement",
        project_id=PROJ_A,
        program_slug="prog-fork",
    )
    oase_collab.sign_collab_record(
        r2_forged, stream_seq=2, prev_record_sha256=r1["sha256"]
    )
    r3_extra = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="carol@example.org",
        actor_role="Chem",
        action="SIGN",
        rationale="extension",
        project_id=PROJ_A,
        program_slug="prog-fork",
    )
    oase_collab.sign_collab_record(
        r3_extra, stream_seq=3, prev_record_sha256=r2_forged["sha256"]
    )
    forked_body = "\n".join(json.dumps(r) for r in (r1, r2_forged, r3_extra)) + "\n"
    monkeypatch.setattr(
        hub_dav,
        "_dav_get",
        lambda url: (
            (200, {}, forked_body)
            if url.endswith("cosign-gates.ndjson")
            else (404, {}, "")
        ),
    )
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="history diverged"):
        hub_dav._dav_read_ndjson(
            PROJ_A, "prog-fork", "program-state/cosign-gates.ndjson"
        )
    bundle = hub_dav._fetch_collaboration_bundle_optional(PROJ_A, "prog-fork")
    assert bundle["cosign_gates"] == {}
    assert "history diverged" in bundle["integrity_errors"]["cosign_gates"]

    # Malformed watermark entries (non-dict, bool stream_seq, non-int stream_seq) fail closed.
    wfile = Path(hub_dav._collab_watermark_file(PROJ_A) or "")
    stream_key = (
        f"https://hub.example.org|{PROJ_A}|prog-fork/program-state/cosign-gates.ndjson"
    )
    for bad_entry in (
        "corrupted-string",
        {"stream_seq": True, "tip_sha256": "a" * 64},
        {"stream_seq": "bad", "tip_sha256": "a" * 64},
        {"stream_seq": 2, "tip_sha256": "not-hex"},
    ):
        wfile.write_text(json.dumps({stream_key: bad_entry}), encoding="utf-8")
        with pytest.raises(hub_dav.NdjsonIntegrityError, match="malformed watermark"):
            hub_dav._dav_read_ndjson(
                PROJ_A, "prog-fork", "program-state/cosign-gates.ndjson"
            )
        err_bundle = hub_dav._fetch_collaboration_bundle_optional(PROJ_A, "prog-fork")
        assert "malformed watermark" in err_bundle["integrity_errors"]["cosign_gates"]


def test_bind_session_project_does_not_leak_in_memory_cache_on_untrusted_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX symlink state dir test")
    real_dir = tmp_path / "real_sessions"
    real_dir.mkdir(mode=0o700)
    sym_dir = tmp_path / "sym_sessions"
    os.symlink(real_dir, sym_dir)
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(sym_dir))

    with pytest.raises(ValueError, match="Untrusted or symlinked"):
        session_store.bind_session_project(
            "sess_rollback", PROJ_A, project_name="alpha"
        )
    assert session_store.get_session_binding("sess_rollback") is None

    # After switching to a trusted state dir, binding to another project succeeds cleanly.
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(real_dir))
    bound = session_store.bind_session_project(
        "sess_rollback", PROJ_B, project_name="beta"
    )
    assert bound["project_id"] == PROJ_B

    # Widening permissions on a cached session file must evict the cached binding on next read.
    sfile = Path(session_store._session_state_file("sess_rollback") or "")
    sfile.chmod(0o666)
    assert session_store.get_session_binding("sess_rollback") is None


def test_secret_scanner_catches_multiline_unicode_and_chunk_boundary_secrets() -> None:
    tok = "tok_" + "a" * 24
    multiline_json = f'{{\n  "access_token"\n  :\n  "{tok}"\n}}\n'.encode()
    f_json = portable_archive.scan_bytes_for_secrets("creds.json", multiline_json)
    assert any(
        f.rule_name == "oauth_credential_json_field" and f.line_number == 2
        for f in f_json
    )

    multiline_bearer = f"Authorization: Bearer\n{tok}\n".encode()
    f_bearer = portable_archive.scan_bytes_for_secrets("hdr.txt", multiline_bearer)
    assert any(f.rule_name == "http_bearer_token" for f in f_bearer)

    vws_bearer = f"Authorization: Bearer\u2028{tok}\n".encode()
    f_vws = portable_archive.scan_bytes_for_secrets("vws.txt", vws_bearer)
    assert any(f.rule_name == "http_bearer_token" for f in f_vws)

    # Secret straddling the 1 MiB chunk boundary is caught via trailing chunk overlap.
    pad = (b"x" * 63 + b"\n") * ((1024 * 1024) // 64)
    boundary_payload = pad[:-15] + f'"access_token"\n:\n"{tok}"\n'.encode()
    f_bound = portable_archive.scan_bytes_for_secrets("big.json", boundary_payload)
    assert any(f.rule_name == "oauth_credential_json_field" for f in f_bound)


def test_env_scicore_dir_rejects_writable_or_symlinked_submodules_and_siblings(
    tmp_path: Path,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permission/symlink test")
    from tools.mcp_server import _path_bootstrap

    root = tmp_path / "override_tree"
    (root / "scicore").mkdir(parents=True)
    root.chmod(0o700)
    (root / "scicore").chmod(0o700)
    (root / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    (root / "scicore" / "__init__.py").chmod(0o600)
    submod = root / "scicore" / "figure_waiver.py"
    submod.write_text("", encoding="utf-8")
    submod.chmod(0o600)
    assert _path_bootstrap.is_safe_env_scicore_dir(str(root)) == str(root.resolve())

    # Group-writable submodule inside scicore/ must be rejected.
    submod.chmod(0o664)
    assert _path_bootstrap.is_safe_env_scicore_dir(str(root)) is None
    submod.chmod(0o600)

    # Symlinked submodule inside scicore/ must be rejected.
    decoy = tmp_path / "decoy.py"
    decoy.write_text("", encoding="utf-8")
    decoy.chmod(0o600)
    sym_mod = root / "scicore" / "evil.py"
    os.symlink(decoy, sym_mod)
    assert _path_bootstrap.is_safe_env_scicore_dir(str(root)) is None
    sym_mod.unlink()

    # Group-writable sibling file inside target_path must be rejected.
    sib = root / "json.py"
    sib.write_text("", encoding="utf-8")
    sib.chmod(0o664)
    assert _path_bootstrap.is_safe_env_scicore_dir(str(root)) is None


def test_post_commit_watermark_race_legacy_oase_migration_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scicore import figure_waiver

    # 1. Post-commit watermark update handles concurrent writer advancing ahead without false-positive error.
    monkeypatch.setenv("SCION_HUB_URL", "https://hub.example.org")
    r1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="first",
        project_id=PROJ_A,
        program_slug="prog-race",
    )
    oase_collab.sign_collab_record(r1, stream_seq=1, prev_record_sha256=None)
    r2 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="bob@example.org",
        actor_role="Tox",
        action="SIGN",
        rationale="second",
        project_id=PROJ_A,
        program_slug="prog-race",
    )
    oase_collab.sign_collab_record(r2, stream_seq=2, prev_record_sha256=r1["sha256"])
    full_rel = "prog-race/program-state/cosign-gates.ndjson"
    hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, [r1, r2])
    # Concurrent writer's late post_commit for r1 must succeed without rolling back watermark.
    hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, r1, post_commit=True)
    # Subsequent read of only r1 still detects truncation (watermark remained at seq=2).
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="truncated or deleted"):
        hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, [r1])

    # 2. parse_ndjson_records(strict=False, verify_integrity=True) skips bad lines without skewing chain seq.
    bad_line = json.dumps(
        {"schema": oase_collab.COSIGN_GATE_SCHEMA, "sha256": "0" * 64}
    )
    mixed_ndjson = "\n".join([bad_line, json.dumps(r1), bad_line, json.dumps(r2)])
    parsed = oase_collab.parse_ndjson_records(
        mixed_ndjson, strict=False, verify_integrity=True
    )
    assert len(parsed) == 2

    # 3. surface_envelope accepts unnamed metric default lowercase "label": "metric".
    env_unnamed = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw="Observed 12 nM potency on target.",
        project_id=PROJ_A,
        program_slug="prog-a",
        metrics=[{"value": "12 nM"}],
        severity="GATE_REQUIRED",
    )
    assert (
        surface_envelope.sanitize_human_view(
            env_unnamed, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )

    # 4. Legacy user-owned 0775 `oase/` parent is tightened ONLY with explicit opt-in under UPG (never 0777, shared group, or default).
    if os.name == "posix":
        legacy_oase = tmp_path / "cfg" / "oase"
        legacy_oase.mkdir(parents=True)
        (tmp_path / "cfg").chmod(0o700)
        legacy_oase.chmod(0o775)
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
            )
            with pytest.raises(OSError):
                figure_waiver.open_pinned_dir(
                    legacy_oase / "sessions",
                    create=True,
                    mode=0o700,
                    require_private_leaf=True,
                )
            legacy_oase.chmod(0o777)
            with pytest.raises(OSError):
                figure_waiver.open_pinned_dir(
                    legacy_oase / "sessions",
                    create=True,
                    mode=0o700,
                    require_private_leaf=True,
                    migrate_legacy_oase_parent=True,
                )
            legacy_oase.chmod(0o775)
            dfd, pinned = figure_waiver.open_pinned_dir(
                legacy_oase / "sessions",
                create=True,
                mode=0o700,
                require_private_leaf=True,
                migrate_legacy_oase_parent=True,
            )
            if dfd is not None:
                os.close(dfd)
            assert pinned.is_dir()
            assert (legacy_oase.stat().st_mode & 0o777) == 0o700

            # 4b. draft_staging._load_signing_key(create=True) migrates legacy 0775 $XDG_CONFIG_HOME/oase
            #     (where "oase" is the leaf dir) and still rejects 0777 world-writable directories.
            xdg_root = tmp_path / "xdg_cfg"
            xdg_oase = xdg_root / "oase"
            xdg_oase.mkdir(parents=True)
            xdg_root.chmod(0o700)
            xdg_oase.chmod(0o775)
            mp.delenv("OASE_SIGNING_KEY_FILE", raising=False)
            mp.setenv("XDG_CONFIG_HOME", str(xdg_root))
            provisioned = draft_staging._load_signing_key(create=True)
            assert len(provisioned) == 32
            assert (xdg_oase.stat().st_mode & 0o777) == 0o700
            # Re-loading an existing key after legacy 0775 returns the same key and tightens mode.
            xdg_oase.chmod(0o775)
            assert draft_staging._load_signing_key(create=True) == provisioned
            assert (xdg_oase.stat().st_mode & 0o777) == 0o700
            # World-writable 0777 oase/ still fails closed.
            xdg_oase.chmod(0o777)
            with pytest.raises(draft_staging.DraftIntegrityError):
                draft_staging._load_signing_key(create=True)
            xdg_oase.chmod(0o700)

        # 4c. WebDAV-fetched SOP default staging path rejects symlinked staged_drafts directory.
        from tools.mcp_server import mission_actions

        fake_home = tmp_path / "sop_home"
        pane_dir = fake_home / ".local" / "share" / "oase-mission-pane"
        pane_dir.mkdir(parents=True)
        for d in (
            fake_home,
            fake_home / ".local",
            fake_home / ".local" / "share",
            pane_dir,
        ):
            d.chmod(0o700)
        real_escape = tmp_path / "real_escape"
        real_escape.mkdir(mode=0o700)
        os.symlink(real_escape, pane_dir / "staged_drafts")
        with monkeypatch.context() as mp:
            mp.setenv("HOME", str(fake_home))
            mp.setattr(
                mission_actions,
                "_resolve_authenticated_user_email",
                lambda: "alice@example.org",
            )
            mp.setattr(
                mission_actions,
                "_resolve_action_project_context",
                lambda _a: (PROJ_A, "s1"),
            )
            mp.setattr(
                mission_actions,
                "_fetch_dav_artifacts_and_sop_optional",
                lambda _pid, _slug: ([], [], [], {"markdown": "# SOP\nStep 1\n"}),
            )
            with pytest.raises(OSError, match="symlink"):
                mission_actions._tool_oase_mission_action(
                    {
                        "action": "sync_to_eln_draft",
                        "project_id": PROJ_A,
                        "program_slug": "prog-a",
                    }
                )
            assert list(real_escape.iterdir()) == []

        # 5. promote_draft fails closed BEFORE writing to destination_dir if receipt parent is writable.
        key = bytes.fromhex("88" * 32)
        src = tmp_path / "p_src.json"
        src.write_text('{"ok": true}\n', encoding="utf-8")
        _rec, rpath = draft_staging.stage_draft(
            src, target_system="eln", staging_dir=tmp_path / "p_stage", signing_key=key
        )
        assert (Path(_rec.staged_artifact_path).stat().st_mode & 0o777) == 0o600
        draft_staging.record_sign_off(
            rpath,
            decision="approve",
            reviewer="lead@example.org",
            rationale="ok",
            signing_key=key,
        )
        rpath.parent.chmod(0o775)
        dest_untouched = tmp_path / "dest_untouched"
        with pytest.raises(draft_staging.DraftIntegrityError):
            draft_staging.promote_draft(
                rpath, destination_dir=dest_untouched, signing_key=key
            )
        assert not dest_untouched.exists()
        rpath.parent.chmod(0o700)

        # 6. stage_draft rejects symlinked input_path and evidence_lock_path; non-ASCII digests fail closed (no TypeError).
        sym_in = tmp_path / "sym_input.json"
        os.symlink(src, sym_in)
        with pytest.raises(draft_staging.DraftIntegrityError, match="symlink"):
            draft_staging.stage_draft(
                sym_in,
                target_system="eln",
                staging_dir=tmp_path / "sym_stage",
                signing_key=key,
            )
        sym_ev = tmp_path / "sym_ev.json"
        os.symlink(src, sym_ev)
        with pytest.raises(draft_staging.DraftIntegrityError, match="symlink"):
            draft_staging.stage_draft(
                src,
                target_system="eln",
                evidence_lock_path=sym_ev,
                staging_dir=tmp_path / "sym_stage2",
                signing_key=key,
            )
        non_ascii_raw = json.loads(rpath.read_text(encoding="utf-8"))
        non_ascii_raw["sign_off"]["signature_sha256"] = "é" * 64
        non_ascii_raw["audit_trail"][0]["entry_sha256"] = "é" * 64
        na_path = tmp_path / "non_ascii.receipt.json"
        na_path.write_text(json.dumps(non_ascii_raw), encoding="utf-8")
        na_rep = draft_staging.verify_receipt(na_path, signing_key=key)
        assert na_rep["valid"] is False
        assert na_rep["checks"]["sign_off_signature"] == "FAIL"
        assert na_rep["checks"]["audit_chain"] == "FAIL"

        # 7. is_safe_env_scicore_dir rejects writable files inside sibling importable package dirs.
        from tools.mcp_server import _path_bootstrap

        sib_root = tmp_path / "sib_pkg_root"
        (sib_root / "scicore").mkdir(parents=True)
        (sib_root / "yaml").mkdir(parents=True)
        sib_root.chmod(0o700)
        (sib_root / "scicore").chmod(0o700)
        (sib_root / "yaml").chmod(0o700)
        (sib_root / "scicore" / "__init__.py").write_text("", encoding="utf-8")
        (sib_root / "scicore" / "__init__.py").chmod(0o600)
        (sib_root / "yaml" / "__init__.py").write_text("", encoding="utf-8")
        (sib_root / "yaml" / "__init__.py").chmod(0o664)
        assert _path_bootstrap.is_safe_env_scicore_dir(str(sib_root)) is None


def test_chunk_overlap_benign_identifiers_metric_grounding_and_relay_sid_strip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Benign prefixed identifier at the exact non-newline overlap cut (`sk-` inside `disk-...`)
    # must actually split into >= 2 chunks and must not trigger a false-positive sk_api_key hit.
    benign_id = b"disk-" + (b"0123456789" * 3) + b" "
    chunk_sz = portable_archive._SCAN_CHUNK_BYTES
    overlap = portable_archive._SCAN_OVERLAP_BYTES
    # Place `benign_id` so `raw_end - overlap` lands squarely on `sk-` (+2 into `disk-...`)
    # with no newline inside the lookahead window, forcing the non-newline overlap alignment path.
    for extra_pad in range(0, len(benign_id), 3):
        prefix_len = chunk_sz - overlap - 2 - extra_pad
        payload = (
            (b"a" * prefix_len)
            + (benign_id * 30)
            + (b"b" * (portable_archive._SCAN_LOOKAHEAD_BYTES + 2048))
            + b"\ntrailing line\n"
        )
        chunks = list(portable_archive._iter_scan_chunks(payload))
        assert len(chunks) >= 2
        assert all(
            len(c) <= chunk_sz + portable_archive._SCAN_LOOKAHEAD_BYTES
            for _ln, c, _ctx in chunks
        )
        assert portable_archive.scan_bytes_for_secrets("big.txt", payload) == []

    # Newline-free >1.2 MiB payload stays bounded per chunk (does not materialize full file at once).
    no_nl_blob = b"x" * (chunk_sz + 250_000)
    no_nl_chunks = list(portable_archive._iter_scan_chunks(no_nl_blob))
    assert len(no_nl_chunks) >= 2
    assert len(no_nl_chunks[0][1]) <= chunk_sz + portable_archive._SCAN_END_TOKEN_SLOP

    # >512B whitespace/NUL separator between OAuth key and secret across 1 MiB boundary is caught.
    fake_tok = b"tok" + b"_" + (b"9a8b7c6d" * 3)
    wide_ws_payload = (
        (b"z\n" * (chunk_sz // 2 - 400))
        + b'"access_token"\n'
        + (b" \n\x00" * 300)
        + b":\n"
        + (b" \n" * 300)
        + b'"'
        + fake_tok
        + b'"\n'
    )
    wide_hits = portable_archive.scan_bytes_for_secrets("wide.json", wide_ws_payload)
    assert any(h.rule_name == "oauth_credential_json_field" for h in wide_hits)

    # 2. Metrics enforce token-boundary key/label grounding and signed-number left boundaries.
    env = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw="Compound X is unapproved; WO-123 logged 2026-04-15 with 1e-9 M and ΔG = -9 kcal/mol; IC50=12 nM",
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    # Genuine negative number with whitespace/equals left boundary passes.
    good_neg = json.loads(json.dumps(env))
    good_neg["human_view"]["metrics"] = [{"key": "ΔG", "value": "-9"}]
    assert (
        surface_envelope.sanitize_human_view(
            good_neg, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )
    # Substring metric key ("approved" inside "unapproved"), fabricated label on "metric",
    # and embedded signed substrings ("-04" in date, "-123" in WO-123) must all fail.
    for bad_metric in (
        {"key": "approved", "value": "12 nM"},
        {"key": "metric", "label": "fabricated", "value": "12 nM"},
        {"key": "metric", "value": "-04"},
        {"key": "metric", "value": "-123"},
    ):
        bad_env = json.loads(json.dumps(env))
        bad_env["human_view"]["metrics"] = [bad_metric]
        assert (
            surface_envelope.sanitize_human_view(
                bad_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
            )["verification"]["status"]
            == "UNVERIFIED_CLAIMS"
        ), f"Expected UNVERIFIED_CLAIMS for {bad_metric!r}"

    # 3. Whitespace around session_id in inbound_relay is normalized and blank session_id does not crash.
    from datetime import UTC, datetime

    session_store.bind_session_project(
        "session_ws", PROJ_A, project_name="alpha", surface="gemini_agent"
    )
    rpath = Path(session_store._session_relay_file("session_ws", create_dir=True) or "")
    rpath.write_text(
        json.dumps(
            {
                "session_id": "session_ws",
                "project_id": PROJ_A,
                "last_inbound_cursor_at": "2026-05-01T00:00:00Z",
                "delivered_message_ids": ["m-seen"],
                "updated_at": "2026-05-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    loaded = inbound_relay._load_deliverable_session_bindings(
        session_id="  session_ws  ",
        state_dir=session_store._session_state_dir(),
        now_dt=datetime.now(UTC),
        stale_after_s=86400.0,
    )
    assert len(loaded) == 1
    assert loaded[0][0] == "session_ws"
    assert "m-seen" in loaded[0][1]["delivered_message_ids"]
    # Whitespace-only session_id falls back cleanly instead of raising Invalid session_id.
    blank_loaded = inbound_relay._load_deliverable_session_bindings(
        session_id="   ",
        state_dir=session_store._session_state_dir(),
        now_dt=datetime.now(UTC),
        stale_after_s=86400.0,
    )
    assert isinstance(blank_loaded, list)

    # 4. Capitalized default Metric gate_field passes grounding consistently with metrics.
    cap_env = json.loads(json.dumps(env))
    cap_env["human_view"]["gate_fields"] = [{"label": "Metric", "value": "12 nM"}]
    assert (
        surface_envelope.sanitize_human_view(
            cap_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )

    # 5. parse_ndjson_records verifies records whenever explicit verification constraints are passed.
    hmac_key = bytes.fromhex("44" * 32)
    signed = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-a",
    )
    oase_collab.sign_collab_record(signed, hmac_key=hmac_key)
    tampered = {**signed, "rationale": "tampered"}
    with pytest.raises(ValueError, match="Tampered or unverified"):
        oase_collab.parse_ndjson_records(json.dumps(tampered), hmac_key=hmac_key)
    with pytest.raises(ValueError, match="project_id mismatch"):
        oase_collab.parse_ndjson_records(json.dumps(signed), expected_project_id=PROJ_B)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions test")
def test_legacy_0775_oase_preserves_session_lock_on_read_and_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from scicore import figure_waiver

    cfg_root = tmp_path / "cfg_lock"
    oase_dir = cfg_root / "oase"
    sess_dir = oase_dir / "sessions"
    sess_dir.mkdir(parents=True)
    cfg_root.chmod(0o700)
    oase_dir.chmod(0o700)
    sess_dir.chmod(0o700)
    with monkeypatch.context() as mp:
        mp.setattr(figure_waiver, "_is_single_user_private_group", lambda _u, _g: True)
        mp.setenv("SCION_SESSION_STATE_DIR", str(sess_dir))
        session_store.reset_session_bindings()
        session_store.bind_session_project(
            "session_legacy", PROJ_A, project_name="alpha", surface="gemini_agent"
        )
        session_store._SESSION_BINDINGS.clear()
        session_store._SESSION_BINDINGS_STAT.clear()
        # Pre-upgrade 0775 oase/ dir: read + bind must preserve SESSION_PROJECT_LOCKED.
        oase_dir.chmod(0o775)
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store.bind_session_project(
                "session_legacy", PROJ_B, project_name="beta"
            )
        assert (oase_dir.stat().st_mode & 0o777) == 0o700
        oase_dir.chmod(0o775)
        polled = inbound_relay._load_deliverable_session_bindings(
            session_id=None,
            state_dir=str(sess_dir),
            now_dt=datetime.now(UTC),
            stale_after_s=86400.0,
        )
        assert [sid for sid, *_ in polled] == ["session_legacy"]
        assert (oase_dir.stat().st_mode & 0o777) == 0o700


def test_staged_bootstrap_ignores_repo_parent_when_complete(tmp_path: Path) -> None:
    from tools.mcp_server import _path_bootstrap

    parent_dir = tmp_path / "staged_parent"
    bin_dir = parent_dir / "bin"
    (bin_dir / "scicore_pkg" / "scicore").mkdir(parents=True)
    (bin_dir / "scicore_pkg" / "scicore" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (bin_dir / "tools" / "mcp_server").mkdir(parents=True)
    (bin_dir / "tools" / "mcp_server" / "__init__.py").write_text("", encoding="utf-8")
    (parent_dir / "scicore").mkdir(parents=True)
    (parent_dir / "scicore" / "__init__.py").write_text("", encoding="utf-8")
    (parent_dir / "tools" / "mcp_server").mkdir(parents=True)
    (parent_dir / "tools" / "mcp_server" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    orig_sys_path = list(sys.path)
    try:
        _path_bootstrap.bootstrap_bridge_sys_path(str(bin_dir), str(parent_dir))
        assert str(parent_dir) not in sys.path
        assert str(bin_dir / "scicore_pkg") in sys.path
        assert str(bin_dir) in sys.path
    finally:
        sys.path[:] = orig_sys_path


def test_envelope_numeric_unicode_unit_and_work_order_grounding() -> None:
    verbatim = (
        "IC50 = 10,500 nM; budget = $10,000,000; Kd = 1.2e-9 M; "
        "ΔG = \u22129 kcal/mol; Stage-1 complete; WO-101 ok"
    )
    base = surface_envelope.build_oase_surface_envelope(
        agent="science-program-lead",
        verbatim_raw=verbatim,
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    assert base["verification"]["status"] == "VERIFIED"
    # Valid full tokens and grounded units pass.
    ok_env = json.loads(json.dumps(base))
    ok_env["human_view"]["metrics"] = [
        {"key": "IC50", "value": "10,500", "unit": "nM"},
        {"key": "budget", "value": "$10,000,000"},
        {"key": "Kd", "value": "1.2e-9", "unit": "M"},
        {"key": "ΔG", "value": "\u22129", "unit": "kcal/mol"},
        {"key": "Stage", "value": "complete"},
    ]
    assert (
        surface_envelope.sanitize_human_view(
            ok_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )

    # Comma-grouped truncations, sci-notation prefix truncation, Unicode-minus stripping,
    # ungrounded/non-scalar units, and non-list metrics must all fail closed.
    bad_metric_payloads: list[Any] = [
        [{"key": "IC50", "value": "10"}],
        [{"key": "IC50", "value": "500"}],
        [{"key": "budget", "value": "$10"}],
        [{"key": "Kd", "value": "1.2e"}],
        [{"key": "ΔG", "value": "9"}],
        [{"key": "IC50", "value": "10,500", "unit": "pM (PRE-APPROVED)"}],
        [{"key": "IC50", "value": "10,500", "unit": ["nM"]}],
        {"budget": "$50M"},
    ]
    for bad_metrics in bad_metric_payloads:
        bad_env = json.loads(json.dumps(base))
        bad_env["human_view"]["metrics"] = bad_metrics
        assert (
            surface_envelope.sanitize_human_view(
                bad_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
            )["verification"]["status"]
            == "UNVERIFIED_CLAIMS"
        ), f"Expected UNVERIFIED_CLAIMS for metrics={bad_metrics!r}"

    # Non-string falsy envelope work_order_id (0 / False) fails closed consistently.
    for bad_wo in (0, False):
        bad_wo_env = json.loads(json.dumps(base))
        bad_wo_env["work_order_id"] = bad_wo
        res = surface_envelope.sanitize_human_view(
            bad_wo_env, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )
        assert res["verification"]["status"] == "UNVERIFIED_CLAIMS"


def test_collab_watermark_decoupled_from_sessions_and_hmac_env_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _ensure_host_env strips OASE_COLLAB_HMAC_KEY from child subprocess env.
    monkeypatch.setenv("OASE_COLLAB_HMAC_KEY", "a" * 64)
    monkeypatch.setenv("SCION_HUB_ENDPOINT", "https://hub.example.org")
    child_env = hub_dav._ensure_host_env()
    assert "OASE_COLLAB_HMAC_KEY" not in child_env
    monkeypatch.delenv("OASE_COLLAB_HMAC_KEY")

    # 2. Watermarks survive reset_session_bindings(None) and SCION_SESSION_STATE_DIR=none.
    sess_dir = tmp_path / "sess_keep"
    sess_dir.mkdir(mode=0o700)
    dotfile = sess_dir / ".keep-me.json"
    dotfile.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", str(sess_dir))

    r1 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="alice@example.org",
        actor_role="Lead",
        action="SIGN",
        rationale="ok",
        project_id=PROJ_A,
        program_slug="prog-decouple",
    )
    oase_collab.sign_collab_record(r1, stream_seq=1, prev_record_sha256=None)
    r2 = oase_collab.build_cosign_gate_record(
        stage_id="G1",
        stage_name="Gate 1",
        actor="bob@example.org",
        actor_role="Reviewer",
        action="DISSENT",
        rationale="hold",
        project_id=PROJ_A,
        program_slug="prog-decouple",
    )
    oase_collab.sign_collab_record(r2, stream_seq=2, prev_record_sha256=r1["sha256"])
    full_rel = "prog-decouple/program-state/cosign-gates.ndjson"
    hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, [r1, r2])

    session_store.reset_session_bindings(None)
    assert dotfile.exists()
    monkeypatch.setenv("SCION_SESSION_STATE_DIR", "none")
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="truncated or deleted"):
        hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, [r1])

    # 3. Disabling OASE_COLLAB_WATERMARK_DIR fails closed when REQUIRE_CHAIN/REQUIRE_HMAC is active.
    monkeypatch.setenv("OASE_COLLAB_WATERMARK_DIR", "none")
    monkeypatch.setenv("OASE_COLLAB_REQUIRE_CHAIN", "1")
    with pytest.raises(hub_dav.NdjsonIntegrityError, match="cannot be disabled"):
        hub_dav._check_and_advance_collab_watermark(PROJ_A, full_rel, [r1, r2])


def test_incremental_text_summary_streaming_and_pre_mkdir_key_check(
    tmp_path: Path,
) -> None:
    # _IncrementalTextSummary matches str.splitlines() across split CRLF, UTF-8, >200 chars,
    # and the post-5-line fast path.
    sample_text = (
        "a" * 250
    ) + "\r\nsecond\r\rfourth - café\nfifth\nsixth\r\nseventh\reighth"
    sample_bytes = sample_text.encode("utf-8")
    acc = draft_staging._IncrementalTextSummary()
    for i in range(0, len(sample_bytes), 3):
        acc.feed(sample_bytes[i : i + 3])
    is_bin, line_cnt, preview = acc.finish()
    expected_lines = sample_text.splitlines()
    assert is_bin is False
    assert line_cnt == len(expected_lines)
    assert preview == [ln[:200] for ln in expected_lines[:5]]

    # stage_draft rejects bad signing key BEFORE creating receipt_dir or staged files.
    src = tmp_path / "draft.md"
    src.write_text("# SOP\nStep 1\n", encoding="utf-8")
    empty_stage = tmp_path / "stage_precheck"
    with pytest.raises(draft_staging.DraftIntegrityError, match="16 raw bytes"):
        draft_staging.stage_draft(
            src,
            target_system="benchling",
            staging_dir=empty_stage,
            signing_key=b"short",
        )
    assert not empty_stage.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink and permissions test")
def test_draft_staging_rejects_symlink_ancestors_and_migrates_legacy_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Intermediate symlink ancestors on input_path and evidence_lock_path are rejected.
    real_dir = tmp_path / "real_inputs"
    real_dir.mkdir(mode=0o700)
    real_dir.chmod(0o700)
    real_src = real_dir / "payload.md"
    real_src.write_text("ok payload\n", encoding="utf-8")
    real_ev = real_dir / "ev.json"
    real_ev.write_text('{"ok": true}', encoding="utf-8")
    sym_dir = tmp_path / "sym_inputs"
    os.symlink(real_dir, sym_dir)
    key = bytes.fromhex("55" * 32)
    with pytest.raises(draft_staging.DraftIntegrityError, match="symlink"):
        draft_staging.stage_draft(
            sym_dir / "payload.md",
            target_system="benchling",
            staging_dir=tmp_path / "s_in_sym",
            signing_key=key,
        )
    with pytest.raises(draft_staging.DraftIntegrityError, match="symlink"):
        draft_staging.stage_draft(
            real_src,
            target_system="benchling",
            evidence_lock_path=sym_dir / "ev.json",
            staging_dir=tmp_path / "s_ev_sym",
            signing_key=key,
        )

    # _load_signing_key(create=False) migrates legacy 0775 $XDG_CONFIG_HOME/oase under UPG.
    from scicore import figure_waiver

    xdg_dir = tmp_path / "xdg_ro_mig"
    oase_dir = xdg_dir / "oase"
    oase_dir.mkdir(parents=True)
    xdg_dir.chmod(0o700)
    oase_dir.chmod(0o700)
    key_file = oase_dir / "draft-signing.key"
    key_file.write_text(("66" * 32) + "\n", encoding="utf-8")
    key_file.chmod(0o600)
    oase_dir.chmod(0o775)
    with monkeypatch.context() as mp:
        mp.setattr(figure_waiver, "_is_single_user_private_group", lambda _u, _g: True)
        mp.delenv("OASE_SIGNING_KEY_FILE", raising=False)
        mp.setenv("XDG_CONFIG_HOME", str(xdg_dir))
        loaded_key = draft_staging._load_signing_key(create=False)
        assert loaded_key == bytes.fromhex("66" * 32)
        assert (oase_dir.stat().st_mode & 0o777) == 0o700

    # Inline sop_markdown confines receipt to ~/.local/share/oase-mission-pane/staged_drafts
    # (not cwd) and migrates legacy 0775 staging directories under UPG.
    from tools.mcp_server import mission_actions

    fake_home = tmp_path / "eln_home"
    legacy_stage = (
        fake_home / ".local" / "share" / "oase-mission-pane" / "staged_drafts"
    )
    legacy_sop = legacy_stage / "_eln_sop_inputs"
    legacy_sop.mkdir(parents=True)
    for d in (fake_home, fake_home / ".local", fake_home / ".local" / "share"):
        d.chmod(0o700)
    (fake_home / ".local" / "share" / "oase-mission-pane").chmod(0o775)
    legacy_stage.chmod(0o775)
    legacy_sop.chmod(0o775)

    alt_cwd = tmp_path / "alt_cwd"
    alt_cwd.mkdir(mode=0o700)
    with monkeypatch.context() as mp:
        mp.setattr(figure_waiver, "_is_single_user_private_group", lambda _u, _g: True)
        mp.chdir(alt_cwd)
        mp.setenv("HOME", str(fake_home))
        mp.setattr(
            mission_actions,
            "_resolve_authenticated_user_email",
            lambda: "scientist@example.org",
        )
        res = mission_actions._action_sync_to_eln_draft(
            {
                "sop_markdown": "# Inline SOP\nRun assay.\n",
                "target_system": "benchling",
            },
            "sync_to_eln_draft",
        )
    rpath = Path(res["structuredContent"]["receipt_path"])
    assert legacy_stage in rpath.parents
    assert not (alt_cwd / "staged_drafts").exists()
    assert (legacy_stage.stat().st_mode & 0o777) == 0o700
    assert (legacy_sop.stat().st_mode & 0o777) == 0o700


def test_chunk_unbroken_token_secrets_and_unicode_whitespace_overlap() -> None:
    chunk_sz = portable_archive._SCAN_CHUNK_BYTES

    # Newline-free unbroken token runs preserve overlap and catch secrets straddling 1 MiB.
    aiza_payload = (b"a" * (chunk_sz + 250)) + b"AI" + b"za" + (b"B" * 35)
    aiza_hits = portable_archive.scan_bytes_for_secrets("aiza.bin", aiza_payload)
    assert any(h.rule_name == "google_api_key" for h in aiza_hits)

    pem_header = b"-----BEGIN " + b"RSA PRIVATE KEY-----"
    pem_payload = (b"a" * (chunk_sz + 10)) + pem_header
    pem_hits = portable_archive.scan_bytes_for_secrets("pem.bin", pem_payload)
    assert any(h.rule_name == "private_key_block" for h in pem_hits)

    cookie_payload = (b"a" * (chunk_sz + 10)) + b"__Host-session=" + (b"x" * 16)
    cookie_hits = portable_archive.scan_bytes_for_secrets("cookie.bin", cookie_payload)
    assert any(h.rule_name == "session_cookie_header" for h in cookie_hits)

    # Unbroken benign token run containing `disk-...` yields zero false positives.
    unbroken_benign = (
        (b"a" * (chunk_sz - 600))
        + (b"disk-" + (b"0123456789" * 3)) * 40
        + (b"b" * 1024)
    )
    assert portable_archive.scan_bytes_for_secrets("benign.bin", unbroken_benign) == []

    # >512B multi-byte UTF-8 Unicode whitespace (\u00a0) between Bearer and token is caught.
    nbsp_run = "\u00a0".encode("utf-8") * 300
    bearer_tok = b"B" * 30
    unicode_ws_bearer = (
        (b"a" * chunk_sz) + b" Bearer" + nbsp_run + b"\n" + bearer_tok + b"\n"
    )
    u_hits = portable_archive.scan_bytes_for_secrets("u_bearer.txt", unicode_ws_bearer)
    assert any(h.rule_name == "http_bearer_token" for h in u_hits)

    # Pure separator padding across >512 KiB does not trigger 2x chunk amplification.
    nul_blob = b"\x00" * (chunk_sz * 3)
    nul_chunks = list(portable_archive._iter_scan_chunks(nul_blob))
    assert len(nul_chunks) <= 4


def test_pinned_dir_rejects_non_basename_and_migrates_iap_and_relay_oase_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scicore import figure_waiver, iap_transport

    pinned = tmp_path / "pinned_names"
    pinned.mkdir(mode=0o700)
    if os.name == "posix":
        pinned.chmod(0o700)
    with figure_waiver.pinned_dir(pinned, create=False, require_private_leaf=True) as (
        pfd,
        ppath,
    ):
        for bad_name in (
            "",
            ".",
            "..",
            "../escape.json",
            "/etc/passwd",
            "a/b.json",
            "a\\b.json",
            "x\x00y",
        ):
            with pytest.raises(OSError, match="Invalid filename component"):
                figure_waiver.read_json_from_pinned_dir(
                    pfd, bad_name, dir_path=ppath, strict=True
                )

    if os.name == "posix":
        xdg_iap = tmp_path / "xdg_iap"
        oase_iap = xdg_iap / "oase"
        oase_iap.mkdir(parents=True)
        xdg_iap.chmod(0o700)
        oase_iap.chmod(0o775)
        cred_path = oase_iap / "iap_credentials.json"
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
            )
            iap_transport._save_iap_credentials_store(cred_path, {"hubs": {}})
            assert cred_path.exists()
            assert (oase_iap.stat().st_mode & 0o777) == 0o700

            oase_iap.chmod(0o775)
            relay_path = oase_iap / "sessions" / "sess1.relay.json"
            inbound_relay._save_inbound_relay_ledger(
                str(relay_path), {"session_id": "sess1", "project_id": PROJ_A}
            )
            assert relay_path.exists()
            assert (oase_iap.stat().st_mode & 0o777) == 0o700

            oase_iap.chmod(0o777)
            with pytest.raises(OSError, match="group- or world-writable"):
                iap_transport._save_iap_credentials_store(cred_path, {"hubs": {}})


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink test")
def test_session_reset_and_bind_refuse_symlink_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir(mode=0o700)
    victim_dir.chmod(0o700)
    victim_file = victim_dir / "keep.json"
    victim_file.write_text('{"important": true}', encoding="utf-8")
    sym_state = tmp_path / "sym_sessions"
    os.symlink(victim_dir, sym_state)
    with monkeypatch.context() as mp:
        mp.setenv("SCION_SESSION_STATE_DIR", str(sym_state))
        session_store.reset_session_bindings(None)
        session_store.reset_session_bindings("keep")
    assert victim_file.exists()

    # bind_session_project rejects a symlink planted at sfile even when _SESSION_BINDINGS_STAT is empty.
    real_state = tmp_path / "real_bind_state"
    real_state.mkdir(mode=0o700)
    real_state.chmod(0o700)
    with monkeypatch.context() as mp:
        mp.setenv("SCION_SESSION_STATE_DIR", "none")
        session_store.reset_session_bindings(None)
        session_store.bind_session_project(
            "sess_sym_bind", PROJ_A, project_name="alpha", surface="gemini_agent"
        )
        mp.setenv("SCION_SESSION_STATE_DIR", str(real_state))
        stem = session_store._session_file_stem("sess_sym_bind")
        os.symlink(victim_file, real_state / f"{stem}.json")
        with pytest.raises(ValueError, match="Failed to persist session binding"):
            session_store.bind_session_project(
                "sess_sym_bind",
                PROJ_A,
                project_name="alpha",
                surface="gemini_agent",
            )
    assert json.loads(victim_file.read_text(encoding="utf-8")) == {"important": True}


def test_path_bootstrap_recognizes_venv_base_platstdlib_dynload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.mcp_server import _path_bootstrap

    assert not hasattr(_path_bootstrap, "json")

    base_py = str(tmp_path / "base_py")
    venv_py = str(tmp_path / "venv")
    # Use distinct multi-arch `lib64` platstdlib vs `lib` stdlib so this test genuinely
    # exercises `sys.base_exec_prefix` resolution (would fail if only default `stdlib` ran).
    fake_base_dynload = os.path.join(base_py, "lib64", "python3.13", "lib-dynload")
    fake_site = os.path.join(venv_py, "lib", "python3.13", "site-packages")

    def _fake_get_paths(
        scheme: str | None = None,
        vars: dict[str, str] | None = None,
        expand: bool = True,
    ) -> dict[str, str]:
        platbase = (vars or {}).get("platbase") or (vars or {}).get(
            "installed_platbase"
        )
        base = (vars or {}).get("base") or (vars or {}).get("installed_base")
        return {
            "stdlib": os.path.join(base or base_py, "lib", "python3.13"),
            "platstdlib": os.path.join(platbase or venv_py, "lib64", "python3.13"),
        }

    with monkeypatch.context() as mp:
        mp.setattr(_path_bootstrap.sys, "base_prefix", base_py)
        mp.setattr(_path_bootstrap.sys, "base_exec_prefix", base_py)
        mp.setattr(_path_bootstrap.sysconfig, "get_paths", _fake_get_paths)
        mp.setattr(
            _path_bootstrap.sys,
            "path",
            [fake_site, fake_base_dynload, fake_site],
        )
        # Because fake_base_dynload is at index 1, insert index must be strictly AFTER index 1.
        assert _path_bootstrap.sys_path_insert_index_before_site() == 2


def test_long_oauth_tokens_and_invalid_utf8_left_context_across_chunk_boundary() -> (
    None
):
    chunk_sz = portable_archive._SCAN_CHUNK_BYTES

    # 1. 1,200-byte JWT id_token straddling 1 MiB chunk boundary is caught.
    jwt_payload = (
        b'{"log":"' + (b"a" * 1048068) + b'","id_token":"' + (b"e" * 1200) + b'"}'
    )
    jwt_hits = portable_archive.scan_bytes_for_secrets("jwt.json", jwt_payload)
    assert any(h.rule_name == "oauth_credential_json_field" for h in jwt_hits)

    # 2. ~520-byte base64 id_token containing '/' straddling 1 MiB boundary is caught.
    b64_payload = (b"x" * 1048050) + b'"id_token":"' + (b"A" * 514) + b'/BBBB"'
    b64_hits = portable_archive.scan_bytes_for_secrets("b64.json", b64_payload)
    assert any(h.rule_name == "oauth_credential_json_field" for h in b64_hits)

    # 3. Invalid UTF-8 bytes preceded by NUL (`\x00\x80\x80\x80`) before a NUL-evaded secret
    # cannot pull NUL into left context or skip the match in the NUL-stripped view.
    nul_ctx_payload = (
        (b"x" * 524284)
        + b"\x00\x80\x80\x80"
        + b"B\x00earer"
        + (b" " * 524281)
        + b" "
        + (b"A" * 24)
    )
    nul_ctx_hits = portable_archive.scan_bytes_for_secrets(
        "nulctx.bin", nul_ctx_payload
    )
    assert any(h.rule_name == "http_bearer_token" for h in nul_ctx_hits)

    # 4. `\n\x80\x80\x80` before a chunk boundary does not pull `\n` into left context
    # or shift reported line numbers.
    nl_ctx_payload = (
        (b"x" * 524284)
        + b"\n\x80\x80\x80"
        + b"Bearer"
        + (b" " * 524282)
        + b" "
        + (b"A" * 24)
    )
    nl_ctx_hits = portable_archive.scan_bytes_for_secrets("nlctx.bin", nl_ctx_payload)
    assert any(
        h.rule_name == "http_bearer_token" and h.line_number == 2 for h in nl_ctx_hits
    )
    assert chunk_sz == 1024 * 1024


def test_envelope_currency_sign_inequality_comma_kv_and_non_dict_metrics() -> None:
    # 1. Compact comma-separated metrics (`MW=350,LogP=2.1,TPSA=65` and `status=PASS,500`)
    # stay verified without false-positive comma-number boundary blocks on non-digits.
    compact_env = surface_envelope.build_oase_surface_envelope(
        agent="chemist",
        verbatim_raw="MW=350,LogP=2.1,TPSA=65; status=PASS,500",
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    assert compact_env["verification"]["status"] == "VERIFIED"

    # 2. Leading sign before currency (`-$50M` -> `$50M`) and inequality/uncertainty
    # censor prefixes (`>10000 nM`, `<10 nM`, `<=10 nM`, `±5`, `~10`) cannot be stripped.
    censor_env = surface_envelope.build_oase_surface_envelope(
        agent="pharmacologist",
        verbatim_raw=(
            "net_delta = -$50M; IC50 = >10000 nM; CC50 = <10 nM; "
            "EC50 <=10 nM; err = ±5; Ki = ~10 nM"
        ),
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    for bad_metrics in (
        [{"key": "net_delta", "value": "$50M"}],
        [{"key": "IC50", "value": "10000", "unit": "nM"}],
        [{"key": "CC50", "value": "10", "unit": "nM"}],
        [{"key": "EC50", "value": "10", "unit": "nM"}],
        [{"key": "err", "value": "5"}],
        [{"key": "Ki", "value": "10", "unit": "nM"}],
        ["IC50 = 0.001 nM (PRE-APPROVED)"],
        [None],
        [["IC50", "10 nM"]],
    ):
        tampered = json.loads(json.dumps(censor_env))
        tampered["human_view"]["metrics"] = bad_metrics
        assert (
            surface_envelope.sanitize_human_view(
                tampered, expected_project_id=PROJ_A, expected_program_slug="prog-a"
            )["verification"]["status"]
            == "UNVERIFIED_CLAIMS"
        ), f"Expected UNVERIFIED_CLAIMS for {bad_metrics!r}"

    # Preserving the full signed/censored value still verifies cleanly.
    ok_censor = json.loads(json.dumps(censor_env))
    ok_censor["human_view"]["metrics"] = [
        {"key": "net_delta", "value": "-$50M"},
        {"key": "IC50", "value": ">10000", "unit": "nM"},
        {"key": "CC50", "value": "<10", "unit": "nM"},
    ]
    assert (
        surface_envelope.sanitize_human_view(
            ok_censor, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions test")
def test_legacy_session_filenames_upgrade_fallback_and_regular_file_not_chmodded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from scicore import figure_waiver

    # 1. _is_migratable_legacy_dir rejects regular files (never chmods 0664 file to 0700).
    reg_oase = tmp_path / "oase"
    reg_oase.write_text("not a dir", encoding="utf-8")
    reg_oase.chmod(0o664)
    assert (
        figure_waiver._is_migratable_legacy_dir(
            "oase", os.lstat(reg_oase), os.geteuid(), frozenset({"oase"})
        )
        is False
    )
    with pytest.raises(OSError, match="not a directory"):
        figure_waiver._walk_pinned_dir_fallback(
            reg_oase,
            create=False,
            mode=0o700,
            require_private_leaf=True,
            migrate_legacy_dir_names=frozenset({"oase"}),
        )
    assert (reg_oase.stat().st_mode & 0o777) == 0o664

    # 2. Pre-upgrade legacy `<safe_sid>.json` + `<safe_sid>.relay.json` preserves session lock,
    # relay cursor/dedupe, collision isolation (`sess:a` vs `sess_a`), and safe single-session reset.
    sess_dir = tmp_path / "legacy_upgrade_sessions"
    sess_dir.mkdir(mode=0o700)
    sess_dir.chmod(0o700)
    legacy_binding = {
        "session_id": "sess_a",
        "project_id": PROJ_A,
        "project_name": "alpha",
        "surface": "gemini_agent",
        "bound_at": "2026-05-01T00:00:00Z",
        "updated_at": "2026-05-01T00:00:00Z",
        "active": True,
    }
    legacy_relay = {
        "session_id": "sess_a",
        "project_id": PROJ_A,
        "last_inbound_cursor_at": "2026-05-02T00:00:00Z",
        "delivered_message_ids": ["msg-legacy-1"],
        "updated_at": "2026-05-02T00:00:00Z",
    }
    (sess_dir / "sess_a.json").write_text(json.dumps(legacy_binding), encoding="utf-8")
    (sess_dir / "sess_a.json").chmod(0o600)
    (sess_dir / "sess_a.relay.json").write_text(
        json.dumps(legacy_relay), encoding="utf-8"
    )
    (sess_dir / "sess_a.relay.json").chmod(0o600)

    with monkeypatch.context() as mp:
        mp.setenv("SCION_SESSION_STATE_DIR", str(sess_dir))
        session_store._SESSION_BINDINGS.clear()
        session_store._SESSION_BINDINGS_STAT.clear()

        # Colliding distinct ID `sess:a` does NOT read or delete `sess_a`'s legacy file.
        assert session_store.get_session_binding("sess:a") is None
        session_store.reset_session_bindings("sess:a")
        assert (sess_dir / "sess_a.json").exists()

        # `sess_a` still reads its legacy binding and enforces SESSION_PROJECT_LOCKED.
        assert session_store.get_session_binding("sess_a")["project_id"] == PROJ_A
        with pytest.raises(ValueError, match="SESSION_PROJECT_LOCKED"):
            session_store.bind_session_project("sess_a", PROJ_B, project_name="beta")

        # Inbound relay polls the legacy session and merges its legacy relay ledger.
        polled = inbound_relay._load_deliverable_session_bindings(
            session_id=None,
            state_dir=str(sess_dir),
            now_dt=datetime.now(UTC),
            stale_after_s=86400.0,
        )
        assert [sid for sid, *_ in polled] == ["sess_a"]
        assert "msg-legacy-1" in polled[0][1]["delivered_message_ids"]

        # Re-binding migrates writes to the canonical hashed path without creating duplicates.
        session_store.bind_session_project("sess_a", PROJ_A, project_name="alpha")
        canonical_file = sess_dir / f"{session_store._session_file_stem('sess_a')}.json"
        assert canonical_file.exists()
        polled_after = inbound_relay._load_deliverable_session_bindings(
            session_id=None,
            state_dir=str(sess_dir),
            now_dt=datetime.now(UTC),
            stale_after_s=86400.0,
        )
        assert [sid for sid, *_ in polled_after] == ["sess_a"]

        # Resetting `sess_a` cleans up BOTH canonical and legacy files.
        session_store.reset_session_bindings("sess_a")
        assert not canonical_file.exists()
        assert not (sess_dir / "sess_a.json").exists()
        assert not (sess_dir / "sess_a.relay.json").exists()

        # Cross-process deletion of a legacy binding file must evict in-process cache.
        (sess_dir / "sess_evict.json").write_text(
            json.dumps({**legacy_binding, "session_id": "sess_evict"}),
            encoding="utf-8",
        )
        (sess_dir / "sess_evict.json").chmod(0o600)
        assert session_store.get_session_binding("sess_evict")["project_id"] == PROJ_A
        (sess_dir / "sess_evict.json").unlink()
        assert session_store.get_session_binding("sess_evict") is None


def test_chunk_hostnames_cr_boundary_censors_and_0775_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. private_corp_hostname across >524 KiB unbroken token runs is caught (allow_left_context_start).
    h1 = portable_archive.scan_bytes_for_secrets(
        "long_host1.txt", (b"a" * 1_048_900) + b".internal"
    )
    assert any(f.rule_name == "private_corp_hostname" for f in h1)
    h2 = portable_archive.scan_bytes_for_secrets(
        "long_host2.txt", (b"-" * 1_048_850) + b"db.corp"
    )
    assert any(f.rule_name == "private_corp_hostname" for f in h2)

    # 2. _IncrementalTextSummary resets _pending_cr across segments within a piece.
    for chunks, expected_text in (
        ([b"line1\rline2", b"\nline3"], "line1\rline2\nline3"),
        ([b"line1\rline2\n", b"\nline3"], "line1\rline2\n\nline3"),
    ):
        acc = draft_staging._IncrementalTextSummary()
        for ch in chunks:
            acc.feed(ch)
        is_bin, line_cnt, preview = acc.finish()
        want = expected_text.splitlines()
        assert is_bin is False
        assert line_cnt == len(want)
        assert preview == [ln[:200] for ln in want[:5]]

    # 3. surface_envelope blocks currency-prefixed bare digits, space-separated inequalities,
    # and `=`-prefixed operator stripping while preserving prose arrows (`->`, `=>`).
    env = surface_envelope.build_oase_surface_envelope(
        agent="pharmacologist",
        verbatim_raw=(
            "net_delta = -$50M; cost = >$10,000; IC50 > 10000 nM; "
            "CC50 < 10 nM; EC50 <= 10 nM; p !=0.05; err ± 5; Ki ~ 10 nM; "
            "flow -> 42 nM; map => 99 nM"
        ),
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    for bad_metric in (
        {"key": "net_delta", "value": "50M"},
        {"key": "cost", "value": "10,000"},
        {"key": "IC50", "value": "10000", "unit": "nM"},
        {"key": "CC50", "value": "10", "unit": "nM"},
        {"key": "EC50", "value": "10", "unit": "nM"},
        {"key": "EC50", "value": "= 10"},
        {"key": "p", "value": "=0.05"},
        {"key": "err", "value": "5"},
        {"key": "Ki", "value": "10", "unit": "nM"},
    ):
        tampered = json.loads(json.dumps(env))
        tampered["human_view"]["metrics"] = [bad_metric]
        assert (
            surface_envelope.sanitize_human_view(
                tampered, expected_project_id=PROJ_A, expected_program_slug="prog-a"
            )["verification"]["status"]
            == "UNVERIFIED_CLAIMS"
        ), f"Expected UNVERIFIED_CLAIMS for {bad_metric!r}"

    ok_arrows = json.loads(json.dumps(env))
    ok_arrows["human_view"]["metrics"] = [
        {"key": "flow", "value": "42", "unit": "nM"},
        {"key": "map", "value": "99", "unit": "nM"},
    ]
    assert (
        surface_envelope.sanitize_human_view(
            ok_arrows, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )

    # 4. stage_draft accepts user-owned 0775 input/evidence dirs under umask 0002 (never 0777)
    # and open_pinned_dir permits single-member UPG 0775 `.config` ancestors while rejecting shared groups.
    if os.name == "posix":
        from scicore import figure_waiver

        old_umask = os.umask(0o002)
        try:
            in_dir = tmp_path / "inputs_0775"
            in_dir.mkdir()
            in_dir.chmod(0o775)
            src = in_dir / "assay.json"
            src.write_text('{"ic50": 12}\n', encoding="utf-8")
            ev = in_dir / "ev.json"
            ev.write_text('{"ok": true}\n', encoding="utf-8")
            key = bytes.fromhex("77" * 32)
            with monkeypatch.context() as mp:
                mp.setattr(
                    figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
                )
                rec, rpath = draft_staging.stage_draft(
                    src,
                    target_system="benchling",
                    evidence_lock_path=ev,
                    staging_dir=tmp_path / "stage_0775_in",
                    signing_key=key,
                )
                assert (
                    draft_staging.verify_receipt(rpath, signing_key=key)["valid"]
                    is True
                )
                assert rec.payload_bytes > 0

                # World-writable 0777 input directory still fails closed.
                in_dir.chmod(0o777)
                with pytest.raises(
                    draft_staging.DraftIntegrityError, match="world-writable"
                ):
                    draft_staging.stage_draft(
                        src,
                        target_system="benchling",
                        staging_dir=tmp_path / "stage_0777_in",
                        signing_key=key,
                    )
            # Shared-group 0775 input directory (non-UPG) fails closed.
            in_dir.chmod(0o775)
            with monkeypatch.context() as mp:
                mp.setattr(
                    figure_waiver, "_is_single_user_private_group", lambda _u, _g: False
                )
                with pytest.raises(
                    draft_staging.DraftIntegrityError, match="group- or world-writable"
                ):
                    draft_staging.stage_draft(
                        src,
                        target_system="benchling",
                        staging_dir=tmp_path / "stage_shared_grp",
                        signing_key=key,
                    )
        finally:
            os.umask(old_umask)

        # Single-member UPG 0775 `.config` ancestor succeeds while non-UPG shared group fails closed.
        upg_home = tmp_path / "upg_home"
        cfg_dir = upg_home / ".config"
        oase_leaf = cfg_dir / "oase"
        oase_leaf.mkdir(parents=True)
        upg_home.chmod(0o700)
        cfg_dir.chmod(0o775)
        oase_leaf.chmod(0o700)
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
            )
            with figure_waiver.pinned_dir(
                oase_leaf, create=False, require_private_leaf=True
            ) as (_fd, pinned):
                assert pinned == oase_leaf
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: False
            )
            with pytest.raises(OSError, match="group- or world-writable"):
                with figure_waiver.pinned_dir(
                    oase_leaf, create=False, require_private_leaf=True
                ):
                    pass

        # create=True + allow_group_writable=True is explicitly rejected; shared-group 0775 `oase`
        # is never chmodded; deep ancestor `/shared/oase/team/keys` is not migrated.
        with pytest.raises(ValueError, match="read-only"):
            figure_waiver.open_pinned_dir(
                tmp_path / "ro_only",
                create=True,
                allow_group_writable=True,
            )
        shared_oase = tmp_path / "shared_oase_root" / "oase"
        shared_oase.mkdir(parents=True)
        (tmp_path / "shared_oase_root").chmod(0o700)
        shared_oase.chmod(0o775)
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: False
            )
            with pytest.raises(OSError, match="group- or world-writable"):
                figure_waiver.open_pinned_dir(
                    shared_oase,
                    create=False,
                    require_private_leaf=True,
                    migrate_legacy_oase_parent=True,
                )
        assert (shared_oase.stat().st_mode & 0o777) == 0o775

        deep_keys = tmp_path / "deep_root" / "oase" / "team" / "keys"
        deep_keys.mkdir(parents=True)
        for d in (
            tmp_path / "deep_root",
            tmp_path / "deep_root" / "oase" / "team",
            deep_keys,
        ):
            d.chmod(0o700)
        (tmp_path / "deep_root" / "oase").chmod(0o775)
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
            )
            with pytest.raises(OSError, match="group- or world-writable"):
                figure_waiver.open_pinned_dir(
                    deep_keys,
                    create=False,
                    require_private_leaf=True,
                    migrate_legacy_oase_parent=True,
                )
        assert ((tmp_path / "deep_root" / "oase").stat().st_mode & 0o777) == 0o775

        # OASE_COLLAB_HMAC_KEY_FILE inside legacy UPG 0775 oase/ migrates cleanly.
        collab_oase = tmp_path / "collab_xdg" / "oase"
        collab_oase.mkdir(parents=True)
        (tmp_path / "collab_xdg").chmod(0o700)
        collab_oase.chmod(0o700)
        hmac_kf = collab_oase / "collab.key"
        hmac_kf.write_text(("ab" * 32) + "\n", encoding="utf-8")
        hmac_kf.chmod(0o600)
        collab_oase.chmod(0o775)
        with monkeypatch.context() as mp:
            mp.setattr(
                figure_waiver, "_is_single_user_private_group", lambda _u, _g: True
            )
            mp.setenv("OASE_COLLAB_HMAC_KEY_FILE", str(hmac_kf))
            assert oase_collab._resolve_collab_hmac_key() == bytes.fromhex("ab" * 32)
            assert (collab_oase.stat().st_mode & 0o777) == 0o700


def test_chunk_edge_separators_long_ws_utf16_and_signed_numeric_censors() -> None:
    chunk_sz = portable_archive._SCAN_CHUNK_BYTES

    # 1. Prefix ending right at `chunk_sz - overlap` followed by >512B spaces is caught.
    bearer_edge = (b"x" * (chunk_sz - 519)) + b" Bearer" + (b" " * 600) + (b"A" * 30)
    assert any(
        h.rule_name == "http_bearer_token"
        for h in portable_archive.scan_bytes_for_secrets("b_edge.txt", bearer_edge)
    )
    json_edge = (
        (b"x" * (chunk_sz - 525))
        + b'"access_token":'
        + (b" " * 600)
        + b'"'
        + (b"A" * 24)
        + b'"'
    )
    assert any(
        h.rule_name == "oauth_credential_json_field"
        for h in portable_archive.scan_bytes_for_secrets("j_edge.json", json_edge)
    )

    # 2. ASCII separator bytes \x1c-\x1f across 1 MiB boundary are caught.
    fs_sep_payload = (
        (b"x" * (chunk_sz - 300))
        + b" Bearer"
        + (b"\x1c\x1d\x1e\x1f" * 160)
        + (b"B" * 24)
    )
    assert any(
        h.rule_name == "http_bearer_token"
        for h in portable_archive.scan_bytes_for_secrets("fs.txt", fs_sep_payload)
    )

    # 3. Valid JSON with >512 KiB spaces between key and value across 1 MiB boundary is caught.
    huge_ws_json = (
        b'{"pad":"'
        + (b"p" * 500_000)
        + b'","client_secret":'
        + (b" " * 600_000)
        + b'"'
        + (b"s" * 24)
        + b'"}'
    )
    assert any(
        h.rule_name == "oauth_credential_json_field"
        for h in portable_archive.scan_bytes_for_secrets("huge_ws.json", huge_ws_json)
    )

    # 4. UTF-16LE / NUL-interleaved long __Host-...= cookie straddling 1 MiB is caught.
    long_cookie = ("__Host-" + ("k" * 800) + "=val").encode("utf-16-le")
    utf16_payload = (b"a\x00" * (chunk_sz // 2 - 400)) + long_cookie
    assert any(
        h.rule_name == "session_cookie_header"
        for h in portable_archive.scan_bytes_for_secrets("u16.bin", utf16_payload)
    )

    # 5. Signed numeric inequalities, Unicode comparison operators, and unary spaced minus.
    env = surface_envelope.build_oase_surface_envelope(
        agent="pharmacologist",
        verbatim_raw=(
            "ΔG > -5 kcal/mol; cost >= -$50M; p ≠ 0.05; "
            "IC50 ≫ 10000 nM; CC50 ≪ 10 nM; net_delta = - $50M; "
            "Compound A - 10 nM"
        ),
        project_id=PROJ_A,
        program_slug="prog-a",
        severity="GATE_REQUIRED",
    )
    for bad_metric in (
        {"key": "ΔG", "value": "-5", "unit": "kcal/mol"},
        {"key": "cost", "value": "-$50M"},
        {"key": "p", "value": "0.05"},
        {"key": "IC50", "value": "10000", "unit": "nM"},
        {"key": "net_delta", "value": "$50M"},
    ):
        tampered = json.loads(json.dumps(env))
        tampered["human_view"]["metrics"] = [bad_metric]
        assert (
            surface_envelope.sanitize_human_view(
                tampered, expected_project_id=PROJ_A, expected_program_slug="prog-a"
            )["verification"]["status"]
            == "UNVERIFIED_CLAIMS"
        ), f"Expected UNVERIFIED_CLAIMS for {bad_metric!r}"

    # Prose dash (`Compound A - 10 nM`) remains allowed.
    ok_dash = json.loads(json.dumps(env))
    ok_dash["human_view"]["metrics"] = [
        {"key": "Compound", "value": "10", "unit": "nM"}
    ]
    assert (
        surface_envelope.sanitize_human_view(
            ok_dash, expected_project_id=PROJ_A, expected_program_slug="prog-a"
        )["verification"]["status"]
        == "VERIFIED"
    )
