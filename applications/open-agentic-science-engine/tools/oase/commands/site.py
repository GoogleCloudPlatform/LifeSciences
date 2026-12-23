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

"""`oase site` — deterministic site build from accepted work-order deliverables.

Builds a static HTML site from scientifically accepted work-order
revisions.  The site reflects the artifact hierarchy:

  Executive Summary (L4) → Program State (L2) → Findings (L1) → Raw Data (L0)

Output is written atomically: a temporary directory is built first,
then moved into the final location only on complete success.  A broken
link or missing reference aborts the build and leaves no partial output.

This is Phase 3 of issue #22 — control plane CLI.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import click

from ..common import (
    AppState,
    OASEGroup,
    emitter,
    output_options,
    pass_state,
)
from ..core import controlstore
from ..core.context import ARTIFACT_DIRS, normalize_artifact_class
from ..core.controlstore import normalize_deliverables
from ..core.env import CLI_VERSION
from ..core.errors import ArtifactError, Refusal, UsageError
from ..core.paths import confine_path, is_safe_to_open

# ---------------------------------------------------------------------------
# Viewer mapping — file extension to viewer HTML file
# ---------------------------------------------------------------------------

# Pinned KaTeX 0.16.21 dist/ SHA-256 digests (verified before copying from
# ${OASE_TOOLS_HOME}/npm/node_modules/katex/dist/ into generated sites).
KATEX_VERSION = "0.16.21"
KATEX_ASSET_SHA256: dict[str, str] = {
    "katex.min.css": "f787891b550d554c214aa8902f39ac46df2dbd48fdec500a2040a5dce1e8ab58",
    "katex.min.js": "863811e2baa0849c77bc92d26d44f4d0a4843c2a8ab52c462017dea57316e4d8",
    "contrib/auto-render.min.js": "bb53eb953394531aae36fdd537065c4244eb8542901a3ce914601d932675b8ac",
    "fonts/KaTeX_AMS-Regular.ttf": "68534840bcfdd2bffb6f0e8deb48684dd01e7f04ea2813267577afb906de1d13",
    "fonts/KaTeX_AMS-Regular.woff": "30da91e84c893f875e252689faebdc590b2871145e8adc7f9a9d4dbd8ce0b251",
    "fonts/KaTeX_AMS-Regular.woff2": "0cdd387c9590a1a9f9794560022dbb59654a7d86f187aa0c81495ad42d3a7308",
    "fonts/KaTeX_Caligraphic-Bold.ttf": "07d8e303ce4fc12b4bb54f1004170dd190a1f3db45d400fe68060df3e0897268",
    "fonts/KaTeX_Caligraphic-Bold.woff": "1ae6bd7475590e97e7f145a89e09ccde322f7a6bc0b91607b1c8b8ee28290fed",
    "fonts/KaTeX_Caligraphic-Bold.woff2": "de7701e42cf1f4cf0b766c03fb27977207eee2f4fd5d76fa82188406da43ea4c",
    "fonts/KaTeX_Caligraphic-Regular.ttf": "ed0b74372feefcbb9c0666b2e210da37b7e49fa7fbbf3eeb11db5f693dacfbb7",
    "fonts/KaTeX_Caligraphic-Regular.woff": "3398dd02302557a793f2863f88e02d96ce10df2abffa07c8e9fa90775116e65c",
    "fonts/KaTeX_Caligraphic-Regular.woff2": "5d53e70ad607c2352162dec9e0923fb54ecdafaccbf604cd8dcf7d00facb989b",
    "fonts/KaTeX_Fraktur-Bold.ttf": "9163df9c7122432e6495b4229fa9071cf9ae86a758ae5efc4924ec2e1a6dbce1",
    "fonts/KaTeX_Fraktur-Bold.woff": "9be7ceb88004ab8ad124082246fbfcca4091e36385d4ec6ed1df67375dad50fb",
    "fonts/KaTeX_Fraktur-Bold.woff2": "74444efd593c005e3f4573b44524704c0af0a937fe911cca9e94068d0d140d3f",
    "fonts/KaTeX_Fraktur-Regular.ttf": "1e6f9579e90e2cac37f8f60a597c436e075c114385652b7cbeb0dec0421291b3",
    "fonts/KaTeX_Fraktur-Regular.woff": "5e28753be717dac97f559f49bc10be9cf3c124ddcabda6659d11cb68febc6463",
    "fonts/KaTeX_Fraktur-Regular.woff2": "51814d270d06ff0255dba0799994fa4d8c84d11f09951d47595f4abb1f3602dc",
    "fonts/KaTeX_Main-Bold.ttf": "138ac28d1663b3037e9c5f52371fa5c63d8324f4a38d22cd573e6ea3a3fd0cf8",
    "fonts/KaTeX_Main-Bold.woff": "c76c5d696297d51b9cb1639c7da4334f0e7dec81b42b11213b5e25ef671bb822",
    "fonts/KaTeX_Main-Bold.woff2": "0f60d1b897938ec918c8ce073092411baf9438f6739465693ff18b0f9d20b021",
    "fonts/KaTeX_Main-BoldItalic.ttf": "70ee1f64a20f2048c21940ef46d0144fd215baa953ca69afd1e31e98544f708f",
    "fonts/KaTeX_Main-BoldItalic.woff": "a6f7ec0d846ac7ad975adb8959c37ed49b94acbc4ae436db9ce9e20287e4a64c",
    "fonts/KaTeX_Main-BoldItalic.woff2": "99cd42a3c072d918f2f44984a807cf7aa16e13545fd0875fc07c6c65f99e715b",
    "fonts/KaTeX_Main-Italic.ttf": "0d85ae7cc30f23790a7f1a58c4a112fdca8aae769b6ba11429af1d98b1b6cb3a",
    "fonts/KaTeX_Main-Italic.woff": "f1d6ef86f3b11a528bd5185199bd2443ecb2b0dead96d88674b5a2c12be24bdf",
    "fonts/KaTeX_Main-Italic.woff2": "97479ca6cce906abc961ecac96faa5f9ca2e61b8e7670d475826bcdee9a7c267",
    "fonts/KaTeX_Main-Regular.ttf": "d0332f52868370fd83ae7fa46470f90c8f2eab2fcf12bc4f88080b340c95a830",
    "fonts/KaTeX_Main-Regular.woff": "c6368d87e8a1a3a5d337623d83d8dc4b868f242a9ad476237d6f8d1e0f168cdc",
    "fonts/KaTeX_Main-Regular.woff2": "c2342cd8b869e01752a9321dc17213fc40d4d04c79688c1d43f2cf316abd7866",
    "fonts/KaTeX_Math-BoldItalic.ttf": "f9377ab0271cda59af24bcffbd46a4d0c8a3572ffafdbb38de2ad5ea7b0d5ee5",
    "fonts/KaTeX_Math-BoldItalic.woff": "850c0af5c2238497febaf5e461d880bf458c341f42f4f330f1b1ab5698b1998e",
    "fonts/KaTeX_Math-BoldItalic.woff2": "dc47344dbb6cb5b655c8460d561f4df5f501b90c804ad3c6cec65fe322351ab1",
    "fonts/KaTeX_Math-Italic.ttf": "08ce98e51b04d58945a301e639e02b6998af29fdfd61a7b8afdd07bbfc479d4a",
    "fonts/KaTeX_Math-Italic.woff": "8a8d244581371912b8f3f5a23e2437cb2a59cd9bcaebb0346e722c05737a2571",
    "fonts/KaTeX_Math-Italic.woff2": "7af58c5ec8f132a2ddde9027c6d7814decce4d3b822a11192a42a20e2e973264",
    "fonts/KaTeX_SansSerif-Bold.ttf": "1ece03f79f95277d57dc7f6b435a74e1379b0d46104a8530286b60ff49369ea0",
    "fonts/KaTeX_SansSerif-Bold.woff": "ece03cfd83e22c212cdef66feb8442d25a083beb988db3f1883f3f9738d750ba",
    "fonts/KaTeX_SansSerif-Bold.woff2": "e99ae51144bf1232efcc1bfe5add36262c6866b0faab24fa75740e1b98577a62",
    "fonts/KaTeX_SansSerif-Italic.ttf": "3931dd81faed86ba021bb2bbdc36f5bed9a38d6b4f4077aca59b265aa1b02083",
    "fonts/KaTeX_SansSerif-Italic.woff": "91ee67500cc0129aa0ace3ac5c61ff1692102f0f31d02b69347fba35dcb75bf2",
    "fonts/KaTeX_SansSerif-Italic.woff2": "00b26ac825e2095056396e0553b8ac26d3f8ad158c3826e28b4c45b385c4714a",
    "fonts/KaTeX_SansSerif-Regular.ttf": "f36ea897e19f4a2e571d1e900e4e3710e438deb05a842486045ba0a3e616a4ad",
    "fonts/KaTeX_SansSerif-Regular.woff": "11e4dc8a6471ff6d6ee561d53d10fde8f7489e798257ff449c5d37c197435605",
    "fonts/KaTeX_SansSerif-Regular.woff2": "68e8c73ef42afd3ccec58bf0fba302cce448938e7fc020a5e31f8a952eee1342",
    "fonts/KaTeX_Script-Regular.ttf": "1c67f068fea8bb09bf099c088b1cf64bd27516a6e07f4684344873564bb66a67",
    "fonts/KaTeX_Script-Regular.woff": "d96cdf2b3bdd4d64a8fd5f74a4c467f123a8a73931cd435889f08ffaf9bf947a",
    "fonts/KaTeX_Script-Regular.woff2": "036d4e95149b69ff9bcc0cd55771efeb25ffa3947293e69acd78d5ac328c684b",
    "fonts/KaTeX_Size1-Regular.ttf": "95b6d2f1a50173bfedb8c63e1d1c99b10427d0a4df4201cb44513b226951a22b",
    "fonts/KaTeX_Size1-Regular.woff": "c943cc986384f59e86bea5fd7dc50a9c4dfe567a7c05eb40d6790720dead97c9",
    "fonts/KaTeX_Size1-Regular.woff2": "6b47c40166b6dbe21a5dfca7718413f2147fd2399be1ba605d8ad39cedf25dfe",
    "fonts/KaTeX_Size2-Regular.ttf": "a6b2099fb555c60e3a0db3a08842ebf1d732c6eb4e4bf44913613bed4fc4e39b",
    "fonts/KaTeX_Size2-Regular.woff": "2014c523c3210bcc166648c4d4cc57f05b747df07a24277bf71c51e67dc79e3d",
    "fonts/KaTeX_Size2-Regular.woff2": "d04c54219f9eaec6d4d4fd42dfb28785975a4794d6b2fc71e566b9cd6db842dd",
    "fonts/KaTeX_Size3-Regular.ttf": "500e04d54f0d51666332c9d2089aa803be22aa878eca539e59fa53c6e522b082",
    "fonts/KaTeX_Size3-Regular.woff": "6ab6b62e9b62dae2c00dd90f791bd10950be0ecc3490d7d6045f51c2e8fe0949",
    "fonts/KaTeX_Size3-Regular.woff2": "73d591271b1604960cb10bb90fee021670af7297017e0e98480b332d11f51995",
    "fonts/KaTeX_Size4-Regular.ttf": "c647367d1dd4e162468717d020e1fc0f1dc5c26ebfdffbe55261713bf88c5877",
    "fonts/KaTeX_Size4-Regular.woff": "99f9c6750b489c9462bf04900bd3f939df9b829339daaaaa99ef5495cdddea58",
    "fonts/KaTeX_Size4-Regular.woff2": "a4af7d414440a1c1790825cfb700cf9cf43b0f2c4b04f0ebc523011ad9853ec0",
    "fonts/KaTeX_Typewriter-Regular.ttf": "f01f3e87d9c6a61c0c081ceb577abd864eb00a612f7ac1620dd6915fad2ef5aa",
    "fonts/KaTeX_Typewriter-Regular.woff": "e14fed02b1aba7ce9f5afd5844b5d0321b22351febc720e0de8b8723527609f7",
    "fonts/KaTeX_Typewriter-Regular.woff2": "71d517d67827787cfabdf186914cc3358eda539e37931941f2b2fd4a21f68c0b",
}


_MAX_KATEX_ASSET_BYTES = 1024 * 1024  # 1 MiB per KaTeX asset
_KATEX_PREFIX_COMPONENTS = ("npm", "node_modules", "katex", "dist")
_KATEX_SUBDIRS = ("contrib", "fonts")
_KATEX_DIR_FD_SUPPORTED = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _katex_integrity_error(detail: str) -> ArtifactError:
    return ArtifactError(
        "KaTeX asset integrity check failed",
        detail=detail,
        remedy="Re-run install.sh to reinstall verified KaTeX assets.",
    )


def _open_katex_dir_fds(tools_home: Path) -> dict[str, int]:
    """Open KaTeX dist/, contrib/, and fonts/ step-by-step via O_NOFOLLOW dir_fd."""
    o_dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        cur_fd = os.open(str(tools_home), root_flags)
    except OSError as exc:
        raise ArtifactError(
            "KaTeX not installed",
            detail=f"cannot open OASE_TOOLS_HOME {tools_home}: {exc}",
            remedy="Run install.sh to provision verified KaTeX assets.",
        ) from None

    opened_dirs: dict[str, int] = {}
    try:
        for comp in _KATEX_PREFIX_COMPONENTS:
            try:
                next_fd = os.open(comp, o_dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise _katex_integrity_error(
                        f"refusing symlink or non-directory component {comp!r} under {tools_home}"
                    ) from None
                raise ArtifactError(
                    "KaTeX not installed",
                    detail=f"expected real directory component {comp!r} under {tools_home}: {exc}",
                    remedy="Run install.sh to provision verified KaTeX assets.",
                ) from None
            os.close(cur_fd)
            cur_fd = next_fd
        opened_dirs[""] = cur_fd
        cur_fd = -1

        for sub in _KATEX_SUBDIRS:
            try:
                opened_dirs[sub] = os.open(sub, o_dir_flags, dir_fd=opened_dirs[""])
            except OSError as exc:
                raise _katex_integrity_error(
                    f"expected real subdirectory {sub!r} under {tools_home}: {exc}"
                ) from None
        return opened_dirs
    except BaseException:
        if cur_fd >= 0:
            os.close(cur_fd)
        for fd in opened_dirs.values():
            os.close(fd)
        raise


def _validate_katex_paths_fallback(tools_home: Path) -> Path:
    """Validate KaTeX directory chain on platforms without POSIX ``dir_fd``."""
    cur = tools_home
    for comp in _KATEX_PREFIX_COMPONENTS:
        cur = cur / comp
        if _is_link_or_junction(cur):
            raise _katex_integrity_error(
                f"refusing symlink or junction component {comp!r} under {tools_home}"
            )
    if not cur.is_dir():
        raise ArtifactError(
            "KaTeX not installed",
            detail=f"expected real directory at {cur}",
            remedy="Run install.sh to provision verified KaTeX assets.",
        )
    for sub in _KATEX_SUBDIRS:
        sub_dir = cur / sub
        if _is_link_or_junction(sub_dir) or not sub_dir.is_dir():
            raise _katex_integrity_error(
                f"expected real subdirectory {sub!r} under {cur}"
            )
    return cur


def _read_verified_katex_fd(fd: int, rel_path: str, expected_sha: str) -> bytes:
    """Validate regular file, enforce size cap, read once, and verify SHA-256."""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _katex_integrity_error(
                f"KaTeX asset {rel_path} is not a regular file"
            )
        if st.st_size > _MAX_KATEX_ASSET_BYTES:
            raise _katex_integrity_error(
                f"KaTeX asset {rel_path} exceeds {_MAX_KATEX_ASSET_BYTES} bytes "
                f"(got {st.st_size})"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(_MAX_KATEX_ASSET_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > _MAX_KATEX_ASSET_BYTES:
        raise _katex_integrity_error(
            f"KaTeX asset {rel_path} exceeded {_MAX_KATEX_ASSET_BYTES} bytes during read"
        )
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != expected_sha:
        raise _katex_integrity_error(
            f"SHA-256 mismatch for {rel_path}: "
            f"expected {expected_sha}, got {actual_sha}"
        )
    return data


def _copy_verified_katex_assets(tools_home: Path, katex_dst: Path) -> None:
    """Copy allowlisted KaTeX dist/ assets after O_NOFOLLOW + size + SHA-256 verification."""
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    use_dir_fd = _KATEX_DIR_FD_SUPPORTED
    if use_dir_fd:
        dir_fds = _open_katex_dir_fds(tools_home)
        katex_npm: Path | None = None
    else:
        dir_fds = {}
        katex_npm = _validate_katex_paths_fallback(tools_home)

    try:
        katex_dst.mkdir()
        created_subdirs = {""}
        for rel_path, expected_sha in KATEX_ASSET_SHA256.items():
            subdir, _, filename = rel_path.rpartition("/")
            try:
                if use_dir_fd:
                    fd = os.open(filename, open_flags, dir_fd=dir_fds[subdir])
                else:
                    assert katex_npm is not None
                    src = katex_npm / rel_path
                    if _is_link_or_junction(src):
                        raise _katex_integrity_error(
                            f"refusing symlinked KaTeX asset: {rel_path}"
                        )
                    fd = os.open(str(src), open_flags)
            except OSError as exc:
                raise _katex_integrity_error(f"cannot open {rel_path}: {exc}") from None
            data = _read_verified_katex_fd(fd, rel_path, expected_sha)
            if subdir not in created_subdirs:
                (katex_dst / subdir).mkdir(parents=True, exist_ok=True)
                created_subdirs.add(subdir)
            (katex_dst / rel_path).write_bytes(data)
    finally:
        for fd in dir_fds.values():
            os.close(fd)


# Ordered most-specific suffix first. Matching stops at the first hit.
VIEWER_MAP: list[tuple[str, str]] = [
    (".afdb.json", "plddt-viewer.html"),
    (".pae.json", "pae-viewer.html"),
    (".gnomad-constraint.json", "constraint-viewer.html"),
    (".tissue.json", "expression-viewer.html"),
    (".tournament.json", "tournament-viewer.html"),
    (".pockets.json", "pockets-viewer.html"),
    (".predict.json", "admet-viewer.html"),
    (".docking_result.json", "docking-scores-viewer.html"),
    (".3d.sdf", "sdf-viewer.html"),
    (".cif", "structure-viewer.html"),
    (".poses.pdbqt", "docking-viewer.html"),
    (".receptor.pdbqt", "docking-viewer.html"),
    (".brics.json", "brics-viewer.html"),
    (".json", "json-viewer.html"),  # fallback for any .json
]


def viewer_url_for(
    filename: str,
    artifact_dir: str,
    bundled: bool = True,
) -> str | None:
    """Return viewer URL with ?file= param, or None if no viewer matches.

    The artifact_dir is the relative path to the artifact directory from
    the project root (e.g., "raw/structures"). The viewer HTML lives in
    viewers/ under the site output. The ?file= path is relative to the
    viewer's location in the output directory.

    When *bundled* is True (default), raw/ is copied into _site/ so
    viewers reach artifacts via ``../raw/…``.  When False, the old
    ``../../raw/…`` paths are used for an unbundled layout.
    """
    lower = filename.lower()
    prefix = ".." if bundled else "../.."
    for suffix, viewer in VIEWER_MAP:
        if lower.endswith(suffix):
            return f"viewers/{viewer}?file={prefix}/{artifact_dir}/{filename}"
    return None


_MARKDOWN_LINK_RE = re.compile(r"!?\[(?:[^\]]*)\]\(([^)]+)\)")


def _strip_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans from markdown.

    This prevents code content (especially SMILES notation) from being
    matched as markdown links by the link validator.
    """
    # Remove fenced code blocks (```...```)
    text = re.sub(r"```[\s\S]*?```", "", text)
    # Remove inline code spans (`...`)
    text = re.sub(r"`[^`]+`", "", text)
    return text


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------


