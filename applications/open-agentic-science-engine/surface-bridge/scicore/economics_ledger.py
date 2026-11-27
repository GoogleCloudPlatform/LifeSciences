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

"""Thread-safe campaign API, cache, and token economics ledger (`oase.economics-ledger.v1`).

Records live per-host HTTP/WebDAV call counts, cache hits (`etag_304`, `range_206`,
`local_cache`), bytes received, bytes avoided, request latency, and metered LLM token
usage strictly under `gate_policy = "LOGGED_NOT_GATED"`.

Engineering Integrity Guarantees:
- Stdlib-only (`packages/scicore` zero-third-party-dependency contract).
- Strictly `LOGGED_NOT_GATED`: never blocks, throttles, or refuses scientific execution.
- Zero fabricated pricing or synthetic estimates: any unmeasured rate, latency, token
  category, or missing caller-supplied cost is reported verbatim as `"NOT_ASSESSED"`.

Capability state: `LOCAL_DETERMINISTIC` (in-memory thread-safe accounting over live
transport and cache events).
"""

from __future__ import annotations

import threading
import urllib.parse
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

OASE_ECONOMICS_LEDGER_SCHEMA = "oase.economics-ledger.v1"
GATE_POLICY_LOGGED_NOT_GATED = "LOGGED_NOT_GATED"
NOT_ASSESSED = "NOT_ASSESSED"
KNOWN_CACHE_MODES: tuple[str, ...] = ("etag_304", "range_206", "local_cache")


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def extract_host(host_or_url: str) -> str:
    """Extracts a normalized lowercase hostname from a URL or host string."""
    raw = str(host_or_url or "").strip()
    if not raw:
        return "unknown-host"
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.hostname:
            return parsed.hostname.lower()
    parsed_fallback = urllib.parse.urlsplit(f"https://{raw}")
    if parsed_fallback.hostname:
        return parsed_fallback.hostname.lower()
    return raw.split("/", 1)[0].strip().lower() or "unknown-host"


def format_bytes_human(num_bytes: int) -> str:
    """Formats a non-negative integer byte count with binary/decimal units."""
    val = max(0, int(num_bytes or 0))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024.0:.1f} KiB"
    if val < 1024 * 1024 * 1024:
        return f"{val / (1024.0 * 1024.0):.2f} MiB"
    return f"{val / (1024.0 * 1024.0 * 1024.0):.2f} GiB"


def _empty_host_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "cache_hits": 0,
        "cache_hits_by_mode": dict.fromkeys(KNOWN_CACHE_MODES, 0),
        "bytes_received": 0,
        "bytes_avoided": 0,
        "latency_samples": 0,
        "cumulative_latency_ms": 0.0,
        "methods": {},
        "statuses": {},
    }


def _empty_model_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "calls_with_cost": 0,
        "calls_without_cost": 0,
        "cumulative_cost_usd": 0.0,
    }


