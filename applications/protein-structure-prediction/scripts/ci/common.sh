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

# Shared POSIX sh helpers for FoldRun CI/CD scripts.
# Avoids Bashisms so scripts work in Alpine docker:29-cli, dash, macOS sh/bash 3.2,
# Cloud Build, GitHub Actions, GitLab CI, and Jenkins.

require_env() {
    for _req_name in "$@"; do
        case "$_req_name" in
            ''|*[!A-Za-z0-9_]*|[0-9]*)
                echo "ERROR: Invalid environment variable name: '${_req_name}'" >&2
                exit 1
                ;;
        esac
        eval "_req_val=\${${_req_name}:-}"
        if [ -z "$_req_val" ]; then
            echo "ERROR: Required environment variable '${_req_name}' is unset or empty." >&2
            exit 1
        fi
    done
}

to_lower_ascii() {
    printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]'
}

target_selected() {
    _sel_target="$1"
    _sel_list="${2:-all}"
    case ",${_sel_list}," in
        *,all,*|*,"${_sel_target}",*) return 0 ;;
        *) return 1 ;;
    esac
}

agent_selected() {
    _agent_list="${1:-all}"
    _skip_agent="${SKIP_AGENT:-false}"
    case "$_skip_agent" in
        true) return 1 ;;
        false) ;;
        *)
            echo "ERROR: Invalid SKIP_AGENT value '${_skip_agent}' (expected 'true' or 'false')." >&2
            exit 1
            ;;
    esac
    for _agent_tok in all agent viewer launcher af2 of3 boltz2 esmfold2; do
        if target_selected "$_agent_tok" "$_agent_list"; then
            return 0
        fi
    done
    return 1
}

resolve_registry() {
    if [ -n "${REGISTRY:-}" ]; then
        printf '%s\n' "${REGISTRY%/}"
    else
        require_env REGION PROJECT_ID
        printf '%s-docker.pkg.dev/%s/%s\n' "$REGION" "$PROJECT_ID" "${AR_REPO:-foldrun-repo}"
    fi
}

_has_newline() {
    case "$1" in
        *'
'*) return 0 ;;
        *) return 1 ;;
    esac
}

validate_hyperdisk_env() {
    if [ -n "${HYPERDISK_ML_DISK_NAME:-}" ]; then
        if _has_newline "$HYPERDISK_ML_DISK_NAME" || \
           ! printf '%s\n' "$HYPERDISK_ML_DISK_NAME" | LC_ALL=C grep -Eq '^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'; then
            echo "ERROR: Invalid HYPERDISK_ML_DISK_NAME value: '${HYPERDISK_ML_DISK_NAME}' (expected RFC-1035 lowercase disk name)." >&2
            exit 1
        fi
    fi

    if [ -n "${HYPERDISK_ML_SIZE_GB:-}" ]; then
        if _has_newline "$HYPERDISK_ML_SIZE_GB" || \
           { [ "$(to_lower_ascii "$HYPERDISK_ML_SIZE_GB")" != "auto" ] && \
             ! printf '%s\n' "$HYPERDISK_ML_SIZE_GB" | LC_ALL=C grep -Eq '^[1-9][0-9]*$'; }; then
            echo "ERROR: Invalid HYPERDISK_ML_SIZE_GB value: '${HYPERDISK_ML_SIZE_GB}' (expected positive integer GiB or 'auto')." >&2
            exit 1
        fi
    fi

    if [ -n "${HYPERDISK_ML_THROUGHPUT_MBPS:-}" ]; then
        if _has_newline "$HYPERDISK_ML_THROUGHPUT_MBPS" || \
           ! printf '%s\n' "$HYPERDISK_ML_THROUGHPUT_MBPS" | LC_ALL=C grep -Eq '^[1-9][0-9]*$'; then
            echo "ERROR: Invalid HYPERDISK_ML_THROUGHPUT_MBPS value: '${HYPERDISK_ML_THROUGHPUT_MBPS}' (expected positive integer MiB/s)." >&2
            exit 1
        fi
    fi

    if [ -n "${ALLOW_DISKLESS_CORE_MODE:-}" ]; then
        if _has_newline "$ALLOW_DISKLESS_CORE_MODE"; then
            echo "ERROR: Invalid ALLOW_DISKLESS_CORE_MODE value: '${ALLOW_DISKLESS_CORE_MODE}' (expected true/false/1/0/yes/no)." >&2
            exit 1
        fi
        case "$(to_lower_ascii "$ALLOW_DISKLESS_CORE_MODE")" in
            true|false|1|0|yes|no) ;;
            *)
                echo "ERROR: Invalid ALLOW_DISKLESS_CORE_MODE value: '${ALLOW_DISKLESS_CORE_MODE}' (expected true/false/1/0/yes/no)." >&2
                exit 1
                ;;
        esac
    fi
}