def _collect_accepted_work_orders(
    project_root: Path,
) -> list[dict[str, Any]]:
    """Return all scientifically_accepted work-order revisions, sorted by id."""
    records = controlstore.list_records(
        project_root,
        "work-order",
        filter_fn=lambda r: r.get("state") == "scientifically_accepted",
    )
    # Deterministic sort: by id, then by revision
    records.sort(key=lambda r: (r.get("id", ""), r.get("revision", 0)))
    return records


def _collect_findings(
    project_root: Path,
    work_orders: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collect Layer 1 findings from accepted work orders.

    Returns a list of finding dicts with metadata for template rendering.
    """
    findings: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for wo in work_orders:
        deliverables_raw = wo.get("deliverables", {})
        if not isinstance(deliverables_raw, dict):
            continue
        deliverables = normalize_deliverables(deliverables_raw)
        layer_1 = deliverables.get("layer_1", [])
        if not isinstance(layer_1, list):
            continue

        # Collect artifact classes for provenance linking
        layer_0_classes = deliverables.get("layer_0_classes", [])
        if not isinstance(layer_0_classes, list):
            layer_0_classes = []

        ac_links = [
            {
                "name": ac,
                "html_filename": f"artifact_{re.sub(r'[^a-zA-Z0-9_-]', '_', ac)}.html",
            }
            for ac in sorted(layer_0_classes)
        ]

        for rel_path in sorted(layer_1):
            if rel_path in seen_paths:
                continue
            seen_paths.add(rel_path)

            resolved = confine_path(project_root, Path(rel_path))
            if resolved is None or not resolved.is_file():
                continue

            content = resolved.read_text(encoding="utf-8", errors="replace")

            # Derive a title from the first markdown heading, or the filename
            title = Path(rel_path).stem.replace("-", " ").replace("_", " ").title()
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith("# "):
                    title = stripped[2:].strip()
                    break

            # Sanitise the filename for HTML output (use full rel_path for uniqueness)
            safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", str(Path(rel_path)))
            html_filename = f"finding_{safe_name}.html"

            findings.append(
                {
                    "title": title,
                    "source_path": rel_path,
                    "html_filename": html_filename,
                    "content": content,
                    "work_order_id": wo.get("id", ""),
                    "revision": wo.get("revision", 0),
                    "requested_role": wo.get("requested_role", ""),
                    "state": wo.get("state", ""),
                    "stage": wo.get("stage", ""),
                    "cycle": wo.get("cycle", ""),
                    "artifact_classes": ac_links,
                }
            )

    return findings


def _collect_artifact_classes(
    project_root: Path,
    work_orders: list[dict[str, Any]],
    bundled: bool = True,
) -> list[dict[str, Any]]:
    """Collect unique Layer 0 artifact classes referenced by accepted WOs.

    Returns a list of artifact-class dicts for template rendering.
    """
    # Gather unique classes and their referencing work orders
    class_to_wos: dict[str, list[dict[str, Any]]] = {}
    for wo in work_orders:
        deliverables_raw = wo.get("deliverables", {})
        if not isinstance(deliverables_raw, dict):
            continue
        deliverables = normalize_deliverables(deliverables_raw)
        layer_0_classes = deliverables.get("layer_0_classes", [])
        if not isinstance(layer_0_classes, list):
            continue
        for ac in layer_0_classes:
            class_to_wos.setdefault(ac, []).append(wo)

    result: list[dict[str, Any]] = []
    for ac_name in sorted(class_to_wos):
        normalized = normalize_artifact_class(ac_name)
        rel_dir = ARTIFACT_DIRS.get(normalized)
        if rel_dir is None:
            # Unknown artifact class — skip rather than using unsanitized fallback
            continue
        art_dir = project_root / rel_dir

        artifacts: list[dict[str, str]] = []
        raw_root = project_root / "raw"
        if (
            art_dir.is_dir()
            and not _is_link_or_junction(raw_root)
            and not _is_link_or_junction(art_dir)
        ):
            root_resolved = project_root.resolve()
            for child in sorted(art_dir.iterdir()):
                if _is_link_or_junction(child) or not child.is_file():
                    continue
                if _is_excluded_raw_name(child.name) or _is_excluded_raw_suffix(
                    child.name
                ):
                    continue
                if child.name.endswith(".meta.json") or child.name.endswith(
                    ".analysis.json"
                ):
                    continue
                # Confine resolved path within project root
                if not child.resolve().is_relative_to(root_resolved):
                    continue
                artifacts.append(
                    {
                        "name": child.name,
                        "rel_path": str(child.relative_to(project_root)),
                        "viewer_url": viewer_url_for(
                            child.name, rel_dir, bundled=bundled
                        ),
                    }
                )

        safe_ac_name = re.sub(r"[^a-zA-Z0-9_-]", "_", ac_name)
        result.append(
            {
                "name": ac_name,
                "html_filename": f"artifact_{safe_ac_name}.html",
                "artifact_dir": rel_dir,
                "count": len(artifacts),
                "artifacts": artifacts,
                "work_orders": class_to_wos[ac_name],
            }
        )

    return result


def _collect_program_state(project_root: Path) -> list[dict[str, Any]]:
    """Collect program-state markdown documents for site rendering.

    Walks ``program-state/`` under *project_root* for ``.md`` files.
    Returns a sorted list of dicts with title, content, source_file,
    and html_filename.  Returns an empty list if the directory does not
    exist.
    """
    ps_dir = project_root / "program-state"
    if not ps_dir.is_dir():
        return []

    root_resolved = project_root.resolve()
    docs: list[dict[str, Any]] = []
    for md_file in sorted(ps_dir.iterdir()):
        if not md_file.is_file() or md_file.suffix != ".md":
            continue
        # Confine symlinks to project root
        if not md_file.resolve().is_relative_to(root_resolved):
            continue

        content = md_file.read_text(encoding="utf-8", errors="replace")

        # Extract title from first ``# `` heading; fallback to filename stem
        title = md_file.stem.replace("-", " ").replace("_", " ").title()
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                title = stripped[2:].strip()
                break

        source_file = f"program-state/{md_file.name}"
        safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", md_file.stem)
        html_filename = f"program_state_{safe_stem}.html"

        docs.append(
            {
                "title": title,
                "source_file": source_file,
                "content": content,
                "html_filename": html_filename,
            }
        )

    return docs


def _collect_executive(project_root: Path) -> dict[str, Any] | None:
    """Collect the executive summary document for site rendering.

    Reads ``executive/program-summary.md`` if it exists.  Returns a dict
    with ``content`` and ``title``, or *None* if the file is absent.
    """
    resolved = confine_path(project_root, Path("executive/program-summary.md"))
    if resolved is None or not resolved.is_file():
        return None

    content = resolved.read_text(encoding="utf-8", errors="replace")

    # Extract title from first ``# `` heading; fallback to "Executive Summary"
    title = "Executive Summary"
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            break

    return {"content": content, "title": title}


def _collect_retrospectives(retro_dir: Path) -> list[dict[str, Any]]:
    """Collect retrospective markdown files from *retro_dir*.

    Walks the directory for ``.md`` files, extracts a title from the
    first ``# `` heading, and returns a sorted list of dicts with title,
    content, source_file, and html_filename.

    Symlinks are confined to *retro_dir* itself (not the project root).
    """
    retro_resolved = retro_dir.resolve()
    docs: list[dict[str, Any]] = []

    for md_file in sorted(retro_dir.rglob("*.md")):
        if not md_file.is_file():
            continue
        # Confine symlinks within the retrospectives directory
        if not md_file.resolve().is_relative_to(retro_resolved):
            continue

        content = md_file.read_text(encoding="utf-8", errors="replace")

        # Extract title from first ``# `` heading; fallback to filename stem
        title = md_file.stem.replace("-", " ").replace("_", " ").title()
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                title = stripped[2:].strip()
                break

        source_file = md_file.name
        safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", md_file.stem)
        html_filename = f"retrospective_{safe_stem}.html"

        docs.append(
            {
                "title": title,
                "content": content,
                "source_file": source_file,
                "html_filename": html_filename,
            }
        )

    # Sort by source_file for determinism
    docs.sort(key=lambda d: d["source_file"])
    return docs


def _collect_gates(project_root: Path) -> list[dict[str, Any]]:
    """Collect gate documents from ``gates/stage*/`` subdirectories.

    Returns a sorted list of gate dicts.  Returns an empty list when the
    ``gates/`` directory does not exist.
    """
    gates_dir = project_root / "gates"
    if not gates_dir.is_dir():
        return []

    root_resolved = project_root.resolve()
    gates: list[dict[str, Any]] = []

    for stage_dir in sorted(gates_dir.iterdir()):
        if not stage_dir.is_dir() or not stage_dir.name.startswith("stage"):
            continue
        # Confine the stage directory itself
        if not stage_dir.resolve().is_relative_to(root_resolved):
            continue

        stage_name = stage_dir.name
        for md_file in sorted(stage_dir.iterdir()):
            if not md_file.is_file() or md_file.suffix != ".md":
                continue
            # Confine each file
            if not md_file.resolve().is_relative_to(root_resolved):
                continue

            content = md_file.read_text(encoding="utf-8", errors="replace")

            # Extract title from first ``# `` heading; fallback to filename
            title = md_file.stem.replace("-", " ").replace("_", " ").title()
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith("# "):
                    title = stripped[2:].strip()
                    break

            source_path = f"gates/{stage_name}/{md_file.name}"
            safe_name = re.sub(
                r"[^a-zA-Z0-9_-]",
                "_",
                f"{stage_name}_{md_file.stem}",
            )
            html_filename = f"gate_{safe_name}.html"

            gates.append(
                {
                    "stage_name": stage_name,
                    "title": title,
                    "content": content,
                    "source_path": source_path,
                    "html_filename": html_filename,
                }
            )

    # Sort by stage_name then source_path for determinism
    gates.sort(key=lambda g: (g["stage_name"], g["source_path"]))
    return gates


# ---------------------------------------------------------------------------
# Link validation
# ---------------------------------------------------------------------------


def _validate_links(
    project_root: Path,
    work_orders: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Validate internal links in Layer 1 deliverables.

    Returns a list of issue dicts for broken/escaped links.
    """
    issues: list[dict[str, str]] = []
    root_resolved = project_root.resolve()

    for wo in work_orders:
        deliverables_raw = wo.get("deliverables", {})
        if not isinstance(deliverables_raw, dict):
            continue
        deliverables = normalize_deliverables(deliverables_raw)
        layer_1 = deliverables.get("layer_1", [])
        if not isinstance(layer_1, list):
            continue

        for rel_path in sorted(layer_1):
            resolved = confine_path(project_root, Path(rel_path))
            if resolved is None:
                issues.append(
                    {
                        "file": str(rel_path),
                        "issue": "path escapes project root",
                    }
                )
                continue
            if not resolved.is_file():
                issues.append(
                    {
                        "file": str(rel_path),
                        "issue": "file does not exist",
                    }
                )
                continue

            content = resolved.read_text(encoding="utf-8", errors="replace")
            content_no_code = _strip_code(
                content
            )  # Strip code to avoid SMILES false positives
            for m in _MARKDOWN_LINK_RE.finditer(content_no_code):
                target = m.group(1).strip()
                # Skip external URLs
                if target.startswith("http://") or target.startswith("https://"):
                    continue
                # Strip fragment identifiers
                target_no_fragment = target.split("#")[0]
                if not target_no_fragment:
                    continue  # pure fragment link
                # Resolve relative to the file's directory
                link_resolved = (resolved.parent / target_no_fragment).resolve()
                if not link_resolved.is_relative_to(root_resolved):
                    issues.append(
                        {
                            "file": str(rel_path),
                            "link": target,
                            "issue": "link escapes project root",
                        }
                    )
                elif not link_resolved.exists():
                    issues.append(
                        {
                            "file": str(rel_path),
                            "link": target,
                            "issue": "broken link — target does not exist",
                        }
                    )

        # Also validate that declared layer_0_classes have artifacts
        layer_0_classes = deliverables.get("layer_0_classes", [])
        if isinstance(layer_0_classes, list):
            for ac in sorted(layer_0_classes):
                normalized = normalize_artifact_class(ac)
                rel_dir = ARTIFACT_DIRS.get(normalized)
                if rel_dir is None:
                    issues.append(
                        {
                            "artifact_class": ac,
                            "issue": f"unknown artifact class: {ac!r}",
                        }
                    )
                    continue
                art_dir = project_root / rel_dir
                if not art_dir.is_dir():
                    issues.append(
                        {
                            "artifact_class": ac,
                            "issue": f"artifact directory does not exist: {rel_dir}",
                        }
                    )

    return issues


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _build_nav_sections(
    program_state_docs: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    artifact_classes: list[dict[str, Any]],
    active_filename: str | None = None,
    executive: dict[str, Any] | None = None,
    gates: list[dict[str, Any]] | None = None,
    work_orders_with_pages: list[dict[str, Any]] | None = None,
    has_retrospectives: bool = False,
) -> list[dict[str, Any]]:
    """Build sidebar nav_sections with the current page marked active."""
    sections: list[dict[str, Any]] = []

    # Executive Summary at the top
    if executive is not None:
        sections.append(
            {
                "title": "Executive Summary",
                "links": [
                    {
                        "label": executive.get("title", "Executive Summary"),
                        "url": "executive.html",
                        "active": "executive.html" == active_filename,
                    },
                ],
            }
        )

    if program_state_docs:
        sections.append(
            {
                "title": "Program State",
                "links": [
                    {
                        "label": doc["title"],
                        "url": doc["html_filename"],
                        "active": doc["html_filename"] == active_filename,
                    }
                    for doc in program_state_docs
                ],
            }
        )

    # Findings grouped by discipline subdirectory
    if findings:
        # Parse discipline groups from source_path
        # e.g. "findings/structural-biology/analysis.md" → "structural-biology"
        grouped: dict[str, list[dict[str, Any]]] = {}
        ungrouped: list[dict[str, Any]] = []
        for f in findings:
            parts = Path(f["source_path"]).parts
            # If path is like findings/<discipline>/<file>.md, group by discipline
            if len(parts) >= 3 and parts[0] == "findings":
                discipline = parts[1]
                grouped.setdefault(discipline, []).append(f)
            else:
                ungrouped.append(f)

        # Build findings links: ungrouped first, then each discipline
        findings_links: list[dict[str, Any]] = []
        for f in ungrouped:
            findings_links.append(
                {
                    "label": f["title"],
                    "url": f["html_filename"],
                    "active": f["html_filename"] == active_filename,
                }
            )
        for discipline in sorted(grouped):
            display_name = discipline.replace("-", " ").replace("_", " ").title()
            findings_links.append(
                {
                    "label": f"— {display_name} —",
                    "url": "",
                    "active": False,
                    "is_group_header": True,
                }
            )
            for f in grouped[discipline]:
                findings_links.append(
                    {
                        "label": f["title"],
                        "url": f["html_filename"],
                        "active": f["html_filename"] == active_filename,
                    }
                )

        sections.append(
            {
                "title": "Findings",
                "links": findings_links,
            }
        )

    # Operations section — per-work-order pages
    if work_orders_with_pages:
        sections.append(
            {
                "title": "Operations",
                "links": [
                    {
                        "label": f"{wo['id']}-r{wo['revision']}",
                        "url": wo["html_filename"],
                        "active": wo["html_filename"] == active_filename,
                    }
                    for wo in work_orders_with_pages
                ],
            }
        )

    # Gates section
    if gates:
        sections.append(
            {
                "title": "Gates",
                "links": [
                    {
                        "label": g["title"],
                        "url": g["html_filename"],
                        "active": g["html_filename"] == active_filename,
                    }
                    for g in gates
                ],
            }
        )

    if artifact_classes:
        sections.append(
            {
                "title": "Raw Data",
                "links": [
                    {
                        "label": ac["name"],
                        "url": ac["html_filename"],
                        "active": ac["html_filename"] == active_filename,
                    }
                    for ac in artifact_classes
                ],
            }
        )

    # Retrospectives section — only if retrospectives exist
    if has_retrospectives:
        sections.append(
            {
                "title": "Retrospectives",
                "links": [
                    {
                        "label": "Retrospectives",
                        "url": "retrospectives.html",
                        "active": "retrospectives.html" == active_filename,
                    },
                ],
            }
        )

    return sections


def _enrich_findings_with_viewers(
    findings: list[dict[str, Any]],
    artifact_classes: list[dict[str, Any]],
) -> None:
    """Cross-reference finding artifact_classes with full artifact data.

    For each finding, adds a ``viewer_artifacts`` list containing the
    artifacts (with viewer URLs) from each matching artifact class.
    Mutates the finding dicts in place.
    """
    ac_by_name: dict[str, dict[str, Any]] = {ac["name"]: ac for ac in artifact_classes}
    for finding in findings:
        viewer_artifacts: list[dict[str, Any]] = []
        for ac_link in finding.get("artifact_classes", []):
            ac_data = ac_by_name.get(ac_link["name"])
            if ac_data is None:
                continue
            for artifact in ac_data.get("artifacts", []):
                if artifact.get("viewer_url"):
                    viewer_artifacts.append(
                        {
                            "name": artifact["name"],
                            "viewer_url": artifact["viewer_url"],
                            "artifact_class": ac_link["name"],
                        }
                    )
        finding["viewer_artifacts"] = viewer_artifacts


def _strip_leading_h1(text: str) -> str:
    """Strip the first markdown H1 (``# Title``) to avoid duplication with template H1.

    The Jinja2 templates already supply ``<h1>{{ title }}</h1>`` from
    page metadata.  The markdown source typically starts with ``# Title``
    which would produce a second ``<h1>`` after rendering.  Stripping the
    markdown H1 before rendering eliminates the duplicate.

    Only the *first* line matching ``^# `` (single hash + space) is
    removed; deeper headings (``##``, ``###``, …) are left untouched.
    """
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if re.match(r"^# ", line):
            lines.pop(i)
            return "\n".join(lines)
    return text


def _slugify_heading(text: str) -> str:
    """Slugify heading text for use as an HTML ``id`` attribute.

    Lowercases, replaces whitespace runs with single hyphens, and strips
    everything that isn't alphanumeric or a hyphen.

    Example::

        >>> _slugify_heading("Decision DEC-003")
        'decision-dec-003'
    """
    slug = text.lower()
    # Strip non-alphanumeric characters except spaces and hyphens
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    # Collapse whitespace to single hyphens
    slug = re.sub(r"[\s]+", "-", slug.strip())
    # Collapse multiple hyphens
    slug = re.sub(r"-+", "-", slug)
    return slug


_HEADING_TAG_RE = re.compile(r"<(h[1-6])(\s[^>]*)?>(.+?)</\1>", re.DOTALL)


def _add_heading_ids(html: str) -> str:
    """Add ``id`` attributes to ``<h1>``-``<h6>`` elements.

    Generates stable, slugified IDs from heading text content.
    Duplicate heading text receives ``-1``, ``-2``, … suffixes to keep
    IDs unique within the page.

    Headings that already carry an ``id=`` attribute are left unchanged.
    """
    seen: dict[str, int] = {}

    def _replace(match: re.Match) -> str:  # type: ignore[type-arg]
        tag = match.group(1)  # e.g. "h2"
        attrs = match.group(2)  # existing attributes or None
        content = match.group(3)  # inner HTML

        # Don't overwrite an existing id
        if attrs and "id=" in attrs:
            return match.group(0)

        # Strip inner HTML tags to get plain text for the slug
        plain = re.sub(r"<[^>]+>", "", content)
        slug = _slugify_heading(plain)

        if not slug:
            return match.group(0)

        # De-duplicate
        if slug in seen:
            seen[slug] += 1
            slug = f"{slug}-{seen[slug]}"
        else:
            seen[slug] = 0

        attrs_str = attrs if attrs else ""
        return f'<{tag} id="{slug}"{attrs_str}>{content}</{tag}>'

    return _HEADING_TAG_RE.sub(_replace, html)


_MD_HREF_RE = re.compile(r'href="([^"]*\.md(?:#[^"]*)?)"')


def _rewrite_md_links(html: str) -> str:
    """Rewrite internal ``.md`` links to ``.html`` in rendered HTML.

    Only relative links are rewritten — external URLs (``http://``,
    ``https://``, ``//``) are left unchanged.  Fragment identifiers
    (``#section``) are preserved across the rewrite.

    Examples::

        href="other-page.md"            → href="other-page.html"
        href="other-page.md#section"    → href="other-page.html#section"
        href="../dir/page.md"           → href="../dir/page.html"
        href="https://example.com/f.md" → (unchanged)
    """

    def _replace(match: re.Match) -> str:  # type: ignore[type-arg]
        url = match.group(1)
        # Skip external URLs
        if url.startswith(("http://", "https://", "//")):
            return match.group(0)
        # Split off fragment
        if "#" in url:
            path, fragment = url.split("#", 1)
            fragment = "#" + fragment
        else:
            path = url
            fragment = ""
        # Rewrite .md → .html
        if path.endswith(".md"):
            path = path[:-3] + ".html"
        return f'href="{path}{fragment}"'

    return _MD_HREF_RE.sub(_replace, html)


# ---------------------------------------------------------------------------
# External URL sanitization (#170) — defense-in-depth Layer 1
# ---------------------------------------------------------------------------

# WHATWG URL Standard §4.2 — characters to strip for safe URL comparison.
# Step 1: leading C0 control characters (U+0000-U+001F) and space (U+0020).
_WHATWG_C0_SPACE_RE = re.compile(r"^[\x00-\x20]+")
# Step 3: embedded tab (\t), newline (\n), and carriage return (\r).
_WHATWG_TAB_NL_RE = re.compile(r"[\x09\x0a\x0d]")


def _whatwg_normalize_url(url: str) -> str:
    """Normalize a URL per WHATWG URL Standard §4.2 for safe comparison.

    Step 1: Strip leading C0 control characters (U+0000-U+001F) and space.
    Step 3: Remove embedded tab (``\\t``), newline (``\\n``), and CR (``\\r``).

    This prevents bypasses where browsers strip these characters but Python's
    ``str.lstrip()`` / ``str.strip()`` only strip whitespace.
    """
    cleaned = _WHATWG_C0_SPACE_RE.sub("", url)
    cleaned = _WHATWG_TAB_NL_RE.sub("", cleaned)
    return cleaned


# Match <img ...> tags
_IMG_TAG_RE = re.compile(r"<img\s+[^>]*>", re.IGNORECASE)
# Extract src="..." from an img tag
_IMG_SRC_RE = re.compile(r'src="([^"]*)"', re.IGNORECASE)

# Match <a href="..."> tags
_A_TAG_RE = re.compile(r"<a\s+([^>]*)>", re.IGNORECASE)
# Extract href="..." from an a tag
_A_HREF_RE = re.compile(r'href="([^"]*)"', re.IGNORECASE)

_DANGEROUS_SCHEMES = ("javascript:", "data:", "vbscript:", "blob:")


def _is_external_url(url: str) -> bool:
    """Return True if *url* is external (has a scheme or is protocol-relative).

    Uses WHATWG normalization (C0 control char stripping) and
    ``urllib.parse.urlsplit`` for robust scheme detection.
    """
    from urllib.parse import urlsplit

    normalized = _whatwg_normalize_url(url)
    # Normalize backslashes → forward slashes (WHATWG URL Standard §4.2).
    normalized = normalized.replace("\\", "/")
    # Protocol-relative URLs: //host/…
    if normalized.startswith("//"):
        return True
    parsed = urlsplit(normalized)
    # Any non-empty scheme means the URL is absolute / external.
    return bool(parsed.scheme)


# Module-level state for security warning aggregation across render calls.
# Cleared at the start of each _render_site() invocation.
_security_warnings: list[str] = []
_current_source_path: str = "<unknown>"


def _sanitize_external_urls(html: str) -> tuple[str, list[str]]:
    """Neutralize external URLs in rendered HTML.

    Designed for mistune's HTML output format (double-quoted attributes,
    no srcset). If reused for arbitrary HTML from other sources, additional
    attribute quoting patterns would need to be handled.

    - External ``<img src>`` tags → visible placeholder
    - ``data:`` URI ``<img>`` tags → visible placeholder
    - Dangerous-scheme ``<a href>`` → href removed
    - External ``<a href>`` → rel/target safety attributes added

    Returns ``(sanitized_html, list_of_warning_strings)``.
    """
    from html import escape as html_escape

    warnings: list[str] = []

    def _replace_img(match: re.Match) -> str:  # type: ignore[type-arg]
        tag = match.group(0)
        src_match = _IMG_SRC_RE.search(tag)
        if not src_match:
            return tag
        url = src_match.group(1)
        if _is_external_url(url):
            safe_url = html_escape(url, quote=True)
            warnings.append(f"blocked external image: {url}")
            return (
                f'<span class="blocked-image" '
                f'title="External image blocked: {safe_url}">'
                f"[external image removed — {safe_url}]</span>"
            )
        if _whatwg_normalize_url(url.lower()).startswith(("data:",)):
            warnings.append(f"blocked data URI image: {url[:80]}")
            return '<span class="blocked-image">[data URI image removed]</span>'
        return tag  # relative/internal images are fine

    def _replace_a(match: re.Match) -> str:  # type: ignore[type-arg]
        attrs = match.group(1)
        href_match = _A_HREF_RE.search(attrs)
        if not href_match:
            return match.group(0)
        url = href_match.group(1)
        if _whatwg_normalize_url(url.lower()).startswith(_DANGEROUS_SCHEMES):
            warnings.append(f"blocked dangerous link scheme: {url[:80]}")
            new_attrs = _A_HREF_RE.sub('href="#"', attrs)
            return f'<a {new_attrs} class="blocked-link">'
        if _is_external_url(url):
            if "rel=" not in attrs.lower():
                attrs += ' rel="nofollow noopener noreferrer"'
            if "target=" not in attrs.lower():
                attrs += ' target="_blank"'
            return f"<a {attrs}>"
        return match.group(0)

    html = _IMG_TAG_RE.sub(_replace_img, html)
    html = _A_TAG_RE.sub(_replace_a, html)
    return html, warnings


def _dedent_tables(text: str) -> str:
    """Dedent pipe tables that are indented inside list items.

    Mistune's table plugin only recognises tables starting at column 0.
    This preprocessor finds contiguous blocks of lines starting with
    optional whitespace followed by a pipe character, and strips the
    common leading whitespace so the table parser can recognise them.
    """
    lines = text.split("\n")
    result = []
    i = 0
    while i < len(lines):
        # Detect start of a potential indented table block
        if re.match(r"^\s+\|", lines[i]):
            # Collect contiguous indented-pipe lines
            block = []
            while i < len(lines) and re.match(r"^\s+\|", lines[i]):
                block.append(lines[i])
                i += 1
            # Only dedent if it looks like a table (has separator row)
            if len(block) >= 2 and re.search(r"[-:]+\s*\|", block[1]):
                # Find common leading whitespace
                leading = min(len(line) - len(line.lstrip()) for line in block)
                result.extend(line[leading:] for line in block)
            else:
                result.extend(block)
        else:
            result.append(lines[i])
            i += 1
    return "\n".join(result)


def _render_site(
    project_root: Path,
    output_dir: Path,
    work_orders: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    artifact_classes: list[dict[str, Any]],
    program_state_docs: list[dict[str, Any]] | None = None,
    executive: dict[str, Any] | None = None,
    gates: list[dict[str, Any]] | None = None,
    retrospectives: list[dict[str, Any]] | None = None,
) -> int:
    """Render all pages into *output_dir* using Jinja2. Returns page count."""
    global _security_warnings, _current_source_path
    _security_warnings = []
    _current_source_path = "<unknown>"

    import mistune
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    if program_state_docs is None:
        program_state_docs = []
    if gates is None:
        gates = []

    # Build work-order page metadata with html_filename for each accepted WO
    work_orders_with_pages: list[dict[str, Any]] = []
    for wo in work_orders:
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", wo.get("id", ""))
        html_filename = f"workorder_{safe_id}_r{wo.get('revision', 0)}.html"
        work_orders_with_pages.append({**wo, "html_filename": html_filename})

    has_retrospectives = bool(retrospectives)

    # Enrich findings with viewer link data before rendering
    _enrich_findings_with_viewers(findings, artifact_classes)

    template_dir = Path(__file__).resolve().parent.parent / "site_templates"
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(["html"]),
    )
    from markupsafe import Markup

    _md = mistune.create_markdown(
        escape=True, plugins=["table", "strikethrough", "math"]
    )

    def _render_markdown(text: str) -> Markup:
        """Render markdown with H1 de-dup, heading IDs, .md link rewriting, and URL sanitization."""
        text = _strip_leading_h1(text)
        text = _dedent_tables(text)
        html = _md(text)
        html = _add_heading_ids(html)
        html = _rewrite_md_links(html)
        html, warnings = _sanitize_external_urls(html)
        for w in warnings:
            _security_warnings.append(f"{_current_source_path}: {w}")
        return Markup(html)

    env.filters["markdown"] = _render_markdown

    # Copy viewers into output
    viewers_src = template_dir / "viewers"
    if viewers_src.is_dir():
        viewers_dst = output_dir / "viewers"
        shutil.copytree(str(viewers_src), str(viewers_dst))

    # Copy KaTeX assets for math rendering after per-file SHA-256 verification.
    # KaTeX is provisioned into ${OASE_TOOLS_HOME}/npm/node_modules/katex/dist/
    # by install.sh; verifying every allowlisted asset protects generated sites
    # against tampering on shared writable tool volumes.
    tools_home = Path(os.environ.get("OASE_TOOLS_HOME", "/scion-volumes/tools"))
    katex_dst = output_dir / "katex"
    _copy_verified_katex_assets(tools_home, katex_dst)

    # Helper for nav_sections kwargs shared across all pages
    def _nav(active: str | None = None) -> list[dict[str, Any]]:
        return _build_nav_sections(
            program_state_docs,
            findings,
            artifact_classes,
            active_filename=active,
            executive=executive,
            gates=gates,
            work_orders_with_pages=work_orders_with_pages,
            has_retrospectives=has_retrospectives,
        )

    pages_rendered = 0

    # --- Index page ---
    index_tmpl = env.get_template("index.html")
    # Build executive excerpt for the landing page
    executive_content = None
    if executive is not None:
        raw = executive["content"]
        # Extract first paragraph (up to first blank line) or ~200 chars
        paragraphs = raw.split("\n\n")
        # Skip the title line if present
        excerpt_parts = []
        chars = 0
        for para in paragraphs:
            stripped = para.strip()
            if not stripped:
                continue
            # Skip heading lines for excerpt
            if stripped.startswith("# "):
                continue
            excerpt_parts.append(stripped)
            chars += len(stripped)
            if chars >= 200:
                break
        executive_content = "\n\n".join(excerpt_parts)

    _current_source_path = (
        executive.get("source_file", "executive") if executive else "<unknown>"
    )
    index_html = index_tmpl.render(
        cli_version=CLI_VERSION,
        work_orders=work_orders,
        findings=findings,
        artifact_classes=artifact_classes,
        program_state_docs=program_state_docs,
        executive_content=executive_content,
        executive=executive,
        gates=gates,
        work_order_pages=work_orders_with_pages,
        has_retrospectives=has_retrospectives,
        accepted_revisions=[f"{wo['id']}-r{wo['revision']}" for wo in work_orders],
        pages_rendered=0,  # placeholder, updated after all rendering
        nav_sections=_nav("index.html"),
    )
    (output_dir / "index.html").write_text(index_html, encoding="utf-8")
    pages_rendered += 1

    # --- Executive page ---
    if executive is not None:
        _current_source_path = executive.get("source_file", "executive")
        exec_tmpl = env.get_template("executive.html")
        html = exec_tmpl.render(
            cli_version=CLI_VERSION,
            content=executive["content"],
            title=executive["title"],
            nav_sections=_nav("executive.html"),
        )
        (output_dir / "executive.html").write_text(html, encoding="utf-8")
        pages_rendered += 1

    # --- Gate pages ---
    if gates:
        gate_tmpl = env.get_template("gate.html")
        for gate in gates:
            _current_source_path = gate.get(
                "source_file", gate.get("html_filename", "<unknown>")
            )
            html = gate_tmpl.render(
                cli_version=CLI_VERSION,
                nav_sections=_nav(gate["html_filename"]),
                **gate,
            )
            (output_dir / gate["html_filename"]).write_text(html, encoding="utf-8")
            pages_rendered += 1

    # --- Finding pages ---
    finding_tmpl = env.get_template("finding.html")
    for finding in findings:
        _current_source_path = finding.get(
            "source_file", finding.get("html_filename", "<unknown>")
        )
        html = finding_tmpl.render(
            cli_version=CLI_VERSION,
            nav_sections=_nav(finding["html_filename"]),
            **finding,
        )
        (output_dir / finding["html_filename"]).write_text(html, encoding="utf-8")
        pages_rendered += 1

    # --- Artifact class pages ---
    artifact_tmpl = env.get_template("artifact.html")
    for ac in artifact_classes:
        html = artifact_tmpl.render(
            cli_version=CLI_VERSION,
            artifact_class=ac["name"],
            artifact_dir=ac["artifact_dir"],
            artifacts=ac["artifacts"],
            work_orders=ac["work_orders"],
            nav_sections=_nav(ac["html_filename"]),
        )
        (output_dir / ac["html_filename"]).write_text(html, encoding="utf-8")
        pages_rendered += 1

    # --- Program state pages ---
    ps_tmpl = env.get_template("program_state.html")
    for doc in program_state_docs:
        _current_source_path = doc.get(
            "source_file", doc.get("html_filename", "<unknown>")
        )
        html = ps_tmpl.render(
            cli_version=CLI_VERSION,
            title=doc["title"],
            content=doc["content"],
            source_file=doc["source_file"],
            nav_sections=_nav(doc["html_filename"]),
        )
        (output_dir / doc["html_filename"]).write_text(html, encoding="utf-8")
        pages_rendered += 1

    # --- Work order pages ---
    wo_tmpl = env.get_template("workorder.html")
    for wo_page in work_orders_with_pages:
        # Cross-reference: findings produced by this WO
        linked_findings = [
            f for f in findings if f.get("work_order_id") == wo_page.get("id")
        ]
        # Cross-reference: artifact classes referencing this WO
        linked_artifact_classes = [
            ac
            for ac in artifact_classes
            if any(w.get("id") == wo_page.get("id") for w in ac.get("work_orders", []))
        ]
        html = wo_tmpl.render(
            cli_version=CLI_VERSION,
            wo=wo_page,
            linked_findings=linked_findings,
            linked_artifact_classes=linked_artifact_classes,
            nav_sections=_nav(wo_page["html_filename"]),
        )
        (output_dir / wo_page["html_filename"]).write_text(html, encoding="utf-8")
        pages_rendered += 1

    # --- Retrospectives page ---
    if retrospectives:
        _current_source_path = "retrospectives"
        retro_tmpl = env.get_template("retrospectives.html")
        html = retro_tmpl.render(
            cli_version=CLI_VERSION,
            retrospectives=retrospectives,
            nav_sections=_nav("retrospectives.html"),
        )
        (output_dir / "retrospectives.html").write_text(html, encoding="utf-8")
        pages_rendered += 1

    # Re-render index with actual page count for determinism
    _current_source_path = (
        executive.get("source_file", "executive") if executive else "<unknown>"
    )
    index_html = index_tmpl.render(
        cli_version=CLI_VERSION,
        work_orders=work_orders,
        findings=findings,
        artifact_classes=artifact_classes,
        program_state_docs=program_state_docs,
        executive_content=executive_content,
        executive=executive,
        gates=gates,
        work_order_pages=work_orders_with_pages,
        has_retrospectives=has_retrospectives,
        accepted_revisions=[f"{wo['id']}-r{wo['revision']}" for wo in work_orders],
        pages_rendered=pages_rendered,
        nav_sections=_nav("index.html"),
    )
    (output_dir / "index.html").write_text(index_html, encoding="utf-8")

    return pages_rendered


