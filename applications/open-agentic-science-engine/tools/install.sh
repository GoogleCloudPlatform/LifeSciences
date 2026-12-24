#!/usr/bin/env bash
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

# OASE tools environment setup
# Creates a Python venv, installs pip dependencies, and provisions
# non-pip tools used by OASE agent skills. Some tools are downloaded;
# Hypex is built from a pinned source revision in the deployment.
#
# Usage:
#   cd tools && ./install.sh              # fresh install
#   cd tools && ./install.sh --update     # update existing venv
#   cd tools && ./install.sh --core-only  # CLI deps only, skip the science stack
#   cd tools && ./install.sh --binaries-only  # binaries + stamp, leave pip alone
#   OASE_VENV=/some/shared/.venv ./install.sh   # install elsewhere
#
# The venv defaults to ${OASE_TOOLS_HOME}/.venv (which itself defaults
# to /scion-volumes/tools/.venv) but can live anywhere, so a shared
# volume can host one environment that several agents run out of without
# each of them building their own copy.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOLS_HOME_DIR="${OASE_TOOLS_HOME:-/scion-volumes/tools}"
VENV_DIR="${OASE_VENV:-${TOOLS_HOME_DIR}/.venv}"
BIN_DIR="${OASE_BIN:-${TOOLS_HOME_DIR}/bin}"

# Hypex is vendored as source. Provisioning builds deployment-local binaries;
# no generated artifact belongs in Git.
HYPEX_REVISION="22316b2db118ab3f3f175a05faa75d74c42a698c"
HYPEX_VENDOR_VERSION="${HYPEX_REVISION}+oase.4"
HYPEX_GO_VERSION="1.26.1"
HYPEX_SHARE_DIR="${TOOLS_HOME_DIR}/share/hypex"
HYPEX_SOURCE_ROOT="${SCRIPT_DIR}/vendor/hypex"
HYPEX_BUILD_WORK=""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m==> WARNING:\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m==> ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

version_at_least() {
    [ "$1" = "$(printf '%s\n' "$1" "$2" | sort -V | head -n 1)" ]
}

# ---------------------------------------------------------------------------
# Parse flags
# ---------------------------------------------------------------------------

UPDATE_ONLY=false
CORE_ONLY=false
BINARIES_ONLY=false
for arg in "$@"; do
    case "$arg" in
        --update) UPDATE_ONLY=true ;;
        --core-only) CORE_ONLY=true ;;
        --binaries-only) BINARIES_ONLY=true; UPDATE_ONLY=true ;;
        --help|-h)
            echo "Usage: $0 [--update] [--core-only]"
            echo "  --update      Skip venv creation, just update pip packages and binaries"
            echo "  --core-only   Install core deps and Go tools; skip prox and science deps"
            echo "  --binaries-only  Install bin/ tools and re-stamp; touch no Python package"
            echo ""
            echo "Environment:"
            echo "  OASE_VENV        venv location (default: \${OASE_TOOLS_HOME}/.venv)"
            echo "  OASE_BIN         binary directory (default: \${OASE_TOOLS_HOME}/bin)"
            echo "  OASE_TOOLS_HOME  tools home / stamp dir (default: /scion-volumes/tools)"
            exit 0
            ;;
        *) err "Unknown argument: $arg" ;;
    esac
done

# ---------------------------------------------------------------------------
# Python venv
# ---------------------------------------------------------------------------

if [ "$UPDATE_ONLY" = false ]; then
    log "Creating Python virtual environment at ${VENV_DIR}"
    python3 -m venv "$VENV_DIR"
fi

if [ ! -f "${VENV_DIR}/bin/activate" ]; then
    err "Virtual environment not found at ${VENV_DIR}. Run without --update first."
fi

# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"

# --binaries-only exists because the two halves of this environment
# change at different rates and for different reasons. Adding a compiled
# tool should not carry the risk of an unpinned dependency resolving one
# minor version forward on the same afternoon — that turns one
# explainable partition into two entangled ones, and the pip half is the
# one nobody meant to change.
if [ "$BINARIES_ONLY" = false ]; then
    # pip is bootstrapped from whatever version the venv ships with — which is
    # necessarily unverified (it is what processes --require-hashes, so it
    # cannot verify itself on first use). This manifest pins and hash-verifies
    # the UPGRADE, ensuring the pip version used for all subsequent installs is
    # known and verified. The venv-bootstrap pip is accepted as a
    # platform-provided trust root, same as the Python interpreter itself.
    #
    # setuptools is also upgraded here (from the venv-bundled 66.x to >=70.1)
    # so the editable install below can use --no-build-isolation with the
    # integrated bdist_wheel command.
    log "Upgrading pip and setuptools (hash-verified)"
    pip install --require-hashes -r "${SCRIPT_DIR}/requirements-pip.txt" --quiet
fi

# The requirement files are installed in separate transactions on purpose.
# pip resolves and installs a file atomically, so when prody
# failed to compile it took click, numpy and zstandard down with it and
# left an empty venv — an unusable CLI as the reported consequence of an
# optional dependency. Core is fatal, Hypex dependencies are isolated from
# unrelated science builds, and the remaining science stack is survivable.

CORE_STATUS="skipped"
if [ "$BINARIES_ONLY" = false ]; then
    log "Installing core CLI dependencies from requirements.txt"
    pip install --require-hashes -r "${SCRIPT_DIR}/requirements.txt" --quiet \
        || err "Core dependencies failed to install; the CLI will not run."
    CORE_STATUS="installed"
fi

HYPEX_PYTHON_STATUS="skipped"
if [ "$CORE_ONLY" = false ] && [ "$BINARIES_ONLY" = false ]; then
    log "Installing Hypex prox dependencies from requirements-hypex.txt"
    if pip install --require-hashes -r "${SCRIPT_DIR}/requirements-hypex.txt" --quiet; then
        HYPEX_PYTHON_STATUS="installed"
    else
        HYPEX_PYTHON_STATUS="failed"
        warn "The Hypex prox dependency transaction failed."
        warn "hypex and elo can still build, but the Hypex strategy will remain unavailable."
    fi
