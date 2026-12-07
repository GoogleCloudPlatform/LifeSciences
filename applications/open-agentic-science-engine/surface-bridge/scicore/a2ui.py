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

"""scicore/a2ui.py — Agent-to-User Interface (A2UI) card primitives and OASE bootstrap cards.

Provides the A2UI card dataclasses, HTML/Markdown renderers, and interactive
Scion Hub Project & OASE Campaign Bootstrap configurator cards.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
from collections.abc import Sequence
from html import escape as html_escape
from html import unescape as html_unescape
from typing import Any

from scicore.decision_record import UnsurfacedDegradationRelay


def _sh_quote(value: str) -> str:
    """POSIX-quote a single-line CLI argument, collapsing CR/LF/NUL to match JS ``shQuote``."""
    return shlex.quote(re.sub(r"[\r\n\x00]+", " ", str(value)))


def _json_for_script(obj: Any) -> str:
    """Serialize ``obj`` for safe embedding inside an HTML ``<script>`` block.

    Escapes ``<``, ``>``, ``&``, and Unicode line separators so embedded JSON
    cannot break out of ``</script>`` or form ``<!--`` HTML comments.
    """
    return (
        json.dumps(obj)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


#: What a card shows where a quantity was not assessed.
#:
#: U08h. Deliberately not "0", "N/A" or a blank: the first is a measurement,
#: and the other two read as "nothing to report". A gate card is read by
#: someone deciding whether to spend the next year of a programme.
NOT_ASSESSED = "NOT ASSESSED"

#: What the initiation card says when no indication was named.
UNNAMED_INDICATION = "the indication under study"

#: The configurator card's client-side check of a ``dde.campaign-seed.v1``
#: payload. LOCAL_DETERMINISTIC.
#:
#: It mirrors ``scicore.oase_client.validate_campaign_seed`` rule for rule.
#: Python ``str(x or "").strip()`` / ``isinstance(x, dict)`` semantics are
#: reproduced by ``pyStr`` / ``isObj``. Returns a list of error strings;
#: empty means the Python validator would accept the same payload for
#: ``expectedMode``.
CAMPAIGN_SEED_JS_VALIDATOR = r"""/* BEGIN dde.campaign-seed.v1 validator */
function ddeSeedValidate(seed, expectedMode) {
  const errs = [];
  const isObj = (x) => x !== null && typeof x === "object" && !Array.isArray(x);
  const truthy = (x) => !(x === null || x === undefined || x === false || x === 0 || x === "" ||
    (Array.isArray(x) && x.length === 0) || (isObj(x) && Object.keys(x).length === 0));
  const pyStr = (x) => truthy(x) ? String(x).trim() : "";
  if (!isObj(seed)) return ["campaign_seed must be a JSON object"];
  const validSchemas = ["dde.campaign-seed.v1", "oase.campaign-seed.v1", "oase.campaign-seed.v2"];
  if (!validSchemas.includes(seed.schema)) errs.push("schema must be dde.campaign-seed.v1, oase.campaign-seed.v1, or oase.campaign-seed.v2");
  const allowedVers = seed.schema === "oase.campaign-seed.v2" ? [1, 2] : [1];
  if (typeof seed.version !== "number" || !allowedVers.includes(seed.version)) errs.push("version must be integer " + allowedVers.join(" or "));
  const mode = pyStr(seed.seed_mode);
  if (mode !== "sciarchitect" && mode !== "bring_your_own") {
    errs.push("seed_mode must be sciarchitect or bring_your_own");
    return errs;
  }
  if (expectedMode && expectedMode !== mode) errs.push("seed_mode " + mode + " does not match selected mode " + expectedMode);
  const pctx = seed.program_context;
  if (!isObj(pctx)) { errs.push("program_context must be an object"); return errs; }
  if (!pyStr(pctx.indication)) errs.push("program_context.indication is required");
  if (!pyStr(pctx.scientific_objective)) errs.push("program_context.scientific_objective is required");
  const entry = pyStr(seed.stage_entry_point);
  if (entry !== "stage0_verification" && entry !== "stage1_direct") errs.push("stage_entry_point must be stage0_verification or stage1_direct");
  const hyps = seed.ranked_hypotheses;
  if (!Array.isArray(hyps)) { errs.push("ranked_hypotheses must be a list"); return errs; }
  const minH = mode === "sciarchitect" ? 2 : 1;
  if (hyps.length < minH) errs.push("ranked_hypotheses requires at least " + minH);
  const minP = (seed.schema === "oase.campaign-seed.v2" && mode === "sciarchitect") ? 0 : (mode === "sciarchitect" ? 2 : 1);
  hyps.forEach((h, i) => {
    const tag = "ranked_hypotheses[" + i + "]";
    if (!isObj(h)) { errs.push(tag + " must be an object"); return; }
    if (!pyStr(h.statement)) errs.push(tag + " requires a non-empty statement");
    const moa = h.mechanism_of_action;
    if (!isObj(moa) || !pyStr(moa.target_gene)) errs.push(tag + " requires mechanism_of_action.target_gene");
    const preds = h.falsifiable_predictions;
    if (!Array.isArray(preds) || preds.filter((p) => pyStr(p)).length < minP) errs.push(tag + " requires at least " + minP + " falsifiable_predictions");
    if (mode === "sciarchitect") {
      const cit = isObj(h.citations) ? h.citations : {};
      const hasCited = Object.prototype.hasOwnProperty.call(cit, "cited_pmids");
      const rawPm = hasCited ? cit.cited_pmids : cit.verified_pmids;
      if (!Array.isArray(rawPm)) {
        errs.push(tag + " requires citations.cited_pmids or citations.verified_pmids list");
      } else {
        const pm = rawPm.filter((p) => isObj(p) ? pyStr(p.pmid || p.id) : pyStr(p));
        if ((entry === "stage1_direct" || !hasCited) && pm.length < 3) {
          errs.push(tag + " requires at least 3 citations.verified_pmids (or cited_pmids with stage0_verification)");
        }
      }
      if ((h.elo === null || h.elo === undefined) && !isObj(h.scores)) errs.push(tag + " requires elo or scores");
    }
    if (entry === "stage1_direct") {
      const vs = pyStr(h.verification_status);
      if (vs !== "SUPPORTED" && vs !== "PARTIALLY_SUPPORTED") errs.push(tag + " stage1_direct requires SUPPORTED or PARTIALLY_SUPPORTED");
      if (!pyStr(h.verification_justification)) errs.push(tag + " stage1_direct requires verification_justification");
    }
  });
  const cm = seed.concept_mapping;
  if (mode === "sciarchitect" && (!Array.isArray(cm) || cm.length < 1)) errs.push("concept_mapping requires at least 1 concept");
  if (Array.isArray(cm)) {
    cm.forEach((c, i) => {
      const tag = "concept_mapping[" + i + "]";
      if (!isObj(c)) { errs.push(tag + " must be an object"); return; }
      if (!pyStr(c.concept_id).startsWith("IC-")) errs.push(tag + ".concept_id must start with IC-");
      if (!pyStr(c.target_gene)) errs.push(tag + " requires target_gene");
      if (!Array.isArray(c.source_hypotheses) || c.source_hypotheses.length === 0) errs.push(tag + " requires non-empty source_hypotheses");
    });
  }
  if (mode === "sciarchitect") {
    const prov = isObj(seed.provenance) ? seed.provenance : {};
    if (!pyStr(prov.source_run_id)) errs.push("provenance.source_run_id is required");
  }
  return errs;
}
/* END dde.campaign-seed.v1 validator */"""

#: Scion size aliases the configurator offers. Each harness resolves them
#: through ``model_aliases`` in scion-cli ``harnesses/<harness>/config.yaml``
#: (scion-cli is the authority for what an alias resolves to; r12: no model
#: id is written here). The card names the alias only; it does not say
#: which model an alias resolves to, because that is the harness's to decide
#: and changes without this file changing.
SCION_MODEL_SIZE_ALIASES = ("small", "medium", "large", "extra-large")

#: Harness configs the oase-bridge CLI accepts (``tools/oase_cli.py`` choices and
#: ``scicore.oase_client.VALID_HARNESS_CONFIGS``).
SCION_HARNESS_CONFIGS = ("claude", "gemini-cli", "antigravity", "codex")

#: Sponsor gate policies the controller accepts; mirrors
#: ``scicore.oase_client.VALID_SPONSOR_GATE_POLICIES``.
SPONSOR_GATE_POLICIES = ("manual", "pre-authorized", "budget-gated")
#: Mirrors ``scicore.oase_client.VALID_SEED_MODES``.
DDE_SEED_MODES = ("hypex", "sciarchitect", "bring_your_own")


def _json_string_values(node: Any) -> list[str]:
    """Every decoded string (keys and values) in a parsed JSON document."""
    out: list[str] = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            out.append(cur)
        elif isinstance(cur, dict):
            for k, v in cur.items():
                out.append(str(k))
                stack.append(v)
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    return out


def assert_relays_surfaced(
    text: str,
    relays: Sequence[str],
    surface: str,
    card_id: str,
    kind: str = "active",
) -> None:
    """Raises ``UnsurfacedDegradationRelay`` unless every relay is in ``text``.

    The comparison is semantic, not a raw substring test on serialized output
    (#148): ``json.dumps`` escapes non-ASCII (em-dash, ``≥``), quotes and
    backslashes, and HTML escapes quotes and ampersands, so a correctly
    surfaced relay used to be reported missing.

    * ``surface == "JSON"``: ``text`` is parsed and each relay must occur inside
      a decoded string. Unparseable JSON fails closed.
    * ``surface == "HTML"``: ``text`` is HTML-unescaped before matching.
    * anything else (terminal, Markdown): plain text match.
    """
    relays = list(relays or [])
    if not relays:
        return
    if surface == "JSON":
        try:
            decoded = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: card {card_id!r} JSON output is not "
                f"parseable, so relays cannot be verified: {exc}"
            ) from exc
        haystacks = _json_string_values(decoded)

        def present(r: str) -> bool:
            return any(r in h for h in haystacks)
    elif surface == "HTML":
        unescaped = html_unescape(text)

        def present(r: str) -> bool:
            return r in unescaped
    else:

        def present(r: str) -> bool:
            return r in text

    for r in relays:
        if isinstance(r, bool) or not isinstance(r, str) or not r.strip():
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: relay must be non-empty text, got {r!r}"
            )
        if not present(r):
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: card {card_id!r} {surface} output "
                f"omitted {kind} degradation relay {r!r}"
            )


@dataclasses.dataclass
class A2UIBadge:
    label: str
    variant: str = "blue"  # "green", "amber", "red", "blue", "neutral"
    tooltip: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class A2UIMetric:
    label: str
    value: str
    unit: str = ""
    status: str = "optimal"  # "optimal", "warning", "critical", "neutral"
    subtext: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class A2UIAction:
    action_id: str
    label: str
    variant: str = "primary"  # "primary", "secondary", "danger", "outline"
    command_snippet: str = ""
    payload: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class A2UICardSpec:
    card_id: str
    card_type: str  # "dde_campaign_bootstrap", "scion_project_creation"
    title: str
    subtitle: str = ""
    badges: list[A2UIBadge] = dataclasses.field(default_factory=list)
    metrics: list[A2UIMetric] = dataclasses.field(default_factory=list)
    table_headers: list[str] = dataclasses.field(default_factory=list)
    table_rows: list[list[str]] = dataclasses.field(default_factory=list)
    content_markdown: str = ""
    actions: list[A2UIAction] = dataclasses.field(default_factory=list)
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)
    active_relays: list[str] = dataclasses.field(default_factory=list)
    _owed_relays: list[str] = dataclasses.field(default_factory=list, repr=False)

    def _validate_relays(self) -> None:
        if not isinstance(self.active_relays, (list, tuple)):
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: active_relays must be a sequence of strings"
            )
        for r in self.active_relays:
            if isinstance(r, bool) or not isinstance(r, str) or not r.strip():
                raise UnsurfacedDegradationRelay(
                    f"{UnsurfacedDegradationRelay.REASON}: active_relays entry must be non-empty text, got {r!r}"
                )
        surfaced = set(self.active_relays)
        missing = [r for r in self._owed_relays if r not in surfaced]
        if missing:
            raise UnsurfacedDegradationRelay(
                f"{UnsurfacedDegradationRelay.REASON}: card {self.card_id!r} omitted owed degradation relay(s): {missing!r}"
            )

    def _verify_relays_in_text(self, text: str, surface: str) -> None:
        """Checks each relay is surfaced in ``text`` semantically (#148)."""
        self._validate_relays()
        assert_relays_surfaced(
            text, self._owed_relays, surface, self.card_id, kind="owed"
        )
        assert_relays_surfaced(
            text, self.active_relays, surface, self.card_id, kind="active"
        )

    def to_dict(self) -> dict[str, Any]:
        self._validate_relays()
        components: list[dict[str, Any]] = []
        if self.active_relays:
            components.append(
                {
                    "type": "degradation_relay_banner",
                    "title": "Active Degradation Relays (Mandatory Disclosure)",
                    "severity": "warning",
                    "collapsible": False,
                    "relays": list(self.active_relays),
                }
            )
        return {
            "card_id": self.card_id,
            "card_type": self.card_type,
            "title": self.title,
            "subtitle": self.subtitle,
            "badges": [b.to_dict() for b in self.badges],
            "metrics": [m.to_dict() for m in self.metrics],
            "table_headers": self.table_headers,
            "table_rows": self.table_rows,
            "content_markdown": self.content_markdown,
            "actions": [a.to_dict() for a in self.actions],
            "metadata": self.metadata,
            "active_relays": list(self.active_relays),
            "components": components,
        }

    def to_json(self, indent: int = 2) -> str:
        out = json.dumps(self.to_dict(), indent=indent)
        self._verify_relays_in_text(out, "JSON")
        return out


class A2UIRenderer:
    """Universal multi-surface renderer for A2UI cards."""

    @staticmethod
    def _render_card_inner_html(card: A2UICardSpec) -> str:
        """Renders the inner body and scripts for a single A2UICardSpec."""
        badge_colors = {
            "green": ("#065f46", "#34d399"),
            "amber": ("#78350f", "#fbbf24"),
            "red": ("#7f1d1d", "#f87171"),
            "blue": ("#1e3a8a", "#60a5fa"),
            "neutral": ("#334155", "#94a3b8"),
        }

        badges_html = "".join(
            [
                f'<span style="display:inline-block; padding:3px 10px; border-radius:9999px; font-size:12px; font-weight:600; margin-right:8px; background:{badge_colors.get(b.variant, badge_colors["blue"])[0]}; color:{badge_colors.get(b.variant, badge_colors["blue"])[1]};" title="{html_escape(str(b.tooltip), quote=True)}">{html_escape(str(b.label), quote=True)}</span>'
                for b in card.badges
            ]
        )

        metrics_html = "".join(
            [
                f'<div style="background:var(--background, #0f172a); border-radius:8px; padding:14px; border:1px solid var(--border, #334155); flex:1; min-width:140px;">'
                f'<div style="font-size:12px; color:var(--muted-foreground, #94a3b8); text-transform:uppercase; margin-bottom:4px;">{html_escape(str(m.label), quote=True)}</div>'
                f'<div style="font-size:22px; font-weight:700; color:var(--foreground, #f8fafc);">{html_escape(str(m.value), quote=True)} <span style="font-size:14px; color:#38bdf8;">{html_escape(str(m.unit), quote=True)}</span></div>'
                f'<div style="font-size:11px; color:#cbd5e1; margin-top:2px;">{html_escape(str(m.subtext), quote=True)}</div>'
                f"</div>"
                for m in card.metrics
            ]
        )

        table_html = ""
        if card.table_headers and card.table_rows:
            th_cells = "".join(
                [
                    f'<th style="padding:10px 14px; text-align:left; border-bottom:1px solid var(--border, #334155); color:var(--muted-foreground, #94a3b8); font-size:12px; text-transform:uppercase;">{html_escape(str(h), quote=True)}</th>'
                    for h in card.table_headers
                ]
            )
            rows_cells = ""
            for row in card.table_rows:
                td_cells = "".join(
                    [
                        f'<td style="padding:10px 14px; border-bottom:1px solid #1e293b; font-size:13px; color:var(--foreground, #f1f5f9);">{html_escape(str(c), quote=True)}</td>'
                        for c in row
                    ]
                )
                rows_cells += f"<tr>{td_cells}</tr>"
            table_html = f'<div style="overflow-x:auto; margin-top:16px; border-radius:8px; border:1px solid var(--border, #334155);"><table style="width:100%; border-collapse:collapse; background:var(--background, #0f172a);"><thead><tr>{th_cells}</tr></thead><tbody>{rows_cells}</tbody></table></div>'

        content_block_html = ""
        if card.content_markdown:
            content_block_html = (
                f'<div style="margin-top:16px; padding:14px 16px; border-radius:8px; '
                f"background:var(--background, #0f172a); border:1px solid var(--border, #334155); "
                f'font-size:13px; line-height:1.6; color:var(--foreground, #e2e8f0); white-space:pre-wrap;">'
                f"{html_escape(str(card.content_markdown), quote=True)}</div>"
            )

        actions_html = ""
        for a in card.actions:
            if a.command_snippet.startswith("https://") or a.command_snippet.startswith(
                "http://"
            ):
                actions_html += (
                    f'<a href="{html_escape(a.command_snippet, quote=True)}" target="_blank" rel="noopener noreferrer" '
                    f'style="display:inline-block; text-decoration:none; cursor:pointer; padding:8px 16px; border-radius:6px; font-size:13px; font-weight:600; margin-right:8px; margin-top:8px; background:{"#0284c7" if a.variant == "primary" else "#334155"}; color:#ffffff;">{html_escape(str(a.label), quote=True)} ↗</a>'
                )
            else:
                # #157: users never run commands. A non-link action is a request the user
                # gives their agent; the command is shown only as what the agent will run.
                actions_html += (
                    f'<span data-agent-action="{html_escape(a.action_id, quote=True)}" title="Ask your agent; it runs this for you" '
                    f'style="display:inline-block; padding:8px 16px; border-radius:6px; font-size:13px; font-weight:600; margin-right:8px; margin-top:8px; background:{"#0284c7" if a.variant == "primary" else ("#b91c1c" if a.variant == "danger" else "#334155")}; color:#ffffff;">Ask your agent: {html_escape(str(a.label), quote=True)}</span>'
                    f'<details style="display:inline-block; margin-top:8px; font-size:12px; color:var(--muted-foreground, #94a3b8);">'
                    f"<summary>what the agent runs</summary><code>{html_escape(a.command_snippet, quote=True)}</code></details>"
                )

        dom_id = re.sub(r"[^A-Za-z0-9_]", "_", str(card.card_id)) or "card"
        card._validate_relays()
        relay_banner_html = ""
        if card.active_relays:
            relay_items = "".join(
                f'<li style="margin:6px 0; font-size:13px; color:#fef3c7; line-height:1.5;">{html_escape(r)}</li>'
                for r in card.active_relays
            )
            relay_banner_html = (
                f'<div class="a2ui-degradation-relay-banner" role="alert" data-non-collapsible="true" '
                f'style="margin:14px 0; padding:14px 16px; border-radius:8px; background:#451a03; '
                f'border:2px solid #f59e0b; color:#fef3c7;">'
                f'<div style="font-size:13px; font-weight:700; color:#fbbf24; text-transform:uppercase; '
                f'letter-spacing:0.04em; margin-bottom:8px;">⚠️ Active Degradation Relays (Mandatory Disclosure)</div>'
                f'<ul style="margin:0; padding-left:20px;">{relay_items}</ul>'
                f"</div>"
            )

        safe_card_id = html_escape(str(card.card_id), quote=True)
        safe_card_type_attr = html_escape(str(card.card_type), quote=True)
        safe_title = html_escape(str(card.title), quote=True)
        safe_subtitle = html_escape(str(card.subtitle), quote=True)
        card_inner = f"""  <div class="card-container" data-card-id="{safe_card_id}" data-card-type="{safe_card_type_attr}">
    <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:12px; flex-wrap:wrap; gap:8px;">
      <div>
        <h2 style="margin:0 0 6px 0; font-size:20px; color:#38bdf8;">{safe_title}</h2>
        <div style="font-size:14px; color:var(--muted-foreground, #94a3b8);">{safe_subtitle}</div>
      </div>
      <div>{badges_html}</div>
    </div>

    {relay_banner_html}

    <div style="display:flex; gap:12px; flex-wrap:wrap; margin:16px 0;">
      {metrics_html}
    </div>

    {A2UIRenderer._render_scion_bootstrap_configurator_html(card, dom_id) if card.card_type in ("dde_campaign_bootstrap", "scion_project_creation") else ""}
    {content_block_html}
    {table_html}

    <div style="margin-top:20px; padding-top:16px; border-top:1px solid var(--border, #334155); display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap;">
      <div>{actions_html}</div>
      <div style="font-size:11px; color:#64748b; margin-top:8px;">Card ID: {safe_card_id} | Surface: A2UI Hybrid</div>
    </div>
  </div>"""
        card._verify_relays_in_text(card_inner, "HTML")
        return card_inner

    @staticmethod
    def _render_scion_bootstrap_configurator_html(
        card: A2UICardSpec, dom_id: str
    ) -> str:
        """Renders an interactive Scion Hub Project & DDE Campaign Configurator panel inside the A2UI card."""
        meta = card.metadata or {}
        slug = str(meta.get("program_slug") or "")
        proj_name = str(meta.get("project_name") or slug or "")
        directive = str(meta.get("program_directive") or "")
        target = str(meta.get("target") or "")
        indication = str(meta.get("indication") or "")
        modality = str(meta.get("modality") or "")
        policy = str(meta.get("sponsor_gate_policy") or "manual")
        seed_mode = str(meta.get("seed_mode") or "hypex")
        stage_entry = str(
            meta.get("stage_entry_point")
            or ("stage0_hypex" if seed_mode == "hypex" else "stage0_verification")
        )
        harness = str(meta.get("default_harness_config") or "claude")
        model = str(meta.get("default_model") or "large")
        sa_email = str(meta.get("service_account_email") or "")
        hub_project_id = str(meta.get("hub_project_id") or "")
        members_list = meta.get("members") or []
        members_str = (
            ", ".join(str(m) for m in members_list)
            if isinstance(members_list, list)
            else str(members_list)
        )
        missing_fields = meta.get("missing_required_fields") or []
        # Audit S1-1 (a2ui REPORT): this used to build a complete PTPN2/ADAR seed
        # from literals -- titles, Elo ratings, PMIDs (four of six unrelated to
        # their sentence), a DOI that does not resolve, a claim of clinical data
        # that does not exist -- and inject it into every card whatever the target.
        # The seed is now whatever the caller supplied, or nothing.
        seed_json_obj = meta.get("campaign_seed")
        seed_supplied = isinstance(seed_json_obj, dict) and bool(seed_json_obj)
        seed_json_str = json.dumps(seed_json_obj, indent=2) if seed_supplied else ""
        seed_absent_reason = str(
            meta.get("campaign_seed_absent_reason") or "no seed supplied"
        )

        def _sel(cur: str, val: str) -> str:
            return ' selected="selected"' if cur == val else ""

        seed_display = "none" if seed_mode == "hypex" else "block"
        harness_choices = list(SCION_HARNESS_CONFIGS)
        if harness and harness not in harness_choices:
            harness_choices.append(harness)
        harness_options = "\n".join(
            f'            <option value="{html_escape(h, quote=True)}"{_sel(harness, h)}>{html_escape(h, quote=True)}'
            + ("" if h in SCION_HARNESS_CONFIGS else " (not a known harness config)")
            + "</option>"
            for h in harness_choices
        )
        model_choices = list(SCION_MODEL_SIZE_ALIASES)
        if model and model not in model_choices:
            model_choices.append(model)
        model_options = "\n".join(
            f'            <option value="{html_escape(m, quote=True)}"{_sel(model, m)}>{html_escape(m, quote=True)}'
            + (
                " (size alias; the harness resolves it)"
                if m in SCION_MODEL_SIZE_ALIASES
                else " (explicit model id, as supplied)"
            )
            + "</option>"
            for m in model_choices
        )
        policy_choices = list(SPONSOR_GATE_POLICIES)
        if policy and policy not in policy_choices:
            policy_choices.append(policy)
        policy_options = "\n".join(
            f'            <option value="{html_escape(p, quote=True)}"{_sel(policy, p)}>{html_escape(p, quote=True)}'
            + ("" if p in SPONSOR_GATE_POLICIES else " (unrecognised by oase_client)")
            + "</option>"
            for p in policy_choices
        )
        seed_badge_text = (
            "Checking seed..."
            if seed_supplied
            else f"{NOT_ASSESSED}: {seed_absent_reason}"
        )

        items_li = "\n".join(
            f"          <li><strong>{html_escape(str(f.get('label') or f.get('field')))}</strong> "
            f"(<code>{html_escape(str(f.get('parameter') or f.get('field')))}</code>) &mdash; "
            f"{html_escape(str(f.get('description') or 'Required by OASE to start project/campaign.'))}</li>"
            for f in missing_fields
            if isinstance(f, dict)
        )
        missing_banner_html = f"""
      <div id="req_banner_{dom_id}" style="display:{"block" if missing_fields else "none"}; margin-bottom:14px; padding:12px 14px; border-radius:8px; background:#451a03; border:1px solid #f59e0b; color:#fef3c7;">
        <div id="req_banner_title_{dom_id}" style="font-size:12px; font-weight:700; color:#fbbf24; text-transform:uppercase; letter-spacing:0.04em; margin-bottom:6px;">
          Action Required: Provide Missing OASE Project Initiation Objects
        </div>
        <div id="req_banner_body_{dom_id}" style="font-size:12px; margin-bottom:6px;">
          OASE requires the following object(s) before creating the Hub project or launching <code>controller</code>. Fill them in below and copy the generated request for your agent:
        </div>
        <ul id="req_banner_list_{dom_id}" style="margin:0; padding-left:18px; font-size:12px; line-height:1.5;">
{items_li if missing_fields else ""}
        </ul>
      </div>"""

        return f"""
    <div id="scion_cfg_{dom_id}" style="margin-top:16px; padding:16px; border-radius:10px; background:#0b1120; border:1px solid #334155;">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
        <div style="font-size:13px; font-weight:700; color:#38bdf8; text-transform:uppercase; letter-spacing:0.05em;">
          Interactive Scion Hub Project &amp; DDE Controller Launch Configurator
        </div>
        <span id="seed_badge_{dom_id}" style="font-size:11px; font-weight:600; padding:3px 10px; border-radius:9999px; background:#065f46; color:#d1fae5;">
          Mode: {html_escape(seed_mode, quote=True)} | Entry: {html_escape(stage_entry, quote=True)}
        </span>
      </div>
{missing_banner_html}
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:12px; margin-bottom:12px;">
        <div>
          <label style="display:block; font-size:11px; color:#93c5fd; font-weight:700; margin-bottom:4px;">
            OASE Project Name / Slug (project_name) *
          </label>
          <input id="cfg_proj_name_{dom_id}" type="text" value="{html_escape(proj_name)}" placeholder="Enter OASE project name / slug (required)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #0284c7; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#93c5fd; font-weight:700; margin-bottom:4px;">
            Existing Hub Project UUID (optional if creating new)
          </label>
          <input id="cfg_proj_id_{dom_id}" type="text" value="{html_escape(hub_project_id)}" placeholder="Leave blank to provision new Hub project" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#93c5fd; font-weight:700; margin-bottom:4px;">
            Program Workspace Slug (program_slug) *
          </label>
          <input id="cfg_prog_slug_{dom_id}" type="text" value="{html_escape(slug)}" placeholder="Enter program workspace slug (required)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #0284c7; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
      </div>

      <div style="margin-bottom:12px;">
        <label style="display:block; font-size:11px; color:#93c5fd; font-weight:700; margin-bottom:4px;">
          Program Scientific Directive (program_directive) *
        </label>
        <input id="cfg_directive_{dom_id}" type="text" value="{html_escape(directive)}" placeholder="Enter scientific objective / program directive (required)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #0284c7; border-radius:6px; padding:7px 10px; font-size:12px;" />
      </div>

      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:12px; margin-bottom:12px;">
        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            Target Symbol (optional)
          </label>
          <input id="cfg_target_{dom_id}" type="text" value="{html_escape(target)}" placeholder="Enter HGNC target symbol (optional)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            Indication (optional)
          </label>
          <input id="cfg_indication_{dom_id}" type="text" value="{html_escape(indication)}" placeholder="Enter disease indication (optional)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            Modality (optional)
          </label>
          <input id="cfg_modality_{dom_id}" type="text" value="{html_escape(modality)}" placeholder="Enter therapeutic modality (optional)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            Project Members (comma-separated emails)
          </label>
          <input id="cfg_members_{dom_id}" type="text" value="{html_escape(members_str)}" placeholder="Enter comma-separated member emails (optional)" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
      </div>

      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(210px, 1fr)); gap:12px;">
        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            1. Agent Harness (defaultHarnessConfig)
          </label>
          <select id="cfg_harness_{dom_id}" onchange="updateScionBootstrap_{dom_id}()" style="width:100%; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;">
{harness_options}
          </select>
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            2. Underlying Agent Model (defaultModel)
          </label>
          <select id="cfg_model_{dom_id}" onchange="updateScionBootstrap_{dom_id}()" style="width:100%; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;">
{model_options}
          </select>
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            3. Controller Initiation / Seed Mode
          </label>
          <select id="cfg_seed_mode_{dom_id}" onchange="updateScionBootstrap_{dom_id}(true)" style="width:100%; background:#1e293b; color:#f8fafc; border:1px solid #0284c7; border-radius:6px; padding:7px 10px; font-size:12px; font-weight:600;">
            <option value="hypex"{_sel(seed_mode, "hypex")}>Mode 1: hypex (In-Container DDE Tournament WO-001)</option>
            <option value="sciarchitect"{_sel(seed_mode, "sciarchitect")}>Mode 2: sciarchitect (Seed from SciArchitect Output)</option>
            <option value="bring_your_own"{_sel(seed_mode, "bring_your_own")}>Mode 3: bring_your_own (User-Supplied Campaign Plan)</option>
          </select>
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            4. Stage Entry Point (stage_entry_point)
          </label>
          <select id="cfg_stage_entry_{dom_id}" onchange="updateScionBootstrap_{dom_id}()" style="width:100%; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;">
            <option value="stage0_hypex"{_sel(stage_entry, "stage0_hypex")}>stage0_hypex (Full HypEx Tournament — Mode 1 only)</option>
            <option value="stage0_verification"{_sel(stage_entry, "stage0_verification")}>stage0_verification (Rationale Verification — Recommended Mode 2/3)</option>
            <option value="stage1_direct"{_sel(stage_entry, "stage1_direct")}>stage1_direct (Skip Stage 0 — Requires SUPPORTED Verification)</option>
          </select>
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            5. Sponsor Gate Policy
          </label>
          <select id="cfg_policy_{dom_id}" onchange="updateScionBootstrap_{dom_id}()" style="width:100%; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;">
{policy_options}
          </select>
        </div>

        <div>
          <label style="display:block; font-size:11px; color:#94a3b8; font-weight:600; margin-bottom:4px;">
            6. Default GCP Service Account (assign)
          </label>
          <input id="cfg_sa_{dom_id}" type="text" value="{html_escape(sa_email)}" oninput="updateScionBootstrap_{dom_id}()" style="width:100%; box-sizing:border-box; background:#1e293b; color:#f8fafc; border:1px solid #475569; border-radius:6px; padding:7px 10px; font-size:12px;" />
        </div>
      </div>

      <div id="seed_panel_{dom_id}" style="display:{seed_display}; margin-top:14px; padding:12px; border-radius:8px; background:#111827; border:1px solid #1d4ed8;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
          <div>
            <span style="font-size:12px; font-weight:700; color:#93c5fd;">
              Experimental Campaign Plan Seed Payload (schema: dde.campaign-seed.v1)
            </span>
            <div style="font-size:11px; color:#94a3b8; margin-top:2px;">
              Staged via WebDAV PUT <code>/api/v1/projects/&lt;id&gt;/dav/.seed/{html_escape(slug or "<slug>", quote=True)}/campaign-seed.json</code> -&gt; container <code>/workspace/.seed/{html_escape(slug or "<slug>", quote=True)}/campaign-seed.json</code> before starting <code>controller</code>.
            </div>
          </div>
          <span id="seed_val_status_{dom_id}" style="font-size:11px; font-weight:700; padding:4px 10px; border-radius:6px; background:#334155; color:#e2e8f0;">
            {html_escape(str(seed_badge_text), quote=True)}
          </span>
        </div>
        <textarea id="cfg_seed_json_{dom_id}" oninput="updateScionBootstrap_{dom_id}()" rows="14" placeholder="{html_escape(f"{NOT_ASSESSED}: {seed_absent_reason}. Paste a dde.campaign-seed.v1 payload built from a real tournament or plan.", quote=True)}" style="width:100%; box-sizing:border-box; font-family:ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size:11px; line-height:1.45; background:#090d16; color:#e2e8f0; border:1px solid #334155; border-radius:6px; padding:10px;">{html_escape(seed_json_str)}</textarea>
      </div>

      <div style="margin-top:14px; display:grid; grid-template-columns:1fr; gap:8px;">
        <div style="padding:10px 12px; border-radius:6px; background:#090d16; border:1px solid #334155;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
            <span style="font-size:11px; font-weight:700; color:#94a3b8; text-transform:uppercase;">Live Negotiated Controller Directive</span>
            <button onclick="navigator.clipboard.writeText(document.getElementById('live_directive_{dom_id}').textContent); this.textContent='✓ Copied Directive';" style="cursor:pointer; padding:3px 8px; border-radius:4px; border:1px solid #475569; background:#1e293b; color:#e2e8f0; font-size:11px;">Copy Directive</button>
          </div>
          <code id="live_directive_{dom_id}" style="display:block; font-size:12px; color:#38bdf8; word-break:break-word;"></code>
        </div>
        <div style="padding:10px 12px; border-radius:6px; background:#090d16; border:1px solid #334155;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
            <span style="font-size:11px; font-weight:700; color:#94a3b8; text-transform:uppercase;">Command your agent runs (oase-bridge)</span>
            <button onclick="navigator.clipboard.writeText('Please run this for me: ' + document.getElementById('live_cli_{dom_id}').textContent); this.textContent='✓ Copied request for your agent';" style="cursor:pointer; padding:3px 8px; border-radius:4px; border:1px solid #0284c7; background:#0284c7; color:#ffffff; font-size:11px; font-weight:600;">Copy request for your agent</button>
          </div>
          <code id="live_cli_{dom_id}" style="display:block; font-size:12px; color:#a7f3d0; word-break:break-word;"></code>
        </div>
        <div style="padding:10px 12px; border-radius:6px; background:#090d16; border:1px solid #334155;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
            <span style="font-size:11px; font-weight:700; color:#94a3b8; text-transform:uppercase;">MCP Tool Call (Gemini Agent / Antigravity scion MCP)</span>
            <button onclick="navigator.clipboard.writeText(document.getElementById('live_mcp_{dom_id}').textContent); this.textContent='✓ Copied MCP Call';" style="cursor:pointer; padding:3px 8px; border-radius:4px; border:1px solid #475569; background:#1e293b; color:#e2e8f0; font-size:11px;">Copy MCP Call</button>
          </div>
          <code id="live_mcp_{dom_id}" style="display:block; font-size:12px; color:#c4b5fd; word-break:break-word;"></code>
        </div>
      </div>
    </div>
    <script>
    (function() {{
      const defaultSlug = {_json_for_script(slug)};
      const defaultProjName = {_json_for_script(proj_name)};
      const defaultDirective = {_json_for_script(directive)};
      const defaultTarget = {_json_for_script(target)};
      const defaultIndication = {_json_for_script(indication)};
      const defaultModality = {_json_for_script(modality)};
      const defaultHubProjId = {_json_for_script(hub_project_id)};
      const hadMissingFields = {_json_for_script(bool(missing_fields))};
      const NOT_ASSESSED = {_json_for_script(NOT_ASSESSED)};
      const seedAbsentReason = {_json_for_script(seed_absent_reason)};
      {CAMPAIGN_SEED_JS_VALIDATOR}

      window.updateScionBootstrap_{dom_id} = function(modeChanged) {{
        const projNameEl = document.getElementById("cfg_proj_name_{dom_id}");
        const projIdEl = document.getElementById("cfg_proj_id_{dom_id}");
        const progSlugEl = document.getElementById("cfg_prog_slug_{dom_id}");
        const directiveEl = document.getElementById("cfg_directive_{dom_id}");
        const targetEl = document.getElementById("cfg_target_{dom_id}");
        const indicationEl = document.getElementById("cfg_indication_{dom_id}");
        const modalityEl = document.getElementById("cfg_modality_{dom_id}");
        const membersEl = document.getElementById("cfg_members_{dom_id}");

        const projName = (projNameEl ? projNameEl.value.trim() : defaultProjName);
        const hubProjId = (projIdEl ? projIdEl.value.trim() : defaultHubProjId);
        const rawProgSlug = (progSlugEl ? progSlugEl.value.trim() : defaultSlug);
        const slug = rawProgSlug || projName || "<program-slug>";
        const rawDirective = (directiveEl ? directiveEl.value.trim() : defaultDirective);
        const baseDirective = rawDirective || "<program-directive>";
        const target = (targetEl ? targetEl.value.trim() : defaultTarget);
        const indication = (indicationEl ? indicationEl.value.trim() : defaultIndication);
        const modality = (modalityEl ? modalityEl.value.trim() : defaultModality);
        const membersRaw = (membersEl ? membersEl.value.trim() : "");

        const harness = document.getElementById("cfg_harness_{dom_id}").value;
        const model = document.getElementById("cfg_model_{dom_id}").value;
        const seedMode = document.getElementById("cfg_seed_mode_{dom_id}").value;
        const entrySelect = document.getElementById("cfg_stage_entry_{dom_id}");
        const policy = document.getElementById("cfg_policy_{dom_id}").value;
        const saEmail = document.getElementById("cfg_sa_{dom_id}").value.trim();
        const seedPanel = document.getElementById("seed_panel_{dom_id}");
        const seedTextarea = document.getElementById("cfg_seed_json_{dom_id}");
        const valBadge = document.getElementById("seed_val_status_{dom_id}");
        const topBadge = document.getElementById("seed_badge_{dom_id}");

        let seedValid = (seedMode === "hypex");
        if (seedMode === "hypex") {{
          entrySelect.value = "stage0_hypex";
          seedPanel.style.display = "none";
        }} else {{
          if (entrySelect.value === "stage0_hypex" || modeChanged) {{
            entrySelect.value = "stage0_verification";
          }}
          seedPanel.style.display = "block";
          const setBadge = (text, bg, fg) => {{
            valBadge.textContent = text;
            valBadge.style.background = bg;
            valBadge.style.color = fg;
          }};
          const raw = (seedTextarea.value || "").trim();
          if (!raw) {{
            setBadge(NOT_ASSESSED + ": " + seedAbsentReason, "#334155", "#e2e8f0");
          }} else {{
            let parsed = null;
            try {{
              parsed = JSON.parse(raw);
            }} catch (e) {{
              setBadge("INVALID: JSON parse error: " + e.message, "#991b1b", "#fee2e2");
            }}
            if (parsed !== null) {{
              const errs = ddeSeedValidate(parsed, seedMode);
              if (parsed && typeof parsed === "object" && parsed.stage_entry_point !== entrySelect.value) {{
                errs.push("seed stage_entry_point " + parsed.stage_entry_point + " differs from selected " + entrySelect.value);
              }}
              if (errs.length === 0) {{
                seedValid = true;
                const n = Array.isArray(parsed.ranked_hypotheses) ? parsed.ranked_hypotheses.length : 0;
                setBadge("STRUCTURALLY VALID dde.campaign-seed.v1 (" + n + " hypotheses; PMIDs not checked)", "#065f46", "#d1fae5");
              }} else {{
                setBadge("INVALID: " + errs.join("; "), "#991b1b", "#fee2e2");
              }}
            }}
          }}
        }}

        const reqBanner = document.getElementById("req_banner_{dom_id}");
        const reqTitle = document.getElementById("req_banner_title_{dom_id}");
        const reqBody = document.getElementById("req_banner_body_{dom_id}");
        if (reqBanner && hadMissingFields) {{
          const stillMissing = [];
          if (!projName && !hubProjId) stillMissing.push("project_name (or project_id)");
          if (!rawProgSlug && !projName) stillMissing.push("program_slug");
          if (!rawDirective) stillMissing.push("program_directive");
          if (!hubProjId && !saEmail) stillMissing.push("service_account_email");
          if (seedMode !== "hypex" && !seedValid) stillMissing.push("campaign_seed (" + seedMode + ")");
          if (stillMissing.length === 0) {{
            reqBanner.style.background = "#064e3b";
            reqBanner.style.borderColor = "#10b981";
            if (reqTitle) reqTitle.textContent = "All Required OASE Initiation Objects Provided";
            if (reqBody) reqBody.textContent = "Ready to copy and dispatch the command or MCP tool call below.";
          }} else {{
            reqBanner.style.background = "#451a03";
            reqBanner.style.borderColor = "#f59e0b";
            if (reqTitle) reqTitle.textContent = "Action Required: Provide Missing OASE Project Initiation Objects (" + stillMissing.join(", ") + ")";
          }}
        }}

        const entry = entrySelect.value;
        topBadge.textContent = "Project: " + (projName || hubProjId || "unset") + " | Harness: " + harness + " | Model: " + model + " | Seed: " + seedMode + " (" + entry + ")";

        const parts = [
          "Program directive: " + baseDirective,
          "Program directory: /workspace/" + slug + "/",
          "Sponsor gate policy: " + policy,
          "Seed mode: " + seedMode
        ];
        if (seedMode !== "hypex") {{
          parts.push("Seed artifact: /workspace/.seed/" + slug + "/campaign-seed.json");
        }}
        parts.push("Stage entry point: " + entry);
        if (target) parts.push("Target: " + target);
        if (indication) parts.push("Indication: " + indication);
        if (modality) parts.push("Modality: " + modality);
        const fullDirective = parts.join(". ") + ".";
        document.getElementById("live_directive_{dom_id}").textContent = fullDirective;

        const shQuote = (s) => "'" + String(s).replace(/[\\r\\n\\0]+/g, " ").replace(/'/g, "'\\\\''") + "'";
        const projFlag = hubProjId
          ? ("--project-id " + shQuote(hubProjId) + (projName ? (" --project-name " + shQuote(projName)) : ""))
          : ("--create-project" + (projName ? (" --project-name " + shQuote(projName)) : ""));
        const seedFlags = (seedMode === "hypex")
          ? "--seed-mode hypex"
          : ("--seed-mode " + shQuote(seedMode) + " --stage-entry-point " + shQuote(entry) + " --seed-file campaign-seed.json");
        const optTarget = target ? (" --target " + shQuote(target)) : "";
        const optIndication = indication ? (" --indication " + shQuote(indication)) : "";
        const optModality = modality ? (" --modality " + shQuote(modality)) : "";
        const memberList = membersRaw ? membersRaw.split(",").map(m => m.trim()).filter(Boolean) : [];
        const optMembers = memberList.map(m => " --member " + shQuote(m)).join("");
        const cliCmd = "oase-bridge bootstrap-campaign --program-slug " + shQuote(slug) + " --directive " + shQuote(baseDirective) + " --gate-policy " + shQuote(policy) + " --harness " + shQuote(harness) + " --model " + shQuote(model) + " --service-account " + shQuote(saEmail) + " " + seedFlags + " " + projFlag + optTarget + optIndication + optModality + optMembers;
        document.getElementById("live_cli_{dom_id}").textContent = cliCmd;

        const mcpArgs = {{
          project_name: projName || slug,
          program_slug: slug,
          program_directive: baseDirective,
          sponsor_gate_policy: policy,
          seed_mode: seedMode,
          stage_entry_point: entry,
          default_harness_config: harness,
          default_model: model
        }};
        if (hubProjId) {{
          mcpArgs.project_id = hubProjId;
        }} else {{
          mcpArgs.create_project = true;
        }}
        if (saEmail) mcpArgs.service_account_email = saEmail;
        if (target) mcpArgs.target = target;
        if (indication) mcpArgs.indication = indication;
        if (modality) mcpArgs.modality = modality;
        if (memberList.length > 0) mcpArgs.members = memberList;
        if (seedMode !== "hypex") mcpArgs.seed_file = "campaign-seed.json";
        const mcpEl = document.getElementById("live_mcp_{dom_id}");
        if (mcpEl) {{
          mcpEl.textContent = 'call_mcp_tool("scion", "bootstrap_campaign", ' + JSON.stringify(mcpArgs) + ')';
        }}
      }};
      setTimeout(function() {{ window.updateScionBootstrap_{dom_id}(false); }}, 0);
    }})();
    </script>
    """

    @staticmethod
    def render_html(card: A2UICardSpec, title_prefix: str = "Science Workbench") -> str:
        card_inner = A2UIRenderer._render_card_inner_html(card)
        # U25b: SciArchitect's renderer marked each card so a reader of raw HTML
        # (and its tests) can find it; kept when the two renderers became one.
        safe_card_type = re.sub(r"[^A-Za-z0-9_.:-]", "_", str(card.card_type))
        html = f"""<!DOCTYPE html>
<!-- A2UI CARD: {safe_card_type} -->
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{html_escape(str(title_prefix), quote=True)}: {html_escape(str(card.title), quote=True)}</title>
  <style>
    :root {{
      --background: #090d16;
      --foreground: #f8fafc;
      --card: #1e293b;
      --border: #334155;
      --muted-foreground: #94a3b8;
    }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--background, #090d16);
      color: var(--foreground, #f8fafc);
      padding: 20px;
      margin: 0;
    }}
    .card-container {{
      max-width: 960px;
      margin: 0 auto;
      background: var(--card, #1e293b);
      border: 1px solid var(--border, #334155);
      border-radius: 12px;
      padding: 24px;
      box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.5);
    }}
  </style>
</head>
<body>
{card_inner}
</body>
</html>
"""
        return html

    @staticmethod
    def render_markdown(card: A2UICardSpec) -> str:
        card._validate_relays()
        lines = [
            f"## {card.title}",
            f"*{card.subtitle}*" if card.subtitle else "",
        ]
        if card.badges:
            lines.append(" ".join(f"`[{b.label}]`" for b in card.badges))
        if card.active_relays:
            lines.append("\n> [!WARNING]")
            lines.append("> **Active Degradation Relays (Mandatory Disclosure)**")
            for r in card.active_relays:
                lines.append(f"> - {r}")
        if card.content_markdown:
            lines.append("\n" + card.content_markdown)
        if card.metrics:
            lines.append("\n### Key Metrics")
            for m in card.metrics:
                lines.append(
                    f"- **{m.label}**: {m.value} {m.unit} ({m.subtext or m.status})"
                )
        out = "\n".join(lines)
        card._verify_relays_in_text(out, "Markdown")
        return out


class A2UICardFactory:
    """Factory methods generating standardized A2UI cards for biopharma workflows."""

    @staticmethod
    def create_dde_campaign_bootstrap_card(
        program_slug: str,
        program_directive: str,
        target: str | None = None,
        indication: str | None = None,
        modality: str | None = None,
        sponsor_gate_policy: str = "manual",
        seed_mode: str = "hypex",
        stage_entry_point: str | None = None,
        seed_artifact_path: str | None = None,
        campaign_seed: dict[str, Any] | None = None,
        default_harness_config: str = "claude",
        default_model: str = "large",
        service_account_email: str | None = None,
        workspace_mode: str = "shared-plain",
        stage_budget: dict[str, Any] | None = None,
        tpp_thresholds: dict[str, Any] | None = None,
        excluded_modalities: list[str] | None = None,
        known_liabilities: list[str] | None = None,
        labels: list[str] | None = None,
        hub_project_id: str | None = None,
        hub_url: str | None = None,
        card_type: str = "dde_campaign_bootstrap",
        gcp_project_id: str | None = None,
        campaign_seed_absent_reason: str | None = None,
        project_name: str | None = None,
        create_project: bool = False,
        members: list[str] | None = None,
        missing_required_fields: list[dict[str, Any]] | None = None,
    ) -> A2UICardSpec:
        """Builds the Scion Hub Project & DDE Campaign Bootstrap Card per controller's negotiated 3-mode contract.

        Enforces the 1-Hub-Project-per-DDE-Campaign architecture and supports all three controller seed modes:
          - Mode 1 (`hypex`): In-container DDE hypothesis tournament (`WO-001`, `stage0_hypex`).
          - Mode 2 (`sciarchitect`): Seeded with surface `SciArchitect` tournament output (`dde.campaign-seed.v1`)
            staged to `/workspace/.seed/<slug>/campaign-seed.json` via WebDAV (`stage0_verification` or `stage1_direct`).
          - Mode 3 (`bring_your_own`): Seeded with a user-authored hypothesis & experimental plan (`dde.campaign-seed.v1`)
            staged to `/workspace/.seed/<slug>/campaign-seed.json` via WebDAV (`stage0_verification` or `stage1_direct`).
        """
        # The Hub URL is read from configuration (scicore.platform_config) when
        # not passed. If none is configured the card says so and shows the fix;
        # it never shows a guessed Hub.
        from scicore import platform_config as _pc

        hub_unconfigured: str | None = None
        if hub_url is None or not str(hub_url).strip():
            try:
                hub_url = _pc.oase_hub_url()
            except (_pc.OaseHubNotConfigured, _pc.OaseHubConfigInvalid) as exc:
                hub_unconfigured = f"{exc.blocked_by}. {exc.recommended_remedy}"
                hub_url = None
        else:
            hub_url = _pc.validate_hub_url(hub_url, source="hub_url argument")
        hub_display = hub_url or "<OASE Hub URL not configured>"
        slug_raw = (program_slug or "").strip().strip("/")
        proj_name_clean = (project_name or slug_raw or "").strip().strip("/")
        slug_clean = slug_raw or proj_name_clean or "unnamed-program"
        directive_clean = (program_directive or "").strip()
        # An unrecognised policy used to become "manual" silently, so a card for
        # `--gate-policy strict` showed and copied a policy nobody chose. It is
        # now refused by name; callers that speak another vocabulary (strict /
        # advisory) must map it themselves, visibly.
        policy_clean = (sponsor_gate_policy or "manual").strip().lower()
        if policy_clean not in SPONSOR_GATE_POLICIES:
            raise ValueError(
                f"sponsor_gate_policy {sponsor_gate_policy!r} is not one of {SPONSOR_GATE_POLICIES} "
                "(scicore.oase_client.VALID_SPONSOR_GATE_POLICIES); map it explicitly before building the card."
            )
        # An unrecognised seed_mode used to become "hypex" silently, so the card
        # showed and copied a mode nobody chose. It is now refused by name.
        mode_clean = (seed_mode or "hypex").strip().lower()
        if mode_clean not in DDE_SEED_MODES:
            raise ValueError(
                f"seed_mode {seed_mode!r} is not one of {DDE_SEED_MODES}; "
                "pick one explicitly before building the card."
            )
        entry_clean = (stage_entry_point or "").strip()
        if not entry_clean:
            if isinstance(campaign_seed, dict) and campaign_seed.get(
                "stage_entry_point"
            ):
                entry_clean = str(campaign_seed["stage_entry_point"]).strip()
            else:
                entry_clean = (
                    "stage0_hypex" if mode_clean == "hypex" else "stage0_verification"
                )
        harness_clean = (default_harness_config or "claude").strip()
        model_clean = (default_model or "large").strip()
        sa_clean = (
            service_account_email
            or _pc.oase_default_service_account_email()
            or "<service-account-unconfigured>"
        ).strip()
        resolved_seed_path = (
            None
            if mode_clean == "hypex"
            else (
                seed_artifact_path
                or f"/workspace/.seed/{slug_clean}/campaign-seed.json"
            )
        )
        proj_display = (
            f"{proj_name_clean} ({hub_project_id})"
            if (proj_name_clean and hub_project_id)
            else (hub_project_id or proj_name_clean or "New Dedicated Hub Project")
        )
        missing_list: list[dict[str, Any]] = list(missing_required_fields or [])

        budget_text = NOT_ASSESSED
        if isinstance(stage_budget, dict) and stage_budget:
            ch = stage_budget.get("compute_hours")
            wk = stage_budget.get("wall_clock_weeks")
            parts = []
            if ch is not None:
                parts.append(f"{ch}h compute")
            if wk is not None:
                parts.append(f"{wk}w wall-clock")
            if parts:
                budget_text = " / ".join(parts)

        badges = [
            A2UIBadge(label="1 Hub Project : 1 DDE Campaign", variant="blue"),
            A2UIBadge(
                label=f"Harness: {harness_clean} ({model_clean})", variant="blue"
            ),
            A2UIBadge(
                label=f"Seed Mode: {mode_clean} ({entry_clean})",
                variant="green" if mode_clean in ("hypex", "sciarchitect") else "amber",
            ),
            A2UIBadge(
                label=f"Gate Policy: {policy_clean}",
                variant="green" if policy_clean == "manual" else "amber",
            ),
            A2UIBadge(
                label=f"Hub Project: {hub_project_id[:8]}..."
                if hub_project_id
                else (
                    f"Project Name: {proj_name_clean}"
                    if proj_name_clean
                    else "Hub Project: Provision on Launch"
                ),
                variant="green" if (hub_project_id or proj_name_clean) else "neutral",
            ),
        ]
        if missing_list:
            badges.insert(
                0,
                A2UIBadge(
                    label=f"Input Required ({len(missing_list)} missing)",
                    variant="red",
                ),
            )

        metrics = [
            A2UIMetric(
                label="Program Workspace",
                value=f"/workspace/{slug_clean}/" if slug_raw else NOT_ASSESSED,
                status="optimal" if slug_raw else "warning",
                subtext=f"Project: {proj_name_clean or NOT_ASSESSED} | Target: {target or NOT_ASSESSED} | Indication: {indication or UNNAMED_INDICATION}",
            ),
            A2UIMetric(
                label="Agent Harness & Model",
                value=f"{harness_clean} / {model_clean}",
                status="optimal",
                subtext=f"Identity: assign ({sa_clean.split('@')[0]})",
            ),
            A2UIMetric(
                label="Controller Seed Mode",
                value=mode_clean,
                status="optimal",
                subtext=f"Entry: {entry_clean}"
                + (
                    f" | {resolved_seed_path}"
                    if resolved_seed_path
                    else " | In-container WO-001"
                ),
            ),
            A2UIMetric(
                label="Governance & Budget",
                value=f"{policy_clean} ({budget_text})",
                status="optimal" if policy_clean == "manual" else "neutral",
                subtext=f"Modality: {modality or NOT_ASSESSED}",
            ),
        ]

        directive_parts = [
            f"Program directive: {directive_clean or '<program-directive>'}",
            f"Program directory: /workspace/{slug_clean}/",
            f"Sponsor gate policy: {policy_clean}",
            f"Seed mode: {mode_clean}",
        ]
        if resolved_seed_path:
            directive_parts.append(f"Seed artifact: {resolved_seed_path}")
        directive_parts.append(f"Stage entry point: {entry_clean}")
        if target:
            directive_parts.append(f"Target: {target}")
        if indication:
            directive_parts.append(f"Indication: {indication}")
        if modality:
            directive_parts.append(f"Modality: {modality}")
        if budget_text != NOT_ASSESSED:
            directive_parts.append(f"Stage budget: {budget_text}")
        if excluded_modalities:
            directive_parts.append(
                f"Excluded modalities: {', '.join(excluded_modalities)}"
            )
        if known_liabilities:
            directive_parts.append(f"Known liabilities: {', '.join(known_liabilities)}")
        canonical_directive = ". ".join(directive_parts) + "."

        proj_flag = (
            f"--project-id {_sh_quote(hub_project_id)}"
            + (
                f" --project-name {_sh_quote(proj_name_clean)}"
                if proj_name_clean
                else ""
            )
            if hub_project_id
            else (
                "--create-project"
                + (
                    f" --project-name {_sh_quote(proj_name_clean)}"
                    if proj_name_clean
                    else ""
                )
            )
        )
        seed_cli_flags = (
            "--seed-mode hypex"
            if mode_clean == "hypex"
            else (
                f"--seed-mode {_sh_quote(mode_clean)} "
                f"--stage-entry-point {_sh_quote(entry_clean)} "
                "--seed-file campaign-seed.json"
            )
        )
        table_headers = ["Step", "Actor", "Operation", "Verification / Artifact"]
        table_rows = [
            [
                "1. Hub Project & Identity",
                "Surface / Hub REST",
                f"POST {hub_display}/api/v1/projects + POST .../gcp-service-accounts + PUT .../settings "
                f"(defaultHarnessConfig='{harness_clean}', defaultModel='{model_clean}')",
                f"{proj_display} | SA: {sa_clean} | GCP project: {gcp_project_id or NOT_ASSESSED}",
            ],
            [
                "2. Workspace Link",
                "Surface Harness",
                "Write .scion/settings.yaml (project_id + hub.endpoint)",
                f"WebDAV /api/v1/projects/<id>/dav/{slug_clean}/",
            ],
            [
                "3. Campaign Seed Stage",
                "Surface / WebDAV"
                if mode_clean != "hypex"
                else "hypex-supervisor (WO-001)",
                (
                    f"PUT /api/v1/projects/<id>/dav/.seed/{slug_clean}/campaign-seed.json (schema: dde.campaign-seed.v1)"
                    if mode_clean != "hypex"
                    else "In-container DDE HypEx tournament (8 agents, 4 rounds, 40+ ideas)"
                ),
                resolved_seed_path or "WO-001 -> .dde/control/runs/WO-001-*.json",
            ],
            [
                "4. Controller Start",
                "controller",
                "scion start controller --type research-operations-controller",
                f"Spawns bootstrapper -> dde init/doctor -> science-program-lead ({entry_clean})",
            ],
        ]

        actions = [
            A2UIAction(
                action_id="bootstrap_campaign",
                label="Bootstrap Campaign on OASE",
                variant="primary",
                command_snippet=(
                    f"oase-bridge bootstrap-campaign --program-slug {_sh_quote(slug_clean)} "
                    f"--directive {_sh_quote(directive_clean)} --gate-policy {_sh_quote(policy_clean)} "
                    f"--harness {_sh_quote(harness_clean)} --model {_sh_quote(model_clean)} "
                    f"--service-account {_sh_quote(sa_clean)} {seed_cli_flags} {proj_flag}"
                ),
            ),
            A2UIAction(
                action_id="start_controller_direct",
                label="Start Controller CLI",
                variant="secondary",
                command_snippet=(
                    "scion start controller --type research-operations-controller "
                    f"--project {_sh_quote(hub_project_id or proj_name_clean or '<project-id>')} "
                    f"{_sh_quote(canonical_directive)}"
                ),
            ),
            A2UIAction(
                action_id="open_scion_hub_ui",
                label="Open OASE (Scion Hub) UI",
                variant="outline",
                command_snippet=f"{hub_url}/projects"
                + (f"/{hub_project_id}" if hub_project_id else ""),
            )
            if hub_url
            else A2UIAction(
                action_id="configure_oase_hub_url",
                label="Configure the OASE Hub URL",
                variant="outline",
                command_snippet=hub_unconfigured or "",
            ),
        ]
        if hub_unconfigured:
            badges.append(A2UIBadge(label="Hub URL: not configured", variant="amber"))

        missing_md = ""
        if missing_list:
            missing_lines = [
                f"- **{f.get('label') or f.get('field')}** (`{f.get('parameter') or f.get('field')}`): "
                f"{f.get('description') or 'Required by OASE to start project/campaign.'}"
                for f in missing_list
                if isinstance(f, dict)
            ]
            missing_md = (
                "ACTION REQUIRED — Missing OASE Project Initiation Objects:\n"
                + "\n".join(missing_lines)
                + "\n\n"
            )

        return A2UICardSpec(
            card_id=f"dde-bootstrap-{slug_clean}",
            card_type=card_type,
            title=f"Scion Hub Project & DDE Campaign Bootstrap: {proj_name_clean or slug_clean}",
            subtitle=directive_clean
            or "Provide required OASE project initiation parameters below",
            badges=badges,
            metrics=metrics,
            table_headers=table_headers,
            table_rows=table_rows,
            content_markdown=(
                missing_md
                + f"Canonical Controller Directive:\n{canonical_directive}"
                + (
                    f"\n\nCampaign seed not attached: {campaign_seed_absent_reason}"
                    if (campaign_seed is None and campaign_seed_absent_reason)
                    else ""
                )
                + (
                    f"\n\nOASE Hub URL not configured: {hub_unconfigured}"
                    if hub_unconfigured
                    else ""
                )
            ),
            actions=actions,
            metadata={
                "program_slug": slug_raw,
                "project_name": proj_name_clean,
                "create_project": bool(create_project),
                "members": list(members or []),
                "missing_required_fields": missing_list,
                "program_directive": directive_clean,
                "sponsor_gate_policy": policy_clean,
                "seed_mode": mode_clean,
                "stage_entry_point": entry_clean,
                "seed_artifact_path": resolved_seed_path,
                "campaign_seed": campaign_seed,
                # Why no seed is attached, when a caller tried to build one and it
                # failed validation. None means nobody said.
                "campaign_seed_absent_reason": (
                    None
                    if campaign_seed is not None
                    else (campaign_seed_absent_reason or None)
                ),
                "default_harness_config": harness_clean,
                "default_model": model_clean,
                "service_account_email": sa_clean,
                "workspace_mode": workspace_mode,
                "target": target,
                "indication": indication,
                "modality": modality,
                "stage_budget": stage_budget,
                "tpp_thresholds": tpp_thresholds,
                "excluded_modalities": excluded_modalities,
                "known_liabilities": known_liabilities,
                "labels": labels or [],
                "hub_project_id": hub_project_id,
                "gcp_project_id": gcp_project_id,
                "canonical_directive": canonical_directive,
                "hub_url": hub_url,
                "hub_url_unconfigured": hub_unconfigured,
            },
        )

    @staticmethod
    def create_scion_project_creation_card(
        program_slug: str,
        program_directive: str,
        *,
        target: str | None = None,
        indication: str | None = None,
        modality: str | None = None,
        sponsor_gate_policy: str = "manual",
        seed_mode: str = "hypex",
        stage_entry_point: str | None = None,
        seed_artifact_path: str | None = None,
        campaign_seed: dict[str, Any] | None = None,
        default_harness_config: str = "claude",
        default_model: str = "large",
        service_account_email: str | None = None,
        workspace_mode: str = "shared-plain",
        stage_budget: dict[str, Any] | None = None,
        tpp_thresholds: dict[str, Any] | None = None,
        excluded_modalities: list[str] | None = None,
        known_liabilities: list[str] | None = None,
        labels: list[str] | None = None,
        hub_project_id: str | None = None,
        hub_url: str | None = None,
        gcp_project_id: str | None = None,
        campaign_seed_absent_reason: str | None = None,
        project_name: str | None = None,
        create_project: bool = False,
        members: list[str] | None = None,
        missing_required_fields: list[dict[str, Any]] | None = None,
    ) -> A2UICardSpec:
        """Builds an interactive A2UI Card when a new Scion Hub Project creation is initiated.

        Accepts exactly the keywords ``oase-bridge create-project`` and
        ``oase-bridge bootstrap-campaign --out-html`` pass (``tools/oase_cli.py``).
        """
        return A2UICardFactory.create_dde_campaign_bootstrap_card(
            program_slug=program_slug,
            program_directive=program_directive,
            target=target,
            indication=indication,
            modality=modality,
            sponsor_gate_policy=sponsor_gate_policy,
            seed_mode=seed_mode,
            stage_entry_point=stage_entry_point,
            seed_artifact_path=seed_artifact_path,
            campaign_seed=campaign_seed,
            default_harness_config=default_harness_config,
            default_model=default_model,
            service_account_email=service_account_email,
            workspace_mode=workspace_mode,
            stage_budget=stage_budget,
            tpp_thresholds=tpp_thresholds,
            excluded_modalities=excluded_modalities,
            known_liabilities=known_liabilities,
            labels=labels,
            hub_project_id=hub_project_id,
            hub_url=hub_url,
            card_type="scion_project_creation",
            gcp_project_id=gcp_project_id,
            campaign_seed_absent_reason=campaign_seed_absent_reason,
            project_name=project_name,
            create_project=create_project,
            members=members,
            missing_required_fields=missing_required_fields,
        )
