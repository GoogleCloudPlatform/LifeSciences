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

"""Structural and contract tests for Scion v0.5 oase packaging artifacts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

OASE_ROOT = Path(__file__).resolve().parent.parent


def test_scion_project_manifest_v1alpha2_parity_with_disk() -> None:
    manifest_path = OASE_ROOT / "scion-project.yaml"
    assert manifest_path.is_file()
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert data["apiVersion"] == "scion.dev/v1alpha2"
    assert data["kind"] == "ProjectTemplateBundle"
    assert data["metadata"]["name"] == "oase"
    assert data["application"]["mountName"] == "oase"
    assert data["application"]["path"] is True

    manifest_templates = sorted(t["slug"] for t in data["templates"])
    disk_templates = sorted(
        d.name
        for d in (OASE_ROOT / "templates").iterdir()
        if d.is_dir() and (d / "scion-agent.yaml").is_file()
    )
    assert manifest_templates == disk_templates

    manifest_skills = sorted(s["slug"] for s in data["skills"])
    disk_skills = sorted(
        d.name
        for d in (OASE_ROOT / "skills").iterdir()
        if d.is_dir() and (d / "SKILL.md").is_file()
    )
    assert manifest_skills == disk_skills

    # Optional EPO credentials stay declaration-only sensitive envVars, never blocking requiredSecrets.
    env_by_key = {e["key"]: e for e in data["envVars"]}
    assert env_by_key["OASE_APP_MOUNT"]["value"] == "/scion-volumes/oase"
    assert env_by_key["EPO_OPS_CONSUMER_KEY"]["sensitive"] is True
    assert env_by_key["EPO_OPS_CONSUMER_SECRET"]["sensitive"] is True
    assert "requiredSecrets" not in data


def test_bin_oase_wrapper_executable_and_valid_bash() -> None:
    wrapper = OASE_ROOT / "bin" / "oase"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK), "bin/oase must be executable"
    chk = subprocess.run(
        ["bash", "-n", str(wrapper)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk.returncode == 0, chk.stderr


def test_dockerfile_oase_science_non_root_and_prefix() -> None:
    df = (OASE_ROOT / "Dockerfile.oase-science").read_text(encoding="utf-8")
    assert 'SHELL ["/bin/bash", "-o", "pipefail", "-c"]' in df
    assert "OASE_SCIENCE_PREFIX=/opt/oase-science" in df
    assert "OASE_TOOLS_HOME=/opt/oase-science" in df
    assert 'OASE_TOOLS_HOME="${OASE_SCIENCE_PREFIX}" ./install.sh;' in df
    assert 'source "${OASE_SCIENCE_PREFIX}/env.sh"' in df
    assert (
        "python -m pip install --no-deps --no-index --no-build-isolation"
        " --force-reinstall /tmp/oase-tools-src;"
    ) in df
    assert df.index("rm -rf /tmp/oase-tools-src") < df.index("oase doctor")
    assert 'tmp_doctor_proj="$(mktemp -d)"' in df
    assert 'oase init "${tmp_doctor_proj}"' in df
    assert 'OASE_PROJECT="${tmp_doctor_proj}" oase doctor;' in df
    assert df.index('OASE_PROJECT="${tmp_doctor_proj}" oase doctor;') < df.index(
        'rm -rf "${tmp_doctor_proj}"'
    )
    assert df.index('rm -rf "${tmp_doctor_proj}"') < df.index(
        'chmod -R a+rX "${OASE_SCIENCE_PREFIX}"'
    )
    assert "ARG GO_VERSION=1.26.1" in df
    assert "--prefix" not in df
    assert "OASE_TOOLS_DIR" not in df
    assert "USER 1000:1000" in df


def test_scientific_avatar_pack_and_template_map() -> None:
    pack_path = OASE_ROOT / "avatars" / "oase-scientists.avatar-pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    assert pack["format_version"] == 1
    assert pack["pack_id"] == "oase-scientists"
    assert pack["kind"] == "family"

    palette_ids = {p["id"] for p in pack["palettes"]}
    assert len(palette_ids) == len(pack["palettes"]) == 5
    body_ids = {b["id"] for b in pack["bodies"]}
    assert len(body_ids) == len(pack["bodies"]) == 12
    for body in pack["bodies"]:
        assert body["default_palette"] in palette_ids
        face = body["face"]
        assert abs(face["x"] - (50 - face["width"] / 2)) < 1e-6

    tmap = yaml.safe_load(
        (OASE_ROOT / "avatars" / "oase-template-avatar-map.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert tmap["avatar_pack"] == "oase-scientists"
    disk_templates = sorted(
        d.name
        for d in (OASE_ROOT / "templates").iterdir()
        if d.is_dir() and (d / "scion-agent.yaml").is_file()
    )
    assert sorted(tmap["template_avatars"].keys()) == disk_templates
    for tmpl, binding in tmap["template_avatars"].items():
        assert binding["body"] in body_ids, f"Unknown body for {tmpl}"
        assert binding["palette"] in palette_ids, f"Unknown palette for {tmpl}"


def test_interactive_dossier_app_contract_and_js_syntax() -> None:
    dos_dir = OASE_ROOT / "artifact-templates" / "gates" / "interactive-dossier"
    manifest = json.loads((dos_dir / "scion-app.json").read_text(encoding="utf-8"))
    assert manifest["schemaVersion"] == 1
    assert manifest["entry"] == "index.html"
    actions = {a["name"]: a for a in manifest["actions"]}
    assert set(actions.keys()) == {
        "approveStageGate",
        "requestWorkOrder",
        "flagLiability",
        "requestBenchExport",
    }

    html = (dos_dir / "index.html").read_text(encoding="utf-8")
    helper = (dos_dir / "scion-app-helper.js").read_text(encoding="utf-8")
    assert "./scion-app-helper.js" in html
    assert "scion.app.v1" in helper
    assert "scion.review.v1" in helper
    for act_name, act in actions.items():
        assert act["mode"] == "typed"
        assert f'"{act_name}"' in html
        for field_name in act["input"]:
            assert field_name in html, (
                f"Missing input field {field_name} for {act_name}"
            )

    node_bin = shutil.which("node")
    if node_bin:
        scripts = [
            m.group(1) for m in re.finditer(r"<script>(.*?)</script>", html, re.S)
        ]
        assert scripts
        for js in scripts:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", encoding="utf-8", delete=False
            ) as tf:
                tf.write(js)
                js_path = Path(tf.name)
            try:
                chk = subprocess.run(
                    [node_bin, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert chk.returncode == 0, chk.stderr
            finally:
                js_path.unlink(missing_ok=True)
        chk_helper = subprocess.run(
            [node_bin, "--check", str(dos_dir / "scion-app-helper.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk_helper.returncode == 0, chk_helper.stderr