# ---------------------------------------------------------------------------
# Click group
# ---------------------------------------------------------------------------


@click.group(cls=OASEGroup)
def site() -> None:
    """Deterministic site build from accepted work-order deliverables."""


# ---------------------------------------------------------------------------
# Prerequisite check — all WOs must be accepted before site build
# ---------------------------------------------------------------------------


def _check_all_accepted(project_root: Path, emit: Any) -> None:
    """Verify every work order is in ``scientifically_accepted`` state.

    Lists all work orders (latest revision per ID), checks each state,
    and raises ``ArtifactError`` with a status table if any are not yet
    accepted.  Called by ``build_cmd`` before starting the build.
    """
    all_records = controlstore.list_records(project_root, "work-order")
    if not all_records:
        return  # No WOs at all — the existing "no accepted WOs" guard handles this.

    # Deduplicate to latest revision per ID.
    by_id: dict[str, dict[str, Any]] = {}
    for r in all_records:
        wo_id = r.get("id", "")
        existing = by_id.get(wo_id)
        if existing is None or r.get("revision", 0) > existing.get("revision", 0):
            by_id[wo_id] = r
    latest = sorted(by_id.values(), key=lambda r: r.get("id", ""))

    not_accepted: list[dict[str, Any]] = []
    for wo in latest:
        if wo.get("state") != "scientifically_accepted":
            not_accepted.append(wo)

    if not not_accepted:
        return  # All accepted — proceed with build.

    # Build status table.
    lines = ["Work order status:"]
    for wo in latest:
        wo_id = wo.get("id", "?")
        wo_state = wo.get("state", "?")
        if wo_state == "scientifically_accepted":
            mark = "✓"
            note = ""
        else:
            mark = "✗"
            if wo_state == "submitted":
                note = " (needs acceptance)"
            elif wo_state in ("draft", "proposed"):
                note = " (needs submission + acceptance)"
            elif wo_state == "committed":
                note = " (needs acceptance)"
            elif wo_state == "validation_failed":
                note = " (needs override or fix)"
            elif wo_state == "mechanically_validated":
                note = " (needs scientific acceptance)"
            else:
                note = f" (state: {wo_state})"
        lines.append(f"  {wo_id:<10} {wo_state:<26} {mark}{note}")

    lines.append("")
    lines.append(
        f"{len(not_accepted)} work order(s) not yet accepted. "
        f"Run `oase workorder accept` on each,\n"
        f"or use `oase workorder accept-all` to validate and accept "
        f"all passing WOs."
    )

    raise ArtifactError(
        f"site build blocked: {len(not_accepted)} work order(s) not in "
        f"scientifically_accepted state",
        detail="\n".join(lines),
        remedy=(
            "run `oase workorder accept` on each work order, "
            "or use `oase workorder accept-all` to batch-accept"
        ),
    )


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


