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

"""Where durable program state lives, and who may write it (U26b).

Two directories, because they have opposite lifetimes:

* ``program-state/`` holds the **record**: what a successor in year four needs
  in order to understand what was decided and why. It is small, and it is
  never pruned.
* ``logs/`` holds **exhaust**: routing telemetry, mock-usage telemetry and
  event streams that machines produce as a side effect of running. Exhaust is
  useful for debugging and for the router's adaptive learning. It is not the
  record, and it has a retention limit.

Before U26b these lived together: 4.4 MB of exhaust (8.7 MB by 2026-09-27) next
to about 60 KB of record, with every exhaust write rewriting its whole file.

:data:`STORES` declares every durable store: its directory, its kind, the
scope that owns it, whether several writers share it, and the retention limit
if it is exhaust. ``scripts/check_write_scopes.py`` holds production code to
that declaration.

Campaign namespace
------------------
``program-state/campaigns/<campaign_id>/`` is where a campaign's own record
goes (ADR-0007, ADR-0008). Three programs sharing one namespace-less
directory is what produced the U03b identity dispute: IRAK4, IL36R and KRAS
were not three views of one program but three programs with nowhere separate
to live. This module creates the namespace. U26c put the agent registry's
campaigns in it by id (the registry file itself is franchise-scoped). Moving
the campaign-scoped stores (liability tracker, scion setup directive) into
the namespace is U26f, because their writers do not yet know which campaign
they are writing for. U26d adds the franchise record above it.

Scopes and promotion
--------------------
The scope rules live in ``scicore.state_io.check_write_scope``, so every write
is checked. :func:`promote` is the only sanctioned way for something a task
agent wrote in its scratch directory to become durable. A stage-scope (or
wider) caller does it and names itself, and the promoted document records
where it came from.

Capability state: LOCAL_DETERMINISTIC (local filesystem only).
"""

from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path

from scicore.state_io import (
    AGENT_SCOPES,
    CAMPAIGNS_DIRNAME,
    SCOPE_ENV,
    WriteScopeViolation,
    read_state,
    write_state,
)

RECORD_DIRNAME = "program-state"
EXHAUST_DIRNAME = "logs"
EXPORT_DIRNAME = "exports"
SCRATCH_DIRNAME = "scratch"
ROOT_ENV = "SCICORE_STATE_ROOT"
CAMPAIGN_ENV = "OASE_CAMPAIGN_ID"
SCICORE_CAMPAIGN_ENV = "SCICORE_CAMPAIGN_ID"

RECORD = "RECORD"
EXHAUST = "EXHAUST"
QUEUE = "QUEUE"
RENDER = (
    "RENDER"  # a human-readable view regenerated from a record; not itself the record
)
EXPORT = "EXPORT"  # a package handed to someone else (archive, RO-Crate); not read back

_CAMPAIGN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclasses.dataclass(frozen=True)
class Store:
    name: str
    kind: str
    scope: str
    fmt: str
    multi_writer: bool
    writers: tuple
    #: EXHAUST only: most recent entries kept. An engineering limit on disk
    #: use, not a scientific threshold.
    retain_last: int | None = None

    @property
    def dirname(self) -> str:
        if self.kind == EXHAUST:
            return EXHAUST_DIRNAME
        if self.kind == EXPORT:
            return EXPORT_DIRNAME
        return RECORD_DIRNAME

    @property
    def is_template(self) -> bool:
        """Named with a ``{key}`` placeholder: one file per stage, batch, etc."""
        return "{key}" in self.name


def _s(name, kind, scope, fmt, multi, writers, retain=None):
    return Store(name, kind, scope, fmt, multi, tuple(writers), retain)


