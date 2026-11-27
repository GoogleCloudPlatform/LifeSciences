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

"""Compact views of large OASE workspace files.

Capability: ``LOCAL_DETERMINISTIC`` -- text in, structured views out; no network.

* :func:`large_file_summary` -- what ``dav_read`` returns, with no slice option,
  for a body over the inline cap: metadata (bytes, lines, sha256, ETag,
  Last-Modified), the top-level Markdown TOC with line ranges, and the tail (the
  latest entries) sized so the whole answer fits the cap. It says exactly what was
  omitted and how to fetch it; nothing is silently dropped.
* :func:`parse_decision_log` / :func:`decision_log_view` -- the ``DEC-###`` entries
  of an OASE decision log as compact structured records (id, date, title, type,
  status, summary, addenda, line range), latest N by default, ``ids`` / ``since``
  filters. Status comes from the log's own INDEX table or an entry's ``State:``
  line; when neither states it, it is ``None`` (never inferred).

Settings (config, not code): ``$OASE_DAV_INLINE_MAX_BYTES`` /
``[oase] dav_inline_max_bytes`` (default 20480) and ``$OASE_DECISION_LOG_LATEST_N``
/ ``[oase] decision_log_latest_n`` (default 5) in ``~/.config/oase/config.toml``.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from scicore import platform_config as _pc

DEFAULT_INLINE_MAX_BYTES = 20480
DEFAULT_DECISION_LOG_LATEST_N = 5
ENV_INLINE_MAX = "OASE_DAV_INLINE_MAX_BYTES"
ENV_LATEST_N = "OASE_DECISION_LOG_LATEST_N"
SUMMARY_SCHEMA = "oase.large_file_summary.v1"
DECISION_LOG_SCHEMA = "oase.decision_log_view.v1"
SUMMARY_CHARS = 300

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_DEC_ID_RE = re.compile(r"\bDEC-(\d{2,4})\b")
_ENTRY_RE = re.compile(
    r"^DEC-(\d{2,4})\b\s*[—\u2013:-]*\s*(.*?)\s*(?:\((\d{4}-\d{2}-\d{2})\))?\s*$"
)
_ADDENDUM_RE = re.compile(
    r"^DEC-(\d{2,4})\s+addendum\s+([A-Za-z]?\d+)\s*(?:\((\d{4}-\d{2}-\d{2})\))?\s*[:—\u2013-]?\s*(.*)$",
    re.I,
)
_STATE_RE = re.compile(r"\*\*State:\s*`?([^`*.]+?)`?\.?\*\*", re.I)
_TYPE_RE = re.compile(r"\*\*Type:\*\*\s*([^*\n]+?)(?:\s*\*\*|$)", re.I)
_DECIDED_BY_RE = re.compile(r"\*\*Decided by:\*\*\s*([^*\n.]+)", re.I)


class OaseSettingInvalid(ValueError):
    """A configured value is not a positive integer."""


def _setting(
    env_name: str, key: str, default: int, env: Mapping[str, str] | None = None
) -> tuple[int, str]:
    env = os.environ if env is None else env
    raw = (env.get(env_name) or "").strip()
    src = f"env:{env_name}"
    if not raw:
        path = _pc.config_path(env)
        if path.is_file():
            table = _pc.read_config(path).get("oase")
            if isinstance(table, dict) and table.get(key) is not None:
                raw, src = str(table[key]).strip(), f"file:{path} [oase] {key}"
    if not raw:
        return default, "default"
    try:
        val = int(raw)
    except ValueError as exc:
        raise OaseSettingInvalid(f"{src}={raw!r} is not an integer") from exc
    if val < 1:
        raise OaseSettingInvalid(f"{src}={raw!r} must be >= 1")
    return val, src


def inline_cap_bytes(env: Mapping[str, str] | None = None) -> tuple[int, str]:
    """``(bytes, source)``: the largest body ``dav_read`` returns inline without slice options."""
    return _setting(
        ENV_INLINE_MAX, "dav_inline_max_bytes", DEFAULT_INLINE_MAX_BYTES, env
    )


def decision_log_latest_n(env: Mapping[str, str] | None = None) -> tuple[int, str]:
    return _setting(
        ENV_LATEST_N, "decision_log_latest_n", DEFAULT_DECISION_LOG_LATEST_N, env
    )


def markdown_toc(lines: Sequence[str]) -> list[dict[str, Any]]:
    """Markdown headings with 1-based ``[line..end_line]`` section bounds (fenced code skipped)."""
    headings: list[dict[str, Any]] = []
    in_fence = False
    total = len(lines)
    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(raw)
        if m:
            headings.append(
                {
                    "level": len(m.group(1)),
                    "title": m.group(2).strip(),
                    "line": idx,
                    "end_line": total,
                }
            )
    for i, h in enumerate(headings):
        for j in range(i + 1, len(headings)):
            if headings[j]["level"] <= h["level"]:
                h["end_line"] = headings[j]["line"] - 1
                break
    return headings


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def large_file_summary(
    body: str,
    *,
    path: str,
    cap: int,
    project_id: str = "",
    validators: Mapping[str, Any] | None = None,
    saved_to: str | None = None,
    cap_source: str = "",
) -> dict[str, Any]:
    """The bounded answer for a body larger than ``cap`` bytes (see module doc)."""
    raw = body.encode("utf-8")
    lines = body.splitlines()
    total_lines = len(lines)
    headings = markdown_toc(lines)
    top = [h for h in headings if h["level"] <= 2]
    toc_budget = max(1024, cap // 4)
    toc: list[dict[str, Any]] = []
    used = 0
    for h in reversed(
        top
    ):  # keep the latest top-level entries when the TOC itself is long
        cost = _nbytes(h["title"]) + 48
        if toc and used + cost > toc_budget:
            break
        toc.insert(0, h)
        used += cost
    out: dict[str, Any] = {
        "schema": SUMMARY_SCHEMA,
        "status": "LARGE_FILE_SUMMARY",
        "project_id": project_id,
        "path": path,
        "total_bytes": len(raw),
        "total_lines": total_lines,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "etag": (validators or {}).get("etag"),
        "last_modified": (validators or {}).get("last_modified"),
        "fetched": (validators or {}).get("fetched"),
        "inline_cap_bytes": cap,
        "inline_cap_source": cap_source,
        "headings_total": len(headings),
        "toc_level": "<= 2",
        "toc": toc,
        "toc_omitted": {
            "top_level_headings_not_listed": len(top) - len(toc),
            "deeper_headings_not_listed": len(headings) - len(top),
        },
    }
    if saved_to:
        out["saved_to"] = saved_to
    import json  # pylint: disable=import-outside-toplevel

    fixed = _nbytes(json.dumps(out)) + 900  # room for the omission note and how-to
    tail_budget = max(512, cap - fixed)
    # The tail: from the latest top-level heading that still fits, else whole lines from the end.
    start = total_lines + 1
    size = 0
    for i in range(total_lines, 0, -1):
        cost = _nbytes(lines[i - 1]) + 1
        if size + cost > tail_budget:
            break
        size += cost
        start = i
    heading_starts = [h["line"] for h in top if h["line"] >= start]
    if heading_starts:
        start = heading_starts[0]
    tail = "\n".join(lines[start - 1 :]) if start <= total_lines else ""
    omitted_bytes = len(raw) - _nbytes(tail)
    has_tail = start <= total_lines
    out["tail"] = {
        "start_line": start if has_tail else 0,
        "end_line": total_lines if has_tail else 0,
        "bytes": _nbytes(tail),
        "text": tail,
    }
    if not has_tail:
        omitted_lines_str = f"1..{total_lines}" if total_lines > 0 else ""
        omitted_stmt = (
            f"Lines 1..{total_lines} ({max(0, omitted_bytes)} bytes) are NOT in this answer; "
            "no tail line fit within the inline budget. Nothing was summarised or altered."
            if total_lines > 0
            else "The whole body is inline."
        )
    elif start > 1:
        omitted_lines_str = f"1..{start - 1}"
        omitted_stmt = (
            f"Lines 1..{start - 1} ({max(0, omitted_bytes)} bytes) are NOT in this answer; only the "
            f"tail (lines {start}..{total_lines}) is inline. Nothing was summarised or altered."
        )
    else:
        omitted_lines_str = ""
        omitted_stmt = "The whole body is inline."
    out["omitted"] = {
        "lines": omitted_lines_str,
        "bytes": max(0, omitted_bytes),
        "statement": omitted_stmt,
    }
    out["how_to_read_more"] = [
        "section='<heading or id, e.g. DEC-012>' returns that heading's section verbatim",
        "start_line=<n>, end_line=<m> returns those lines verbatim",
        "toc_only=true returns every heading with its line range",
        "for a decision log, the decision_log tool returns the latest entries as structured records",
    ] + ([f"the verbatim file is staged at {saved_to}"] if saved_to else [])
    return out


# --- decision log ---------------------------------------------------------------------------


def _strip_md(text: str) -> str:
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _first_paragraph(lines: Sequence[str]) -> str:
    para: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("#"):
            if para:
                break
            continue
        if not s or s == "---":
            if para:
                break
            continue
        if re.match(r"^\*\*(Type|Decided by|Evidence|Date):\*\*", s, re.I) and not para:
            continue
        para.append(s)
    return _strip_md(" ".join(para))


_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_STATUS_HEADER_RE = re.compile(r"\b(?:status|state)\b", re.I)


def _index_status(lines: Sequence[str]) -> dict[str, str]:
    """``{entry label: status}`` from Markdown INDEX tables that declare a Status/State column."""
    out: dict[str, str] = {}
    in_table = False
    status_col: int | None = None
    for ln in lines:
        s = ln.strip()
        if not (s.startswith("|") and s.endswith("|")):
            in_table = False
            status_col = None
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not in_table:
            in_table = True
            status_col = None
            if cells and not re.match(r"^DEC-\d{2,4}$", cells[0]):
                for idx, header in enumerate(cells[1:], start=1):
                    if _STATUS_HEADER_RE.search(_strip_md(header)):
                        status_col = idx
                        break
            continue
        if all(_TABLE_SEP_CELL_RE.match(c) for c in cells if c):
            continue
        if (
            status_col is not None
            and len(cells) > status_col
            and re.match(r"^DEC-\d{2,4}$", cells[0])
        ):
            val = _strip_md(cells[status_col])
            if val:
                out[cells[0]] = val
    return out


def parse_decision_log(text: str) -> dict[str, Any]:
    """Every ``DEC-###`` entry heading (the shallowest level they use) with its addenda."""
    lines = text.splitlines()
    heads = markdown_toc(lines)
    entry_heads = [
        h
        for h in heads
        if _ENTRY_RE.match(h["title"]) and not _ADDENDUM_RE.match(h["title"])
    ]
    if not entry_heads:
        return {"entries": [], "index_rows": 0, "total_lines": len(lines)}
    level = min(h["level"] for h in entry_heads)
    entry_heads = [h for h in entry_heads if h["level"] == level]
    index = _index_status(lines)
    entries: list[dict[str, Any]] = []
    for h in entry_heads:
        m = _ENTRY_RE.match(h["title"])
        dec_id = f"DEC-{m.group(1)}"
        body = lines[h["line"] : h["end_line"]]
        joined = "\n".join(body)
        state = _STATE_RE.search(joined)
        status, status_source = None, None
        if dec_id in index:
            status, status_source = index[dec_id], "INDEX table"
        elif state:
            status, status_source = _strip_md(state.group(1)), "entry State: line"
        typ = _TYPE_RE.search(joined)
        by = _DECIDED_BY_RE.search(joined)
        summary = _first_paragraph(body)
        addenda = []
        for sub in heads:
            if h["line"] < sub["line"] <= h["end_line"] and sub["level"] > level:
                am = _ADDENDUM_RE.match(sub["title"])
                if am and f"DEC-{am.group(1)}" == dec_id:
                    addenda.append(
                        {
                            "id": f"{dec_id} {am.group(2)}",
                            "date": am.group(3),
                            "title": _strip_md(am.group(4)),
                            "line": sub["line"],
                        }
                    )
        entries.append(
            {
                "id": dec_id,
                "date": m.group(3),
                "title": _strip_md(m.group(2)),
                "type": _strip_md(typ.group(1)) if typ else None,
                "decided_by": _strip_md(by.group(1)) if by else None,
                "status": status,
                "status_source": status_source,
                "summary": summary[:SUMMARY_CHARS]
                + ("…" if len(summary) > SUMMARY_CHARS else ""),
                "summary_truncated_chars": max(0, len(summary) - SUMMARY_CHARS),
                "addenda": addenda,
                "line": h["line"],
                "end_line": h["end_line"],
                "bytes": _nbytes("\n".join(lines[h["line"] - 1 : h["end_line"]])),
            }
        )
    return {"entries": entries, "index_rows": len(index), "total_lines": len(lines)}


