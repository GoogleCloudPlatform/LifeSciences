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
"""KFP component that launches Cloud Batch MSA search for full ESMFold2 protein chains."""

import config as config

from foldrun_app.core.msa_pipeline import create_batch_msa_launcher_component

batch_msa_launcher_esmfold2 = (
    create_batch_msa_launcher_component(
        launcher_image=config.BATCH_LAUNCHER_IMAGE,
    )
    if config.BATCH_LAUNCHER_IMAGE
    else None
)