fi

SCIENCE_STATUS="skipped"
if [ "$CORE_ONLY" = false ] && [ "$BINARIES_ONLY" = false ]; then
    log "Installing science stack from requirements-science.txt"
    if pip install --require-hashes -r "${SCRIPT_DIR}/requirements-science.txt" --quiet; then
        SCIENCE_STATUS="installed"
    else
        SCIENCE_STATUS="failed"
        warn "The science stack did not install. The oase CLI itself is"
        warn "unaffected — it imports none of those packages — but specialist"
        warn "skills that use rdkit, biopython, prody, scipy, pandas or"
        warn "matplotlib will raise DependencyError until this is resolved."
        warn "Most often this is a missing toolchain:"
        warn "  apt-get install -y build-essential python3-dev"
    fi
fi

# ---------------------------------------------------------------------------
# KaTeX assets for site math rendering (SHA-256-verified tarball, no npm scripts)
# ---------------------------------------------------------------------------
#
# KaTeX was previously vendored in site_templates/katex/. Google OSS policy
# requires that third-party code not be committed to the repo when it can be
# provisioned at build time. Downloading the pinned npm registry tarball and
# verifying its SHA-256 avoids running untrusted npm lifecycle scripts while
# keeping the expected ${TOOLS_HOME_DIR}/npm/node_modules/katex/dist/ layout
# that site.py verifies per-asset before copying into generated sites.

KATEX_VERSION="0.16.21"
KATEX_URL="https://registry.npmjs.org/katex/-/katex-${KATEX_VERSION}.tgz"
KATEX_SHA256="7764a23b6c42d0a260fc1c8dcfe91d73e07d802dfc0624c08997b33c02dac0cd"

reject_symlink_paths() {
    local p
    for p in "$@"; do
        if [ -L "$p" ]; then
            warn "Refusing to operate through symlink path: ${p}"
            return 1
        fi
    done
}

download_verified_tarball() {
    local label="$1"
    local url="$2"
    local expected_sha256="$3"
    local dest="$4"

    if ! curl --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL \
            -o "$dest" "$url" 2>/dev/null; then
        warn "Could not download ${label} (network may be unavailable)."
        return 1
    fi
    local got
    got="$(sha256sum "$dest" | cut -d' ' -f1)"
    if [ "$got" != "$expected_sha256" ]; then
        warn "${label} checksum mismatch; refusing to install."
        warn "  expected ${expected_sha256}"
        warn "  got      ${got}"
        return 1
    fi
}

_install_katex_in() {
    local tmpdir="$1"
    local npm_dir="${TOOLS_HOME_DIR}/npm"
    local node_modules_dir="${npm_dir}/node_modules"
    local katex_root="${node_modules_dir}/katex"
    local katex_dist="${katex_root}/dist"

    reject_symlink_paths "$npm_dir" "$node_modules_dir" "$katex_root" "$katex_dist" || return 1

    log "Downloading KaTeX ${KATEX_VERSION} (SHA-256 verified)..."
    download_verified_tarball "KaTeX ${KATEX_VERSION}" "$KATEX_URL" "$KATEX_SHA256" \
        "${tmpdir}/katex.tgz" || return 1

    if ! mkdir -p "${tmpdir}/extracted" || \
            ! tar --no-same-owner --no-same-permissions -xzf "${tmpdir}/katex.tgz" \
                -C "${tmpdir}/extracted" package/dist 2>/dev/null; then
        warn "Could not extract KaTeX dist/ assets from verified tarball."
        return 1
    fi
    if [ ! -d "${TOOLS_HOME_DIR}" ] && ! mkdir -p "${TOOLS_HOME_DIR}"; then
        warn "Could not create tools home directory ${TOOLS_HOME_DIR}."
        return 1
    fi
    # Check each component immediately before creating it to avoid traversing
    # symlinks planted on a shared tools volume during the network fetch.
    local dir
    for dir in "$npm_dir" "$node_modules_dir" "$katex_root"; do
        reject_symlink_paths "$dir" || return 1
        if [ ! -d "$dir" ]; then
            if ! mkdir "$dir"; then
                warn "Could not create KaTeX directory ${dir}."
                return 1
            fi
        fi
    done
    reject_symlink_paths "$npm_dir" "$node_modules_dir" "$katex_root" "$katex_dist" || return 1

    local staged
    staged="$(mktemp -d "${katex_root}/.dist.XXXXXX")" || {
        warn "Could not create KaTeX staging directory under ${katex_root}."
        return 1
    }
    if ! cp -R "${tmpdir}/extracted/package/dist/." "${staged}/"; then
        warn "Could not stage KaTeX dist/ assets."
        rm -rf "$staged"
        return 1
    fi
    if ! chmod 0755 "$staged" || ! chmod -R u=rwX,go=rX "$staged"; then
        warn "Could not set permissions on staged KaTeX dist/ directory."
        rm -rf "$staged"
        return 1
    fi

    local old_parent=""
    if [ -e "$katex_dist" ]; then
        old_parent="$(mktemp -d "${katex_root}/.dist.old.XXXXXX")" || {
            warn "Could not prepare backup directory for existing KaTeX install."
            rm -rf "$staged"
            return 1
        }
        if ! mv -T "$katex_dist" "${old_parent}/dist"; then
            warn "Could not move existing KaTeX install aside."
            rm -rf "$old_parent" "$staged"
            return 1
        fi
    fi

    if ! mv -T "$staged" "$katex_dist"; then
        warn "Could not activate staged KaTeX dist/ directory."
        if [ -n "$old_parent" ] && [ -d "${old_parent}/dist" ] && [ ! -e "$katex_dist" ]; then
            mv -T "${old_parent}/dist" "$katex_dist" || true
        fi
        rm -rf "$staged" ${old_parent:+"$old_parent"}
        return 1
    fi

    if [ -n "$old_parent" ]; then
        rm -rf "$old_parent"
    fi
    log "KaTeX ${KATEX_VERSION} installed at ${katex_dist}/"
}

