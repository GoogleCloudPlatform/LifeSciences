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

"""Pure HMMER execution, Stockholm-to-A3M conversion, and OF3 template bundling helpers.

Contains zero GCS or Cloud Batch SDK dependencies. Maintains Python 3.11-3.14
runtime compatibility.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger(__name__)

MAX_COMBINED_A3M_SEQS = 16384

_PDB_SEQRES_ID_RE = re.compile(r"^([0-9][A-Za-z0-9]{3})_[A-Za-z0-9]+\b")
_PDB_ID_RE = re.compile(r"^[0-9A-Za-z]{4}$")

__all__ = [
    "MAX_COMBINED_A3M_SEQS",
    "build_combined_a3m",
    "build_jackhmmer_cmd",
    "build_nhmmer_cmd",
    "build_templates_tar",
    "extract_matched_pdb_ids",
    "resolve_hmmer_cpus",
    "run_hmmer_parallel",
    "sto_to_a3m_rows",
]


def build_jackhmmer_cmd(
    query_fasta: str,
    db_path: str,
    output_sto: str,
    *,
    e_value: str | None = None,
) -> list[str]:
    """Build a standardized tuned ``jackhmmer`` CLI command template with ``{CPU}`` placeholder."""
    cmd = ["jackhmmer", "--noali", "-o", os.devnull, "-N", "1", "--cpu", "{CPU}"]
    if e_value is not None:
        cmd.extend(["-E", e_value, "--incE", e_value])
    cmd.extend(["-A", output_sto, query_fasta, db_path])
    return cmd


def build_nhmmer_cmd(query_fasta: str, db_path: str, output_sto: str) -> list[str]:
    """Build a standardized tuned ``nhmmer`` CLI command template with ``{CPU}`` placeholder."""
    return [
        "nhmmer",
        "--noali",
        "-o",
        os.devnull,
        "--cpu",
        "{CPU}",
        "-A",
        output_sto,
        query_fasta,
        db_path,
    ]


def resolve_hmmer_cpus(
    jobs: list[tuple[str, list[str], float]],
    total_cpus: int | None = None,
) -> list[int]:
    """Allocate vCPUs across HMMER jobs proportional to database size.

    - Jobs are ordered largest-first and executed with ``max_workers=min(2, len(jobs))``.
    - A single job receives all ``total_cpus``; >= 2 jobs split ``total_cpus`` across
      ``jobs[:2]`` proportional to actual file size when both files >= 1 MiB, else
      nominal weights (``mgnify=2.0``, ``uniref90=1.0``, ``pdb_seqres=1.0``;
      ``rnacentral=7.0``, ``rfam=1.0``), guaranteeing ``>= 1`` vCPU each and
      ``cpu0 + cpu1 == total_cpus``. Trailing jobs inherit ``min(cpu0, cpu1)``.
    """
    if not jobs:
        return []
    cpus = total_cpus if total_cpus is not None else (os.cpu_count() or 8)
    if len(jobs) == 1:
        return [max(1, cpus)]
    if cpus <= 1:
        return [1] * len(jobs)

    min_real_db_bytes = 1_048_576  # 1 MiB threshold vs tiny unit-test stubs
    try:
        sizes = [os.path.getsize(cmd[-1]) for _, cmd, _ in jobs[:2]]
    except OSError:
        sizes = [0, 0]

    if sizes[0] >= min_real_db_bytes and sizes[1] >= min_real_db_bytes:
        w0, w1 = float(sizes[0]), float(sizes[1])
    else:
        w0 = max(0.01, float(jobs[0][2]))
        w1 = max(0.01, float(jobs[1][2]))

    cpu0 = round(cpus * w0 / (w0 + w1))
    cpu0 = max(1, min(cpus - 1, cpu0))
    cpu1 = cpus - cpu0
    trailing_cpus = min(cpu0, cpu1)
    return [cpu0, cpu1] + [trailing_cpus] * (len(jobs) - 2)


def run_hmmer_parallel(
    jobs: list[tuple[str, list[str], float]],
    total_cpus: int | None = None,
    *,
    progress_callback: Callable[[str, str], None] | None = None,
) -> None:
    """Run independent HMMER searches concurrently with DB-size-weighted CPU splitting."""
    if not jobs:
        return
    max_workers = min(2, len(jobs))
    alloc_cpus = resolve_hmmer_cpus(jobs, total_cpus=total_cpus)

    def _exec(job: tuple[str, list[str], float], job_cpus: int) -> None:
        label, cmd_template, _ = job
        cpu_str = str(job_cpus)
        cmd = [cpu_str if arg == "{CPU}" else arg for arg in cmd_template]
        logger.info("Running %s (--cpu %s)", label, cpu_str)
        if progress_callback is not None:
            progress_callback("hmmer_start", f"Starting {label} (--cpu {cpu_str})")
        job_t0 = time.time()
        subprocess.run(cmd, check=True)
        elapsed = time.time() - job_t0
        logger.info("Completed %s (--cpu %s) in %.1fs", label, cpu_str, elapsed)
        if progress_callback is not None:
            progress_callback(
                "hmmer_done", f"Completed {label} (--cpu {cpu_str}) in {elapsed:.1f}s"
            )

    if max_workers == 1:
        _exec(jobs[0], alloc_cpus[0])
        return

    failed = threading.Event()

    def _exec_checked(job: tuple[str, list[str], float], job_cpus: int) -> None:
        if failed.is_set():
            return
        try:
            _exec(job, job_cpus)
        except BaseException:
            failed.set()
            raise

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(_exec_checked, job, job_cpus)
            for job, job_cpus in zip(jobs, alloc_cpus, strict=True)
        ]
        try:
            for fut in as_completed(futures):
                fut.result()
        except BaseException:
            failed.set()
            for fut in futures:
                fut.cancel()
            raise


def sto_to_a3m_rows(sto_path: str, expected_len: int) -> Iterator[tuple[str, str]]:
    """Yield validated A3M ``(header, seq)`` rows lazily from a Jackhmmer Stockholm file.

    - Tracks ``#=GC RF`` (or query row fallback) match columns (``c not in ('.', '-')``).
    - Validates ``sum(is_match) == expected_len`` (returns immediately on mismatch).
    - Skips query row (``idx == 0``) and rows with length != ``len(is_match)``.
    - Converts match columns to uppercase / ``'-'`` and insertion columns to lowercase
      non-gap characters.
    """
    seqs: dict[str, list[str]] = {}
    order: list[str] = []
    rf_chunks: list[str] = []
    with open(sto_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip()
            if not line or line == "//":
                continue
            if line.startswith("#=GC RF"):
                parts = line.split()
                if len(parts) >= 3:
                    rf_chunks.append(parts[2])
                continue
            if line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                name, seq = parts
                if name not in seqs:
                    seqs[name] = []
                    order.append(name)
                seqs[name].append(seq)

    if not order:
        return

    rf_str = "".join(rf_chunks)
    col_ref = rf_str if rf_str else "".join(seqs[order[0]])
    is_match = tuple(c not in (".", "-") for c in col_ref)
    if sum(is_match) != expected_len:
        return

    for idx, name in enumerate(order):
        if idx == 0:
            continue
        full_seq = "".join(seqs[name])
        if len(full_seq) != len(is_match):
            continue
        a3m_chars: list[str] = []
        for match_col, c in zip(is_match, full_seq):
            if match_col:
                a3m_chars.append("-" if c in ("-", ".") else c.upper())
            elif c not in ("-", "."):
                a3m_chars.append(c.lower())
        yield name, "".join(a3m_chars)


def build_combined_a3m(
    uniref90_sto: str,
    mgnify_sto: str,
    output_a3m_path: str,
    seq_hash: str,
    sequence: str,
    *,
    max_seqs: int = MAX_COMBINED_A3M_SEQS,
) -> tuple[int, int, int]:
    """Build deduplicated, match-length-validated ``combined.a3m``.

    - Writes deterministic ``>protein_{seq_hash}\\n{sequence.upper()}\\n`` query header first.
    - Appends UniRef90 hits before MGnify hits, deduplicating by aligned sequence string,
      capped at ``max_seqs`` (default ``MAX_COMBINED_A3M_SEQS = 16384``).
    - Returns ``(total_unique_seqs, uniref90_added, mgnify_added)``.
    """
    query_seq = sequence.strip().upper()
    seen_seqs = {query_seq}
    uniref_added = 0
    mgnify_added = 0

    parent = os.path.dirname(os.path.abspath(output_a3m_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    with open(output_a3m_path, "w", encoding="utf-8") as fout:
        fout.write(f">protein_{seq_hash}\n{query_seq}\n")
        if len(seen_seqs) < max_seqs and uniref90_sto and os.path.isfile(uniref90_sto):
            for hdr, a3m_seq in sto_to_a3m_rows(uniref90_sto, len(query_seq)):
                if a3m_seq in seen_seqs:
                    continue
                seen_seqs.add(a3m_seq)
                fout.write(f">{hdr}\n{a3m_seq}\n")
                uniref_added += 1
                if len(seen_seqs) >= max_seqs:
                    break
        if len(seen_seqs) < max_seqs and mgnify_sto and os.path.isfile(mgnify_sto):
            for hdr, a3m_seq in sto_to_a3m_rows(mgnify_sto, len(query_seq)):
                if a3m_seq in seen_seqs:
                    continue
                seen_seqs.add(a3m_seq)
                fout.write(f">{hdr}\n{a3m_seq}\n")
                mgnify_added += 1
                if len(seen_seqs) >= max_seqs:
                    break

    return len(seen_seqs), uniref_added, mgnify_added


def extract_matched_pdb_ids(sto_path: str, max_templates: int | None = 500) -> list[str]:
    """Parse unique lowercase 4-char PDB IDs from a ``pdb_seqres`` Stockholm alignment."""
    if max_templates is not None and max_templates <= 0:
        return []
    if not sto_path or not os.path.isfile(sto_path):
        return []

    pdb_ids: list[str] = []
    seen: set[str] = set()
    with open(sto_path, encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line == "//" or line.startswith("#"):
                continue
            match = _PDB_SEQRES_ID_RE.match(line)
            if not match:
                continue
            pdb_id = match.group(1).lower()
            if pdb_id not in seen:
                seen.add(pdb_id)
                pdb_ids.append(pdb_id)
                if max_templates is not None and len(pdb_ids) >= max_templates:
                    break
    return pdb_ids


def build_templates_tar(
    pdb_ids: list[str],
    mmcif_dir: str,
    output_tar_path: str,
    *,
    allowed_root: str | None = None,
) -> tuple[int, list[str]]:
    """Bundle matched ``{pdb_id}.cif`` files from ``mmcif_dir`` into an uncompressed tar archive.

    Checks both ``{pdb_id.lower()}.cif`` and ``{pdb_id.upper()}.cif``; archives as flat
    ``{pdb_id.lower()}.cif``. Verifies symlink targets remain strictly inside
    ``allowed_root`` (defaults to ``mmcif_dir``) before dereferencing.
    """
    parent = os.path.dirname(os.path.abspath(output_tar_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    real_root = os.path.realpath(allowed_root or mmcif_dir)
    if real_root == "/":
        raise ValueError(f"allowed_root for template bundling cannot be '/': {allowed_root!r}")

    bundled_pdb_ids: list[str] = []
    seen: set[str] = set()

    with tarfile.open(output_tar_path, "w", dereference=True) as tf:
        for raw_id in pdb_ids:
            pid = raw_id.strip().lower()
            if not _PDB_ID_RE.fullmatch(pid):
                logger.warning("Skipping invalid PDB ID %r during template bundling.", raw_id)
                continue
            if pid in seen:
                continue
            seen.add(pid)

            lower_path = os.path.join(mmcif_dir, f"{pid}.cif")
            upper_path = os.path.join(mmcif_dir, f"{pid.upper()}.cif")
            src_path: str | None = None
            if os.path.isfile(lower_path):
                src_path = lower_path
            elif os.path.isfile(upper_path):
                src_path = upper_path

            if src_path is None:
                logger.warning("Matched template CIF not found for PDB ID %s in %s", pid, mmcif_dir)
                continue

            real_src = os.path.realpath(src_path)
            try:
                is_contained = (
                    os.path.commonpath([real_root, real_src]) == real_root
                    and real_src != real_root
                    and os.path.isfile(real_src)
                )
            except ValueError:
                is_contained = False
            if not is_contained:
                logger.warning(
                    "Skipping template CIF symlink escaping allowed root %s: %s -> %s",
                    real_root,
                    src_path,
                    real_src,
                )
                continue

            tf.add(real_src, arcname=f"{pid}.cif")
            bundled_pdb_ids.append(pid)

    return len(bundled_pdb_ids), bundled_pdb_ids