#: Every durable store. Paths are relative to the store's directory.
STORES: dict[str, Store] = {
    s.name: s
    for s in (
        # -- the record ---------------------------------------------------------
        _s(
            "project_parameters.json",
            RECORD,
            "franchise",
            "json",
            False,
            ["scripts/init_durable_stores.py"],
        ),
        _s(
            "decisions.jsonl",
            RECORD,
            "franchise",
            "jsonl",
            True,
            ["scicore/decision_record.py", "core/dormant_vault.py"],
        ),
        _s(
            "dormant_asset_vault/dormant_vault.json",
            RECORD,
            "franchise",
            "json",
            False,
            ["core/dormant_vault.py"],
        ),
        _s(
            "portfolio/decisions.jsonl",
            RECORD,
            "franchise",
            "jsonl",
            False,
            ["scicore/portfolio_record.py"],
        ),
        _s(
            "capability_gaps.json",
            RECORD,
            "franchise",
            "json",
            True,
            ["scicore/provenance.py"],
        ),
        _s(
            "project_agent_registry.json",
            RECORD,
            "franchise",
            "json",
            False,
            ["core/agent_registry.py"],
        ),
        _s(
            "schema_migration_log.json",
            RECORD,
            "franchise",
            "json",
            True,
            ["scicore/evolution_manager.py"],
        ),
        _s(
            "provenance_trail.json",
            RECORD,
            "franchise",
            "json",
            True,
            ["scicore/evolution_manager.py"],
        ),
        _s(
            "liability-tracker.json",
            RECORD,
            "campaign",
            "json",
            True,
            ["core/liability_engine.py"],
        ),
        _s(
            "scion_project_setup_directive.json",
            RECORD,
            "campaign",
            "json",
            False,
            ["core/gemini_agent_scion_bridge.py"],
        ),
        _s(
            "indication.json",
            RECORD,
            "campaign",
            "json",
            False,
            ["scicore/indication_card.py"],
        ),
        _s(
            "active_session.json",
            RECORD,
            "stage",
            "json",
            True,
            [
                "core/stage_session_engine.py",
                "core/preference_engine.py",
                "core/agent_registry.py",
                "core/gemini_agent_scion_bridge.py",
                "core/project_manager.py",
            ],
        ),
        _s("active_fibers.jsonl", RECORD, "stage", "jsonl", True, ["oase"]),
        _s(
            "component_artifact_ledger.jsonl",
            RECORD,
            "stage",
            "jsonl",
            True,
            ["core/artifact_assembler.py"],
        ),
        _s(
            "assay_drift_tracker.json",
            RECORD,
            "stage",
            "json",
            True,
            ["core/assay_scorecard.py", "core/reproducibility_engine.py"],
        ),
        _s(
            "container_lineage.json",
            RECORD,
            "stage",
            "json",
            True,
            ["core/reproducibility_engine.py"],
        ),
        _s(
            "eln_sync_queue.json",
            QUEUE,
            "stage",
            "json",
            True,
            ["core/eln_sync_engine.py"],
        ),
        _s(
            "reproducibility_manifest.json",
            RECORD,
            "stage",
            "json",
            False,
            ["core/reproducibility_engine.py"],
        ),
        _s(
            "reproducibility_manifest_{key}.json",
            RECORD,
            "stage",
            "json",
            False,
            ["core/reproducibility_engine.py"],
        ),
        _s(
            "assay_scorecard_{key}.json",
            RECORD,
            "stage",
            "json",
            False,
            ["core/reproducibility_engine.py"],
        ),
        # -- exports ----------------------------------------------------------------
        _s(
            "compendium_{key}",
            EXPORT,
            "stage",
            "dir",
            False,
            ["core/reproducibility_engine.py"],
        ),
        _s(
            "research_compendium_{key}.tar.gz",
            EXPORT,
            "stage",
            "tar.gz",
            False,
            ["core/reproducibility_engine.py"],
        ),
        # -- renders of the record ----------------------------------------------
        _s(
            "liability-tracker.md",
            RENDER,
            "campaign",
            "md",
            True,
            ["core/liability_engine.py"],
        ),
        _s(
            "scion_project_setup_directive.md",
            RENDER,
            "campaign",
            "md",
            False,
            ["core/gemini_agent_scion_bridge.py"],
        ),
        # -- exhaust --------------------------------------------------------------
        _s(
            "task_routing_history.json",
            EXHAUST,
            "stage",
            "json",
            True,
            ["core/task_router.py"],
            retain=500,
        ),
        _s(
            "task_routing_reassessment_log.json",
            EXHAUST,
            "stage",
            "json",
            True,
            ["core/task_router.py"],
            retain=50,
        ),
        _s(
            "task_routing_reassessment_report.md",
            EXHAUST,
            "stage",
            "md",
            True,
            ["core/task_router.py"],
        ),
        _s(
            "dev_mock_telemetry.json",
            EXHAUST,
            "stage",
            "json",
            True,
            ["core/mock_audit_tracker.py"],
            retain=5000,
        ),
        _s(
            "dev_mock_audit_report.md",
            EXHAUST,
            "stage",
            "md",
            True,
            ["core/mock_audit_tracker.py"],
        ),
        _s(
            "gemini_agent_scion_event_stream.json",
            EXHAUST,
            "stage",
            "json",
            True,
            ["core/gemini_agent_scion_bridge.py"],
            retain=500,
        ),
    )
}