class CampaignEconomicsLedger:
    """Thread-safe ledger for per-host HTTP/cache economics and `LOGGED_NOT_GATED` token usage."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._hosts: dict[str, dict[str, Any]] = {}
        self._models: dict[str, dict[str, Any]] = {}
        self._token_calls: int = 0

    def reset(self) -> None:
        """Clears all recorded HTTP, cache, and token metrics (for clean test isolation)."""
        with self._lock:
            self._hosts.clear()
            self._models.clear()
            self._token_calls = 0

    def host_call_count(self, host_or_url: str) -> int:
        """Returns the current recorded call count for `host_or_url`."""
        host_key = extract_host(host_or_url)
        with self._lock:
            bucket = self._hosts.get(host_key)
            return int(bucket["calls"]) if bucket is not None else 0

    def record_http_call(
        self,
        host: str,
        *,
        method: str = "GET",
        status_code: int | None = None,
        bytes_received: int = 0,
        bytes_avoided: int = 0,
        cache_hit: bool = False,
        cache_mode: str | None = None,
        latency_ms: float | None = None,
    ) -> None:
        """Records one HTTP or local-cache read operation against `host` (`LOGGED_NOT_GATED`)."""
        host_key = extract_host(host)
        method_up = str(method or "GET").strip().upper() or "GET"
        status_key = "none" if status_code is None else str(int(status_code))
        rx = max(0, int(bytes_received or 0))
        avoided = max(0, int(bytes_avoided or 0))
        is_hit = bool(cache_hit)

        resolved_mode: str | None = None
        if is_hit:
            if cache_mode and str(cache_mode).strip():
                resolved_mode = str(cache_mode).strip().lower()
            elif status_code == 304:
                resolved_mode = "etag_304"
            elif status_code == 206:
                resolved_mode = "range_206"
            else:
                resolved_mode = "local_cache"

        lat_val: float | None = None
        if latency_ms is not None and not isinstance(latency_ms, bool):
            lat_val = max(0.0, float(latency_ms))

        with self._lock:
            bucket = self._hosts.get(host_key)
            if bucket is None:
                bucket = _empty_host_bucket()
                self._hosts[host_key] = bucket
            bucket["calls"] += 1
            bucket["bytes_received"] += rx
            bucket["bytes_avoided"] += avoided
            bucket["methods"][method_up] = bucket["methods"].get(method_up, 0) + 1
            bucket["statuses"][status_key] = bucket["statuses"].get(status_key, 0) + 1
            if is_hit:
                bucket["cache_hits"] += 1
                mode_map = bucket["cache_hits_by_mode"]
                assert resolved_mode is not None
                mode_map[resolved_mode] = mode_map.get(resolved_mode, 0) + 1
            if lat_val is not None:
                bucket["latency_samples"] += 1
                bucket["cumulative_latency_ms"] += lat_val

    def add_bytes_avoided(self, host: str, bytes_avoided: int) -> None:
        """Adds verified cached `bytes_avoided` to an already-recorded host entry without double-counting calls."""
        delta = max(0, int(bytes_avoided or 0))
        if delta <= 0:
            return
        host_key = extract_host(host)
        with self._lock:
            bucket = self._hosts.get(host_key)
            if bucket is not None:
                bucket["bytes_avoided"] += delta

    def record_token_usage(
        self,
        model_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost_usd: float | None = None,
    ) -> None:
        """Logs observed LLM token usage strictly as `LOGGED_NOT_GATED` without fabricating costs.

        If `estimated_cost_usd` is omitted (`None`), cost is recorded as `"NOT_ASSESSED"` —
        never estimated from hardcoded per-token price tables.
        """
        model_key = str(model_id or "").strip() or "unknown-model"
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        cost_val: float | None = None
        if estimated_cost_usd is not None and not isinstance(estimated_cost_usd, bool):
            cost_val = max(0.0, float(estimated_cost_usd))

        with self._lock:
            self._token_calls += 1
            mb = self._models.get(model_key)
            if mb is None:
                mb = _empty_model_bucket()
                self._models[model_key] = mb
            mb["calls"] += 1
            mb["input_tokens"] += in_tok
            mb["output_tokens"] += out_tok
            mb["total_tokens"] += in_tok + out_tok
            if cost_val is not None:
                mb["calls_with_cost"] += 1
                mb["cumulative_cost_usd"] += cost_val
            else:
                mb["calls_without_cost"] += 1

    def snapshot(self) -> dict[str, Any]:
        """Emits a point-in-time `oase.economics-ledger.v1` dictionary."""
        with self._lock:
            total_calls = 0
            total_hits = 0
            total_rx = 0
            total_avoided = 0
            total_lat_samples = 0
            total_lat_ms = 0.0
            agg_modes: dict[str, int] = dict.fromkeys(KNOWN_CACHE_MODES, 0)
            per_host_out: dict[str, dict[str, Any]] = {}

            for host_key in sorted(self._hosts.keys()):
                b = self._hosts[host_key]
                c_cnt = int(b["calls"])
                h_cnt = int(b["cache_hits"])
                rx_cnt = int(b["bytes_received"])
                av_cnt = int(b["bytes_avoided"])
                l_samp = int(b["latency_samples"])
                l_sum = float(b["cumulative_latency_ms"])
                modes_copy = dict(sorted(b["cache_hits_by_mode"].items()))

                total_calls += c_cnt
                total_hits += h_cnt
                total_rx += rx_cnt
                total_avoided += av_cnt
                total_lat_samples += l_samp
                total_lat_ms += l_sum
                for mk, mv in modes_copy.items():
                    agg_modes[mk] = agg_modes.get(mk, 0) + int(mv)

                per_host_out[host_key] = {
                    "calls": c_cnt,
                    "cache_hits": h_cnt,
                    "cache_hit_rate_pct": round((h_cnt / c_cnt) * 100.0, 2)
                    if c_cnt > 0
                    else NOT_ASSESSED,
                    "cache_hits_by_mode": modes_copy,
                    "bytes_received": rx_cnt,
                    "bytes_avoided": av_cnt,
                    "cumulative_latency_ms": round(l_sum, 2)
                    if l_samp > 0
                    else NOT_ASSESSED,
                    "mean_latency_ms": round(l_sum / l_samp, 2)
                    if l_samp > 0
                    else NOT_ASSESSED,
                    "methods": dict(sorted(b["methods"].items())),
                    "statuses": dict(sorted(b["statuses"].items())),
                }

            if self._token_calls == 0:
                tokens_out: Any = NOT_ASSESSED
            else:
                tot_in = 0
                tot_out = 0
                tot_all = 0
                tot_with_cost = 0
                tot_without_cost = 0
                tot_cost_usd = 0.0
                per_model_out: dict[str, dict[str, Any]] = {}
                for m_key in sorted(self._models.keys()):
                    mb = self._models[m_key]
                    m_calls = int(mb["calls"])
                    m_in = int(mb["input_tokens"])
                    m_out = int(mb["output_tokens"])
                    m_tot = int(mb["total_tokens"])
                    m_wc = int(mb["calls_with_cost"])
                    m_woc = int(mb["calls_without_cost"])
                    m_cost = float(mb["cumulative_cost_usd"])

                    tot_in += m_in
                    tot_out += m_out
                    tot_all += m_tot
                    tot_with_cost += m_wc
                    tot_without_cost += m_woc
                    tot_cost_usd += m_cost

                    per_model_out[m_key] = {
                        "calls": m_calls,
                        "input_tokens": m_in,
                        "output_tokens": m_out,
                        "total_tokens": m_tot,
                        "estimated_cost_usd": (
                            round(m_cost, 6)
                            if (m_wc > 0 and m_woc == 0)
                            else NOT_ASSESSED
                        ),
                        "calls_with_cost": m_wc,
                        "calls_without_cost": m_woc,
                    }

                tokens_out = {
                    "gate_policy": GATE_POLICY_LOGGED_NOT_GATED,
                    "total_calls": self._token_calls,
                    "input_tokens": tot_in,
                    "output_tokens": tot_out,
                    "total_tokens": tot_all,
                    "estimated_cost_usd": (
                        round(tot_cost_usd, 6)
                        if (tot_with_cost > 0 and tot_without_cost == 0)
                        else NOT_ASSESSED
                    ),
                    "calls_with_cost": tot_with_cost,
                    "calls_without_cost": tot_without_cost,
                    "per_model": per_model_out,
                }

            return {
                "schema": OASE_ECONOMICS_LEDGER_SCHEMA,
                "capability_state": "LOCAL_DETERMINISTIC",
                "gate_policy": GATE_POLICY_LOGGED_NOT_GATED,
                "generated_at_utc": _now_utc_iso(),
                "total_api_calls": total_calls,
                "cache_hits": total_hits,
                "cache_hit_rate_pct": (
                    round((total_hits / total_calls) * 100.0, 2)
                    if total_calls > 0
                    else NOT_ASSESSED
                ),
                "cache_hits_by_mode": agg_modes,
                "total_bytes_received": total_rx,
                "total_bytes_avoided": total_avoided,
                "cumulative_latency_ms": round(total_lat_ms, 2)
                if total_lat_samples > 0
                else NOT_ASSESSED,
                "mean_latency_ms": (
                    round(total_lat_ms / total_lat_samples, 2)
                    if total_lat_samples > 0
                    else NOT_ASSESSED
                ),
                "per_host": per_host_out,
                "tokens": tokens_out,
            }

    def render_markdown_appendix(self) -> str:
        """Renders a campaign dossier Markdown appendix table from the current ledger snapshot."""
        return render_economics_markdown_appendix(self.snapshot())


def render_economics_markdown_appendix(snapshot: Mapping[str, Any]) -> str:
    """Formats an `oase.economics-ledger.v1` snapshot as a GitHub-flavored Markdown dossier appendix."""
    total_calls = int(snapshot.get("total_api_calls") or 0)
    cache_hits = int(snapshot.get("cache_hits") or 0)
    hit_rate = snapshot.get("cache_hit_rate_pct", NOT_ASSESSED)
    hit_rate_str = (
        f"{hit_rate:.2f}%"
        if isinstance(hit_rate, (int, float)) and not isinstance(hit_rate, bool)
        else str(hit_rate)
    )
    rx_bytes = int(snapshot.get("total_bytes_received") or 0)
    av_bytes = int(snapshot.get("total_bytes_avoided") or 0)
    mean_lat = snapshot.get("mean_latency_ms", NOT_ASSESSED)
    mean_lat_str = (
        f"{mean_lat:.2f} ms"
        if isinstance(mean_lat, (int, float)) and not isinstance(mean_lat, bool)
        else str(mean_lat)
    )
    gate_pol = str(snapshot.get("gate_policy") or GATE_POLICY_LOGGED_NOT_GATED)

    lines: list[str] = [
        f"## Appendix: Campaign API, Cache & Token Economics (`{gate_pol}`)",
        "",
        f"- **Schema**: `{snapshot.get('schema') or OASE_ECONOMICS_LEDGER_SCHEMA}`",
        f"- **Gate Policy**: `{gate_pol}` (observability only; zero blocking cost gates)",
        f"- **Total API & WebDAV Calls**: `{total_calls}`",
        f"- **Cache Hits (`304` / `206` / Local)**: `{cache_hits}` (`{hit_rate_str}`)",
        f"- **Bytes Received / Bytes Avoided**: `{format_bytes_human(rx_bytes)}` (`{rx_bytes}` B) / `{format_bytes_human(av_bytes)}` (`{av_bytes}` B)",
        f"- **Mean HTTP Latency**: `{mean_lat_str}`",
        "",
        "### Per-Host API & Cache Savings",
        "",
    ]

    per_host = snapshot.get("per_host")
    if isinstance(per_host, Mapping) and per_host:
        lines.extend(
            [
                "| Host | Calls | Cache Hits (`304` / `206` / Local) | Hit Rate | Bytes Received | Bytes Avoided | Mean Latency |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for host_key in sorted(per_host.keys()):
            hb = per_host[host_key]
            if not isinstance(hb, Mapping):
                continue
            modes = (
                hb.get("cache_hits_by_mode")
                if isinstance(hb.get("cache_hits_by_mode"), Mapping)
                else {}
            )
            c304 = int(modes.get("etag_304") or 0)
            c206 = int(modes.get("range_206") or 0)
            cloc = int(modes.get("local_cache") or 0)
            h_rate = hb.get("cache_hit_rate_pct", NOT_ASSESSED)
            h_rate_s = (
                f"{h_rate:.2f}%"
                if isinstance(h_rate, (int, float)) and not isinstance(h_rate, bool)
                else str(h_rate)
            )
            h_lat = hb.get("mean_latency_ms", NOT_ASSESSED)
            h_lat_s = (
                f"{h_lat:.2f} ms"
                if isinstance(h_lat, (int, float)) and not isinstance(h_lat, bool)
                else str(h_lat)
            )
            h_rx = int(hb.get("bytes_received") or 0)
            h_av = int(hb.get("bytes_avoided") or 0)
            lines.append(
                f"| `{host_key}` | {int(hb.get('calls') or 0)} | "
                f"{int(hb.get('cache_hits') or 0)} ({c304} / {c206} / {cloc}) | "
                f"{h_rate_s} | {format_bytes_human(h_rx)} | {format_bytes_human(h_av)} | {h_lat_s} |"
            )
    else:
        lines.append(f"_No external API or Hub calls recorded (`{NOT_ASSESSED}`)._")

    lines.extend(["", "### Metered LLM Token Accounting", ""])
    tokens = snapshot.get("tokens", NOT_ASSESSED)
    if not isinstance(tokens, Mapping):
        lines.append(
            f"- **Token Usage**: `{NOT_ASSESSED}` (no metered LLM token calls logged in this scope; zero fabricated costs)."
        )
    else:
        t_cost = tokens.get("estimated_cost_usd", NOT_ASSESSED)
        t_cost_s = (
            f"${t_cost:.6f}"
            if isinstance(t_cost, (int, float)) and not isinstance(t_cost, bool)
            else str(t_cost)
        )
        lines.append(
            f"- **Total Metered Calls**: `{int(tokens.get('total_calls') or 0)}` | "
            f"**Input Tokens**: `{int(tokens.get('input_tokens') or 0)}` | "
            f"**Output Tokens**: `{int(tokens.get('output_tokens') or 0)}` | "
            f"**Reported Cost (USD)**: `{t_cost_s}`"
        )
        per_model = tokens.get("per_model")
        if isinstance(per_model, Mapping) and per_model:
            lines.extend(
                [
                    "",
                    "| Model | Calls | Input Tokens | Output Tokens | Total Tokens | Reported Cost (USD) |",
                    "| :--- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for m_id in sorted(per_model.keys()):
                mb = per_model[m_id]
                if not isinstance(mb, Mapping):
                    continue
                mc = mb.get("estimated_cost_usd", NOT_ASSESSED)
                mc_s = (
                    f"${mc:.6f}"
                    if isinstance(mc, (int, float)) and not isinstance(mc, bool)
                    else str(mc)
                )
                lines.append(
                    f"| `{m_id}` | {int(mb.get('calls') or 0)} | "
                    f"{int(mb.get('input_tokens') or 0)} | {int(mb.get('output_tokens') or 0)} | "
                    f"{int(mb.get('total_tokens') or 0)} | {mc_s} |"
                )

    return "\n".join(lines) + "\n"


_DEFAULT_LEDGER_LOCK = threading.Lock()
_DEFAULT_LEDGER: CampaignEconomicsLedger | None = None


def default_economics_ledger() -> CampaignEconomicsLedger:
    """Returns the process-wide thread-safe `CampaignEconomicsLedger` singleton."""
    global _DEFAULT_LEDGER
    if _DEFAULT_LEDGER is not None:
        return _DEFAULT_LEDGER
    with _DEFAULT_LEDGER_LOCK:
        if _DEFAULT_LEDGER is None:
            _DEFAULT_LEDGER = CampaignEconomicsLedger()
        return _DEFAULT_LEDGER


def reset_default_economics_ledger() -> None:
    """Resets the process-wide `CampaignEconomicsLedger` singleton."""
    default_economics_ledger().reset()


__all__ = [
    "GATE_POLICY_LOGGED_NOT_GATED",
    "KNOWN_CACHE_MODES",
    "NOT_ASSESSED",
    "OASE_ECONOMICS_LEDGER_SCHEMA",
    "CampaignEconomicsLedger",
    "default_economics_ledger",
    "extract_host",
    "format_bytes_human",
    "render_economics_markdown_appendix",
    "reset_default_economics_ledger",
]
