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

"""Tier 3: Templates, bootstrap contracts, seed handoff, and optional Scion Hub verification."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shlex
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..core.paths import confine_path, is_safe_to_open
from .config import HillclimbConfig
from .models import CapabilityState, CheckResult, CheckStatus, RemediationLayer
from .runner_utils import (
    check_no_symlink_components,
    run_cmd,
    safe_read_bytes,
    safe_read_text,
    sanitize_hub_url,
    sanitize_text,
    sha256_bytes,
    sha256_file_with_size,
    strip_sensitive_env,
)

MAX_CHECKSUMS_BYTES = 10 * 1024 * 1024  # 10 MiB safety ceiling for CHECKSUMS.json


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on /healthz so auth/IAP 302 pages cannot falsely return 200."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


CRITICAL_TEMPLATES = (
    "research-operations-controller",
    "science-program-lead",
    "bootstrapper",
    "head-of-discovery",
    "finding-validator",
    "hypex-supervisor",
    "hillclimb-verifier",
)

EXPECTED_TEMPLATE_COUNT = 23
FORBIDDEN_TEMPLATE_FIELDS = (
    "harness",
    "harness_config",
    "explicit_workspace",
    "config_dir",
)
_FORBIDDEN_FIELD_RE = re.compile(
    r"^[ \t]*(" + "|".join(FORBIDDEN_TEMPLATE_FIELDS) + r")[ \t]*:",
    re.MULTILINE,
)
_OPTIONAL_SKILL_RE = re.compile(
    r"^[ \t]*(?:-[ \t]*)?optional[ \t]*:[ \t]*[\"']?(?:true|yes|on)[\"']?(?:[ \t]*(?:#.*)?)?\r?$",
    re.MULTILINE | re.IGNORECASE,
)


def _check_t3_01_template_inventory_and_model_neutrality(
    cfg: HillclimbConfig,
) -> CheckResult:
    """Verify all critical templates (23 total) exist and obey OASE's template contract."""
    refs = ["template-inventory", "check_skill_uris.py"]
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T3-01",
            tier="T3",
            title=f"Template inventory ({EXPECTED_TEMPLATE_COUNT} templates) & model neutrality",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` not configured.",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )

    t0 = time.monotonic()
    tpl_dir = cfg.oase_repo_path / "templates"
    if not is_safe_to_open(tpl_dir) or not tpl_dir.is_dir():
        return CheckResult(
            check_id="T3-01",
            tier="T3",
            title=f"Template inventory ({EXPECTED_TEMPLATE_COUNT} templates) & model neutrality",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LOCAL_DETERMINISTIC,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=(
                f"Refusing symlinked templates directory: {tpl_dir}"
                if not is_safe_to_open(tpl_dir)
                else f"Templates directory missing: {tpl_dir}"
            ),
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    found_templates: list[str] = []
    unsafe_template_paths: list[str] = []

    def _on_tpl_walk_error(exc: OSError) -> None:
        unsafe_template_paths.append(f"{exc.filename or tpl_dir} (unreadable: {exc})")

    for root_str, dirnames, filenames in os.walk(
        tpl_dir, followlinks=False, onerror=_on_tpl_walk_error
    ):
        root_path = Path(root_str)
        for dname in list(dirnames):
            dpath = root_path / dname
            try:
                is_sym = dpath.is_symlink()
            except OSError as exc:
                rel_d = dpath.relative_to(tpl_dir).as_posix()
                unsafe_template_paths.append(f"{rel_d} (unreadable: {exc})")
                dirnames.remove(dname)
                continue
            if is_sym:
                rel_d = dpath.relative_to(tpl_dir).as_posix()
                unsafe_template_paths.append(f"{rel_d} (symlink dir)")
                dirnames.remove(dname)
        for fname in filenames:
            fpath = root_path / fname
            try:
                is_sym = fpath.is_symlink()
                is_reg = not is_sym and fpath.is_file()
            except OSError as exc:
                rel_f = fpath.relative_to(tpl_dir).as_posix()
                unsafe_template_paths.append(f"{rel_f} (unreadable: {exc})")
                continue
            if is_sym:
                rel_f = fpath.relative_to(tpl_dir).as_posix()
                unsafe_template_paths.append(f"{rel_f} (symlink file)")
            elif fname == "scion-agent.yaml" and root_path.parent == tpl_dir and is_reg:
                found_templates.append(root_path.name)
    found_templates.sort()
    unsafe_template_paths.sort()
    missing_critical = [t for t in CRITICAL_TEMPLATES if t not in found_templates]
    forbidden_field_templates: list[str] = []
    optional_skill_templates: list[str] = []
    empty_controller_skills = False

    unreadable_templates: list[str] = []
    for name in found_templates:
        try:
            yaml_text = safe_read_bytes(
                tpl_dir / name / "scion-agent.yaml", max_bytes=1 * 1024 * 1024
            ).decode("utf-8", errors="ignore")
        except (OSError, ValueError):
            unreadable_templates.append(name)
            continue
        if _FORBIDDEN_FIELD_RE.search(yaml_text):
            forbidden_field_templates.append(name)
        if _OPTIONAL_SKILL_RE.search(yaml_text):
            optional_skill_templates.append(name)
        if name == "research-operations-controller" and (
            "artifact-conventions" not in yaml_text
        ):
            empty_controller_skills = True

    issues: list[str] = []
    if unsafe_template_paths:
        issues.append(
            f"symlinks or unreadable paths under templates/: {unsafe_template_paths}"
        )
    if unreadable_templates:
        issues.append(
            f"unreadable scion-agent.yaml in templates: {unreadable_templates}"
        )
    if not found_templates:
        issues.append("0 templates discovered (zero-item failure)")
    if len(found_templates) < EXPECTED_TEMPLATE_COUNT:
        issues.append(
            f"discovered {len(found_templates)} templates, expected >= {EXPECTED_TEMPLATE_COUNT}"
        )
    if missing_critical:
        issues.append(f"missing critical templates: {missing_critical}")
    if forbidden_field_templates:
        issues.append(
            f"templates with forbidden fields ({', '.join(FORBIDDEN_TEMPLATE_FIELDS)}): {forbidden_field_templates}"
        )
    if optional_skill_templates:
        issues.append(
            f"templates declaring forbidden `optional: true` skills: {optional_skill_templates}"
        )
    if empty_controller_skills:
        issues.append(
            "research-operations-controller missing `artifact-conventions` skill"
        )

    status = CheckStatus.PASS if not issues else CheckStatus.FAIL
    return CheckResult(
        check_id="T3-01",
        tier="T3",
        title=f"Template inventory ({EXPECTED_TEMPLATE_COUNT} templates) & model neutrality",
        status=status,
        capability_state=CapabilityState.LOCAL_DETERMINISTIC,
        remediation_layer=(
            RemediationLayer.NONE
            if status == CheckStatus.PASS
            else RemediationLayer.INSTALL_ENV
        ),
        summary=(
            f"Discovered {len(found_templates)} templates (expected >= {EXPECTED_TEMPLATE_COUNT}); "
            f"all {len(CRITICAL_TEMPLATES)} critical templates present and model/harness-neutral."
            if status == CheckStatus.PASS
            else "; ".join(issues)
        ),
        maturity="ENFORCED_IN_HEAD",
        red_green_pair={
            "green": "All critical templates present, non-empty skills, zero forbidden fields or optional skills",
            "red": "0 templates, missing controller/bootstrapper/verifier, or forbidden template fields fail",
        },
        provenance_refs=refs,
        evidence={
            "found_count": len(found_templates),
            "expected_count": EXPECTED_TEMPLATE_COUNT,
            "missing_critical": missing_critical,
            "forbidden_field_templates": forbidden_field_templates,
            "optional_skill_templates": optional_skill_templates,
            "controller_missing_artifact_conventions": empty_controller_skills,
            "unsafe_template_paths": unsafe_template_paths,
        },
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                f"Import all {EXPECTED_TEMPLATE_COUNT} templates from `applications/open-agentic-science-engine/templates/` into the Hub project.",
                "Remove any forbidden fields (`harness`, `harness_config`, `explicit_workspace`, `config_dir`) or `optional: true` skill entries from `scion-agent.yaml` files.",
            ]
        ),
        verification_cmd="ls applications/open-agentic-science-engine/templates/*/scion-agent.yaml | wc -l",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t3_02_bootstrap_preflight_nondestructive(
    cfg: HillclimbConfig,
) -> CheckResult:
    """Verify ``tools/bootstrap-preflight.sh --no-remediate`` runs cleanly without mutating the host."""
    refs = ["test_bootstrap_preflight.py"]
    if cfg.oase_repo_path is None:
        return CheckResult(
            check_id="T3-02",
            tier="T3",
            title="Non-destructive bootstrap preflight (`--no-remediate`)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary="Skipped: `--oase-repo` not configured.",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="OASE_REPO_PATH_NOT_CONFIGURED",
        )

    if sys.platform != "linux":
        return CheckResult(
            check_id="T3-02",
            tier="T3",
            title="Non-destructive bootstrap preflight (`--no-remediate`)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.NONE,
            summary=(
                f"Skipped on non-Linux platform ({sys.platform}): "
                "`tools/bootstrap-preflight.sh` checks Debian/Linux x86_64 prerequisites."
            ),
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="UNSUPPORTED_PLATFORM_NON_LINUX",
        )

    if not cfg.include_live_network:
        return CheckResult(
            check_id="T3-02",
            tier="T3",
            title="Non-destructive bootstrap preflight (`--no-remediate`)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.NONE,
            summary=(
                "Skipped: `tools/bootstrap-preflight.sh --no-remediate` performs live "
                "PyPI/GitHub HTTPS reachability checks (pass `--live` to enable)."
            ),
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="LIVE_NETWORK_DISABLED",
        )

    t0 = time.monotonic()
    tools_dir = cfg.oase_repo_path / "tools"
    script = tools_dir / "bootstrap-preflight.sh"
    if not is_safe_to_open(tools_dir) or not is_safe_to_open(script):
        return CheckResult(
            check_id="T3-02",
            tier="T3",
            title="Non-destructive bootstrap preflight (`--no-remediate`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LIVE_OPERATIONAL,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Refusing symlinked bootstrap preflight path: {script}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    if not script.is_file():
        return CheckResult(
            check_id="T3-02",
            tier="T3",
            title="Non-destructive bootstrap preflight (`--no-remediate`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.LIVE_OPERATIONAL,
            remediation_layer=RemediationLayer.INSTALL_ENV,
            summary=f"Missing {script}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    preflight_env = strip_sensitive_env()
    preflight_env["PYTHONSAFEPATH"] = "1"
    preflight_env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="oase_hc_t302_") as tmp_cwd:
        res = run_cmd(
            ["bash", str(script), "--no-remediate"],
            env=preflight_env,
            cwd=Path(tmp_cwd),
            timeout=cfg.command_timeout_seconds,
        )
    if res.returncode == 0:
        status = CheckStatus.PASS
        layer = RemediationLayer.NONE
        summary = "bootstrap-preflight.sh --no-remediate exited 0 (READY)."
    elif res.returncode == 1:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = (
            "bootstrap-preflight.sh --no-remediate exited 1 "
            "(missing OS build prerequisites, non-x86_64 architecture, insufficient "
            "disk space, or unreachable PyPI/GitHub egress)."
        )
    else:
        status = CheckStatus.FAIL
        layer = RemediationLayer.INSTALL_ENV
        summary = f"bootstrap-preflight.sh --no-remediate exited {res.returncode} (cannot check / unsupported platform)."

    return CheckResult(
        check_id="T3-02",
        tier="T3",
        title="Non-destructive bootstrap preflight (`--no-remediate`)",
        status=status,
        capability_state=CapabilityState.LIVE_OPERATIONAL,
        remediation_layer=layer,
        summary=summary,
        maturity="ENFORCED_IN_HEAD",
        provenance_refs=refs,
        evidence={
            "returncode": res.returncode,
            "stdout_tail": sanitize_text(res.stdout).strip().splitlines()[-8:],
        },
        remediation_steps=(
            []
            if status == CheckStatus.PASS
            else [
                "Inspect `tools/bootstrap-preflight.sh --no-remediate` output and resolve missing Debian/Ubuntu build packages, architecture/disk requirements, or PyPI/GitHub egress."
            ]
        ),
        verification_cmd="bash tools/bootstrap-preflight.sh --no-remediate",
        duration_seconds=round(time.monotonic() - t0, 4),
    )


def _check_t3_03_hub_healthz(cfg: HillclimbConfig) -> CheckResult:
    """Optional Hub check: verify configured SCION_HUB_URL responds to /healthz."""
    refs = ["surface-bridge", "Scion Hub onboarding"]
    if not cfg.scion_hub_url:
        return CheckResult(
            check_id="T3-03",
            tier="T3",
            title="Scion Hub reachability (`/healthz`)",
            status=CheckStatus.NOT_EVALUATED,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.NONE,
            summary="Skipped: `--hub-url` / `SCION_HUB_URL` not configured.",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            not_evaluated_reason="SCION_HUB_URL_NOT_CONFIGURED",
        )

    t0 = time.monotonic()
    safe_base, url_err = sanitize_hub_url(cfg.scion_hub_url)
    if safe_base is None:
        return CheckResult(
            check_id="T3-03",
            tier="T3",
            title="Scion Hub reachability (`/healthz`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.CONFIG_POLICY,
            summary=f"Invalid SCION_HUB_URL / --hub-url: {url_err}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            evidence={"error": url_err},
            remediation_steps=[
                "Provide a valid `https://` Hub URL (or `http://` for loopback hosts only) without whitespace, control characters, or embedded credentials.",
            ],
            duration_seconds=round(time.monotonic() - t0, 4),
        )

    safe_url = f"{safe_base}/healthz"
    verify_cmd = f"curl -fsS {shlex.quote(safe_url)}"
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        req = urllib.request.Request(safe_url, method="GET")
        with opener.open(req, timeout=cfg.command_timeout_seconds) as resp:
            code = resp.status
            body_len = len(resp.read(4096))
        ok = 200 <= code < 300
        return CheckResult(
            check_id="T3-03",
            tier="T3",
            title="Scion Hub reachability (`/healthz`)",
            status=CheckStatus.PASS if ok else CheckStatus.FAIL,
            capability_state=(
                CapabilityState.LIVE_OPERATIONAL if ok else CapabilityState.UNAVAILABLE
            ),
            remediation_layer=(
                RemediationLayer.NONE if ok else RemediationLayer.HUB_ORCHESTRATOR
            ),
            summary=f"GET {safe_url} returned HTTP {code}.",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            evidence={
                "url": safe_url,
                "http_status": code,
                "response_bytes_read": body_len,
            },
            verification_cmd=verify_cmd,
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    except urllib.error.HTTPError as exc:
        try:
            code = exc.code
            reason = sanitize_text(str(exc.reason))
        finally:
            exc.close()
        is_redirect = 300 <= code < 400
        detail = (
            f"HTTP {code} redirect refused (Hub may require IAP/SSO authentication)"
            if is_redirect
            else f"HTTP {code}: {reason[:240]}"
        )
        return CheckResult(
            check_id="T3-03",
            tier="T3",
            title="Scion Hub reachability (`/healthz`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.HUB_ORCHESTRATOR,
            summary=f"GET {safe_url} failed: {detail}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            evidence={
                "url": safe_url,
                "http_status": code,
                "redirect": is_redirect,
            },
            remediation_steps=[
                "Verify SCION_HUB_URL responds 200 OK to an unauthenticated `GET /healthz` without redirecting to a login page.",
                "For IAP-protected Hubs where `/healthz` requires authentication, omit `--hub-url` / `SCION_HUB_URL` (using a fresh `--state-dir` if `T3-03` already failed in an active climb state) and verify authenticated Hub access separately via `oase-bridge`.",
            ],
            verification_cmd=verify_cmd,
            duration_seconds=round(time.monotonic() - t0, 4),
        )
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
    ) as exc:
        safe_err = sanitize_text(str(exc))
        return CheckResult(
            check_id="T3-03",
            tier="T3",
            title="Scion Hub reachability (`/healthz`)",
            status=CheckStatus.FAIL,
            capability_state=CapabilityState.UNAVAILABLE,
            remediation_layer=RemediationLayer.HUB_ORCHESTRATOR,
            summary=f"GET {safe_url} failed: {safe_err[:240]}",
            maturity="ENFORCED_IN_HEAD",
            provenance_refs=refs,
            evidence={"url": safe_url, "error": safe_err[:300]},
            remediation_steps=[
                "Verify SCION_HUB_URL is reachable (or authenticated via proxy / IAP).",
                "Check Hub service health and network/VPC-SC rules.",
            ],
            verification_cmd=verify_cmd,
            duration_seconds=round(time.monotonic() - t0, 4),
        )