class CampaignScopedStore(KeyError):
    """A campaign-scoped store was asked for without a campaign (U26f)."""


class AmbiguousCampaignScopeError(CampaignScopedStore, ValueError):
    """Multiple campaigns exist in program-state/campaigns/ and no campaign_id was given (#189)."""


def _env_campaign_id() -> str | None:
    """Resolve optional campaign scope from ``OASE_CAMPAIGN_ID`` or ``SCICORE_CAMPAIGN_ID``."""
    for env_key in (CAMPAIGN_ENV, SCICORE_CAMPAIGN_ENV):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return raw
    return None


class StateLayout:
    """Paths into one deployment's state. ``root`` is required.

    :func:`layout_for` resolves ``SCICORE_STATE_ROOT`` first, so a deployment
    can put state somewhere other than beside the code. When ``campaign_id``
    (or ``OASE_CAMPAIGN_ID`` / ``SCICORE_CAMPAIGN_ID``) is provided, campaign
    and stage workspace stores resolve under ``program-state/campaigns/<id>/``.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        campaign_id: str | None = None,
    ) -> None:
        if not root:
            raise ValueError("StateLayout requires a root directory")
        self.root = Path(root)
        self.campaign_id: str | None = None
        if campaign_id is not None and str(campaign_id).strip():
            clean = str(campaign_id).strip()
            self.campaign_dir(clean)
            self.campaign_id = clean

    @property
    def record_dir(self) -> Path:
        return self.root / RECORD_DIRNAME

    @property
    def exhaust_dir(self) -> Path:
        return self.root / EXHAUST_DIRNAME

    @property
    def export_dir(self) -> Path:
        return self.root / EXPORT_DIRNAME

    def list_campaigns(self) -> list[str]:
        """Return sorted valid campaign subdirectories under ``program-state/campaigns/``."""
        cdir = self.record_dir / CAMPAIGNS_DIRNAME
        if not cdir.is_dir():
            return []
        found: list[str] = []
        for child in sorted(cdir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and _CAMPAIGN_ID.match(child.name):
                found.append(child.name)
        return found

    def _effective_campaign_id(self, campaign_id: str | None = None) -> str | None:
        explicit = (
            campaign_id.strip()
            if isinstance(campaign_id, str) and campaign_id.strip()
            else None
        )
        chosen = explicit or self.campaign_id or _env_campaign_id()
        if chosen is not None:
            self.campaign_dir(chosen)
        return chosen

    def resolve_campaign_scope(
        self,
        campaign_id: str | None = None,
        *,
        required: bool = False,
    ) -> str | None:
        """Resolve explicit/env campaign ID, sole campaign if 1 exists, or fail closed if >=2 exist."""
        chosen = self._effective_campaign_id(campaign_id)
        if chosen is not None:
            return chosen
        existing = self.list_campaigns()
        if len(existing) >= 2:
            raise AmbiguousCampaignScopeError(
                f"Ambiguous campaign scope under {self.record_dir / CAMPAIGNS_DIRNAME}: "
                f"{len(existing)} campaigns exist ({', '.join(existing)}) and no campaign_id "
                f"or {CAMPAIGN_ENV} was supplied."
            )
        if len(existing) == 1:
            return existing[0]
        if required:
            raise CampaignScopedStore(
                "No campaign_id supplied and no campaign directory exists under "
                f"{self.record_dir / CAMPAIGNS_DIRNAME}."
            )
        return None

    def _campaign_scoped_file(
        self, store: Store, campaign_id: str, filename: str
    ) -> Path:
        base = self.campaign_dir(campaign_id)
        if store.kind == EXHAUST:
            return base / EXHAUST_DIRNAME / filename
        if store.kind == EXPORT:
            return base / EXPORT_DIRNAME / filename
        return base / filename

    def path(self, name: str, campaign_id: str | None = None) -> Path:
        """The declared location of store *name*. Unknown names raise.

        U26f: a campaign-scoped store has no project-level location. Asking
        for one raises :class:`CampaignScopedStore`, so a writer that does not
        know its campaign cannot write one campaign's record over another's.
        #189: when ``campaign_id`` (or ``OASE_CAMPAIGN_ID``) is provided,
        workspace stores resolve under ``program-state/campaigns/<campaign_id>/``.
        When omitted and >=2 campaigns exist on disk, stage/campaign workspace
        stores refuse with :class:`AmbiguousCampaignScopeError`.
        """
        store = STORES.get(name)
        if store is None:
            raise KeyError(
                f"{name!r} is not a declared store (scicore.state_layout.STORES)"
            )
        if store.is_template:
            raise KeyError(f"{name!r} is a template; use instance_path(name, key)")
        explicit_arg = campaign_id is not None and str(campaign_id).strip() != ""
        cid = self._effective_campaign_id(campaign_id)
        if cid is not None and (
            store.scope in ("campaign", "stage")
            or explicit_arg
            or self.campaign_id is not None
        ):
            return self._campaign_scoped_file(store, cid, name)
        if store.scope == "campaign":
            raise CampaignScopedStore(
                f"{name!r} is campaign-scoped; its location is "
                f"program-state/campaigns/<campaign_id>/{name}. Use "
                f"campaign_path({name!r}, campaign_id)."
            )
        if store.scope == "stage" and store.kind != EXHAUST:
            existing = self.list_campaigns()
            if len(existing) >= 2:
                raise AmbiguousCampaignScopeError(
                    f"{name!r} cannot resolve implicitly because {len(existing)} campaigns exist "
                    f"({', '.join(existing)}). Supply campaign_id or export {CAMPAIGN_ENV}."
                )
        return self.root / store.dirname / name

    def campaign_path(self, name: str, campaign_id: str) -> Path:
        """The location of campaign-scoped store *name* for one campaign."""
        store = STORES.get(name)
        if store is None:
            raise KeyError(
                f"{name!r} is not a declared store (scicore.state_layout.STORES)"
            )
        if store.scope != "campaign":
            raise KeyError(
                f"{name!r} is {store.scope}-scoped, not campaign-scoped; use path({name!r})"
            )
        return self.campaign_dir(campaign_id) / name

    def instance_path(
        self,
        template: str,
        key: str,
        campaign_id: str | None = None,
    ) -> Path:
        """One instance of a templated store, e.g. a per-stage manifest."""
        store = STORES.get(template)
        if store is None or not store.is_template:
            raise KeyError(f"{template!r} is not a declared templated store")
        fname = instance_name(template, key)
        explicit_arg = campaign_id is not None and str(campaign_id).strip() != ""
        cid = self._effective_campaign_id(campaign_id)
        if cid is not None and (
            store.scope in ("campaign", "stage")
            or explicit_arg
            or self.campaign_id is not None
        ):
            return self._campaign_scoped_file(store, cid, fname)
        if store.scope == "stage" and store.kind != EXHAUST:
            existing = self.list_campaigns()
            if len(existing) >= 2:
                raise AmbiguousCampaignScopeError(
                    f"{template!r} cannot resolve implicitly because {len(existing)} campaigns exist "
                    f"({', '.join(existing)}). Supply campaign_id or export {CAMPAIGN_ENV}."
                )
        return self.root / store.dirname / fname

    def resolve_store_path(
        self,
        name: str,
        campaign_id: str | None = None,
        *,
        key: str | None = None,
    ) -> Path:
        """Resolve any declared store (templated or plain) under campaign scope when available."""
        store = STORES.get(name)
        if store is None:
            raise KeyError(
                f"{name!r} is not a declared store (scicore.state_layout.STORES)"
            )
        if store.is_template and key is None:
            raise KeyError(f"{name!r} is a template; pass key=")
        fname = instance_name(name, key) if store.is_template else name
        cid = self.resolve_campaign_scope(
            campaign_id, required=(store.scope == "campaign")
        )
        if cid is not None and (
            store.scope in ("campaign", "stage")
            or campaign_id is not None
            or self.campaign_id is not None
        ):
            return self._campaign_scoped_file(store, cid, fname)
        return self.root / store.dirname / fname

    def campaign_dir(self, campaign_id: str) -> Path:
        if not isinstance(campaign_id, str) or not _CAMPAIGN_ID.match(campaign_id):
            raise ValueError(
                f"campaign id {campaign_id!r} must be 1-128 characters of letters, digits, "
                "'.', '_' or '-', starting with a letter or digit"
            )
        return self.record_dir / CAMPAIGNS_DIRNAME / campaign_id

    def task_scratch_dir(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not _CAMPAIGN_ID.match(task_id):
            raise ValueError(f"task id {task_id!r} is not a safe directory name")
        return self.root / SCRATCH_DIRNAME / task_id


def instance_name(template: str, key: str) -> str:
    """``template`` with ``{key}`` filled; the key must be a safe file-name part."""
    if not isinstance(key, str) or not _CAMPAIGN_ID.match(key):
        raise ValueError(f"store key {key!r} is not a safe file-name part")
    return template.replace("{key}", key)


def layout_for(
    default_root: str | os.PathLike[str],
    campaign_id: str | None = None,
) -> StateLayout:
    """``SCICORE_STATE_ROOT`` if set, else *default_root* (the caller's repo)."""
    return StateLayout(
        os.environ.get(ROOT_ENV, "").strip() or default_root,
        campaign_id=campaign_id,
    )


def store_path(
    default_root: str | os.PathLike[str],
    name: str,
    campaign_id: str | None = None,
) -> str:
    """Convenience for modules that keep ``str`` paths."""
    return str(
        layout_for(default_root, campaign_id=campaign_id).path(
            name, campaign_id=campaign_id
        )
    )


def retain(entries: list, name: str) -> list:
    """Apply an exhaust store's retention limit. Record stores are never pruned."""
    store = STORES[name]
    if store.kind != EXHAUST:
        raise ValueError(f"{name} is {store.kind}; only exhaust is pruned")
    if store.retain_last is None or len(entries) <= store.retain_last:
        return entries
    return entries[-store.retain_last :]


def promote(
    scratch_file: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    promoted_by: str,
    schema_version: int,
) -> Path:
    """Copy a task agent's scratch document into a durable store.

    The caller must hold a scope wider than ``task``: a task agent cannot
    promote its own output. The promoted document's ``written_by`` names
    both the promoter and the scratch file it came from.
    """
    scope = os.environ.get(SCOPE_ENV, "").strip()
    if scope == "task":
        raise WriteScopeViolation(
            "a task-scope agent cannot promote its own scratch output"
        )
    if scope and scope not in AGENT_SCOPES:
        raise WriteScopeViolation(f"unknown scope {scope!r}")
    if not promoted_by or not promoted_by.strip():
        raise ValueError("promote requires promoted_by")
    doc = read_state(scratch_file)
    if doc.payload is None:
        raise FileNotFoundError(f"nothing to promote at {scratch_file}")
    return write_state(
        destination,
        doc.payload,
        schema_version=schema_version,
        written_by=f"promoted by {promoted_by} from {Path(scratch_file).name}",
    )