install_katex() {
    local tmpdir
    tmpdir="$(mktemp -d)" || return 1
    local rc=0
    _install_katex_in "$tmpdir" || rc=$?
    rm -rf "$tmpdir"
    return "$rc"
}

NPM_STATUS="skipped"
if [ "$BINARIES_ONLY" = false ]; then
    if install_katex; then
        NPM_STATUS="installed"
    else
        NPM_STATUS="failed"
        warn "KaTeX installation failed. Site math rendering will be"
        warn "unavailable until this is resolved."
    fi
fi

# ---------------------------------------------------------------------------
# Non-pip binaries
# ---------------------------------------------------------------------------

mkdir -p "$BIN_DIR"

# Every binary here ends up hashed into ENV_VERSION, so each one is
# declared with the version it claims to be and installed by a function
# that is safe to re-run. Re-running must be free: an environment you
# cannot re-provision without churning its identity is an environment
# nobody will re-provision.
#
# Security note: ProDy (requirements-science.txt) includes C extensions
# compiled by pip during install. Those extensions are not controllable
# by install.sh; hardening them would require CFLAGS/LDFLAGS set before
# pip install, which is a separate scope affecting all pip-built packages.

# --- AutoDock Vina ---
# Molecular docking engine used by structural-biologist and
# computational-chemist skills for binding pose prediction.
VINA_VERSION="1.2.5"
VINA_URL="https://github.com/ccsb-scripps/AutoDock-Vina/releases/download/v${VINA_VERSION}/vina_1.2.5_linux_x86_64"
VINA_SHA256="fa0126a28a9ea9162d1b161dfa92bc76e632416db28ca246278ea4b2dc6860cb"

install_vina() {
    local target="${BIN_DIR}/vina"
    if [ -x "$target" ]; then
        log "AutoDock Vina already installed at ${target}"
        return 0
    fi
    log "Downloading AutoDock Vina ${VINA_VERSION}"
    if ! curl -fsSL -o "$target" "$VINA_URL" 2>/dev/null; then
        warn "Could not download AutoDock Vina (network may be unavailable). Skipping."
        rm -f "$target"
        return 1
    fi

    local got
    got="$(sha256sum "$target" | cut -d' ' -f1)"
    if [ "$got" != "$VINA_SHA256" ]; then
        warn "Vina checksum mismatch; refusing to install."
        warn "  expected ${VINA_SHA256}"
        warn "  got      ${got}"
        rm -f "$target"
        return 1
    fi
    log "Vina SHA256 verification passed"

    chmod +x "$target"
    log "AutoDock Vina installed at ${target}"
}

# --- fpocket ---
# Ligand-binding-site detection. Not packaged for Debian, so it is built
# from a pinned source tarball.
#
# Built STATIC on purpose. A normally linked fpocket runs in the
# container that built it and fails in every other one, because the base
# image has no libstdc++ guarantee and the failure surfaces as a missing
# .so at the moment a specialist needs an answer. Static costs 1.7 MB and
# removes the whole class.
FPOCKET_VERSION="4.2.2"
FPOCKET_URL="https://github.com/Discngine/fpocket/archive/refs/tags/${FPOCKET_VERSION}.tar.gz"
FPOCKET_SHA256="4042125e7243e03465200bee787e55a54c16c1a10908718af75275c46bfafaad"