def validate_seed_bundle(seed_dir: Path) -> tuple[bool, list[str]]:
    """Validate an ``oase.campaign-seed.v2`` bundle directory.

    Atomically reads ``CHECKSUMS.json`` via ``O_NOFOLLOW | O_NONBLOCK`` with a
    size ceiling, validates ``manifest_digest``, ``file_count``, and required
    ``campaign-seed.json``, rejects unsafe/Windows/symlink paths, hashes every
    listed file via ``O_NOFOLLOW | O_NONBLOCK``, and walks ``seed_dir`` without
    following symlinks to reject any unlisted rogue files or symlinks.
    """
    errors: list[str] = []
    if not seed_dir.is_dir() or not is_safe_to_open(seed_dir):
        return False, [f"Seed directory missing or is a symlink: {seed_dir}"]
    checksums_path = seed_dir / "CHECKSUMS.json"
    if not checksums_path.exists() or not is_safe_to_open(checksums_path):
        return False, [
            "Missing CHECKSUMS.json (must be a regular file written last after upload verification)"
        ]
    try:
        raw_checksums = safe_read_text(checksums_path, max_bytes=MAX_CHECKSUMS_BYTES)
        data = json.loads(raw_checksums)
    except (json.JSONDecodeError, OSError, ValueError, RecursionError) as exc:
        return False, [f"Invalid or unreadable CHECKSUMS.json: {exc}"]

    if not isinstance(data, dict):
        return False, ["CHECKSUMS.json must decode to a JSON object"]
    files_map = data.get("files")
    if not isinstance(files_map, dict) or not files_map:
        return False, [
            "CHECKSUMS.json has empty or missing `files` map (zero-item refusal)"
        ]

    if "file_count" in data:
        fc = data["file_count"]
        if isinstance(fc, bool) or not isinstance(fc, int) or fc != len(files_map):
            errors.append(
                f"CHECKSUMS.json file_count mismatch (declared {fc!r}, actual {len(files_map)})"
            )

    if "manifest_digest" in data:
        declared_md = data["manifest_digest"]
        canonical_files = json.dumps(
            files_map, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        expected_md = hashlib.sha256(canonical_files).hexdigest()
        if not isinstance(declared_md, str) or declared_md != expected_md:
            errors.append(
                "CHECKSUMS.json manifest_digest mismatch (manifest tampering or truncation)"
            )

    if "campaign-seed.json" not in files_map:
        errors.append("CHECKSUMS.json must list required `campaign-seed.json`")

    hex64 = re.compile(r"^[0-9a-f]{64}$")
    listed_posix: set[str] = set()
    for rel, expected in files_map.items():
        if not isinstance(rel, str) or not rel:
            errors.append(f"{rel!r}: file entry key must be a non-empty string")
            continue
        if "\x00" in rel:
            errors.append(f"{rel!r}: NUL byte forbidden in CHECKSUMS.json path")
            continue
        if "\\" in rel or rel.startswith("/"):
            errors.append(
                f"{rel}: backslashes and leading slashes are forbidden in CHECKSUMS.json"
            )
            continue
        # Reject Windows drive-relative prefixes (e.g. C:foo) on all platforms.
        if len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha():
            errors.append(
                f"{rel}: drive-prefixed paths are forbidden in CHECKSUMS.json"
            )
            continue
        segments = rel.split("/")
        if "" in segments or "." in segments or ".." in segments:
            errors.append(
                f"{rel}: empty or traversal path segments (`//`, trailing `/`, `.`, `..`) are forbidden in CHECKSUMS.json"
            )
            continue
        digest = expected.get("sha256") if isinstance(expected, dict) else expected
        if not isinstance(digest, str) or not hex64.match(digest):
            errors.append(f"{rel}: digest must be bare 64-char lowercase hex sha256")
            continue
        expected_bytes: int | None = None
        if isinstance(expected, dict) and "bytes" in expected:
            raw_bytes = expected["bytes"]
            if (
                isinstance(raw_bytes, bool)
                or not isinstance(raw_bytes, int)
                or raw_bytes < 0
            ):
                errors.append(
                    f"{rel}: declared `bytes` must be a non-negative integer, got {raw_bytes!r}"
                )
                continue
            expected_bytes = raw_bytes
        try:
            rel_path = Path(rel)
        except ValueError as exc:
            errors.append(f"{rel!r}: invalid path ({exc})")
            continue
        if rel_path.is_absolute() or rel_path.drive or rel_path.anchor:
            errors.append(f"{rel}: absolute paths are forbidden in CHECKSUMS.json")
            continue
        if ".." in rel_path.parts or "." in rel_path.parts:
            errors.append(f"{rel}: traversal segments are forbidden in CHECKSUMS.json")
            continue
        try:
            sym_err = check_no_symlink_components(seed_dir, rel_path)
        except OSError as exc:
            errors.append(f"{rel}: filesystem error during symlink check ({exc})")
            continue
        if sym_err is not None:
            errors.append(f"{rel}: symlinks are forbidden in seed bundles ({sym_err})")
            continue
        confined = confine_path(seed_dir, rel_path)
        if confined is None:
            errors.append(f"{rel}: path escapes seed directory")
            continue
        norm_rel = rel_path.as_posix()
        if norm_rel != rel or norm_rel in listed_posix:
            errors.append(
                f"{rel}: non-canonical or duplicate normalized path in CHECKSUMS.json"
            )
            continue
        listed_posix.add(norm_rel)
        seed_raw: bytes | None = None
        try:
            if rel == "campaign-seed.json":
                seed_raw = safe_read_bytes(confined, max_bytes=MAX_CHECKSUMS_BYTES)
                actual = sha256_bytes(seed_raw)
                actual_bytes = len(seed_raw)
            else:
                actual, actual_bytes = sha256_file_with_size(confined)
        except FileNotFoundError:
            errors.append(f"{rel}: file listed in CHECKSUMS.json is missing on disk")
            continue
        except (OSError, ValueError) as exc:
            errors.append(f"{rel}: could not read/hash file ({exc})")
            continue
        if actual != digest:
            errors.append(
                f"{rel}: sha256 mismatch (expected {digest[:12]}, got {actual[:12]})"
            )
        if expected_bytes is not None and actual_bytes != expected_bytes:
            errors.append(
                f"{rel}: byte size mismatch (expected {expected_bytes}, got {actual_bytes})"
            )
        if seed_raw is not None and actual == digest:
            try:
                seed_obj = json.loads(seed_raw.decode("utf-8"))
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                ValueError,
                RecursionError,
            ) as exc:
                errors.append(f"campaign-seed.json: invalid or unreadable JSON ({exc})")
            else:
                if not isinstance(seed_obj, dict):
                    errors.append("campaign-seed.json: must decode to a JSON object")

    # Walk seed_dir without following symlinks to reject unlisted files, symlinks,
    # or unreadable subdirectories (fail closed via explicit onerror callback).
    def _on_walk_error(exc: OSError) -> None:
        target = exc.filename or str(seed_dir)
        errors.append(f"{target}: unreadable directory in seed bundle ({exc})")

    for root_str, dirnames, filenames in os.walk(
        seed_dir, followlinks=False, onerror=_on_walk_error
    ):
        root_path = Path(root_str)
        for dname in list(dirnames):
            dpath = root_path / dname
            if dpath.is_symlink():
                rel_d = dpath.relative_to(seed_dir).as_posix()
                errors.append(f"{rel_d}: symlinked directory forbidden in seed bundle")
                dirnames.remove(dname)
        for fname in filenames:
            fpath = root_path / fname
            rel_f = fpath.relative_to(seed_dir).as_posix()
            if fpath.is_symlink():
                errors.append(f"{rel_f}: symlink forbidden in seed bundle")
                continue
            if rel_f == "CHECKSUMS.json":
                continue
            if rel_f not in listed_posix:
                errors.append(
                    f"{rel_f}: unlisted file in seed bundle (not present in CHECKSUMS.json)"
                )

    return len(errors) == 0, errors


def run_tier3(cfg: HillclimbConfig) -> list[CheckResult]:
    """Run all Tier 3 template, bootstrap preflight, and Hub reachability checks."""
    return [
        _check_t3_01_template_inventory_and_model_neutrality(cfg),
        _check_t3_02_bootstrap_preflight_nondestructive(cfg),
        _check_t3_03_hub_healthz(cfg),
    ]