@site.command("build")
@click.option(
    "--output-dir",
    default="_site",
    help="Output directory for the built site (default: _site).",
)
@click.option(
    "--retrospectives-dir",
    default=None,
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="Directory containing retrospective markdown files.",
)
@click.option(
    "--no-bundle-raw",
    is_flag=True,
    default=False,
    help="Do not copy raw/ artifacts into the site output.",
)
@output_options
@pass_state
def build_cmd(
    state: AppState,
    output_dir: str,
    retrospectives_dir: str | None,
    no_bundle_raw: bool,
    as_json: bool,
    quiet: bool,
) -> None:
    """Build a static site from accepted work-order deliverables.

    All work orders must be in ``scientifically_accepted`` state before
    the build can proceed.  Run ``oase workorder accept`` on each, or
    use ``oase workorder accept-all`` to validate and accept all passing
    WOs in one pass.
    """
    emit = emitter(as_json, quiet)
    project = state.project()

    # 0. Prerequisite check — all WOs must be scientifically_accepted.
    _check_all_accepted(project.root, emit)

    # 1. Collect accepted work orders
    work_orders = _collect_accepted_work_orders(project.root)
    if not work_orders:
        raise ArtifactError(
            "no scientifically_accepted work orders found",
            detail="the site build requires at least one accepted revision",
            remedy="accept a work order with `oase workorder accept` first",
        )

    # 2. Collect findings, artifact classes, program state, executive, gates, and retrospectives
    bundled = not no_bundle_raw
    findings = _collect_findings(project.root, work_orders)
    artifact_classes = _collect_artifact_classes(
        project.root, work_orders, bundled=bundled
    )
    program_state_docs = _collect_program_state(project.root)
    executive = _collect_executive(project.root)
    gates = _collect_gates(project.root)

    # Retrospectives — only collected when explicitly opted-in via CLI flag
    retrospectives: list[dict[str, Any]] | None = None
    if retrospectives_dir is not None:
        retrospectives = _collect_retrospectives(Path(retrospectives_dir))

    # 3. Validate links — abort if any are broken
    issues = _validate_links(project.root, work_orders)
    if issues:
        detail_parts = []
        for issue in issues:
            parts = []
            for k, v in sorted(issue.items()):
                parts.append(f"{k}={v}")
            detail_parts.append("; ".join(parts))
        raise ArtifactError(
            f"site build aborted: {len(issues)} broken link(s) or missing reference(s)",
            detail="\n".join(detail_parts),
            remedy="fix the broken links and re-run `oase site build`",
        )

    # 4. Resolve output directory (relative to project root)
    out_path = Path(output_dir)
    if not out_path.is_absolute():
        out_path = project.root / out_path
    # Confine output to project root
    out_resolved = out_path.resolve()
    project_resolved = project.root.resolve()
    if not out_resolved.is_relative_to(project_resolved):
        raise ArtifactError(
            f"output directory escapes project root: {output_dir}",
            detail=f"resolved to {out_resolved}",
            remedy="use a path within the project directory",
        )
    # Guard: output dir must not BE the project root itself (#271).
    # confine_path passes because a path is relative to itself, but
    # the atomic-swap logic would rename the entire project root away.
    if out_resolved == project_resolved:
        raise Refusal(
            "--output-dir must not be the project root itself",
            detail=f"resolved output directory {out_resolved} equals project root",
            remedy="use a subdirectory such as '_site'",
        )
    # Guard: output dir must not be a parent of .oase/ (the control store).
    oase_dir = (project_resolved / ".oase").resolve()
    if oase_dir.is_relative_to(out_resolved) and out_resolved != project_resolved:
        raise Refusal(
            "--output-dir must not contain the .oase control directory",
            detail=f"resolved output directory {out_resolved} is a parent of {oase_dir}",
            remedy="use a subdirectory that does not contain .oase/",
        )

    # 5. Atomic write: render to temp dir, then move into place
    parent_dir = out_path.parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=parent_dir, prefix=".oase-site-"))

    try:
        pages_rendered = _render_site(
            project.root,
            tmp_dir,
            work_orders,
            findings,
            artifact_classes,
            program_state_docs=program_state_docs,
            executive=executive,
            gates=gates,
            retrospectives=retrospectives,
        )
    except Exception:
        # Clean up temp dir on any failure
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    # Check for security warnings from URL sanitization (#170)
    if _security_warnings:
        # Clean up temp dir — build is refused
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # Deduplicate warnings (index re-render can produce duplicates)
        unique_warnings = list(dict.fromkeys(_security_warnings))
        detail_lines = []
        for w in unique_warnings:
            detail_lines.append(f"  • {w}")
        raise Refusal(
            f"site build refused: {len(unique_warnings)} external URL(s) "
            f"blocked in rendered content",
            detail="\n".join(detail_lines),
            remedy=(
                "Remove external image URLs from the source markdown files "
                "listed above. If these are legitimate references, convert "
                "them to text citations."
            ),
        )

    # 5b. Bundle raw/ into tmp_dir before the atomic swap so any failure leaves
    # any previous site build intact.
    if bundled:
        raw_src = project.root / "raw"
        if raw_src.is_dir() and not _is_link_or_junction(raw_src):
            try:
                _bundle_raw_dir(
                    raw_src,
                    tmp_dir / "raw",
                    exclude_dirs=(tmp_dir, out_path),
                )
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

    # Move into final location atomically
    trash_dir = None
    if out_path.exists():
        trash_dir = Path(tempfile.mkdtemp(dir=parent_dir, prefix=".oase-site-old-"))
        shutil.rmtree(trash_dir)  # mkdtemp creates it; we need just the name
        out_path.rename(trash_dir)
    try:
        shutil.move(str(tmp_dir), str(out_path))
    except Exception:
        # Restore old site if move failed
        if trash_dir is not None and trash_dir.exists():
            trash_dir.rename(out_path)
        raise
    # Clean up old site only after new is safely in place
    if trash_dir is not None and trash_dir.exists():
        shutil.rmtree(trash_dir, ignore_errors=True)

    # 6. Record build in publish-state.json
    accepted_revisions = [f"{wo['id']}-r{wo['revision']}" for wo in work_orders]
    publish_state = {
        "last_build_at": _deterministic_build_id(work_orders),
        "accepted_revisions": accepted_revisions,
        "output_dir": str(output_dir),
        "cli_version": CLI_VERSION,
        "pages_rendered": pages_rendered,
    }
    controlstore.write_publish_state(project.root, publish_state)

    # 7. Append event
    controlstore.append_event(
        project.root,
        {
            "type": "site.published",
            "subject_id": None,
            "revision": None,
            "from_state": None,
            "to_state": None,
            "detail": {
                "pages_rendered": pages_rendered,
                "output_dir": str(output_dir),
                "accepted_revisions": accepted_revisions,
            },
        },
    )

    # 8. Output
    if as_json:
        emit.data("pages_rendered", pages_rendered)
        emit.data("output_dir", str(out_path))
        emit.data("accepted_revisions", accepted_revisions)
        emit.data("cli_version", CLI_VERSION)
        emit.path(out_path, role="site_output")
        emit.flush()
        return

    if quiet:
        emit.path(out_path, role="site_output")
        emit.flush()
        return

    emit.line(f"Site built: {pages_rendered} page(s) in {out_path}")
    emit.line(f"  Accepted revisions: {', '.join(accepted_revisions)}")
    emit.line(f"  Findings: {len(findings)}")
    emit.line(f"  Artifact classes: {len(artifact_classes)}")
    emit.path(out_path, role="site_output")
    emit.flush()


