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

"""SciArchitect tournament run seed-bundle builder and deterministic WebDAV sharding helpers."""

from __future__ import annotations

import datetime as _dt
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from scicore.seed_validation import (
    CAMPAIGN_SEED_CHECKSUM_ALGORITHM,
    CAMPAIGN_SEED_VERSION,
    OASE_CAMPAIGN_SEED_V2_SCHEMA,
    WEBDAV_MAX_PUT_BYTES,
    _extract_pmid_str,
    _installed_distribution_version,
    normalize_pmid_lists_in_markdown,
    validate_campaign_seed,
)


def _opt_float(*vals: Any) -> float | None:
    for v in vals:
        if v is not None and not isinstance(v, bool):
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _format_idea_description_text(idea: Mapping[str, Any]) -> str:
    """Return a clean human-readable description string whether ``idea['description']`` is a dict of sections or a str."""
    desc = idea.get("description")
    if isinstance(desc, str) and desc.strip():
        return desc.strip()
    if isinstance(desc, Mapping):
        parts: list[str] = []
        for sec_key in sorted(desc.keys()):
            sec = desc[sec_key]
            if isinstance(sec, Mapping):
                txt = str(sec.get("text") or "").strip()
                if txt:
                    parts.append(f"[{sec_key}] {txt}")
            elif isinstance(sec, str) and sec.strip():
                parts.append(f"[{sec_key}] {sec.strip()}")
        if parts:
            return "\n\n".join(parts)
    for fallback_key in ("summary", "rationale", "mechanism", "title"):
        val = str(idea.get(fallback_key) or "").strip()
        if val:
            return val
    return ""


