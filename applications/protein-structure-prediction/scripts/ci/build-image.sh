#!/bin/sh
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

# Build (and optionally push) a single FoldRun container image using BuildKit
# inline registry layer caching.
#
# Usage:
#   sh scripts/ci/build-image.sh <viewer|analysis|launcher|af2|of3|boltz2|esmfold2>
#
# Environment variables:
#   PROJECT_ID, REGION, AR_REPO (default: foldrun-repo) — or REGISTRY override
#   BUILD_TARGET  Comma-separated target list (default: all)
#   IMAGE_TAG     Tag to build/push (default: latest)
#   CACHE_TAG     Registry cache source tag (default: latest)
#   PUSH          Set to "false" to build locally without pushing (default: true)
#   AF2_VERSION   Override AlphaFold 2 git commit (default: scripts/ci/versions.sh)
#   OF3_VERSION   Override OpenFold 3 base image tag[@digest] (default: scripts/ci/versions.sh)

set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 <viewer|analysis|launcher|af2|of3|boltz2|esmfold2>" >&2
    exit 1
fi

TARGET="$1"
SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
FOLDRUN_ROOT="$(CDPATH='' cd -- "${SCRIPT_DIR}/../.." && pwd)"

# shellcheck source=versions.sh
. "${SCRIPT_DIR}/versions.sh"
# shellcheck source=common.sh
. "${SCRIPT_DIR}/common.sh"

_version_arg=""
case "$TARGET" in
    viewer)
        _image_name="foldrun-viewer"
        _dockerfile="src/foldrun-viewer/Dockerfile"
        _context="."
        ;;
    analysis)
        _image_name="foldrun-analysis-job"
        _dockerfile="src/foldrun-analysis-job/Dockerfile"
        _context="."
        ;;
    launcher)
        _image_name="batch-launcher"
        _dockerfile="src/batch-launcher/Dockerfile"
        _context="."
        ;;
    af2)
        _image_name="alphafold-components"
        _dockerfile="src/alphafold-components/Dockerfile"
        _context="."
        _version_arg="AF2_VERSION=${AF2_VERSION}"
        ;;
    of3)
        _image_name="openfold3-components"
        _dockerfile="src/openfold3-components/Dockerfile"
        _context="."
        _version_arg="OF3_VERSION=${OF3_VERSION}"
        ;;
    boltz2)
        _image_name="boltz2-components"
        _dockerfile="src/boltz2-components/Dockerfile"
        _context="."
        ;;
    esmfold2)
        _image_name="esmfold2-components"
        _dockerfile="src/esmfold2-components/Dockerfile"
        _context="."
        ;;
    *)
        echo "ERROR: Unknown build target '${TARGET}'." >&2
        echo "Supported targets: viewer, analysis, launcher, af2, of3, boltz2, esmfold2" >&2
        exit 1
        ;;
esac

_build_target="${BUILD_TARGET:-all}"
if ! target_selected "$TARGET" "$_build_target"; then
    echo "Skipping ${_image_name} build (BUILD_TARGET=${_build_target})"
    exit 0
fi

_push="${PUSH:-true}"
case "$_push" in
    true|false) ;;
    *)
        echo "ERROR: Invalid PUSH value '${_push}' (expected 'true' or 'false')." >&2
        exit 1
        ;;
esac

_registry="$(resolve_registry)"
_image_ref="${_registry}/${_image_name}:${IMAGE_TAG}"
_cache_ref="${_registry}/${_image_name}:${CACHE_TAG}"

cd "$FOLDRUN_ROOT"
export DOCKER_BUILDKIT=1

docker pull "${_cache_ref}" || true

set -- \
    --build-arg BUILDKIT_INLINE_CACHE=1 \
    --cache-from "${_cache_ref}" \
    -t "${_image_ref}" \
    -f "${_dockerfile}"
if [ -n "$_version_arg" ]; then
    set -- "$@" --build-arg "${_version_arg}"
fi

docker build "$@" "${_context}"

if [ "$_push" = "true" ]; then
    docker push "${_image_ref}"
else
    echo "Skipping docker push for ${_image_ref} (PUSH=false)"
fi
