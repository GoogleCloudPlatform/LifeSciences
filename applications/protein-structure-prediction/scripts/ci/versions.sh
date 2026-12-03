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

# Pinned default versions shared across Cloud Build, deploy-all.sh, and any
# external CI/CD runner. Empty or unset variables fall back to these defaults;
# override via environment variables or CI substitutions.
: "${AGENTS_CLI_VERSION:=1.11.0}"
: "${AF2_VERSION:=42719e135a62438aa651d2bc1d143626083c3703}"
: "${OF3_VERSION:=0.5-pixi@sha256:8764f7320ff12c52e9b9ec6bb0047f71df0ab197d401d04a78a51f48e9913335}"
: "${IMAGE_TAG:=latest}"
: "${CACHE_TAG:=latest}"