def _split_oversized_single_record(rec: Any, max_record_bytes: int) -> list[Any]:
    """Split a single oversized JSON record (e.g. a 3 MB debate_dialogue) into chunked records without truncation (#171)."""
    raw_len = len(
        json.dumps(rec, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    )
    if raw_len <= max_record_bytes or not isinstance(rec, Mapping):
        return [rec]
    # Find largest string field in rec
    largest_str_key: str | None = None
    largest_str_len = 0
    for k, v in rec.items():
        if isinstance(v, str):
            b_len = len(v.encode("utf-8"))
            if b_len > largest_str_len:
                largest_str_len = b_len
                largest_str_key = str(k)
    if not largest_str_key or largest_str_len <= 64_000:
        return [rec]
    overhead = max(4096, raw_len - largest_str_len + 2048)
    chunk_budget = max(64_000, max_record_bytes - overhead)
    str_chunks = _split_oversized_text(str(rec[largest_str_key]), chunk_budget)
    if len(str_chunks) <= 1:
        return [rec]
    split_recs: list[dict[str, Any]] = []
    for c_idx, s_chunk in enumerate(str_chunks, start=1):
        r_copy = dict(rec)
        r_copy[largest_str_key] = s_chunk
        r_copy["_chunked_field"] = largest_str_key
        r_copy["_chunk_part"] = c_idx
        r_copy["_chunk_total"] = len(str_chunks)
        split_recs.append(r_copy)
    return split_recs


def _shard_json_records(
    records: Sequence[Any],
    *,
    prefix: str,
    schema: str,
    source_run_id: str,
    records_key: str,
    max_shard_bytes: int = 1_900_000,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Shard a list of JSON records into indented JSON files each <= ``max_shard_bytes`` (#171)."""
    shards: dict[str, dict[str, Any]] = {}
    shard_index: list[dict[str, Any]] = []
    if not records:
        return shards, shard_index

    normalized_records: list[Any] = []
    single_rec_budget = max(128_000, max_shard_bytes - 16_384)
    for raw_rec in records:
        normalized_records.extend(
            _split_oversized_single_record(raw_rec, single_rec_budget)
        )

    envelope_overhead = 512
    batches: list[list[Any]] = []
    cur_batch: list[Any] = []
    cur_bytes = envelope_overhead
    for rec in normalized_records:
        rec_indented = json.dumps(rec, indent=2, sort_keys=True, ensure_ascii=False)
        # Account for 4-space array item indentation across lines + trailing comma/newline
        line_count = rec_indented.count("\n") + 1
        rec_bytes = len(rec_indented.encode("utf-8")) + line_count * 4 + 8
        if cur_batch and (cur_bytes + rec_bytes > max_shard_bytes):
            batches.append(cur_batch)
            cur_batch = [rec]
            cur_bytes = envelope_overhead + rec_bytes
        else:
            cur_batch.append(rec)
            cur_bytes += rec_bytes
    if cur_batch:
        batches.append(cur_batch)

    # Exact verification pass over indented payloads so no shard ever exceeds max_shard_bytes
    verified_batches: list[list[Any]] = []
    queue = list(batches)
    while queue:
        b = queue.pop(0)
        probe = {
            "schema": schema,
            "source_run_id": source_run_id,
            "part": 1,
            "total_parts": 99,
            "record_count": len(b),
            records_key: b,
        }
        b_len = len(
            (
                json.dumps(probe, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            ).encode("utf-8")
        )
        if b_len > max_shard_bytes and len(b) > 1:
            mid = max(1, len(b) // 2)
            queue.insert(0, b[mid:])
            queue.insert(0, b[:mid])
        else:
            verified_batches.append(b)

    total_parts = len(verified_batches)
    for idx, batch in enumerate(verified_batches, start=1):
        rel_path = f"{prefix}-part-{idx:02d}.json"
        payload = {
            "schema": schema,
            "source_run_id": source_run_id,
            "part": idx,
            "total_parts": total_parts,
            "record_count": len(batch),
            records_key: batch,
        }
        shards[rel_path] = payload
        shard_index.append(
            {
                "part": idx,
                "total_parts": total_parts,
                "path": rel_path,
                "record_count": len(batch),
            }
        )
    return shards, shard_index


def _split_oversized_text(text: str, max_bytes: int) -> list[str]:
    """Split a text block on natural markdown/line/word boundaries in O(N) time so every piece <= max_bytes."""
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    chunks: list[str] = []
    remaining = text
    # Conservative char window (UTF-8 <= 4 bytes/char; ASCII = 1 byte/char)
    while remaining:
        rem_bytes = remaining.encode("utf-8")
        if len(rem_bytes) <= max_bytes:
            chunks.append(remaining)
            break
        # Decode a valid UTF-8 prefix of at most max_bytes
        prefix_str = rem_bytes[:max_bytes].decode("utf-8", errors="ignore")
        if not prefix_str:
            prefix_str = remaining[: max(1, max_bytes // 4)]
        cut = -1
        min_cut = max(1, len(prefix_str) // 2)
        for sep in ("\n## ", "\n### ", "\n#### ", "\n\n", "\n", " "):
            pos = prefix_str.rfind(sep)
            if pos >= min_cut:
                cut = pos
                break
        if cut <= 0:
            cut = len(prefix_str)
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    return chunks


def _shard_markdown_text(
    md_text: str,
    *,
    prefix: str,
    max_shard_bytes: int = WEBDAV_MAX_PUT_BYTES,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Shard a large markdown document (such as ``debates.md``) on paragraph/section boundaries into <= ``max_shard_bytes`` files."""
    shards: dict[str, str] = {}
    shard_index: list[dict[str, Any]] = []
    clean = str(md_text or "")
    if not clean.strip():
        return shards, shard_index
    final_single = clean if clean.endswith("\n") else clean + "\n"
    if len(final_single.encode("utf-8")) <= max_shard_bytes:
        rel_path = f"{prefix}-part-01.md"
        shards[rel_path] = final_single
        shard_index.append(
            {
                "part": 1,
                "total_parts": 1,
                "path": rel_path,
                "bytes": len(final_single.encode("utf-8")),
            }
        )
        return shards, shard_index

    reconstructed = _split_oversized_text(clean, max_shard_bytes - 16)

    batches: list[str] = []
    cur_chunks: list[str] = []
    cur_size = 0
    for chunk in reconstructed:
        c_len = len(chunk.encode("utf-8"))
        if cur_chunks and (cur_size + c_len + 2 > max_shard_bytes):
            batches.append("".join(cur_chunks))
            cur_chunks = [chunk]
            cur_size = c_len
        else:
            cur_chunks.append(chunk)
            cur_size += c_len
    if cur_chunks:
        batches.append("".join(cur_chunks))

    total_parts = len(batches)
    for idx, text_part in enumerate(batches, start=1):
        rel_path = f"{prefix}-part-{idx:02d}.md"
        final_text = text_part if text_part.endswith("\n") else text_part + "\n"
        shards[rel_path] = final_text
        shard_index.append(
            {
                "part": idx,
                "total_parts": total_parts,
                "path": rel_path,
                "bytes": len(final_text.encode("utf-8")),
            }
        )
    return shards, shard_index


def _auto_shard_oversized_companion_files(
    companion_files: Mapping[str, Any],
    *,
    source_run_id: str,
    max_bytes: int = WEBDAV_MAX_PUT_BYTES,
) -> dict[str, Any]:
    """Ensure every companion artifact stays <= ``max_bytes`` (2.0 MB) for WebDAV PUT reliability (#171)."""
    out: dict[str, Any] = {}
    shard_budget = max(250_000, max_bytes - 100_000)
    for rel_path, content in companion_files.items():
        clean_rel = str(rel_path).strip().lstrip("/")
        if isinstance(content, str) and not clean_rel.endswith(".json"):
            raw_b = content.encode("utf-8")
            if len(raw_b) <= max_bytes:
                out[clean_rel] = content
            else:
                stem = clean_rel[:-3] if clean_rel.endswith(".md") else clean_rel
                md_shards, md_idx = _shard_markdown_text(
                    content, prefix=stem, max_shard_bytes=shard_budget
                )
                out.update(md_shards)
                out[clean_rel] = (
                    f"# Sharded Document Index (`{clean_rel}`)\n\n"
                    + "\n".join(
                        f"- Part {s['part']}/{s['total_parts']}: `{s['path']}` ({s['bytes']} bytes)"
                        for s in md_idx
                    )
                    + "\n"
                )
            continue

        if isinstance(content, dict):
            serialized = (
                json.dumps(content, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            if len(serialized) <= max_bytes:
                out[clean_rel] = content
                continue
            stem = clean_rel[:-5] if clean_rel.endswith(".json") else clean_rel
            # Find the largest shardable collection field (list or dict)
            best_key: str | None = None
            best_size = 0
            for k, v in content.items():
                if isinstance(v, (list, dict)) and len(v) > 1:
                    v_sz = len(
                        json.dumps(
                            v, indent=2, sort_keys=True, ensure_ascii=False
                        ).encode("utf-8")
                    )
                    if v_sz > best_size:
                        best_size = v_sz
                        best_key = k
            if best_key is not None:
                val_obj = content[best_key]
                base_schema = str(
                    content.get("schema")
                    or content.get("format")
                    or "oase.companion-artifact.v1"
                )
                if isinstance(val_obj, list):
                    rec_shards, rec_idx = _shard_json_records(
                        val_obj,
                        prefix=stem,
                        schema=f"{base_schema}.shard",
                        source_run_id=source_run_id,
                        records_key=best_key,
                        max_shard_bytes=shard_budget,
                    )
                else:
                    kv_items = [
                        {"key": k, "value": val_obj[k]}
                        for k in sorted(val_obj.keys(), key=str)
                    ]
                    rec_shards, rec_idx = _shard_json_records(
                        kv_items,
                        prefix=stem,
                        schema=f"{base_schema}.shard",
                        source_run_id=source_run_id,
                        records_key=f"{best_key}_entries",
                        max_shard_bytes=shard_budget,
                    )
                manifest_copy = {k: v for k, v in content.items() if k != best_key}
                manifest_copy["sharded_field"] = best_key
                manifest_copy["total_records"] = len(val_obj)
                manifest_copy["shards"] = rec_idx
                out.update(rec_shards)
                # Recurse if a second field in manifest_copy also makes it > max_bytes
                nested = _auto_shard_oversized_companion_files(
                    {clean_rel: manifest_copy},
                    source_run_id=source_run_id,
                    max_bytes=max_bytes,
                )
                out.update(nested)
                continue
        out[clean_rel] = content
    return out


def _summarize_measured_dimension_for_seed(dim_obj: Any) -> dict[str, Any] | None:
    """Compact scalar/provenance summary of a measured dimension for `campaign-seed.json` (full raw stays in companion JSON)."""
    if not isinstance(dim_obj, Mapping):
        return None
    comps_summary: dict[str, Any] = {}
    for comp_name, comp_val in (dim_obj.get("components") or {}).items():
        if not isinstance(comp_val, Mapping):
            continue
        c_entry: dict[str, Any] = {
            "value": comp_val.get("value"),
            "status": comp_val.get("status"),
        }
        if comp_val.get("link") or comp_val.get("url"):
            c_entry["link"] = comp_val.get("link") or comp_val.get("url")
        raw_sub = comp_val.get("raw")
        if isinstance(raw_sub, Mapping):
            scalar_raw = {
                rk: rv
                for rk, rv in raw_sub.items()
                if isinstance(rv, (str, int, float, bool)) or rv is None
            }
            if scalar_raw:
                c_entry["raw_summary"] = scalar_raw
        comps_summary[str(comp_name)] = c_entry
    return {
        "score": dim_obj.get("score"),
        "partial": dim_obj.get("partial"),
        "components_missing": dim_obj.get("components_missing"),
        "components": comps_summary,
    }


def _load_sciarchitect_run_artifacts(
    run_dir_or_result: str | Path | Mapping[str, Any],
    *,
    indication: str | None,
    scientific_objective: str | None,
) -> dict[str, Any]:
    """Load run directory files (result.json, manifests, args, state, reports) and resolve metadata."""
    run_dir: Path | None = None
    result_data: dict[str, Any]
    upfront_manifest: dict[str, Any] = {}
    post_manifest: dict[str, Any] = {}
    args_json_data: dict[str, Any] = {}
    state_json_data: dict[str, Any] = {}
    report_md_disk: str = ""
    debates_md_disk: str = ""

    if isinstance(run_dir_or_result, (str, Path)):
        p = Path(run_dir_or_result).expanduser().resolve()
        if p.is_dir():
            run_dir = p
            res_file = p / "result.json"
            if not res_file.is_file():
                raise FileNotFoundError(
                    f"SciArchitect run directory {p} has no result.json"
                )
            result_data = json.loads(res_file.read_text(encoding="utf-8"))
        else:
            run_dir = p.parent
            result_data = json.loads(p.read_text(encoding="utf-8"))

        if run_dir and run_dir.is_dir():
            for up_candidate in (
                run_dir / "upfront_evidence_manifest.json",
                run_dir / "evidence" / "upfront_evidence_manifest.json",
            ):
                if up_candidate.is_file():
                    upfront_manifest = json.loads(
                        up_candidate.read_text(encoding="utf-8")
                    )
                    break
            for post_candidate in (
                run_dir / "evidence" / "post_ideation_evidence_manifest.json",
                run_dir / "post_ideation_evidence_manifest.json",
            ):
                if post_candidate.is_file():
                    post_manifest = json.loads(
                        post_candidate.read_text(encoding="utf-8")
                    )
                    break
            args_file = run_dir / "args.json"
            if args_file.is_file():
                args_json_data = json.loads(args_file.read_text(encoding="utf-8"))
            state_file = run_dir / "state.json"
            if state_file.is_file():
                state_json_data = json.loads(state_file.read_text(encoding="utf-8"))
            rep_file = run_dir / "report.md"
            if rep_file.is_file():
                report_md_disk = rep_file.read_text(encoding="utf-8")
            deb_file = run_dir / "debates.md"
            if deb_file.is_file():
                debates_md_disk = deb_file.read_text(encoding="utf-8")
    elif isinstance(run_dir_or_result, Mapping):
        result_data = dict(run_dir_or_result)
    else:
        raise TypeError("run_dir_or_result must be a path or a result dict")

    p1 = result_data.get("phase1_ideation") or {}
    audit = result_data.get("audit_trail") or {}
    meta_block = (
        result_data.get("metadata")
        if isinstance(result_data.get("metadata"), dict)
        else {}
    )
    if (
        not post_manifest
        and run_dir is not None
        and run_dir.is_dir()
        and isinstance(meta_block.get("citation_lock"), Mapping)
    ):
        eff_src = str(meta_block["citation_lock"].get("effective_source") or "").strip()
        if eff_src.endswith(".json"):
            raw_eff = Path(eff_src).expanduser()
            candidate = raw_eff if raw_eff.is_absolute() else (run_dir / raw_eff)
            resolved_run = run_dir.resolve()
            has_symlink = candidate.is_symlink()
            if not has_symlink:
                rel_unresolved: Path | None = None
                walk_base: Path = resolved_run
                for base in (run_dir, resolved_run):
                    try:
                        rel_unresolved = candidate.relative_to(base)
                        walk_base = base
                        break
                    except ValueError:
                        continue
                if rel_unresolved is None or ".." in rel_unresolved.parts:
                    has_symlink = True
                else:
                    cur = walk_base
                    for part in rel_unresolved.parts:
                        cur = cur / part
                        if cur.is_symlink():
                            has_symlink = True
                            break
            resolved_eff = candidate.resolve()
            if (
                not has_symlink
                and resolved_eff != resolved_run
                and resolved_eff.is_relative_to(resolved_run)
                and resolved_eff.is_file()
            ):
                post_manifest = json.loads(resolved_eff.read_text(encoding="utf-8"))
    ind_res_meta = (
        meta_block.get("indication_resolution")
        if isinstance(meta_block.get("indication_resolution"), dict)
        else {}
    )
    resolved_indication = str(
        indication
        or ind_res_meta.get("term")
        or meta_block.get("indication")
        or result_data.get("indication")
        or args_json_data.get("citation_lock_disease")
        or ""
    ).strip()
    resolved_objective = str(
        scientific_objective
        or meta_block.get("research_goal")
        or meta_block.get("scientific_objective")
        or result_data.get("research_goal")
        or args_json_data.get("goal")
        or ""
    ).strip()
    if not resolved_indication:
        raise ValueError(
            "build_seed_bundle_from_sciarchitect_run requires a non-empty `indication` "
            "(pass `indication=...` or ensure `metadata.indication_resolution.term` is populated)"
        )
    if not resolved_objective:
        raise ValueError(
            "build_seed_bundle_from_sciarchitect_run requires a non-empty `scientific_objective` "
            "(pass `scientific_objective=...` or ensure `metadata.research_goal` is populated)"
        )
    indication = resolved_indication
    scientific_objective = resolved_objective
    source_run_id = str(
        result_data.get("job_id")
        or (run_dir.name if run_dir else "")
        or meta_block.get("run_id")
        or "sciarchitect-run"
    ).strip()
    tournament_id = str(p1.get("tournament_id") or source_run_id).strip()
    now_iso = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Support both top-level unified_runner result.json (`ranked_ideas`) and legacy `phase1_ideation.top_ideas`
    top_ideas = list(
        result_data.get("ranked_ideas")
        or p1.get("top_ideas")
        or p1.get("hypotheses")
        or []
    )
    if not top_ideas:
        raise ValueError(
            "SciArchitect result has no ranked_ideas or phase1_ideation.top_ideas to export"
        )
    return {
        "run_dir": run_dir,
        "result_data": result_data,
        "p1": p1,
        "audit": audit,
        "meta_block": meta_block,
        "upfront_manifest": upfront_manifest,
        "post_manifest": post_manifest,
        "args_json_data": args_json_data,
        "state_json_data": state_json_data,
        "report_md_disk": report_md_disk,
        "debates_md_disk": debates_md_disk,
        "indication": indication,
        "scientific_objective": scientific_objective,
        "source_run_id": source_run_id,
        "tournament_id": tournament_id,
        "now_iso": now_iso,
        "top_ideas": top_ideas,
    }


def _collect_targets_and_references(
    result_data: Mapping[str, Any],
    p1: Mapping[str, Any],
    post_manifest: Mapping[str, Any],
    top_ideas: Sequence[Mapping[str, Any]],
    indication: str,
) -> dict[str, Any]:
    """Extract target evidence manifests, lookup references, and quarantined corpus PMIDs."""
    targets_manifest: dict[str, Any] = {}
    if isinstance(post_manifest, dict) and isinstance(
        post_manifest.get("targets"), dict
    ):
        targets_manifest = post_manifest["targets"]
    entity_summary = (
        result_data.get("entity_support_summary")
        or p1.get("entity_support_summary")
        or {}
    )
    if not targets_manifest and isinstance(entity_summary, dict):
        if isinstance(entity_summary.get("targets"), dict):
            targets_manifest = entity_summary["targets"]
        elif isinstance(entity_summary.get("verified_genes"), dict):
            targets_manifest = entity_summary["verified_genes"]
    if (
        not targets_manifest
        and top_ideas
        and isinstance(top_ideas[0].get("entity_support"), dict)
    ):
        es0 = top_ideas[0]["entity_support"]
        if isinstance(es0.get("verified_genes"), dict):
            targets_manifest = es0["verified_genes"]

    # Also check top-level `references` map/list in result_data
    raw_references = result_data.get("references") or {}
    refs_by_pmid: dict[str, dict[str, Any]] = {}
    if isinstance(raw_references, Mapping):
        for ref_key, ref_val in raw_references.items():
            if isinstance(ref_val, Mapping):
                p_id = _extract_pmid_str(
                    ref_val.get("pmid") or ref_val.get("id") or ref_key
                )
                if p_id:
                    refs_by_pmid[p_id] = dict(ref_val)
    elif isinstance(raw_references, list):
        for ref_val in raw_references:
            if isinstance(ref_val, Mapping):
                p_id = _extract_pmid_str(ref_val.get("pmid") or ref_val.get("id") or "")
                if p_id:
                    refs_by_pmid[p_id] = dict(ref_val)

    # Collect corpus-level --seed-pmids separately so they never pollute per-hypothesis cited_pmids
    corpus_by_pmid: dict[str, dict[str, Any]] = {}
    target_specific_pmids: dict[str, list[dict[str, Any]]] = {}

    if isinstance(post_manifest, dict):
        raw_csl = post_manifest.get("corpus_seed_literature")
        if isinstance(raw_csl, dict):
            csl_status = str(raw_csl.get("status") or "CONFIRMED").upper()
            csl_records = (
                list(raw_csl.get("value") or [])
                if csl_status in ("CONFIRMED", "SEED_UNSCOPED")
                else []
            )
        elif isinstance(raw_csl, list):
            csl_records = raw_csl
        else:
            csl_records = []
        for c_rec in csl_records:
            if isinstance(c_rec, dict):
                p_str = str(c_rec.get("pmid") or "").strip()
                if p_str:
                    corpus_by_pmid[p_str] = {
                        "pmid": p_str,
                        "title": str(c_rec.get("title") or ""),
                        "journal": str(c_rec.get("journal") or ""),
                        "pubdate": str(
                            c_rec.get("pubdate") or c_rec.get("pub_date") or ""
                        ),
                        "doi": str(c_rec.get("doi") or ""),
                        "role": "unscoped_seed_pmid_from_initial_ideation",
                        "seeded_by": "--seed-pmids",
                    }

    for sym, t_entry in (targets_manifest or {}).items():
        if not isinstance(t_entry, dict):
            continue
        lit = t_entry.get("literature") or {}
        lit_val = (
            lit.get("value")
            if isinstance(lit, dict)
            else (lit if isinstance(lit, list) else [])
        )
        if not isinstance(lit_val, list):
            continue
        for rec in lit_val:
            if not isinstance(rec, dict):
                continue
            pmid_str = str(rec.get("pmid") or "").strip()
            if not pmid_str:
                continue
            if str(rec.get("seeded_by") or "").strip() == "--seed-pmids":
                if pmid_str not in corpus_by_pmid:
                    corpus_by_pmid[pmid_str] = {
                        "pmid": pmid_str,
                        "title": str(rec.get("title") or ""),
                        "journal": str(rec.get("journal") or ""),
                        "pubdate": str(rec.get("pubdate") or ""),
                        "doi": str(rec.get("doi") or ""),
                        "role": "disease_and_comparator_context",
                        "seeded_by": "--seed-pmids",
                    }
            else:
                target_specific_pmids.setdefault(str(sym).upper(), []).append(
                    {
                        "pmid": pmid_str,
                        "title": str(rec.get("title") or ""),
                        "journal": str(rec.get("journal") or ""),
                        "pubdate": str(rec.get("pubdate") or ""),
                        "doi": str(rec.get("doi") or ""),
                        "relevance_to_hypothesis": f"Retrieved via target-specific PubMed search for {sym} and {indication}.",
                        "retrieval_source": "target_pubmed_esearch",
                    }
                )

    return {
        "targets_manifest": targets_manifest,
        "entity_summary": entity_summary,
        "raw_references": raw_references,
        "refs_by_pmid": refs_by_pmid,
        "corpus_by_pmid": corpus_by_pmid,
        "target_specific_pmids": target_specific_pmids,
    }


def _extract_complete_idea_records(
    top_ideas: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build untruncated idea, novelty/veracity, and per-idea citation records for all ranked ideas."""
    all_ranked_ideas_complete: list[dict[str, Any]] = []
    novelty_and_veracity_records: list[dict[str, Any]] = []
    per_idea_citation_records: list[dict[str, Any]] = []
    for full_idx, full_idea in enumerate(top_ideas, start=1):
        idea_copy = dict(full_idea)
        if "entity_support" in idea_copy:
            es_obj = idea_copy.pop("entity_support")
            idea_copy["entity_support_ref"] = {
                "bundle_path": "verification/entity-support.json",
                "primary_gene": (
                    es_obj.get("primary_gene")
                    if isinstance(es_obj, dict)
                    else full_idea.get("target_gene")
                ),
            }
        all_ranked_ideas_complete.append(idea_copy)
        novelty_and_veracity_records.append(
            {
                "rank": full_idx,
                "idea_id": str(full_idea.get("id") or f"H-{full_idx:03d}"),
                "title": str(full_idea.get("title") or ""),
                "target_gene": str(
                    full_idea.get("target_gene") or full_idea.get("target") or "UNKNOWN"
                ),
                "modality": str(full_idea.get("modality") or ""),
                "epistemic_status": full_idea.get("epistemic_status"),
                "evidence_basis": full_idea.get("evidence_basis"),
                "viability_stamp": full_idea.get("viability_stamp"),
                "disqualified": full_idea.get("disqualified"),
                "disqualification_reason": full_idea.get("disqualification_reason"),
                "novelty_assessment": full_idea.get("novelty_assessment"),
                "novelty_score": full_idea.get("novelty_score")
                if full_idea.get("novelty_score") is not None
                else full_idea.get("novelty"),
                "novelty_level": full_idea.get("novelty_level"),
                "known_solution_comparison": full_idea.get("known_solution_comparison"),
                "benchmark_standard": full_idea.get("benchmark_standard"),
                "verification_gate": full_idea.get("verification_gate"),
                "measured_scores": full_idea.get("measured_scores"),
                "rating": full_idea.get("rating"),
                "composite_score": full_idea.get("composite_score"),
                "composite_formula": full_idea.get("composite_formula"),
                "composite_elo": full_idea.get("composite_elo"),
                "tournament_elo": full_idea.get("tournament_elo")
                if full_idea.get("tournament_elo") is not None
                else full_idea.get("elo_rating"),
                "debate_ranking": full_idea.get("debate_ranking"),
                "evidence_score": full_idea.get("evidence_score"),
                "feasibility_score": full_idea.get("feasibility_score"),
                "safety_score": full_idea.get("safety_score"),
                "safety_margin_status": full_idea.get("safety_margin_status"),
                "scores_unassessed": full_idea.get("scores_unassessed"),
                "pareto_rank": full_idea.get("pareto_rank"),
                "pareto_champion_role": full_idea.get("pareto_champion_role"),
                "pareto_vector": full_idea.get("pareto_vector"),
                "pareto_dimensions_used": full_idea.get("pareto_dimensions_used"),
                "pareto_dimensions_not_assessed": full_idea.get(
                    "pareto_dimensions_not_assessed"
                ),
                "lexical_compliance_checks": full_idea.get("lexical_compliance_checks"),
                "matched_negative_assays": full_idea.get("matched_negative_assays"),
                "identifier_checks": full_idea.get("identifier_checks"),
                "unverified_identifiers": full_idea.get("unverified_identifiers"),
            }
        )
        per_idea_citation_records.append(
            {
                "rank": full_idx,
                "idea_id": str(full_idea.get("id") or f"H-{full_idx:03d}"),
                "target_gene": str(
                    full_idea.get("target_gene") or full_idea.get("target") or "UNKNOWN"
                ),
                "citations": full_idea.get("citations") or [],
                "canonical_citations": full_idea.get("canonical_citations") or [],
                "verified_dois": full_idea.get("verified_dois") or [],
                "identifier_checks": full_idea.get("identifier_checks") or [],
                "unverified_identifiers": full_idea.get("unverified_identifiers") or [],
            }
        )

    return (
        all_ranked_ideas_complete,
        novelty_and_veracity_records,
        per_idea_citation_records,
    )


def _extract_selected_hypotheses_and_concepts(
    selected_ideas: Sequence[Mapping[str, Any]],
    *,
    indication: str,
    modality_preference: str | None,
    stage_entry_point: str,
    result_data: Mapping[str, Any],
    meta_block: Mapping[str, Any],
    targets_manifest: Mapping[str, Any],
    refs_by_pmid: Mapping[str, dict[str, Any]],
    corpus_by_pmid: Mapping[str, dict[str, Any]],
    target_specific_pmids: Mapping[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Convert selected SciArchitect ideas into normalized hypotheses, concept mappings, and claim maps."""
    ranked_hypotheses: list[dict[str, Any]] = []
    claim_map_entries: list[dict[str, Any]] = []
    clinical_screen_entries: list[dict[str, Any]] = []
    coscientist_hypotheses: list[dict[str, Any]] = []
    concept_groups: dict[tuple[str, str], dict[str, Any]] = {}

    for idx, idea in enumerate(selected_ideas, start=1):
        hid = f"H-{idx:03d}"
        idea_id = str(idea.get("id") or hid)
        title = str(idea.get("title") or "").strip()
        description_text = _format_idea_description_text(idea)
        diff_claim = str(
            idea.get("differentiation_claim")
            or idea.get("novelty_assessment")
            or idea.get("known_solution_comparison")
            or ""
        ).strip()
        target_gene = (
            str(idea.get("target_gene") or idea.get("target") or "").strip()
            or "UNKNOWN"
        )
        modality = str(
            idea.get("modality") or modality_preference or "small_molecule_inhibitor"
        ).strip()
        pathway = str(
            idea.get("pathway")
            or idea.get("mechanism")
            or description_text[:240]
            or title
        ).strip()
        statement = str(idea.get("summary") or description_text or title).strip()

        # Target-specific citations ONLY when actually cited by this hypothesis (never --seed-pmids or uncited target papers)
        raw_cits = (
            list(idea.get("citations") or [])
            if isinstance(idea.get("citations"), list)
            else []
        )
        desc_obj_cits = idea.get("description")
        if isinstance(desc_obj_cits, dict):
            for sec_v in desc_obj_cits.values():
                if isinstance(sec_v, dict):
                    raw_cits.extend(sec_v.get("refs") or [])
        if isinstance(idea.get("claims"), list):
            for cl_v in idea["claims"]:
                if isinstance(cl_v, dict):
                    raw_cits.extend(cl_v.get("refs") or [])
                    for sup_v in cl_v.get("support") or []:
                        if isinstance(sup_v, dict) and sup_v.get("ref"):
                            raw_cits.append(sup_v["ref"])
                        elif isinstance(sup_v, str):
                            raw_cits.append(sup_v)
        target_harvest_by_pmid = {
            tc["pmid"]: tc
            for tc in target_specific_pmids.get(target_gene.upper(), [])
            if isinstance(tc, dict) and tc.get("pmid")
        }
        cited_pmids: list[dict[str, Any]] = []
        idea_seed_pmids_excluded: list[str] = []
        seen_pmids = set()
        for c in raw_cits:
            if isinstance(c, dict):
                if str(c.get("seeded_by") or "").strip() == "--seed-pmids":
                    p_s = _extract_pmid_str(c)
                    if p_s and p_s not in idea_seed_pmids_excluded:
                        idea_seed_pmids_excluded.append(p_s)
                    continue
                p_str = _extract_pmid_str(c)
                if (
                    p_str
                    and p_str in corpus_by_pmid
                    and p_str not in target_harvest_by_pmid
                ):
                    if p_str not in idea_seed_pmids_excluded:
                        idea_seed_pmids_excluded.append(p_str)
                    continue
                if p_str and p_str not in seen_pmids:
                    harvest_meta = target_harvest_by_pmid.get(p_str) or {}
                    cited_pmids.append(
                        {
                            "pmid": p_str,
                            "title": str(
                                c.get("title")
                                or (refs_by_pmid.get(p_str) or {}).get("title")
                                or harvest_meta.get("title")
                                or ""
                            ),
                            "relevance_to_hypothesis": str(
                                c.get("relevance_to_hypothesis")
                                or f"Cited for {target_gene} hypothesis {hid} ({idea_id})."
                            ),
                        }
                    )
                    seen_pmids.add(p_str)
            elif isinstance(c, (str, int)) and not isinstance(c, bool):
                p_str = _extract_pmid_str(c)
                if not p_str:
                    continue
                if p_str in corpus_by_pmid and p_str not in target_harvest_by_pmid:
                    if p_str not in idea_seed_pmids_excluded:
                        idea_seed_pmids_excluded.append(p_str)
                    continue
                if p_str not in seen_pmids:
                    ref_meta = refs_by_pmid.get(p_str) or {}
                    harvest_meta = target_harvest_by_pmid.get(p_str) or {}
                    cited_pmids.append(
                        {
                            "pmid": p_str,
                            "title": str(
                                ref_meta.get("title") or harvest_meta.get("title") or ""
                            ),
                            "relevance_to_hypothesis": f"Cited directly in {idea_id} ({target_gene}).",
                        }
                    )
                    seen_pmids.add(p_str)

        # Target registry confirmation status from post_ideation_evidence_manifest
        t_record = (
            targets_manifest.get(target_gene)
            or targets_manifest.get(target_gene.upper())
            or {}
        )
        hgnc_status = str(((t_record.get("hgnc") or {}).get("status")) or "UNVERIFIED")
        uniprot_status = str(
            ((t_record.get("uniprot") or {}).get("status")) or "UNVERIFIED"
        )
        ot_status = str(
            ((t_record.get("opentargets") or {}).get("status")) or "UNVERIFIED"
        )
        chembl_status = str(
            ((t_record.get("chembl") or {}).get("status")) or "UNVERIFIED"
        )
        entity_confirmed = hgnc_status == "CONFIRMED" and uniprot_status == "CONFIRMED"

        # Inspect verification_gate for objections (contradicts / unsupported)
        vgate = (
            idea.get("verification_gate")
            if isinstance(idea.get("verification_gate"), dict)
            else {}
        )
        vgate_verdict = (
            vgate.get("verdict") if isinstance(vgate.get("verdict"), dict) else {}
        )
        vgate_objections = list(
            vgate_verdict.get("objections") or vgate.get("objections") or []
        )
        contradicting_objs = [
            o
            for o in vgate_objections
            if isinstance(o, dict) and str(o.get("kind") or "").lower() == "contradicts"
        ]
        unsupported_objs = [
            o
            for o in vgate_objections
            if isinstance(o, dict) and str(o.get("kind") or "").lower() == "unsupported"
        ]
        has_contradiction = (
            bool(contradicting_objs)
            or str(vgate.get("gate_status") or "").upper() == "CONTRADICTED"
        )
        has_unsupported_obj = bool(unsupported_objs)

        # Structured claim decomposition (established vs retrieved vs asserted per SEED-SURFACE-DEFECTS.md §7a)
        claims: list[dict[str, Any]] = [
            {
                "claim_id": f"{hid}-C1",
                "text": f"Target {target_gene} resolves in HGNC ({hgnc_status}) and UniProt ({uniprot_status}).",
                "status": "established" if entity_confirmed else "retrieved",
                "supporting_pmids": [],
                "evidence_source": "post_ideation_evidence_manifest.json (HGNC/UniProt)",
            },
            {
                "claim_id": f"{hid}-C2",
                "text": statement,
                "status": "retrieved" if cited_pmids else "asserted",
                "supporting_pmids": [c["pmid"] for c in cited_pmids],
                "check_needed": (
                    f"Stage 0 literature and human-tissue transcriptomic verification of {target_gene} in {indication}."
                    if not cited_pmids
                    else f"Verify causal directionality of {target_gene} in {indication} from cited literature."
                ),
            },
        ]
        if diff_claim:
            claims.append(
                {
                    "claim_id": f"{hid}-C3",
                    "text": diff_claim,
                    "status": "asserted",
                    "supporting_pmids": [],
                    "check_needed": f"Benchmark {target_gene} ({modality}) differentiation claim against standard of care.",
                }
            )
        if isinstance(idea.get("claims"), list):
            for raw_c_idx, raw_c in enumerate(idea["claims"], start=len(claims) + 1):
                if (
                    isinstance(raw_c, dict)
                    and str(raw_c.get("statement") or "").strip()
                ):
                    claims.append(
                        {
                            "claim_id": f"{hid}-C{raw_c_idx}",
                            "text": str(raw_c["statement"]).strip(),
                            "status": str(
                                raw_c.get("epistemic_tag") or "asserted"
                            ).lower(),
                            "supporting_pmids": [
                                _extract_pmid_str(r)
                                for r in (raw_c.get("refs") or [])
                                if _extract_pmid_str(r)
                                and _extract_pmid_str(r) not in corpus_by_pmid
                            ],
                        }
                    )
        claim_map_entries.append(
            {
                "hypothesis_id": hid,
                "source_idea_id": idea_id,
                "target_gene": target_gene,
                "verification_gate": vgate,
                "claims": claims,
            }
        )

        def _opt_float(*vals: Any) -> float | None:
            for v in vals:
                if v is None or isinstance(v, bool):
                    continue
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
            return None

        # Sub-scores with explicit scale [0.0, 1.0], rubric, inputs, and scorer (None when unmeasured)
        novelty_val = _opt_float(idea.get("novelty_score"), idea.get("novelty"))
        feasibility_val = _opt_float(
            idea.get("feasibility_score"), idea.get("testability")
        )
        evidence_val = _opt_float(idea.get("evidence_score"), idea.get("impact"))
        safety_val = _opt_float(idea.get("safety_score"))
        composite_val = _opt_float(idea.get("composite_score"))
        deb_rank = (
            idea.get("debate_ranking")
            if isinstance(idea.get("debate_ranking"), dict)
            else {}
        )
        elo_val = _opt_float(
            idea.get("tournament_elo"), deb_rank.get("elo"), idea.get("elo_rating")
        )
        composite_elo_val = _opt_float(idea.get("composite_elo"))
        scorer_model = str(
            idea.get("description_author")
            or meta_block.get("ranking_model")
            or idea.get("scorer_model")
            or "sciarchitect-measured-and-debate-scorer"
        )
        measured_scores_obj = (
            idea.get("measured_scores")
            if isinstance(idea.get("measured_scores"), dict)
            else {}
        )
        rating_obj = idea.get("rating") if isinstance(idea.get("rating"), dict) else {}

        ev_dim_raw = measured_scores_obj.get("evidence") or (
            measured_scores_obj.get("measured") or {}
        ).get("evidence")
        nov_dim_raw = measured_scores_obj.get("novelty") or (
            measured_scores_obj.get("measured") or {}
        ).get("novelty")
        feas_dim_raw = measured_scores_obj.get("feasibility") or (
            measured_scores_obj.get("measured") or {}
        ).get("feasibility")
        saf_dim_raw = measured_scores_obj.get("safety") or (
            measured_scores_obj.get("measured") or {}
        ).get("safety")

        scores_block: dict[str, Any] = {
            "elo_rating": elo_val,
            "composite_elo": composite_elo_val,
            "debate_ranking": deb_rank,
            "composite_score": {
                "value": composite_val,
                "scale": [0.0, 1.0],
                "rubric": str(
                    idea.get("composite_formula")
                    or rating_obj.get("formula")
                    or "Weighted composite of evidence, feasibility, safety, and novelty."
                ),
                "inputs": ["evidence", "feasibility", "safety", "novelty"],
                "weights": rating_obj.get("weights"),
                "scorer": scorer_model,
            },
            "evidence": {
                "value": evidence_val,
                "scale": [0.0, 1.0],
                "rubric": "Measured Open Targets association, disease-tissue expression, and locked citation support.",
                "inputs": [
                    "ot_association",
                    "disease_tissue_expression",
                    "claim_support",
                ],
                "measured_components": _summarize_measured_dimension_for_seed(
                    ev_dim_raw
                ),
                "scorer": "measured_scoring.py",
            },
            "novelty": {
                "value": novelty_val,
                "scale": [0.0, 1.0],
                "rubric": "Mechanistic and target differentiation relative to ChEMBL/OpenTargets/ClinicalTrials prior art.",
                "inputs": [
                    "description",
                    "novelty_assessment",
                    "opentargets",
                    "clinicaltrials",
                ],
                "measured_components": _summarize_measured_dimension_for_seed(
                    nov_dim_raw
                ),
                "scorer": scorer_model,
            },
            "testability": {
                "value": feasibility_val,
                "scale": [0.0, 1.0],
                "rubric": "Measured structural (PDB), chemical (ChEMBL), and assay tractability.",
                "inputs": ["rcsb_pdb", "chembl", "experimental_plan"],
                "measured_components": _summarize_measured_dimension_for_seed(
                    feas_dim_raw
                ),
                "scorer": "measured_scoring.py",
            },
            "impact": {
                "value": evidence_val,
                "scale": [0.0, 1.0],
                "rubric": "Measured disease-target genetic/expression association and translational relevance.",
                "inputs": ["evidence_score", "safety_score"],
                "scorer": scorer_model,
            },
            "safety": {
                "value": safety_val,
                "scale": [0.0, 1.0],
                "rubric": "Measured tissue specificity, essentiality, and off-target liability screen.",
                "measured_components": _summarize_measured_dimension_for_seed(
                    saf_dim_raw
                ),
                "safety_margin_status": idea.get("safety_margin_status"),
                "scorer": "measured_scoring.py",
            },
        }

        cds = idea.get("clinical_development_screen")
        cds_compact: dict[str, Any] | None = None
        if isinstance(cds, dict):
            clinical_screen_entries.append(
                {
                    "hypothesis_id": hid,
                    "source_idea_id": idea_id,
                    "target_gene": target_gene,
                    "clinical_development_screen": cds,
                    "clinical_whitespace": idea.get("clinical_whitespace"),
                }
            )
            cds_compact = {
                "status": cds.get("status"),
                "flag": cds.get("flag"),
                "development_nct_ids": cds.get("development_nct_ids"),
                "active_nct_ids": cds.get("active_nct_ids"),
                "stopped_nct_ids": cds.get("stopped_nct_ids"),
                "stopped_trials": cds.get("stopped_trials"),
                "efficacy_failure_flag": cds.get("efficacy_failure_flag"),
                "efficacy_failed_trials": cds.get("efficacy_failed_trials"),
                "cross_indication_safety_signals": cds.get(
                    "cross_indication_safety_signals"
                ),
                "bundle_ref": "verification/clinical-development-screen.json",
            }

        falsifiable = [
            str(p).strip()
            for p in (idea.get("falsifiable_predictions") or [])
            if str(p or "").strip()
        ]
        test_str = str(idea.get("test") or "").strip()
        if test_str and test_str not in falsifiable:
            falsifiable.insert(0, test_str)
        exp_plan = idea.get("experimental_plan")
        if isinstance(exp_plan, dict):
            for gate_str in (
                exp_plan.get("go_no_go_gates") or exp_plan.get("decision_gates") or []
            ):
                if (
                    str(gate_str or "").strip()
                    and str(gate_str).strip() not in falsifiable
                ):
                    falsifiable.append(str(gate_str).strip())
        exp_val = idea.get("experimental_validation")
        if isinstance(exp_val, dict):
            for ev_key in ("go_no_go_cutoff", "go_no_go_criteria", "primary_readout"):
                ev_str = str(exp_val.get(ev_key) or "").strip()
                if ev_str and ev_str not in falsifiable:
                    falsifiable.append(ev_str)
        for rec_item in idea.get("recommendations") or []:
            rec_str = str(rec_item or "").strip()
            if rec_str and rec_str not in falsifiable:
                falsifiable.append(rec_str)

        not_checked = [
            f"Target-specific causal genetics and lesional transcriptomic effect size for {target_gene} in {indication}",
            f"Direct head-to-head biochemical selectivity and off-target safety liabilities of {modality} on {target_gene}",
        ]
        if not cited_pmids:
            not_checked.insert(
                0,
                f"Target-specific PubMed literature linking {target_gene} directly to {indication} (0 target-specific hits after excluding unscoped --seed-pmids)",
            )
        if has_unsupported_obj or has_contradiction:
            for obj in vgate_objections:
                if isinstance(obj, dict):
                    not_checked.insert(
                        0,
                        f"Verification Gate Objection ({obj.get('kind')} on {obj.get('dimension')} citing {obj.get('ref')}): {obj.get('text')}",
                    )

        if has_contradiction:
            ver_status = "CONTRADICTED_BY_LOCKED_PASSAGE"
        elif has_unsupported_obj:
            ver_status = "UNSUPPORTED_CITATION_FLAGGED"
        elif entity_confirmed and cited_pmids:
            ver_status = "PARTIALLY_VERIFIED"
        else:
            ver_status = "UNVERIFIED"

        ver_justification = (
            f"Entity registries checked (HGNC={hgnc_status}, UniProt={uniprot_status}, OpenTargets={ot_status}, ChEMBL={chembl_status}); "
            f"{len(cited_pmids)} target-specific PubMed citation(s) attached ({len(idea_seed_pmids_excluded)} unscoped --seed-pmids excluded); "
            f"verification_gate={vgate.get('gate_status', 'NOT_RUN')} ({len(vgate_objections)} objection(s)). "
            f"Disease-specific causal validation in {indication} is deferred to Stage 0 ({stage_entry_point})."
        )

        vgate_compact: dict[str, Any] = (
            {
                "gate_status": vgate.get("gate_status"),
                "decision": vgate.get("decision"),
                "citation_check": vgate.get("citation_check"),
                "objection_count": len(vgate_objections),
                "objections": vgate_objections,
                "bundle_ref": "verification/novelty-and-veracity-assessments.json",
            }
            if vgate
            else {}
        )
        evidence_count = len(cited_pmids)
        evidence_sufficiency = (
            "NONE"
            if evidence_count == 0
            else ("SPARSE" if evidence_count < 3 else "ADEQUATE")
        )

        hyp_entry: dict[str, Any] = {
            "id": hid,
            "source_idea_id": idea_id,
            "rank": idx,
            "title": title,
            "statement": statement,
            "description": description_text or statement,
            "summary": idea.get("summary"),
            "rationale": idea.get("rationale"),
            "mechanism": idea.get("mechanism"),
            "test": idea.get("test"),
            "recommendations": idea.get("recommendations"),
            "differentiation_claim": diff_claim,
            "novelty_assessment": idea.get("novelty_assessment"),
            "known_solution_comparison": idea.get("known_solution_comparison"),
            "benchmark_standard": idea.get("benchmark_standard"),
            "pareto_rank": idea.get("pareto_rank"),
            "pareto_champion_role": idea.get("pareto_champion_role"),
            "pareto_vector": idea.get("pareto_vector"),
            "cluster_id": idea.get("cluster_id"),
            "mechanism_of_action": {
                "target_gene": target_gene,
                "pathway": pathway,
                "proposed_modality": modality,
            },
            "scores": scores_block,
            "rating": rating_obj,
            "verification_gate": vgate_compact,
            "clinical_development_screen": cds_compact,
            "clinical_whitespace": idea.get("clinical_whitespace"),
            "biological_plausibility": idea.get("biological_plausibility"),
            "ranking_demotion": idea.get("ranking_demotion"),
            "falsifiable_predictions": falsifiable,
            "claims": claims,
            "citations": {
                "cited_pmids": cited_pmids,
                "evidence_count": evidence_count,
                "evidence_sufficiency": evidence_sufficiency,
                "excluded_seed_pmids": idea_seed_pmids_excluded,
                "target_harvest_pmids": [
                    tc["pmid"]
                    for tc in target_specific_pmids.get(target_gene.upper(), [])
                    if tc.get("pmid")
                ],
                "canonical_citations": list(idea.get("canonical_citations") or []),
                "verified_dois": list(idea.get("verified_dois") or []),
                "unverified_identifiers": list(
                    idea.get("unverified_identifiers") or []
                ),
                "unverified_claims": [
                    c["text"] for c in claims if c["status"] == "asserted"
                ],
            },
            "bundle_refs": {
                "complete_idea": "ideas/all-ranked-ideas-complete.json",
                "veracity_assessment": "verification/novelty-and-veracity-assessments.json",
                "clinical_screen": "verification/clinical-development-screen.json",
                "entity_support": "verification/entity-support.json",
                "citations_lookup": "citations/references-and-lookup-map.json",
            },
            "verification_status": ver_status,
            "verification_justification": ver_justification,
            "verification_scope": (
                "Target gene symbol (HGNC), canonical protein accession (UniProt), Open Targets tractability, "
                "ChEMBL bioactivity presence, and pre-tournament HypothesisGateVerifier objections exported."
            ),
            "not_checked": not_checked,
        }
        ranked_hypotheses.append(hyp_entry)

        # Group into deduplicated concept_mapping by (target_gene.upper(), modality.lower())
        group_key = (target_gene.upper(), modality.lower())
        if group_key not in concept_groups:
            concept_id = f"IC-{len(concept_groups) + 1:03d}"
            concept_groups[group_key] = {
                "concept_id": concept_id,
                "source_hypotheses": [hid],
                "source_idea_ids": [idea_id],
                "target_gene": target_gene,
                "modality": modality,
                "rationale": diff_claim or title,
            }
        else:
            concept_groups[group_key]["source_hypotheses"].append(hid)
            concept_groups[group_key]["source_idea_ids"].append(idea_id)

        coscientist_hypotheses.append(
            {
                "id": hid,
                "source_idea_id": idea_id,
                "rank": idx,
                "title": title,
                "statement": statement,
                "description": description_text or statement,
                "summary": idea.get("summary"),
                "rationale": idea.get("rationale"),
                "mechanism": idea.get("mechanism"),
                "test": idea.get("test"),
                "experimental_plan": idea.get("experimental_plan"),
                "recommendations": idea.get("recommendations"),
                "differentiation_claim": diff_claim,
                "novelty_assessment": idea.get("novelty_assessment"),
                "known_solution_comparison": idea.get("known_solution_comparison"),
                "target_gene": target_gene,
                "modality": modality,
                "elo_rating": elo_val,
                "composite_elo": composite_elo_val,
                "composite_score": composite_val,
                "novelty": novelty_val,
                "testability": feasibility_val,
                "impact": evidence_val,
                "safety": safety_val,
                "measured_scores": measured_scores_obj,
                "rating": rating_obj,
                "verification_gate": vgate,
                "cited_pmids": cited_pmids,
                "verification_status": ver_status,
            }
        )

    concept_mapping = list(concept_groups.values())

    return {
        "ranked_hypotheses": ranked_hypotheses,
        "concept_mapping": concept_mapping,
        "claim_map_entries": claim_map_entries,
        "clinical_screen_entries": clinical_screen_entries,
        "coscientist_hypotheses": coscientist_hypotheses,
    }


def _build_rejected_hypotheses_list(
    result_data: Mapping[str, Any],
    p1: Mapping[str, Any],
    selected_ideas: Sequence[Mapping[str, Any]],
    cutoff_rejected_ideas: Sequence[Mapping[str, Any]],
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Combine pre-tournament gate-rejected hypotheses and cutoff-excluded ideas."""
    gate_rejected_raw = list(
        result_data.get("rejected_hypotheses") or p1.get("rejected_hypotheses") or []
    )
    rejected_list: list[dict[str, Any]] = []
    for r_item in gate_rejected_raw:
        if isinstance(r_item, dict):
            rejected_list.append(dict(r_item))
    for r_idx, r_idea in enumerate(
        cutoff_rejected_ideas, start=len(selected_ideas) + 1
    ):
        r_elo = _opt_float(r_idea.get("tournament_elo"), r_idea.get("elo_rating"))
        r_comp = _opt_float(r_idea.get("composite_score"))
        elo_fmt = f"{r_elo:.1f}" if r_elo is not None else "unrated"
        comp_fmt = f"{r_comp:.3f}" if r_comp is not None else "unmeasured"
        rejected_list.append(
            {
                "id": str(r_idea.get("id") or f"H-{r_idx:03d}"),
                "hypothesis_id": str(r_idea.get("id") or f"H-{r_idx:03d}"),
                "rank": r_idx,
                "title": str(r_idea.get("title") or ""),
                "target_gene": str(
                    r_idea.get("target_gene") or r_idea.get("target") or "UNKNOWN"
                ),
                "modality": str(r_idea.get("modality") or ""),
                "elo_rating": r_elo,
                "composite_score": r_comp,
                "decision": "EXCLUDED_BY_CUTOFF",
                "exclusion_reason": (
                    f"Ranked #{r_idx} (below top-{len(selected_ideas)} cutoff; "
                    f"Elo={elo_fmt}, composite={comp_fmt})."
                ),
            }
        )

    return gate_rejected_raw, rejected_list


def _enforce_seed_size_budget(
    seed_payload: dict[str, Any], rejected_list: Sequence[Mapping[str, Any]]
) -> None:
    """Compact oversized inline prose/rejections in ``campaign-seed.json`` while keeping full files in companions."""
    # Guarantee campaign-seed.json itself stays <= WEBDAV_MAX_PUT_BYTES (2.0 MB) (#171);
    # complete untruncated records remain in exclusions/rejected-hypotheses-complete.json
    # and ideas/all-ranked-ideas-complete.json.
    seed_budget_bytes = WEBDAV_MAX_PUT_BYTES - 50_000
    probe_bytes = len(
        (
            json.dumps(seed_payload, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
    )
    if probe_bytes > seed_budget_bytes and rejected_list:
        compact_rejected: list[dict[str, Any]] = []
        for r_entry in rejected_list:
            r_short: dict[str, Any] = {
                k: r_entry[k]
                for k in (
                    "id",
                    "hypothesis_id",
                    "rank",
                    "title",
                    "target_gene",
                    "modality",
                    "elo_rating",
                    "composite_score",
                    "decision",
                )
                if k in r_entry
            }
            raw_reason = str(
                r_entry.get("exclusion_reason") or r_entry.get("reason") or ""
            )
            if len(raw_reason) > 240:
                r_short["exclusion_reason"] = (
                    raw_reason[:240]
                    + "... [full text in exclusions/rejected-hypotheses-complete.json]"
                )
            elif raw_reason:
                r_short["exclusion_reason"] = raw_reason
            r_short["bundle_ref"] = "exclusions/rejected-hypotheses-complete.json"
            compact_rejected.append(r_short)
        seed_payload["rejected_hypotheses"] = compact_rejected
        probe_bytes = len(
            (
                json.dumps(seed_payload, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
        )

    if probe_bytes > seed_budget_bytes:
        for h_item in seed_payload.get("ranked_hypotheses") or []:
            if not isinstance(h_item, dict):
                continue
            for prose_key in ("description", "rationale", "summary"):
                val_s = h_item.get(prose_key)
                if isinstance(val_s, str) and len(val_s) > 400:
                    h_item[prose_key] = (
                        val_s[:400]
                        + "... [complete text in ideas/all-ranked-ideas-complete.json]"
                    )


def _build_tournament_and_telemetry_shards(
    result_data: Mapping[str, Any],
    p1: Mapping[str, Any],
    audit: Mapping[str, Any],
    meta_block: Mapping[str, Any],
    debates_md_disk: str,
    source_run_id: str,
) -> dict[str, Any]:
    """Shard debate logs, markdown transcripts, and model call telemetry to fit WebDAV PUT budgets."""
    # Shard full debate_logs (all 201 matches with complete debate_dialogue and specialist_audits)
    raw_debate_logs = list(
        result_data.get("debate_logs")
        or p1.get("tournament_matches")
        or audit.get("tournament_matches")
        or []
    )
    debate_log_shards, debate_log_shard_index = _shard_json_records(
        raw_debate_logs,
        prefix="tournament/debate-logs",
        schema="oase.tournament-debate-logs-shard.v1",
        source_run_id=source_run_id,
        records_key="debate_logs",
        max_shard_bytes=1_800_000,
    )

    # Build match index mapping every match_id to its shard path + summary stats
    match_to_shard: dict[str, str] = {}
    for shard_path, shard_payload in debate_log_shards.items():
        for m_rec in shard_payload.get("debate_logs") or []:
            if isinstance(m_rec, dict) and m_rec.get("match_id"):
                match_to_shard[str(m_rec["match_id"])] = shard_path

    compact_match_index: list[dict[str, Any]] = []
    for m_rec in raw_debate_logs:
        if not isinstance(m_rec, dict):
            continue
        mid = str(m_rec.get("match_id") or "")
        compact_match_index.append(
            {
                "match_id": mid,
                "match_kind": m_rec.get("match_kind"),
                "round": m_rec.get("round"),
                "candidate_a": m_rec.get("candidate_a"),
                "candidate_b": m_rec.get("candidate_b"),
                "score_a": m_rec.get("score_a"),
                "score_b": m_rec.get("score_b"),
                "winner": m_rec.get("winner"),
                "elo_a_before": m_rec.get("elo_a_before"),
                "elo_b_before": m_rec.get("elo_b_before"),
                "elo_a_after": m_rec.get("elo_a_after"),
                "elo_b_after": m_rec.get("elo_b_after"),
                "k_factor": m_rec.get("k_factor"),
                "axes_evaluated": m_rec.get("axes_evaluated"),
                "not_scored_axes": m_rec.get("not_scored_axes"),
                "outcome_rule": m_rec.get("outcome_rule"),
                "full_dialogue_shard": match_to_shard.get(mid),
            }
        )

    # Shard debates.md markdown transcript if present
    debates_md_shards, debates_md_shard_index = _shard_markdown_text(
        debates_md_disk,
        prefix="tournament/debates",
        max_shard_bytes=2_000_000,
    )

    # Shard model_calls ledger if present (can be a dict with `model_choices` list or a list)
    raw_mc_obj = result_data.get("model_calls")
    model_calls_summary: dict[str, Any] = {}
    if isinstance(raw_mc_obj, dict):
        raw_model_calls = list(raw_mc_obj.get("model_choices") or [])
        model_calls_summary = {
            k: v for k, v in raw_mc_obj.items() if k != "model_choices"
        }
        model_calls_summary["model_choices_count"] = len(raw_model_calls)
    elif isinstance(raw_mc_obj, list):
        raw_model_calls = list(raw_mc_obj)
        model_calls_summary = {"model_choices_count": len(raw_model_calls)}
    else:
        raw_model_calls = []
    model_call_shards, model_call_shard_index = _shard_json_records(
        raw_model_calls,
        prefix="submission/model-calls",
        schema="oase.model-calls-shard.v1",
        source_run_id=source_run_id,
        records_key="model_calls",
        max_shard_bytes=1_800_000,
    )
    model_calls_summary["shards"] = model_call_shard_index

    # Clean evolution_summary so it doesn't duplicate the 4.5 MB model_calls list inline
    raw_evol = result_data.get("evolution_summary")
    evol_clean: dict[str, Any] = {}
    if isinstance(raw_evol, dict):
        evol_clean = dict(raw_evol)
        if "model_calls" in evol_clean:
            evol_clean.pop("model_calls", None)
            evol_clean["model_calls_summary"] = model_calls_summary

    # Clean metadata copy for submitted-summary-and-hardened-prompt.json so it doesn't duplicate entity_support_summary
    meta_clean = dict(meta_block)
    if "entity_support_summary" in meta_clean:
        meta_clean.pop("entity_support_summary", None)
        meta_clean["entity_support_summary_ref"] = "verification/entity-support.json"
    if "clinical_development_screen" in meta_clean:
        meta_clean.pop("clinical_development_screen", None)
        meta_clean["clinical_development_screen_ref"] = (
            "verification/clinical-development-screen.json"
        )

    return {
        "raw_debate_logs": raw_debate_logs,
        "debate_log_shards": debate_log_shards,
        "debate_log_shard_index": debate_log_shard_index,
        "compact_match_index": compact_match_index,
        "debates_md_shards": debates_md_shards,
        "debates_md_shard_index": debates_md_shard_index,
        "model_call_shards": model_call_shards,
        "model_calls_summary": model_calls_summary,
        "evol_clean": evol_clean,
        "meta_clean": meta_clean,
    }


def _assemble_bundle_companion_files(
    *,
    result_data: Mapping[str, Any],
    meta_block: Mapping[str, Any],
    source_run_id: str,
    tournament_id: str,
    now_iso: str,
    indication: str,
    scientific_objective: str,
    ranked_hypotheses: list[dict[str, Any]],
    concept_mapping: list[dict[str, Any]],
    coscientist_hypotheses: list[dict[str, Any]],
    all_ranked_ideas_complete: list[dict[str, Any]],
    novelty_and_veracity_records: list[dict[str, Any]],
    per_idea_citation_records: list[dict[str, Any]],
    claim_map_entries: list[dict[str, Any]],
    clinical_screen_entries: list[dict[str, Any]],
    gate_rejected_raw: list[Any],
    cutoff_rejected_ideas: Sequence[Mapping[str, Any]],
    rejected_list: list[dict[str, Any]],
    raw_references: Any,
    corpus_refs_list: list[dict[str, Any]],
    full_report_markdown: str,
    recommendation_text: str,
    recommendation_block: dict[str, Any],
    post_manifest: Mapping[str, Any],
    entity_summary: Any,
    upfront_manifest: Mapping[str, Any],
    args_json_data: Mapping[str, Any],
    state_json_data: Mapping[str, Any],
    shards: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble all six zero-truncation seed package sections and auto-shard oversized payloads."""
    raw_debate_logs = shards["raw_debate_logs"]
    debate_log_shards = shards["debate_log_shards"]
    debate_log_shard_index = shards["debate_log_shard_index"]
    compact_match_index = shards["compact_match_index"]
    debates_md_shards = shards["debates_md_shards"]
    debates_md_shard_index = shards["debates_md_shard_index"]
    model_call_shards = shards["model_call_shards"]
    model_calls_summary = shards["model_calls_summary"]
    evol_clean = shards["evol_clean"]
    meta_clean = shards["meta_clean"]
    deb_ranking_meta = (
        result_data.get("debate_ranking")
        if isinstance(result_data.get("debate_ranking"), dict)
        else {}
    )
    not_scored_list = list(result_data.get("not_scored_matches") or [])
    match_ledger = {
        "schema": "oase.tournament-match-ledger.v1",
        "source_run_id": source_run_id,
        "tournament_id": tournament_id,
        "elo_k_factor": deb_ranking_meta.get("k_factor")
        or deb_ranking_meta.get("elo_k_factor"),
        "initial_elo": deb_ranking_meta.get("initial_elo"),
        "scored_match_count": len(raw_debate_logs),
        "not_scored_match_count": len(not_scored_list),
        "debate_log_shards": debate_log_shard_index,
        "debates_markdown_shards": debates_md_shard_index,
        "debate_ranking": deb_ranking_meta,
        "matches": compact_match_index,
        "not_scored_matches": not_scored_list,
        "standings": [
            {
                "hypothesis_id": h["id"],
                "source_idea_id": h["source_idea_id"],
                "rank": h["rank"],
                "target_gene": h["mechanism_of_action"]["target_gene"],
                "modality": h["mechanism_of_action"]["proposed_modality"],
                "elo_rating": h["scores"]["elo_rating"],
                "composite_elo": h["scores"]["composite_elo"],
                "composite_score": h["scores"]["composite_score"]["value"],
                "verification_status": h["verification_status"],
            }
            for h in ranked_hypotheses
        ],
    }

    coscientist_export = {
        "format": "google.coscientist.tournament_export.v1",
        "source_system": "sciarchitect",
        "source_run_id": source_run_id,
        "tournament_id": tournament_id,
        "exported_at": now_iso,
        "research_goal": scientific_objective,
        "indication": indication,
        "hypotheses": coscientist_hypotheses,
        "concept_mapping": concept_mapping,
        "rejected_hypotheses": rejected_list,
        "recommendation": recommendation_block,
    }

    attestation = {
        "schema": "oase.seed-attestation.v1",
        "source_run_id": source_run_id,
        "generated_at": now_iso,
        "scope": [
            "Every target gene symbol in post_ideation_evidence_manifest.json was queried live against HGNC, UniProt, Open Targets, RCSB PDB, and ChEMBL.",
            "Every PMID in citations/references-and-lookup-map.json and citations/corpus-references.json was verified for identifier existence by live NCBI PubMed esummary (HTTP 200).",
            "Unscoped --seed-pmids from initial ideation are strictly quarantined in citations/corpus-references.json and excluded from per-hypothesis citations.cited_pmids.",
            "Pre-tournament HypothesisGateVerifier verdicts and objections (including 'unsupported' and 'contradicts' citation objections) are exported in full in verification/novelty-and-veracity-assessments.json and citations/claim-ledger-complete.json.",
            "All ranked ideas (zero truncation), all rejected hypotheses, all pairwise debate logs, and the hardened prompt profile are included in this seed package.",
        ],
        "not_attested": [
            "Identifier resolution in PubMed (HTTP 200) does NOT by itself attest that a paper's full text supports the specific disease mechanism; check verification_gate.verdict.objections and citations/claim-ledger-complete.json.",
            "Causal human genetics or transcriptomic effect directionality for targets with 0 target-specific PubMed hits or Mendelian phenotype inversions (deferred to Stage 0 verification work orders).",
            "Indication-specific clinical trial efficacy or on-target clinical safety where prior clinical trials failed or terminated (inspect verification/clinical-development-screen.json and run Stage 0 clinical/toxicology work orders).",
        ],
    }

    readme_package_md = (
        f"# SciArchitect Complete Zero-Truncation Seed Package (`{source_run_id}`)\n\n"
        f"- **Source Run ID**: `{source_run_id}`\n"
        f"- **Indication**: `{indication}`\n"
        f"- **Scientific Objective**: {scientific_objective}\n"
        f"- **Ranked Ideas (Complete, Zero Truncation)**: `{len(all_ranked_ideas_complete)}` (`{len(ranked_hypotheses)}` in `campaign-seed.json`, `{len(concept_mapping)}` deduplicated `(target_gene, modality)` concepts)\n"
        f"- **Rejected / Excluded Hypotheses**: `{len(rejected_list)}` (`{len(gate_rejected_raw)}` rejected by pre-tournament verification gate)\n"
        f"- **Scored Tournament Debate Matches**: `{len(raw_debate_logs)}` (`{len(debate_log_shards)}` JSON shards + `{len(debates_md_shards)}` Markdown shards) + `{len(result_data.get('not_scored_matches') or [])}` not-scored matches\n\n"
        "## Package Inventory (`/workspace/.seed/<slug>/`)\n\n"
        "### 1. Every Idea in Its Complete Form (Zero Truncation)\n"
        "- `campaign-seed.json` — Validated `oase.campaign-seed.v2` seed with all ranked hypotheses, deduplicated `concept_mapping`, `recommendation`, `rejected_hypotheses`, and `corpus_references`.\n"
        "- `coscientist-export.json` — Native tournament export for `oase coscientist ingest` (avoids the lossy 2-field `oase hypothesis adopt` CLI).\n"
        f"- `ideas/all-ranked-ideas-complete.json` — All `{len(all_ranked_ideas_complete)}` `ranked_ideas` with all native SciArchitect fields preserved verbatim (`description` sections, `summary`, `rationale`, `mechanism`, `test`, `experimental_plan`, `recommendations`, `known_solution_comparison`, `druggability_snapshot`, `tool_plan`, `pareto_vector`, `measured_scores`, `rating`, `verification_gate`, `debate_ranking`).\n"
        f"- `ideas/candidate-population-100.json` — Complete initial candidate population (`{len(result_data.get('hypotheses_100') or [])}` candidates).\n"
        f"- `exclusions/rejected-hypotheses-complete.json` (and `exclusions/rejected.json`) — All `{len(gate_rejected_raw)}` pre-tournament gate-rejected hypotheses and `{len(cutoff_rejected_ideas)}` cutoff-excluded hypotheses with full `verification_gate` objections plus `description_conformance_drops`.\n\n"
        "### 2. All Citations & Claim Provenance\n"
        "- `citations/references-and-lookup-map.json` — Complete `references` dictionary/list, `lookup_map`, `metadata.citation_lock`, and per-idea citation checks.\n"
        '- `citations/corpus-references.json` — Quarantined `--seed-pmids` records (`seeded_by: "--seed-pmids"`), separated so they never pollute per-hypothesis `cited_pmids`.\n'
        "- `citations/claim-ledger-complete.json` — Complete `claim_ledger` (`established`, `dead_ends`, `claims_not_established`, `objections_without_cited_claim`).\n"
        "- `citations/claim-map.json` — Per-hypothesis structured claims (`established`, `retrieved`, `asserted`).\n\n"
        "### 3. Summary and Recommendations\n"
        "- `summary/report.md` (and `tournament/recommendation.md`) — Complete, untruncated synthesis report (`report.md`).\n"
        "- `summary/recommendations-and-pareto.json` — `recommendation_outcome`, `recommendation_summary`, `pareto_champions`, `top_pareto_exemplars`, `map_elites_archive`, `stage_report`, `termination`, and `run_lifecycle`.\n\n"
        "### 4. Novelty and Scientific Veracity Assessment (Complete Form)\n"
        "- `verification/novelty-and-veracity-assessments.json` — Complete per-idea `novelty_assessment`, `known_solution_comparison`, `benchmark_standard`, `verification_gate` (including `verdict.dimensions` and `verdict.objections`), `measured_scores` (with component formulas), `rating` (with weights and formula), `safety_margin_status`, and `tier_compliance`.\n"
        "- `verification/clinical-development-screen.json` — Complete ClinicalTrials.gov `clinical_development_screen` across all target genes plus `clinical_whitespace`.\n"
        "- `verification/entity-support.json` — Complete `post_ideation_evidence_manifest.json` / `entity_support_summary` (HGNC, UniProt, Open Targets, RCSB PDB, ChEMBL, PubMed).\n"
        "- `verification/data-connectors-audit.json` — Complete `data_connectors_audit`, `connectors_manifest`, and `asset_inventory`.\n"
        "- `ATTESTATION.json` — Explicit attestation `scope` and `not_attested` boundaries.\n\n"
        "### 5. Tournament Data (Debates and Bracket)\n"
        f"- `tournament/match-ledger-index.json` (and `tournament/match-ledger.json`) — Complete tournament bracket index of all `{len(raw_debate_logs)}` scored matches, all `{len(not_scored_list)}` `not_scored_matches`, and `debate_ranking`.\n"
        f"- `tournament/debate-logs-part-01.json` .. `part-{max(1, len(debate_log_shards)):02d}.json` — All `{len(raw_debate_logs)}` complete pairwise debate logs with full `debate_dialogue` and `specialist_audits`.\n"
        f"- `tournament/debates-part-01.md` .. `part-{max(1, len(debates_md_shards)):02d}.md` — Complete markdown debate transcript (`debates.md`).\n"
        "- `tournament/evolution-and-bracket-summary.json` — Complete `evolution_summary` (generational stats, convergence, leader gap, direction allocations, lock lineage, attempt records).\n\n"
        "### 6. Summary of What Was Submitted Including the Hardened Prompt\n"
        "- `submission/submitted-summary-and-hardened-prompt.json` — Complete `args.json`, `state.json`, `metadata`, and `domain_profile` (the hardened prompt profile, `tool_plan`, and upfront domain evidence across Open Targets, UniProt, ChEMBL, GTEx, AlphaFold 3, Google Patents, AlphaGenome, AlphaMissense, and preprints).\n"
        "- `submission/model-calls-part-01.json` .. `part-NN.json` — Complete model call telemetry ledger.\n\n"
        "### 7. Integrity Verification\n"
        "- `CHECKSUMS.json` — Written LAST; contains bare 64-character lowercase hex SHA-256 digests (`sha256(raw_file_bytes)`) and exact byte counts for every file in `/workspace/.seed/<slug>/`.\n"
    )

    companion_files: dict[str, Any] = {
        "README-SEED-PACKAGE.md": normalize_pmid_lists_in_markdown(readme_package_md),
        "coscientist-export.json": coscientist_export,
        "ATTESTATION.json": attestation,
        # 1. Every idea in its complete form (no truncation)
        "ideas/all-ranked-ideas-complete.json": {
            "schema": "oase.all-ranked-ideas-complete.v1",
            "source_run_id": source_run_id,
            "idea_count": len(all_ranked_ideas_complete),
            "truncation": "NONE",
            "entity_support_bundle_path": "verification/entity-support.json",
            "ranked_ideas": all_ranked_ideas_complete,
        },
        "ideas/candidate-population-100.json": {
            "schema": "oase.candidate-population.v1",
            "source_run_id": source_run_id,
            "candidate_count": len(result_data.get("hypotheses_100") or []),
            "hypotheses_100": list(result_data.get("hypotheses_100") or []),
            "candidate_population_database": result_data.get(
                "candidate_population_database"
            ),
        },
        "exclusions/rejected-hypotheses-complete.json": {
            "schema": "oase.rejected-hypotheses-complete.v1",
            "source_run_id": source_run_id,
            "gate_rejected_count": len(gate_rejected_raw),
            "cutoff_excluded_count": len(cutoff_rejected_ideas),
            "total_excluded_count": len(rejected_list),
            "description_conformance_drops": meta_block.get(
                "description_conformance_drops"
            )
            or [],
            "rejected_hypotheses": rejected_list,
        },
        "exclusions/rejected.json": {
            "schema": "oase.rejected-hypotheses.v1",
            "source_run_id": source_run_id,
            "rejected_count": len(rejected_list),
            "rejected_hypotheses": rejected_list,
        },
        # 2. All citations
        "citations/references-and-lookup-map.json": {
            "schema": "oase.references-and-lookup-map.v1",
            "source_run_id": source_run_id,
            "citation_lock": meta_block.get("citation_lock") or {},
            "references": raw_references,
            "lookup_map": result_data.get("lookup_map") or {},
            "per_idea_citations": per_idea_citation_records,
        },
        "citations/corpus-references.json": {
            "schema": "oase.corpus-references.v1",
            "source_run_id": source_run_id,
            "description": (
                "Unscoped references supplied via --seed-pmids during Phase-1 lock building. "
                "These are quarantined here and are NEVER attached as per-hypothesis target citations."
            ),
            "references": corpus_refs_list,
        },
        "citations/claim-ledger-complete.json": {
            "schema": "oase.claim-ledger-complete.v1",
            "source_run_id": source_run_id,
            "claim_ledger": result_data.get("claim_ledger") or {},
        },
        "citations/claim-map.json": {
            "schema": "oase.claim-map.v1",
            "source_run_id": source_run_id,
            "epistemic_categories": {
                "established": "Directly verified against an authoritative registry (HGNC, UniProt, ChEMBL, PDB) in this run.",
                "retrieved": "Backed by target-specific PubMed literature retrieved in this run; requires Stage 0 reading/synthesis.",
                "asserted": "Mechanistic or differentiation hypothesis asserted by the tournament model; requires Stage 0 verification.",
            },
            "hypotheses": claim_map_entries,
        },
        # 3. Summary and recommendations
        "summary/report.md": normalize_pmid_lists_in_markdown(
            full_report_markdown + "\n"
            if full_report_markdown
            else (
                f"# SciArchitect Tournament Report ({source_run_id})\n\n"
                + (recommendation_text or recommendation_block["summary"])
                + "\n"
            )
        ),
        "tournament/recommendation.md": normalize_pmid_lists_in_markdown(
            full_report_markdown + "\n"
            if full_report_markdown
            else (
                f"# SciArchitect Tournament Recommendation ({source_run_id})\n\n"
                + (recommendation_text or recommendation_block["summary"])
                + "\n"
            )
        ),
        "summary/recommendations-and-pareto.json": {
            "schema": "oase.recommendations-and-pareto.v1",
            "source_run_id": source_run_id,
            "recommendation": recommendation_block,
            "recommendation_outcome": meta_block.get("recommendation_outcome"),
            "recommendation_summary": meta_block.get("recommendation_summary"),
            "pareto_champions": result_data.get("pareto_champions") or [],
            "top_pareto_exemplars": result_data.get("top_pareto_exemplars") or [],
            "map_elites_archive": result_data.get("map_elites_archive") or {},
            "stage_report": result_data.get("stage_report") or {},
            "termination": meta_block.get("termination") or {},
            "run_lifecycle": meta_block.get("run_lifecycle") or {},
        },
        # 4. Novelty and scientific veracity assessment in its complete form
        "verification/novelty-and-veracity-assessments.json": {
            "schema": "oase.novelty-and-veracity-assessments.v1",
            "source_run_id": source_run_id,
            "measured_scoring_config": result_data.get("measured_scoring") or {},
            "tier_compliance": result_data.get("tier_compliance") or {},
            "idea_count": len(novelty_and_veracity_records),
            "assessments": novelty_and_veracity_records,
        },
        "verification/entity-support.json": post_manifest or entity_summary,
        "verification/clinical-development-screen.json": {
            "schema": "oase.clinical-development-screen.v1",
            "source_run_id": source_run_id,
            "global_screen": result_data.get("clinical_development_screen") or {},
            "per_hypothesis_screens": clinical_screen_entries,
        },
        "verification/data-connectors-audit.json": {
            "schema": "oase.data-connectors-audit.v1",
            "source_run_id": source_run_id,
            "data_connectors_audit": result_data.get("data_connectors_audit") or {},
            "connectors_manifest": result_data.get("connectors_manifest") or {},
            "asset_inventory": result_data.get("asset_inventory") or {},
        },
        # 5. Tournament data (debates and bracket)
        "tournament/match-ledger-index.json": match_ledger,
        "tournament/match-ledger.json": match_ledger,
        "tournament/evolution-and-bracket-summary.json": {
            "schema": "oase.evolution-and-bracket-summary.v1",
            "source_run_id": source_run_id,
            "tournament_id": tournament_id,
            "debate_ranking": result_data.get("debate_ranking") or {},
            "evolution_summary": evol_clean,
        },
        # 6. Summary of what was submitted including the hardened prompt
        "submission/submitted-summary-and-hardened-prompt.json": {
            "schema": "oase.submitted-summary-and-hardened-prompt.v1",
            "source_run_id": source_run_id,
            "args": args_json_data,
            "state": state_json_data,
            "metadata": meta_clean,
            "domain_profile": result_data.get("domain_profile") or {},
            "upfront_evidence_manifest": upfront_manifest,
            "connectors_manifest": result_data.get("connectors_manifest") or {},
            "asset_inventory": result_data.get("asset_inventory") or {},
            "model_calls_summary": model_calls_summary,
        },
    }

    for shard_rel_path, shard_payload in debate_log_shards.items():
        companion_files[shard_rel_path] = shard_payload
    for md_rel_path, md_payload in debates_md_shards.items():
        companion_files[md_rel_path] = normalize_pmid_lists_in_markdown(md_payload)
    for mc_rel_path, mc_payload in model_call_shards.items():
        companion_files[mc_rel_path] = mc_payload

    sharded_companions = _auto_shard_oversized_companion_files(
        companion_files,
        source_run_id=source_run_id,
        max_bytes=WEBDAV_MAX_PUT_BYTES,
    )

    return sharded_companions


def build_seed_bundle_from_sciarchitect_run(
    run_dir_or_result: str | Path | Mapping[str, Any],
    *,
    indication: str | None = None,
    scientific_objective: str | None = None,
    max_hypotheses: int | None = None,
    stage_entry_point: str = "stage0_verification",
    resistance_context: str | None = None,
    modality_preference: str | None = None,
    excluded_modalities: list[str] | None = None,
    patient_population: str | None = None,
    proposed_work_orders: list[dict[str, Any]] | None = None,
    target_product_profile: dict[str, Any] | None = None,
    created_by: str = "surface:sciarchitect",
    schema: str = OASE_CAMPAIGN_SEED_V2_SCHEMA,
) -> dict[str, Any]:
    """Build a complete, zero-truncation, self-verifying OASE seed package from a SciArchitect tournament run."""
    loaded = _load_sciarchitect_run_artifacts(
        run_dir_or_result,
        indication=indication,
        scientific_objective=scientific_objective,
    )
    result_data = loaded["result_data"]
    p1 = loaded["p1"]
    audit = loaded["audit"]
    meta_block = loaded["meta_block"]
    indication = loaded["indication"]
    scientific_objective = loaded["scientific_objective"]
    source_run_id = loaded["source_run_id"]
    tournament_id = loaded["tournament_id"]
    now_iso = loaded["now_iso"]
    top_ideas = loaded["top_ideas"]
    report_md_disk = loaded["report_md_disk"]
    debates_md_disk = loaded["debates_md_disk"]
    post_manifest = loaded["post_manifest"]

    refs = _collect_targets_and_references(
        result_data, p1, post_manifest, top_ideas, indication
    )
    targets_manifest = refs["targets_manifest"]
    entity_summary = refs["entity_summary"]
    raw_references = refs["raw_references"]
    refs_by_pmid = refs["refs_by_pmid"]
    corpus_by_pmid = refs["corpus_by_pmid"]
    target_specific_pmids = refs["target_specific_pmids"]

    if max_hypotheses is None or int(max_hypotheses) <= 0:
        selected_ideas = list(top_ideas)
        cutoff_rejected_ideas: list[dict[str, Any]] = []
    else:
        selected_ideas = top_ideas[: max(1, int(max_hypotheses))]
        cutoff_rejected_ideas = top_ideas[max(1, int(max_hypotheses)) :]

    (
        all_ranked_ideas_complete,
        novelty_and_veracity_records,
        per_idea_citation_records,
    ) = _extract_complete_idea_records(top_ideas)

    extracted = _extract_selected_hypotheses_and_concepts(
        selected_ideas,
        indication=indication,
        modality_preference=modality_preference,
        stage_entry_point=stage_entry_point,
        result_data=result_data,
        meta_block=meta_block,
        targets_manifest=targets_manifest,
        refs_by_pmid=refs_by_pmid,
        corpus_by_pmid=corpus_by_pmid,
        target_specific_pmids=target_specific_pmids,
    )
    ranked_hypotheses = extracted["ranked_hypotheses"]
    concept_mapping = extracted["concept_mapping"]
    claim_map_entries = extracted["claim_map_entries"]
    clinical_screen_entries = extracted["clinical_screen_entries"]
    coscientist_hypotheses = extracted["coscientist_hypotheses"]

    gate_rejected_raw, rejected_list = _build_rejected_hypotheses_list(
        result_data, p1, selected_ideas, cutoff_rejected_ideas
    )
    full_report_markdown = str(
        report_md_disk
        or result_data.get("report_markdown")
        or p1.get("recommendation")
        or ""
    ).strip()
    rec_summary_meta = (
        meta_block.get("recommendation_summary") or p1.get("recommendation") or ""
    )
    rec_outcome_meta = meta_block.get("recommendation_outcome") or ""
    if isinstance(rec_summary_meta, dict):
        recommendation_text = json.dumps(rec_summary_meta, sort_keys=True)
    else:
        recommendation_text = str(rec_summary_meta or "").strip()

    recommendation_block = {
        "lead_hypothesis_ids": [h["id"] for h in ranked_hypotheses[:5]],
        "lead_source_idea_ids": [h["source_idea_id"] for h in ranked_hypotheses[:5]],
        "lead_concept_ids": [c["concept_id"] for c in concept_mapping[:5]],
        "recommendation_outcome": rec_outcome_meta,
        "recommendation_summary": rec_summary_meta,
        "pareto_champions": result_data.get("pareto_champions") or [],
        "top_pareto_exemplars": [
            {
                "id": p_ex.get("id"),
                "title": p_ex.get("title"),
                "target_gene": p_ex.get("target_gene") or p_ex.get("target"),
                "pareto_champion_role": p_ex.get("pareto_champion_role"),
                "pareto_rank": p_ex.get("pareto_rank"),
                "composite_score": p_ex.get("composite_score"),
                "tournament_elo": p_ex.get("tournament_elo"),
            }
            for p_ex in (result_data.get("top_pareto_exemplars") or [])
            if isinstance(p_ex, dict)
        ],
        "summary": recommendation_text
        or (
            f"All {len(ranked_hypotheses)} ranked tournament hypotheses ({len(concept_mapping)} deduplicated target-modality concepts) "
            f"and {len(rejected_list)} rejected hypotheses exported with zero truncation for Stage 0 verification."
        ),
    }

    corpus_refs_list = sorted(corpus_by_pmid.values(), key=lambda x: x["pmid"])
    seed_payload: dict[str, Any] = {
        "schema": schema,
        "version": CAMPAIGN_SEED_VERSION,
        "seed_mode": "sciarchitect",
        "created_at": now_iso,
        "created_by": created_by,
        "program_context": {
            "indication": indication,
            "scientific_objective": scientific_objective,
            "resistance_context": resistance_context,
            "modality_preference": modality_preference,
            "excluded_modalities": list(excluded_modalities or []),
            "patient_population": patient_population,
        },
        "ranked_hypotheses": ranked_hypotheses,
        "concept_mapping": concept_mapping,
        "corpus_references": corpus_refs_list,
        "recommendation": recommendation_block,
        "rejected_hypotheses": rejected_list,
        "proposed_work_orders": list(proposed_work_orders or []),
        "target_product_profile": dict(target_product_profile or {}),
        "stage_entry_point": stage_entry_point,
        "provenance": {
            "source_system": "sciarchitect",
            "source_run_id": source_run_id,
            "tournament_id": tournament_id,
            "export_timestamp": now_iso,
            "checksum_algorithm": CAMPAIGN_SEED_CHECKSUM_ALGORITHM,
        },
    }
    version = _installed_distribution_version("sciarchitect")
    if version:
        seed_payload["provenance"]["source_version"] = f"sciarchitect {version}"

    _enforce_seed_size_budget(seed_payload, rejected_list)
    validated_seed = validate_campaign_seed(
        seed_payload, expected_seed_mode="sciarchitect"
    )
    shards = _build_tournament_and_telemetry_shards(
        result_data, p1, audit, meta_block, debates_md_disk, source_run_id
    )
    sharded_companions = _assemble_bundle_companion_files(
        result_data=result_data,
        meta_block=meta_block,
        source_run_id=source_run_id,
        tournament_id=tournament_id,
        now_iso=now_iso,
        indication=indication,
        scientific_objective=scientific_objective,
        ranked_hypotheses=ranked_hypotheses,
        concept_mapping=concept_mapping,
        coscientist_hypotheses=coscientist_hypotheses,
        all_ranked_ideas_complete=all_ranked_ideas_complete,
        novelty_and_veracity_records=novelty_and_veracity_records,
        per_idea_citation_records=per_idea_citation_records,
        claim_map_entries=claim_map_entries,
        clinical_screen_entries=clinical_screen_entries,
        gate_rejected_raw=gate_rejected_raw,
        cutoff_rejected_ideas=cutoff_rejected_ideas,
        rejected_list=rejected_list,
        raw_references=raw_references,
        corpus_refs_list=corpus_refs_list,
        full_report_markdown=full_report_markdown,
        recommendation_text=recommendation_text,
        recommendation_block=recommendation_block,
        post_manifest=post_manifest,
        entity_summary=entity_summary,
        upfront_manifest=loaded["upfront_manifest"],
        args_json_data=loaded["args_json_data"],
        state_json_data=loaded["state_json_data"],
        shards=shards,
    )
    return {
        "campaign_seed": validated_seed,
        "companion_files": sharded_companions,
        "source_run_id": source_run_id,
    }