install_fpocket() {
    local target="${BIN_DIR}/fpocket"
    if [ -x "$target" ] && "$target" 2>&1 | grep -q "fpocket"; then
        log "fpocket already installed at ${target}"
        return 0
    fi
    if ! command -v gcc &>/dev/null || ! command -v make &>/dev/null; then
        warn "fpocket needs gcc and make to build from source; skipping."
        warn "  apt-get install -y build-essential"
        return 1
    fi

    local work
    work="$(mktemp -d)"
    log "Building fpocket ${FPOCKET_VERSION} (static) in ${work}"

    if ! curl -fsSL -o "${work}/src.tar.gz" "$FPOCKET_URL"; then
        warn "Could not download fpocket source. Skipping."
        rm -rf "$work"
        return 1
    fi

    # The pin is checked, not just written down. An unverified pinned URL
    # records a version number and guarantees nothing about the bytes.
    local got
    got="$(sha256sum "${work}/src.tar.gz" | cut -d' ' -f1)"
    if [ "$got" != "$FPOCKET_SHA256" ]; then
        warn "fpocket source checksum mismatch; refusing to build."
        warn "  expected ${FPOCKET_SHA256}"
        warn "  got      ${got}"
        rm -rf "$work"
        return 1
    fi

    tar -xzf "${work}/src.tar.gz" -C "$work"
    local src="${work}/fpocket-${FPOCKET_VERSION}"

    # -pg and -g are dropped from upstream's default CFLAGS: profiling
    # makes the binary write gmon.out into whatever directory an agent
    # happened to run it from, which would litter a program's raw/ tree
    # with build artefacts of ours.
    # Hardening: -fstack-protector-strong and -D_FORTIFY_SOURCE=2 harden
    # against stack and buffer overflows in PDB file parsing. PIE is not
    # added — it is incompatible with the -static link (the ldd acceptance
    # check requires "not a dynamic executable").
    local cflags="-W -Wextra -Wwrite-strings -Wstrict-prototypes -DM_OS_LINUX"
    cflags="${cflags} -DMNO_MEM_DEBUG -O2 -fstack-protector-strong -D_FORTIFY_SOURCE=2"
    cflags="${cflags} -std=gnu99 -Iplugins/include"
    cflags="${cflags} -Iplugins/LINUXAMD64/molfile"
    local lflags="-static -lm -Lplugins/LINUXAMD64/molfile"
    lflags="${lflags} plugins/LINUXAMD64/molfile/libmolfile_plugin.a -lstdc++"

    # Two steps, and the order is not decoration. The vendored qhull has
    # its own makefile with its own include paths; `make bin/fpocket`
    # alone makes the top-level makefile compile those sources with the
    # wrong flags and fail on a missing libqhull.h. Build qhull with its
    # own rules first, and without passing CFLAGS down — a command-line
    # variable propagates into sub-makes and breaks the same build a
    # second way.
    if ! (cd "$src" && make qhull > "${work}/qhull.log" 2>&1); then
        warn "fpocket: vendored qhull failed to build; see ${work}/qhull.log (kept)."
        return 1
    fi
    if ! (cd "$src" && make bin/fpocket CFLAGS="$cflags" LFLAGS="$lflags" \
            > "${work}/build.log" 2>&1); then
        warn "fpocket build failed; see ${work}/build.log (kept)."
        return 1
    fi

    # Two acceptance checks before this binary is allowed near the shared
    # volume, because "it built" is not the claim being made.
    #
    # 1. Static. `ldd` on a static binary says it is not dynamic; if the
    #    link went dynamic anyway the binary works here and breaks there,
    #    which is the exact failure the static link was for.
    if ldd "${src}/bin/fpocket" 2>&1 | grep -qv "not a dynamic executable"; then
        warn "fpocket linked against shared libraries; refusing to install."
        ldd "${src}/bin/fpocket" 2>&1 | sed 's/^/    /' >&2
        rm -rf "$work"
        return 1
    fi

    # 2. Correct. Upstream ships reference outputs; ours must reproduce
    #    them line for line, excluding Volume — fpocket estimates pocket
    #    volume by Monte Carlo seeded from the clock, so volume moves
    #    between runs and upstream's own test suite excludes it too.
    local ref="${src}/tests/reference_output/1UYD_out/1UYD_info.txt"
    if [ -f "$ref" ]; then
        (cd "$src" && env -i ./bin/fpocket -f data/sample/1UYD.pdb >/dev/null 2>&1) || true
        local mine="${src}/data/sample/1UYD_out/1UYD_info.txt"
        if [ ! -f "$mine" ]; then
            warn "fpocket built but produced no output on the reference input; refusing."
            rm -rf "$work"
            return 1
        fi
        if ! diff <(grep -v Volume "$mine") <(grep -v Volume "$ref") >/dev/null; then
            warn "fpocket output does not match upstream's reference; refusing to install."
            diff <(grep -v Volume "$mine") <(grep -v Volume "$ref") | head -20 >&2
            rm -rf "$work"
            return 1
        fi
        log "fpocket reproduces upstream reference output (1UYD, volume excluded)"
    else
        warn "fpocket reference output missing from the tarball; installed unverified."
    fi

    install -m 0755 "${src}/bin/fpocket" "$target"
    rm -rf "$work"
    log "fpocket ${FPOCKET_VERSION} installed at ${target} (static)"
}

# --- Hypex toolchain (hypex, elo, prox) ---
# Upstream does not publish release binaries. Provision from the source for a
# recorded upstream revision vendored in OASE: the two Go CLIs are built locally
# and prox's Python source is copied beside the shared environment. Nothing
# generated is committed to this repository.

cleanup_hypex_source() {
    if [ -n "$HYPEX_BUILD_WORK" ] && [ -d "$HYPEX_BUILD_WORK" ]; then
        rm -rf "$HYPEX_BUILD_WORK"
    fi
}
trap cleanup_hypex_source EXIT

hypex_tool_revision_installed() {
    local name="$1"
    [ -r "${HYPEX_SHARE_DIR}/${name}.SOURCE_REVISION" ] &&
        [ "$(cat "${HYPEX_SHARE_DIR}/${name}.SOURCE_REVISION")" = "$HYPEX_VENDOR_VERSION" ]
}

prepare_hypex_source() {
    # Tests may point at another copy, but production always uses OASE's vendored
    # tree and therefore has no runtime GitHub/authentication dependency.
    if [ -n "${OASE_HYPEX_SOURCE_DIR:-}" ]; then
        HYPEX_SOURCE_ROOT="$(cd "$OASE_HYPEX_SOURCE_DIR" 2>/dev/null && pwd)" || {
            warn "OASE_HYPEX_SOURCE_DIR does not exist: ${OASE_HYPEX_SOURCE_DIR}"
            return 1
        }
    fi
    [ -n "$HYPEX_BUILD_WORK" ] || HYPEX_BUILD_WORK="$(mktemp -d)"

    local required
    for required in \
        hypothesis-explorer/tools/hypex/go.mod \
        hypothesis-explorer/tools/elo/go.mod \
        hypothesis-explorer/tools/prox/prox/cli.py \
        hypothesis-explorer/schemas/hypothesis.schema.json; do
        if [ ! -f "${HYPEX_SOURCE_ROOT}/${required}" ]; then
            warn "Hypex source is incomplete; missing ${required}."
            return 1
        fi
    done
}

build_hypex_go_tool() {
    local name="$1"
    local source_dir="${HYPEX_SOURCE_ROOT}/hypothesis-explorer/tools/${name}"
    local output="${HYPEX_BUILD_WORK}/${name}"

    if ! command -v go >/dev/null 2>&1; then
        warn "${name} requires Go ${HYPEX_GO_VERSION}; go is not on PATH."
        return 1
    fi
    log "Building ${name} from Hypex ${HYPEX_REVISION}"
    local actual_go
    actual_go="$(GOTOOLCHAIN=local go env GOVERSION 2>/dev/null || true)"
    if ! version_at_least "$HYPEX_GO_VERSION" "${actual_go#go}"; then
        warn "${name} requires Go ${HYPEX_GO_VERSION} or newer; found ${actual_go:-unknown}."
        return 1
    fi
    if ! (cd "$source_dir" && CGO_ENABLED=0 GOTOOLCHAIN=local \
            go build -trimpath -ldflags='-s -w -buildid=' \
            -o "$output" .); then
        warn "${name} failed to build from pinned Hypex source."
        return 1
    fi
    if ! "$output" --help >/dev/null 2>&1; then
        warn "${name} built but failed its --help smoke test."
        return 1
    fi
    install -m 0755 "$output" "${BIN_DIR}/${name}"
}