def _render_markdown(view: Mapping[str, Any]) -> str:
    out = [
        f"**Decision log** `{view['path']}` -- {view['total_entries']} entries; showing {view['returned']} "
        f"({view['selection']}). Latest first. Full file: {view['total_bytes']} bytes, sha256 "
        f"{view['sha256'][:12]}…"
    ]
    for e in view["entries"]:
        status = (
            f" -- status: {e['status']}"
            if e.get("status")
            else " -- status: not stated in the log"
        )
        out.append(
            f"\n### {e['id']} -- {e['title']} ({e.get('date') or 'undated'}){status}"
        )
        if e.get("summary"):
            out.append(e["summary"])
        if e.get("addenda"):
            out.append(
                "Addenda: "
                + "; ".join(
                    f"{a['id']} {a.get('title') or ''}".strip() for a in e["addenda"]
                )
            )
        out.append(f"_lines {e['line']}..{e['end_line']}_")
        if e.get("text"):
            out.append("\n" + e["text"])
    if view.get("omitted_entries"):
        out.append(
            f"\n{view['omitted_entries']} older entr{'y' if view['omitted_entries'] == 1 else 'ies'} not shown "
            "(pass ids=[...] or since=YYYY-MM-DD, or n=<more>)."
        )
    return "\n".join(out)