# Active browser-executable extensions excluded when bundling raw/ into static
# site output to prevent stored XSS from untrusted third-party raw captures.
_BUNDLED_RAW_EXCLUDED_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pyc",
        ".html",
        ".htm",
        ".xhtml",
        ".xht",
        ".shtml",
        ".mhtml",
        ".mht",
        ".svg",
        ".svgz",
        ".xml",
        ".xsl",
        ".xslt",
        ".rdf",
        ".mml",
        ".js",
        ".mjs",
        ".cjs",
    }
)
_BUNDLED_RAW_EXCLUDED_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".DS_Store",
    }
)


def _is_link_or_junction(obj: Path | os.DirEntry[str]) -> bool:
    """Return True if *obj* is a symlink or a Windows NTFS junction."""
    if obj.is_symlink():
        return True
    is_junc = getattr(obj, "is_junction", None)
    return bool(callable(is_junc) and is_junc())


def _is_excluded_raw_name(name: str) -> bool:
    return name.startswith(".") or name in _BUNDLED_RAW_EXCLUDED_NAMES


def _is_excluded_raw_suffix(name: str) -> bool:
    cleaned = name.rstrip(". ")
    return Path(cleaned).suffix.lower() in _BUNDLED_RAW_EXCLUDED_SUFFIXES