install_hypex() {
    local target="${BIN_DIR}/hypex"
    if hypex_tool_revision_installed hypex && [ -x "$target" ] && \
            "$target" --help >/dev/null 2>&1; then
        log "hypex ${HYPEX_REVISION} already installed at ${target}"
        return 0
    fi
    prepare_hypex_source || return 1
    build_hypex_go_tool hypex || return 1
    mkdir -p "$HYPEX_SHARE_DIR"
    local staged_schemas
    staged_schemas="$(mktemp -d "${HYPEX_SHARE_DIR}/schemas.XXXXXX")"
    cp -R "${HYPEX_SOURCE_ROOT}/hypothesis-explorer/schemas/." "$staged_schemas/"
    rm -rf "${HYPEX_SHARE_DIR}/schemas"
    mv "$staged_schemas" "${HYPEX_SHARE_DIR}/schemas"
    printf '%s\n' "$HYPEX_VENDOR_VERSION" > "${HYPEX_SHARE_DIR}/hypex.SOURCE_REVISION"
    log "hypex installed at ${target}"
}

install_elo() {
    local target="${BIN_DIR}/elo"
    if hypex_tool_revision_installed elo && [ -x "$target" ] && \
            "$target" --help >/dev/null 2>&1; then
        log "elo ${HYPEX_REVISION} already installed at ${target}"
        return 0
    fi
    prepare_hypex_source || return 1
    build_hypex_go_tool elo || return 1
    mkdir -p "$HYPEX_SHARE_DIR"
    printf '%s\n' "$HYPEX_VENDOR_VERSION" > "${HYPEX_SHARE_DIR}/elo.SOURCE_REVISION"
    log "elo installed at ${target}"
}