def decision_log_view(
    text: str,
    *,
    path: str,
    n: int | None = None,
    ids: Iterable[str] = (),
    since: str | None = None,
    include_text: bool = False,
    text_cap: int = DEFAULT_INLINE_MAX_BYTES,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The latest ``n`` entries (or the ``ids`` / ``since`` selection), structured + Markdown."""
    parsed = parse_decision_log(text)
    entries = parsed["entries"]
    raw = text.encode("utf-8")
    want = [i.strip().upper() for i in ids if i and i.strip()]
    if since and not re.match(r"^\d{4}-\d{2}-\d{2}$", since):
        raise ValueError(f"since={since!r} must be YYYY-MM-DD")
    n_src = "argument"
    if n is None:
        n, n_src = decision_log_latest_n(env)
    elif isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"n must be >= 1, got {n!r}")
    if want:
        missing = [i for i in want if i not in {e["id"] for e in entries}]
        if missing:
            raise ValueError(
                f"{missing} not found in {path}; entries present: "
                f"{[e['id'] for e in entries][-40:]}"
            )
        chosen = [e for e in entries if e["id"] in want]
        selection = f"ids={want}"
        include_text = True
    elif since:
        chosen = [e for e in entries if e.get("date") and e["date"] >= since]
        selection = f"since={since}"
    else:
        chosen = entries[-n:]
        selection = f"latest {n} ({n_src})"
    chosen = list(reversed(chosen))
    if include_text:
        lines = text.splitlines()
        budget = text_cap
        for e in chosen:
            block = "\n".join(lines[e["line"] - 1 : e["end_line"]])
            if _nbytes(block) <= budget:
                e["text"] = block
                budget -= _nbytes(block)
            else:
                e["text"] = None
                e["text_omitted"] = (
                    f"{e['bytes']} bytes exceed the remaining inline budget ({budget} of {text_cap}); "
                    f"read lines {e['line']}..{e['end_line']} with dav_read start_line/end_line"
                )
    view = {
        "schema": DECISION_LOG_SCHEMA,
        "status": "OK" if entries else "NO_DEC_ENTRIES_FOUND",
        "path": path,
        "total_bytes": len(raw),
        "total_lines": parsed["total_lines"],
        "sha256": hashlib.sha256(raw).hexdigest(),
        "total_entries": len(entries),
        "index_rows": parsed["index_rows"],
        "selection": selection,
        "returned": len(chosen),
        "omitted_entries": len(entries) - len(chosen),
        "entries": chosen,
        "note": (
            "Summaries are the first paragraph of each entry, verbatim minus Markdown emphasis, cut at "
            f"{SUMMARY_CHARS} chars. Status comes from the log's INDEX table or an entry's State: line, "
            "else it is null. This log is append-only: later entries may correct earlier ones."
        ),
    }
    view["markdown"] = _render_markdown(view)
    return view