def _bundle_raw_dir(
    raw_src: Path,
    raw_dst: Path,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> None:
    """Copy regular, non-executable files from *raw_src* into *raw_dst*.

    Symlinks and NTFS junctions (files and directories) are skipped rather than
    dereferenced or preserved, preventing file disclosure during static serving
    or ``oase site export``. Hidden entries, bytecode, and active browser-executable
    formats (HTML/XHTML/XML/SVG/JS) are also excluded.
    """
    if _is_link_or_junction(raw_src) or not raw_src.is_dir():
        return
    excluded_resolved = tuple(p.resolve() for p in (raw_dst, *exclude_dirs))
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_binary = getattr(os, "O_BINARY", 0)

    def _copy_tree(src_dir: Path, dst_dir: Path) -> None:
        dst_dir.mkdir(parents=True, exist_ok=True)
        with os.scandir(src_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            name = entry.name
            if _is_excluded_raw_name(name) or _is_link_or_junction(entry):
                continue
            src_path = Path(entry.path)
            src_resolved = src_path.resolve()
            if any(
                src_resolved == ex or src_resolved.is_relative_to(ex)
                for ex in excluded_resolved
            ):
                continue
            dst_path = dst_dir / name
            if entry.is_dir(follow_symlinks=False):
                _copy_tree(src_path, dst_path)
            elif entry.is_file(follow_symlinks=False):
                if _is_excluded_raw_suffix(name):
                    continue
                try:
                    fd = os.open(src_path, os.O_RDONLY | o_nofollow | o_binary)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOENT, errno.EISDIR):
                        continue
                    raise
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    continue
                with os.fdopen(fd, "rb") as src_fh, open(dst_path, "wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)

    _copy_tree(raw_src, raw_dst)


def _deterministic_build_id(work_orders: list[dict[str, Any]]) -> str:
    """Derive a build identifier from the accepted work orders.

    Uses the latest ``committed_at`` or ``created_at`` timestamp from the
    accepted work orders.  Falls back to an empty string if none found.
    This avoids wall-clock timestamps in the publish state, keeping builds
    deterministic given the same input.
    """
    timestamps: list[str] = []
    for wo in work_orders:
        for field in ("committed_at", "created_at"):
            ts = wo.get(field)
            if isinstance(ts, str) and ts:
                timestamps.append(ts)
    return max(timestamps) if timestamps else ""


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


@site.command("validate")
@output_options
@pass_state
def validate_cmd(
    state: AppState,
    as_json: bool,
    quiet: bool,
) -> None:
    """Validate links and references without rendering the site."""
    emit = emitter(as_json, quiet)
    project = state.project()

    # 1. Collect accepted work orders
    work_orders = _collect_accepted_work_orders(project.root)
    if not work_orders:
        raise ArtifactError(
            "no scientifically_accepted work orders found",
            detail="site validation requires at least one accepted revision",
            remedy="accept a work order with `oase workorder accept` first",
        )

    # 2. Collect findings for reporting
    findings = _collect_findings(project.root, work_orders)
    artifact_classes = _collect_artifact_classes(project.root, work_orders)

    # 3. Validate links
    issues = _validate_links(project.root, work_orders)

    accepted_revisions = [f"{wo['id']}-r{wo['revision']}" for wo in work_orders]

    # 4. Output
    if as_json:
        emit.data("accepted_revisions", accepted_revisions)
        emit.data("findings_count", len(findings))
        emit.data("artifact_classes_count", len(artifact_classes))
        emit.data("issues", issues)
        emit.data("valid", len(issues) == 0)
        emit.flush()
    elif quiet:
        if issues:
            for issue in issues:
                parts = []
                for k, v in sorted(issue.items()):
                    parts.append(f"{k}={v}")
                emit.line("; ".join(parts))
        emit.flush()
    else:
        emit.line(f"Site validation: {len(work_orders)} accepted revision(s)")
        emit.line(f"  Revisions: {', '.join(accepted_revisions)}")
        emit.line(f"  Findings: {len(findings)}")
        emit.line(f"  Artifact classes: {len(artifact_classes)}")
        emit.line("")
        if issues:
            emit.line(f"Issues ({len(issues)}):")
            for issue in issues:
                parts = []
                for k, v in sorted(issue.items()):
                    parts.append(f"{k}={v}")
                emit.line(f"  {'; '.join(parts)}")
        else:
            emit.line("No issues found — site is ready to build.")
        emit.flush()

    # Raise AFTER output in all modes
    if issues:
        raise ArtifactError(
            f"site validation failed: {len(issues)} issue(s) found",
            remedy="fix the issues and re-run `oase site validate`",
        )


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


@site.command("export")
@click.option(
    "--output",
    "-o",
    default=None,
    help="Output zip file path (default: <project-slug>-site.zip).",
)
@click.option(
    "--site-dir",
    default="_site",
    help="Site directory to bundle (default: _site).",
)
@pass_state
def export_cmd(state: AppState, output: str | None, site_dir: str) -> None:
    """Create a relocatable zip archive of the built site.

    Packages the site output directory into a standalone zip archive
    with index.html at the root.  Run ``oase site build`` first to
    generate the site.
    """
    project = state.project()
    project_root = project.root
    site_path = confine_path(project_root, Path(site_dir))
    if site_path is None:
        raise UsageError(
            f"site directory escapes project root: {site_dir}",
            remedy="provide a site directory within the project root",
        )

    if not site_path.is_dir():
        raise UsageError(
            f"site directory {site_dir}/ does not exist",
            remedy="run `oase site build` first",
        )

    # Validate index.html exists
    if not (site_path / "index.html").is_file():
        raise UsageError(
            "no index.html found in site directory",
            remedy="run `oase site build` to generate the site",
        )

    # Validate raw/ is bundled
    if not (site_path / "raw").is_dir():
        click.echo(
            "Warning: raw/ not bundled in site. Viewers may not work standalone.",
            err=True,
        )

    # Default output filename
    if output is None:
        slug = project_root.name or "oase-site"
        output = str(project_root / f"{slug}-site.zip")

    out_path = Path(output)
    if not is_safe_to_open(out_path):
        raise Refusal(
            f"refusing to write zip archive through symlink: {out_path}",
            remedy="remove the symlink or specify a regular output path with -o",
        )

    site_resolved = site_path.resolve()
    out_resolved = out_path.resolve()
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root_dir, dirs, files in os.walk(site_path, followlinks=False):
            root_path = Path(root_dir)
            rel_root = root_path.relative_to(site_path)
            in_raw = bool(rel_root.parts and rel_root.parts[0].lower() == "raw")
            # Skip hidden dirs, symlinked/junctioned dirs, and excluded raw/ dirs (e.g. __pycache__)
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and not _is_link_or_junction(root_path / d)
                and not (in_raw and _is_excluded_raw_name(d))
            ]
            for f in files:
                if f.startswith("."):
                    continue
                full = root_path / f
                if _is_link_or_junction(full):
                    continue
                try:
                    if not stat.S_ISREG(full.lstat().st_mode):
                        continue
                    full_resolved = full.resolve()
                except (OSError, RuntimeError):
                    continue
                if full_resolved == out_resolved or not full_resolved.is_relative_to(
                    site_resolved
                ):
                    continue
                arcname = full.relative_to(site_path)
                if (
                    arcname.parts
                    and arcname.parts[0].lower() == "raw"
                    and (
                        _is_excluded_raw_name(full.name)
                        or _is_excluded_raw_suffix(full.name)
                    )
                ):
                    continue
                zf.write(full, arcname)

    click.echo(f"Site exported to {out_path} ({out_path.stat().st_size} bytes)")