install_prox() {
    local target="${BIN_DIR}/prox"
    local prox_lib="${HYPEX_SHARE_DIR}/python"
    local share_dir="${TOOLS_HOME_DIR}/share"
    local rev_file="${HYPEX_SHARE_DIR}/prox.SOURCE_REVISION"
    reject_symlink_paths "$TOOLS_HOME_DIR" "$share_dir" "$HYPEX_SHARE_DIR" "$prox_lib" \
        "$BIN_DIR" "$target" "$rev_file" || return 1
    # Require `-I -B` in the launcher so upgrades replace legacy PYTHONPATH wrappers.
    if hypex_tool_revision_installed prox && [ -x "$target" ] && \
            grep -q -- ' -I -B ' "$target" && \
            "$target" --help 2>&1 | grep -q "Commands:"; then
        log "prox ${HYPEX_REVISION} already installed at ${target}"
        return 0
    fi
    prepare_hypex_source || return 1

    if ! "${VENV_DIR}/bin/python" -c \
            'import click, networkx, numpy, scipy, sklearn' >/dev/null 2>&1; then
        warn "prox dependencies are unavailable in ${VENV_DIR}."
        warn "Run a full install so requirements-hypex.txt is installed;"
        warn "--core-only intentionally excludes the prox dependencies."
        return 1
    fi

    log "Installing prox source from Hypex ${HYPEX_REVISION}"
    if [ ! -d "$TOOLS_HOME_DIR" ] && ! mkdir -p "$TOOLS_HOME_DIR"; then
        warn "Could not create tools home directory ${TOOLS_HOME_DIR}."
        return 1
    fi
    local dir
    for dir in "$share_dir" "$HYPEX_SHARE_DIR" "$BIN_DIR"; do
        reject_symlink_paths "$dir" || return 1
        if [ ! -d "$dir" ]; then
            if ! mkdir "$dir"; then
                warn "Could not create directory ${dir}."
                return 1
            fi
        fi
    done
    reject_symlink_paths "$TOOLS_HOME_DIR" "$share_dir" "$HYPEX_SHARE_DIR" "$prox_lib" \
        "$BIN_DIR" "$target" "$rev_file" || return 1

    local staged
    staged="$(mktemp -d "${HYPEX_SHARE_DIR}/python.XXXXXX")" || {
        warn "Could not create prox staging directory under ${HYPEX_SHARE_DIR}."
        return 1
    }
    if ! cp -R "${HYPEX_SOURCE_ROOT}/hypothesis-explorer/tools/prox/prox" \
            "${staged}/prox" || \
            ! chmod 0755 "$staged" || \
            ! chmod -R u=rwX,go=rX "$staged"; then
        warn "Could not stage prox Python package."
        rm -rf "$staged"
        return 1
    fi

    reject_symlink_paths "$HYPEX_SHARE_DIR" "$prox_lib" || {
        rm -rf "$staged"
        return 1
    }
    local old_parent=""
    if [ -e "$prox_lib" ] || [ -L "$prox_lib" ]; then
        old_parent="$(mktemp -d "${HYPEX_SHARE_DIR}/.python.old.XXXXXX")" || {
            warn "Could not prepare backup directory for existing prox install."
            rm -rf "$staged"
            return 1
        }
        if ! mv -T "$prox_lib" "${old_parent}/python"; then
            warn "Could not move existing prox install aside."
            rm -rf "$old_parent" "$staged"
            return 1
        fi
    fi

    if ! reject_symlink_paths "$HYPEX_SHARE_DIR" "$prox_lib" || ! mv -T "$staged" "$prox_lib"; then
        warn "Could not activate staged prox package."
        if [ -n "$old_parent" ] && [ -d "${old_parent}/python" ] && [ ! -e "$prox_lib" ]; then
            mv -T "${old_parent}/python" "$prox_lib" || true
        fi
        rm -rf "$staged" ${old_parent:+"$old_parent"}
        return 1
    fi
    if [ -n "$old_parent" ]; then
        rm -rf "$old_parent"
    fi

    local abs_prox_lib abs_venv_bin abs_py
    abs_prox_lib="$(cd "$prox_lib" && pwd -P)" || {
        warn "Could not resolve canonical path for ${prox_lib}."
        return 1
    }
    abs_venv_bin="$(cd "${VENV_DIR}/bin" && pwd -P)" || {
        warn "Could not resolve canonical path for ${VENV_DIR}/bin."
        return 1
    }
    abs_py="${abs_venv_bin}/python"
    case "$abs_prox_lib" in
        /*) ;;
        *) warn "Non-absolute canonical prox library path: ${abs_prox_lib}"; return 1 ;;
    esac
    case "$abs_py" in
        /*) ;;
        *) warn "Non-absolute canonical python path: ${abs_py}"; return 1 ;;
    esac

    local py_entry='import sys; sys.argv[0] = "prox"; sys.path.append(sys.argv.pop(1)); from prox.cli import main; main()'
    local quoted_py quoted_entry quoted_lib tmp_launcher tmp_rev
    printf -v quoted_py '%q' "$abs_py"
    printf -v quoted_entry '%q' "$py_entry"
    printf -v quoted_lib '%q' "$abs_prox_lib"
    tmp_launcher="$(mktemp "${BIN_DIR}/.prox.XXXXXX")" || {
        warn "Could not create temporary prox launcher under ${BIN_DIR}."
        return 1
    }
    if ! {
        printf '#!/usr/bin/env bash\n'
        printf 'exec -- %s -I -B -c %s %s "$@"\n' \
            "$quoted_py" "$quoted_entry" "$quoted_lib"
    } > "$tmp_launcher" || ! chmod 0755 "$tmp_launcher" || \
            ! reject_symlink_paths "$BIN_DIR" "$target" || \
            ! mv -fT "$tmp_launcher" "$target"; then
        warn "Could not install prox launcher at ${target}."
        rm -f "$tmp_launcher"
        return 1
    fi

    tmp_rev="$(mktemp "${HYPEX_SHARE_DIR}/.prox.SOURCE_REVISION.XXXXXX")" || {
        warn "Could not create temporary prox revision stamp."
        return 1
    }
    if ! printf '%s\n' "$HYPEX_VENDOR_VERSION" > "$tmp_rev" || \
            ! chmod 0644 "$tmp_rev" || \
            ! reject_symlink_paths "$HYPEX_SHARE_DIR" "$rev_file" || \
            ! mv -fT "$tmp_rev" "$rev_file"; then
        warn "Could not write prox revision stamp at ${rev_file}."
        rm -f "$tmp_rev"
        return 1
    fi

    if ! "$target" --help 2>&1 | grep -q "Commands:"; then
        warn "prox was installed but failed its --help smoke test."
        return 1
    fi
    log "prox installed at ${target}"
}

# --- rate4site ---
# Evolutionary conservation scoring engine used by conservation analysis.
# Built from source with g++; no cmake, no autotools, no external
# libraries beyond libc/libstdc++/libm.
RATE4SITE_SHA="fa13d64beaaa544fd977566f16eeb8ec44f80458"
RATE4SITE_URL="https://github.com/barakav/r4s_for_collab/archive/${RATE4SITE_SHA}.tar.gz"
RATE4SITE_SHA256="44e82776420cdec72cc8ae8ef9ac16501cb126fd360d8454eaa0af2ed76b469d"

_install_rate4site_in() {
    local tmpdir="$1"
    local target="$2"
    log "Installing rate4site from source (pinned ${RATE4SITE_SHA}, SHA-256 verified)..."
    download_verified_tarball "rate4site source tarball" "$RATE4SITE_URL" \
        "$RATE4SITE_SHA256" "${tmpdir}/r4s.tar.gz" || return 1
    if ! tar --no-same-owner --no-same-permissions -xzf "${tmpdir}/r4s.tar.gz" -C "$tmpdir" 2>/dev/null; then
        warn "Could not extract verified rate4site source tarball."
        return 1
    fi
    local src_dir="${tmpdir}/r4s_for_collab-${RATE4SITE_SHA}"
    if [ ! -d "$src_dir" ]; then
        warn "Expected rate4site source directory ${src_dir} not found."
        return 1
    fi
    # Override upstream's default CXXFLAGS to add stack protection and
    # FORTIFY_SOURCE while preserving its -O3 and -Wno-deprecated.
    if ! (cd "$src_dir" && make CXXFLAGS="-O3 -Wno-deprecated -fstack-protector-strong -D_FORTIFY_SOURCE=2") 2>/dev/null; then
        warn "rate4site build failed."
        return 1
    fi
    if ! install -m 0755 "${src_dir}/rate4site" "$target"; then
        warn "Could not install built rate4site binary to ${target}."
        return 1
    fi
    log "rate4site installed at ${target}"
}

install_rate4site() {
    local target="${BIN_DIR}/rate4site"
    if [ -x "$target" ]; then
        log "rate4site already installed at ${target}"
        return 0
    fi
    if ! command -v g++ &>/dev/null; then
        warn "rate4site needs g++ to build from source; skipping."
        warn "  apt-get install -y build-essential"
        return 1
    fi
    local tmpdir
    tmpdir="$(mktemp -d)" || return 1
    local rc=0
    _install_rate4site_in "$tmpdir" "$target" || rc=$?
    rm -rf "$tmpdir"
    return "$rc"
}

# --- muscle5 ---
# Multiple sequence alignment engine used by conservation analysis for
# local alignment of orthologous sequences.  Pre-built static binary
# from upstream; Apache-2.0 licensed.
MUSCLE_VERSION="5.3"
MUSCLE_URL="https://github.com/rcedgar/muscle/releases/download/v${MUSCLE_VERSION}/muscle-linux-x86.v${MUSCLE_VERSION}"
MUSCLE_SHA256="318abeb951d786a3e2532714cc81ad3b3d8f79a2b517dc31316eeb5b694db2bc"

install_muscle() {
    local target="${BIN_DIR}/muscle"
    if [ -x "$target" ]; then
        log "muscle already installed at ${target}"
        return 0
    fi
    log "Downloading muscle ${MUSCLE_VERSION}"
    if ! curl -fsSL -o "$target" "$MUSCLE_URL" 2>/dev/null; then
        warn "Could not download muscle (network may be unavailable). Skipping."
        rm -f "$target"
        return 1
    fi

    local got
    got="$(sha256sum "$target" | cut -d' ' -f1)"
    if [ "$got" != "$MUSCLE_SHA256" ]; then
        warn "muscle checksum mismatch; refusing to install."
        warn "  expected ${MUSCLE_SHA256}"
        warn "  got      ${got}"
        rm -f "$target"
        return 1
    fi

    chmod +x "$target"
    log "muscle ${MUSCLE_VERSION} installed at ${target}"
}

BINARY_STATUS=""
for tool in vina fpocket rate4site muscle hypex elo prox; do
    if [ "$CORE_ONLY" = true ] && [ "$tool" = "prox" ]; then
        log "prox requires Hypex Python dependencies; skipped by --core-only."
        BINARY_STATUS="${BINARY_STATUS} prox=SKIPPED(core-only)"
        continue
    fi
    if "install_${tool}"; then
        BINARY_STATUS="${BINARY_STATUS} ${tool}=ok"
    else
        BINARY_STATUS="${BINARY_STATUS} ${tool}=MISSING"
    fi
done

# --- OpenBabel ---
# Chemical format conversion used by computational-chemist skills.
# Prefer system package if available; otherwise note it as missing.
if command -v obabel &>/dev/null; then
    log "OpenBabel found at $(command -v obabel)"
elif [ -x "${BIN_DIR}/obabel" ]; then
    log "OpenBabel found at ${BIN_DIR}/obabel"
else
    warn "OpenBabel (obabel) not found. Install via system package manager:"
    warn "  apt-get install -y openbabel   # Debian/Ubuntu"
    warn "  conda install -c conda-forge openbabel  # Conda"
fi

# ---------------------------------------------------------------------------
# Install the package as an editable console_scripts entry point
# ---------------------------------------------------------------------------
#
# `pip install --no-deps -e .` registers `oase = oase.cli:main` as a
# proper console script in the venv's bin/.  This replaces the old
# oase-cli shim that was symlinked by hand — the pip-managed wrapper
# works correctly in subshells and shell loops without PYTHONPATH.
#
# --no-deps because dependencies are already installed above from the
# core, Hypex, and optional science requirement files in separate
# transactions with separate failure semantics. The deps declared in
# pyproject.toml mirror those files for metadata completeness but must
# not override the explicit install order.
#
# Guarded by BINARIES_ONLY: that flag means "touch no Python package",
# and on a previously provisioned venv the entry point is already set
# up from the initial install.

# ---------------------------------------------------------------------------
# Editable install of the local oase package
# ---------------------------------------------------------------------------
#
# SCANNER EXEMPTION (UnverifiedPackageInstall-SHELL-PIP-PHASE2, #313):
#
# pip does not support --require-hashes with editable (-e) installs.
# The scanner exempts local/editable installs when --no-deps AND
# --no-index are both passed (without --find-links), since this
# combination ensures no network fetch occurs. --no-build-isolation
# prevents pip from creating an isolated build environment that would
# need index access to fetch setuptools; the venv's own setuptools
# (upgraded to >=70.1 by requirements-pip.txt) is used instead.
#
# The editable mode is deliberate — it allows agents sharing a workspace
# to pick up CLI changes from a git pull without re-running install.sh.

if [ "$BINARIES_ONLY" = false ]; then
    log "Installing oase package (editable, console_scripts entry point)"
    pip install --no-deps --no-index --no-build-isolation -e "${SCRIPT_DIR}" --quiet \
        || err "Editable install of oase package failed."
fi

# ---------------------------------------------------------------------------
# env.sh — the one thing an agent has to source
# ---------------------------------------------------------------------------
#
# Written by this script rather than maintained by hand on the volume.
# It was hand-maintained, and it had drifted: bin/ was never added to
# PATH, so every binary this script installs was invisible to anything
# that shells out by name — `oase doctor` reported fpocket present and
# unreachable in the same line. A file that provisioning depends on, and
# that provisioning does not write, is a file that describes an earlier
# installation.

if mkdir -p "$TOOLS_HOME_DIR" 2>/dev/null; then
    cat > "${TOOLS_HOME_DIR}/env.sh" <<ENVSH
# Shared OASE tools environment. GENERATED by tools/install.sh —
# edit that script, not this file, or the next provisioning run
# discards your change.
#
#   source ${TOOLS_HOME_DIR}/env.sh
#   oase doctor
#
# Sourcing this is all you need. Do not pip install into this venv — it
# is shared, and a package added for one agent changes the env_version
# stamped into every other agent's provenance sidecars. Ask the tooling
# lead instead.

OASE_TOOLS_DIR="${TOOLS_HOME_DIR}"

# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"

# Read by oase/core/env.py to find the ENV_VERSION stamp. Without it
# every artifact records an "unpinned-dev" env_version and carries a
# warning saying its environment is not reproducible.
export OASE_TOOLS_HOME="\${OASE_TOOLS_DIR}"

# Provisioned binaries — fpocket, vina, hypex, elo, prox. They are hashed into
# ENV_VERSION, so a tool found here is a tool the provenance record can
# account for; one found elsewhere on PATH is not. Hence prepend.
export PATH="${BIN_DIR}:\${PATH}"

# The CLI source lives in the shared workspace, so several agents import
# the same files and write into the same __pycache__. An agent has
# already been served stale bytecode from before a commit it had pulled,
# and the failure looked like a bug in the tooling rather than a caching
# artifact. The cost of not caching is milliseconds; the cost of caching
# is an agent debugging code that is not the code that ran.
export PYTHONDONTWRITEBYTECODE=1

# Where artifacts land. Point this at your own program directory before
# running anything that writes, or let the CLI discover it via .oase/
# walk-up. The CLI produces a clear error with remedy text when it
# cannot resolve the project root (see core/context.py).

echo "oase \$(oase --version 2>/dev/null | awk '{print \$3}') from \${OASE_TOOLS_DIR}/.venv" >&2
ENVSH
    log "Wrote ${TOOLS_HOME_DIR}/env.sh"
else
    warn "Could not write ${TOOLS_HOME_DIR}/env.sh"
fi

# ---------------------------------------------------------------------------
# Environment stamp
# ---------------------------------------------------------------------------
#
# Every provenance sidecar records an `env_version`. When this file is
# present the CLI reports the hash it holds; when it is absent it falls
# back to hashing requirements.txt and warns in every sidecar that
# transitive dependencies are unpinned. Writing it here is what makes an
# artifact's environment reproducible after the fact.
#
# The stamp is computed by `oase env stamp`, not by this script. It
# hashes env-manifest.txt — interpreter, packages, and every file in
# bin/ with its own digest — and archives that manifest under its own
# hash so an old env_version in an old sidecar can still be explained.
#
# It used to be computed here, from `pip freeze` alone. Under that rule
# installing fpocket changed what the tools do and did not change the
# value that claims to identify them, and two binaries were one line of
# shell away from being invisible to provenance. One producer of the
# canonical document, and it is the one that can also read it back.

export OASE_TOOLS_HOME="${OASE_TOOLS_HOME:-/scion-volumes/tools}"
if mkdir -p "$OASE_TOOLS_HOME" 2>/dev/null; then
    if python -m oase.cli env stamp \
            --note "install.sh${BINARY_STATUS}"; then
        :
    else
        warn "Could not stamp ${OASE_TOOLS_HOME}; artifacts will record an"
        warn "unpinned developer env_version and carry a warning saying so."
    fi
else
    warn "Could not create ${OASE_TOOLS_HOME}; artifacts will record an"
    warn "unpinned developer env_version and carry a warning saying so."
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

log "Setup complete."
echo ""
echo "  Core CLI dependencies: ${CORE_STATUS}"
echo "  Hypex Python deps:      ${HYPEX_PYTHON_STATUS}"
echo "  Science stack:         ${SCIENCE_STATUS}"
echo "  npm (KaTeX):           ${NPM_STATUS}"
echo "  Binaries:             ${BINARY_STATUS}"
echo ""
# Point at env.sh, not at the venv's activate. This block used to say
# `source .venv/bin/activate`, and an agent that followed it got a
# working `oase` and a broken environment: no bin/ on PATH, so
# `oase pocket` reported fpocket missing, and no OASE_TOOLS_HOME, so
# the CLI read the compiled-in default, found no stamp there, and
# recorded `unpinned-dev` in every sidecar. The environment it had just
# built was invisible to it. Instructions that produce a silently
# degraded environment are worse than no instructions, because the agent
# has already been told it succeeded.
if [ -f "${TOOLS_HOME_DIR}/env.sh" ]; then
    echo "  Activate the environment (this, not the venv's activate — it also"
    echo "  puts bin/ on PATH and points the CLI at this tools home):"
    echo "    source ${TOOLS_HOME_DIR}/env.sh"
else
    # env.sh could not be written. Say so here rather than printing an
    # instruction to source a file that does not exist, and give the
    # three variables it would have set, because an agent can still
    # recover from those.
    warn "No env.sh at ${TOOLS_HOME_DIR}; set these by hand or nothing below works:"
    echo "    export OASE_TOOLS_HOME=${TOOLS_HOME_DIR}"
    echo "    export PATH=${BIN_DIR}:\$PATH"
    echo "    export PATH=${VENV_DIR}/bin:\$PATH"
fi
echo ""
echo "  Create a program to write artifacts into:"
echo "    oase init ~/my-program && export OASE_PROJECT=~/my-program"
echo ""
echo "  Check the installation — do this before trusting any result:"
echo "    oase doctor"
echo ""
echo "  Before changing this environment again, price the change first:"
echo "    oase env plan     # the ENV_VERSION it would produce, and why"
echo ""

# A partial install exits non-zero even though the CLI works, so that a
# provisioning script cannot record success for an environment that is
# missing half of what was asked for. Use --core-only to ask for the
# smaller environment deliberately and get a zero exit for it.
if [ "$SCIENCE_STATUS" = "failed" ]; then
    warn "Exiting non-zero: the science stack was requested and did not install."
    exit 3
fi

# Same rule for the binaries, and it is worth stating why the stamp was
# still written above. The environment is stamped for what it actually
# is, missing tool and all — a stamp that waits for a perfect install is
# a stamp that is absent exactly when artifacts are being produced by a
# partial one. But the script exits non-zero so nothing upstream records
# this as a completed provisioning, and `oase doctor` names the
# missing binary directly.
if [[ "$BINARY_STATUS" == *MISSING* ]]; then
    warn "Exiting non-zero: a declared binary did not install:${BINARY_STATUS}"
    exit 4
fi

if [ "$NPM_STATUS" = "failed" ]; then
    warn "Exiting non-zero: KaTeX assets did not install."
    exit 5
fi
