"""Execute and stage the three additional pinned post-LGZ refinement engines.

The outer runner owns locking, independent branch failure handling and publication.
This module executes one native tool, validates native trace/FASTA agreement, and
builds a genuinely refined sourced Final Path. No scheduler jobs are submitted.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import uuid
import time
from datetime import datetime, timezone

try:
    from project_minimap import project_policy
    from refinement_reads import shared_cache
    from refinement_presets import effective as effective_degap
    from refinement_read_subtraction import prepare_read_subtraction_for_conversions, resolve_workspace_telomere_motif
    from runtime_verification import fast_digest
    from workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from post_lgz_degap import IndexedFasta, atomic_json, digest, stat_key
    from refinement_tools import load_lock, validate_runtime, fingerprint, source_location, ToolError, verify_directory_links, equivalent_tool_runtime_sha256s
    from refinement_recipes import Invocation, make_invocation, prepare_native_reads, select_reads, materialize_native_driver
    from refinement_sources import FastaCatalog
    from refinement_publication import verify_baseline, prepare_publication
    from refinement_path import BLOCK, PathError
    from refinement_degap import materialize_patches, stage_degap
    from refinement_admission import filter_tandem_repeat_collapses
    from refinement_native_trace import retained, verify_trace, normalized_edits, CLOSED_GAP_POLICY, closed_gap_edits, filter_unanchored_lr_edits, TraceError
    from refinement_native_formats import (
        CandidateStore,
        parse_tgs,
        parse_quartet,
        parse_lr_rows,
        apply_lr_round,
        plan_tgs_windows,
        project_tgs_window_traces,
        plan_lr_windows,
        project_lr_window_traces,
    )
    from refinement_native_checkpoint import execute as execute_native, quartet_empty_outcome
except ModuleNotFoundError:
    from .project_minimap import project_policy
    from .refinement_reads import shared_cache
    from .refinement_presets import effective as effective_degap
    from .refinement_read_subtraction import prepare_read_subtraction_for_conversions, resolve_workspace_telomere_motif
    from .runtime_verification import fast_digest
    from .workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from .post_lgz_degap import IndexedFasta, atomic_json, digest, stat_key
    from .refinement_tools import load_lock, validate_runtime, fingerprint, source_location, ToolError, verify_directory_links, equivalent_tool_runtime_sha256s
    from .refinement_recipes import Invocation, make_invocation, prepare_native_reads, select_reads, materialize_native_driver
    from .refinement_sources import FastaCatalog
    from .refinement_publication import verify_baseline, prepare_publication
    from .refinement_path import BLOCK, PathError
    from .refinement_degap import materialize_patches, stage_degap
    from .refinement_admission import filter_tandem_repeat_collapses
    from .refinement_native_trace import retained, verify_trace, normalized_edits, CLOSED_GAP_POLICY, closed_gap_edits, filter_unanchored_lr_edits, TraceError
    from .refinement_native_formats import (
        CandidateStore,
        parse_tgs,
        parse_quartet,
        parse_lr_rows,
        apply_lr_round,
        plan_tgs_windows,
        project_tgs_window_traces,
        plan_lr_windows,
        project_lr_window_traces,
    )
    from .refinement_native_checkpoint import execute as execute_native, quartet_empty_outcome


TGS_READ_SUBTRACTION_MIN_CHR_BP = 200_000
ENV_LR_WINDOW_READ_PREFILTER = "CGAT_LR_WINDOW_READ_PREFILTER"
LR_WINDOW_PREFILTER_MIN_READ_BYTES = 16 * 1024 * 1024
ENV_LR_WINDOW_PREFILTER_MIN_BYTES = "CGAT_LR_WINDOW_PREFILTER_MIN_BYTES"
LR_WINDOW_PREFILTER_MAX_KEEP_RATIO = 0.65
_LR_PREFILTER_DISABLED_VALUES = frozenset({"0", "off", "false", "no"})
_LR_PREFILTER_STDERR_LIMIT = 4096


ADAPTER_FILES = ("refinement_native.py", "refinement_native_formats.py", "refinement_native_trace.py",
                 "refinement_admission.py", "refinement_presets.py", "refinement_read_subtraction.py",
                 "refinement_path.py", "refinement_sources.py", "refinement_publication.py",
                 "refinement_degap.py", "refinement_recipes.py", "refinement_reads.py", "refinement_tools.py", "refinement_native_checkpoint.py",
                 "refinement_native_units.py", "refinement_native_runner.py", "refinement_degap_units.py", "refinement_tgs_units.py", "refinement_lr_units.py")

class NamedGenome:
    def __init__(self, index, original_to_native):
        if set(index.records) != set(original_to_native.values()):
            raise TraceError("native assembly has missing or unexpected chromosome identities")
        self.index, self.names = index, original_to_native
        self.records = {original: index.records[native] for original, native in original_to_native.items()}

    def fetch(self, name, start, end):
        return self.index.fetch(self.names[name], start, end)

    def blocks(self, name, start, end):
        yield from self.index.blocks(self.names[name], start, end)


class WindowedResultGenome:
    """Composite full-chromosome genome backed by baseline spans and verified native window outputs."""
    def __init__(self, baseline, window_index, composite_spans):
        if set(baseline.records) != set(composite_spans):
            raise TraceError("windowed native result does not cover every baseline chromosome")
        self.baseline = baseline
        self.window_index = window_index
        self.spans = composite_spans
        self.records = {}
        self._ends = {}
        for chrom, spans in composite_spans.items():
            if not spans:
                raise TraceError(f"empty composite spans for chromosome {chrom}")
            cursor = 0
            ends = []
            for kind, src_name, src_start, src_end, out_start, out_end in spans:
                if kind not in ("baseline", "window") or out_start != cursor or out_end <= out_start or (out_end - out_start) != (src_end - src_start):
                    raise TraceError(f"noncontiguous composite span on {chrom}")
                cursor = out_end
                ends.append(out_end)
            self.records[chrom] = (cursor,)
            self._ends[chrom] = ends

    def fetch(self, name, start, end):
        length = self.records[name][0]
        if not 0 <= start <= end <= length or end - start > BLOCK:
            raise TraceError("invalid or unbounded windowed genome slice")
        if start == end:
            return b""
        spans = self.spans[name]
        idx = bisect_right(self._ends[name], start)
        chunks = []
        while idx < len(spans):
            kind, src_name, src_start, _, out_start, out_end = spans[idx]
            if out_start >= end:
                break
            a, b = max(start, out_start), min(end, out_end)
            if a < b:
                offset = a - out_start
                count = b - a
                if kind == "baseline":
                    chunks.append(self.baseline.fetch(src_name, src_start + offset, src_start + offset + count))
                else:
                    chunks.append(self.window_index.fetch(src_name, src_start + offset, src_start + offset + count))
            idx += 1
        data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        if len(data) != end - start:
            raise TraceError(f"windowed genome slice length mismatch on {name}:{start}-{end}")
        return data

    def blocks(self, name, start, end):
        for offset in range(start, end, BLOCK):
            yield self.fetch(name, offset, min(end, offset + BLOCK))

    def locate_window(self, name, begin, end):
        length = self.records[name][0]
        if not 0 <= begin < end <= length:
            raise TraceError(f"windowed edit exceeds composite chromosome {name}")
        spans = self.spans[name]
        idx = bisect_right(self._ends[name], begin)
        if idx >= len(spans):
            raise TraceError(f"windowed edit has no backing span on {name}")
        kind, src_name, src_start, _, out_start, out_end = spans[idx]
        if kind != "window" or not (out_start <= begin < end <= out_end):
            raise TraceError(f"windowed native edit crosses window boundary on {name}:{begin}-{end}")
        return src_name, src_start + (begin - out_start), src_start + (end - out_start)


def write_window_baseline(baseline, window_plan, input_directory):
    path = input_directory / "baseline.fa"
    with path.open("xb") as stream:
        for window in window_plan["windows"]:
            stream.write(b">" + window["native_name"].encode("ascii") + b"\n")
            for block in baseline.blocks(window["chromosome"], window["start"], window["end"]):
                stream.write(block.upper())
            stream.write(b"\n")
    return path


write_tgs_window_baseline = write_window_baseline


def rebind_windowed_edits(edits, result_genome: WindowedResultGenome, native_dataset: str, *, tool: str = "tgsgapcloser") -> list:
    window_key = "lr_window" if tool == "lrgapcloser" else "tgs_window"
    interval_key = "lr_window_native_interval" if tool == "lrgapcloser" else "tgs_window_native_interval"
    rebound = []
    for edit in edits:
        if edit.replacement is None:
            rebound.append(edit)
            continue
        begin, end = edit.replacement["start"] - 1, edit.replacement["end"]
        wname, local_start, local_end = result_genome.locate_window(edit.chromosome, begin, end)
        for comp_block, win_block in zip(
            result_genome.blocks(edit.chromosome, begin, end),
            result_genome.window_index.blocks(wname, local_start, local_end),
        ):
            if comp_block.upper() != win_block.upper():
                raise TraceError(f"windowed native edit sequence disagrees with native window {wname}")
        replacement = {
            "dataset": native_dataset,
            "contig": wname,
            "start": local_start + 1,
            "end": local_end,
            "orientation": "+",
        }
        evidence = {
            **edit.evidence,
            window_key: wname,
            interval_key: [local_start, local_end],
        }
        rebound.append(replace(edit, replacement=replacement, evidence=evidence))
    return rebound


def _windowed_native_summary(baseline_payload: dict, window_plan: dict, result_genome: WindowedResultGenome,
                             window_native_assembly: dict) -> dict:
    for window in window_plan["windows"]:
        wname = window["native_name"]
        sealed = window_native_assembly.get(wname)
        if not isinstance(sealed, dict) or sealed.get("length") != result_genome.window_index.records[wname][0]:
            raise TraceError(f"windowed native assembly summary mismatch for {wname}")
    baseline_by_chr = {row["chr"]: row for row in baseline_payload["chromosomes"]}
    skipped = set(window_plan.get("skipped_chromosomes") or ())
    summary = {}
    for chrom, (length, *_) in result_genome.records.items():
        if chrom in skipped:
            row = baseline_by_chr[chrom]
            if row["q4_length"] != length:
                raise TraceError(f"skipped chromosome length mismatch: {chrom}")
            summary[chrom] = {"length": length, "sha256": row["q4_sha256"], "n_bases": 0}
            continue
        sha, n = hashlib.sha256(), 0
        for block in result_genome.blocks(chrom, 0, length):
            block = block.upper()
            sha.update(block)
            n += block.count(b"N")
        summary[chrom] = {"length": length, "sha256": sha.hexdigest(), "n_bases": n}
    return summary


def _prepare_tgs_read_subtraction(root, baseline, baseline_path, prepared, selection, gaps, threads):
    conversions = prepared.get("conversions") or {}
    if not conversions:
        return {}
    degap_params = effective_degap(root)
    sub_mode = degap_params.get("read_subtraction", "auto")
    if sub_mode not in ("shadow", "auto"):
        return {}
    mode_key = selection["mode"]
    conv = conversions.get(mode_key)
    has_existing_sub = conv is not None and (Path(conv["fasta"]).parent / "subtracted").is_dir()
    has_subtractable_chr = any(row[0] > TGS_READ_SUBTRACTION_MIN_CHR_BP for row in baseline.records.values())
    if not (has_subtractable_chr or has_existing_sub):
        return {}
    motif = resolve_workspace_telomere_motif(root)
    baseline_bp = sum(row[0] for row in baseline.records.values()) or None
    return prepare_read_subtraction_for_conversions(
        conversions,
        baseline_path,
        mode=sub_mode,
        threads=threads,
        policy=project_policy(root),
        motif=motif,
        edge=degap_params.get("edge", 500),
        allow_step3_reuse=False,
        target_count=len(gaps),
        baseline_bp=baseline_bp,
    )


def _lr_prefilter_min_bytes() -> int:
    raw = os.environ.get(ENV_LR_WINDOW_PREFILTER_MIN_BYTES)
    if raw is None or not raw.strip():
        return LR_WINDOW_PREFILTER_MIN_READ_BYTES
    text = raw.strip()
    if not text.isascii() or not text.isdecimal():
        raise ToolError(f"{ENV_LR_WINDOW_PREFILTER_MIN_BYTES} must be a non-negative integer")
    return int(text)


def _find_prefilter_minimap2() -> str | None:
    prefix_bin = Path(sys.prefix) / "bin/minimap2"
    if prefix_bin.is_file() and os.access(prefix_bin, os.X_OK):
        return str(prefix_bin)
    found = shutil.which("minimap2")
    if found and Path(found).is_file() and os.access(found, os.X_OK):
        return found
    return None


def _link_or_copy2_atomic(source: Path, destination: Path) -> None:
    nonce = f"{os.getpid()}.{uuid.uuid4().hex}"
    tmp = destination.parent / f".{destination.name}.{nonce}.tmp"
    try:
        try:
            os.link(source, tmp)
        except OSError:
            shutil.copy2(source, tmp)
        os.replace(tmp, destination)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _reuse_prior_lr_prefilter(input_directory: Path, expected_fields: dict) -> dict | None:
    """Reuse a verified sibling attempt's LR prefiltered reads without re-running minimap2."""
    if not re.fullmatch(r"[0-9a-f]{32}", input_directory.name):
        return None
    inputs_parent = input_directory.parent
    if inputs_parent.is_symlink() or not inputs_parent.is_dir():
        return None
    jobs_parent = inputs_parent.parent / "02_jobs"
    candidates = []
    try:
        siblings = sorted(inputs_parent.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for prior_dir in siblings:
        if prior_dir.name == input_directory.name or not re.fullmatch(r"[0-9a-f]{32}", prior_dir.name):
            continue
        if prior_dir.is_symlink() or not prior_dir.is_dir():
            continue
        prior_receipt = prior_dir / "lr_window_prefilter.json"
        if prior_receipt.is_symlink() or not prior_receipt.is_file():
            continue
        has_completion = (jobs_parent / prior_dir.name / "native_complete.json").is_file()
        candidates.append((0 if has_completion else 1, prior_dir.name, has_completion, prior_dir))
    candidates.sort()
    max_keep_ratio = expected_fields["max_keep_ratio"]
    for _, prior_run_id, has_completion, prior_dir in candidates:
        prior_receipt = prior_dir / "lr_window_prefilter.json"
        prior_fa = prior_dir / "lr_prefiltered_reads.fa"
        prior_fai = prior_dir / "lr_prefiltered_reads.fa.fai"
        try:
            if prior_fa.is_symlink() or not prior_fa.is_file() or prior_fai.is_symlink():
                continue
            raw_receipt = prior_receipt.read_bytes()
            prior_meta = json.loads(raw_receipt)
            if not isinstance(prior_meta, dict):
                continue
            if any(prior_meta.get(key) != value for key, value in expected_fields.items()):
                continue
            total_reads = prior_meta.get("total_reads")
            kept_reads = prior_meta.get("kept_reads")
            kept_bp = prior_meta.get("kept_bp")
            if (type(total_reads) is not int or type(kept_reads) is not int or type(kept_bp) is not int
                    or kept_reads <= 0 or kept_reads >= total_reads
                    or (kept_reads / total_reads) > max_keep_ratio or kept_bp < 0):
                continue
            expected_out_sha = prior_meta.get("output_sha256")
            if not isinstance(expected_out_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_out_sha):
                continue
            fa_fast = fast_digest(prior_fa)
            matched_fast = fa_fast == expected_out_sha
            matched_exact = False
            if not matched_fast:
                if digest(prior_fa) != expected_out_sha:
                    continue
                matched_exact = True
            expected_fai_sha = prior_meta.get("output_fai_sha256")
            if expected_fai_sha is not None:
                if (not isinstance(expected_fai_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_fai_sha)
                        or not prior_fai.is_file() or digest(prior_fai) != expected_fai_sha):
                    continue
            output_fasta = input_directory / "lr_prefiltered_reads.fa"
            output_fai = input_directory / "lr_prefiltered_reads.fa.fai"
            receipt_path = input_directory / "lr_window_prefilter.json"
            _link_or_copy2_atomic(prior_fa, output_fasta)
            if prior_fai.is_file():
                _link_or_copy2_atomic(prior_fai, output_fai)
            is_new_format = prior_meta.get("output_fasta") == "@01_inputs/lr_prefiltered_reads.fa"
            if is_new_format or has_completion:
                if not matched_exact and fast_digest(output_fasta) != expected_out_sha:
                    output_fasta.unlink(missing_ok=True)
                    output_fai.unlink(missing_ok=True)
                    continue
                nonce = f"{os.getpid()}.{uuid.uuid4().hex}"
                tmp_receipt = input_directory / f".lr_window_prefilter.{nonce}.tmp"
                try:
                    tmp_receipt.write_bytes(raw_receipt)
                    os.replace(tmp_receipt, receipt_path)
                except BaseException:
                    tmp_receipt.unlink(missing_ok=True)
                    raise
                receipt = prior_meta
            else:
                exact_fa_sha = expected_out_sha if matched_exact else digest(output_fasta)
                exact_fai_sha = digest(output_fai) if output_fai.is_file() else None
                receipt = {
                    **expected_fields,
                    "output_fasta": "@01_inputs/lr_prefiltered_reads.fa",
                    "output_sha256": exact_fa_sha,
                    **({"output_fai_sha256": exact_fai_sha} if exact_fai_sha is not None else {}),
                    "total_reads": total_reads,
                    "kept_reads": kept_reads,
                    "kept_bp": kept_bp,
                }
                atomic_json(receipt_path, receipt)
            print(
                f"[LR PREFILTER] reused from run={prior_run_id} mode={expected_fields['mode']} "
                f"kept={kept_reads}/{total_reads} reads ({kept_bp / 1e6:.1f} Mb) -> {output_fasta.name}",
                flush=True,
            )
            return {
                **receipt,
                "output_fasta": str(output_fasta),
                "receipt_path": str(receipt_path),
                "reused_from_run_id": prior_run_id,
            }
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _prefilter_lr_window_reads(
    actual_input: Path,
    source_fasta: Path,
    mode: str,
    input_directory: Path,
    threads: int,
) -> dict | None:
    """Stream minimap2 against the gap-window baseline and extract all reads with any alignment hit."""
    raw_enabled = os.environ.get(ENV_LR_WINDOW_READ_PREFILTER)
    if raw_enabled is not None and raw_enabled.strip().lower() in _LR_PREFILTER_DISABLED_VALUES:
        return None
    min_bytes = _lr_prefilter_min_bytes()
    if not source_fasta.is_file() or source_fasta.stat().st_size < min_bytes:
        return None
    if mode == "hifi":
        preset = "map-hifi"
        base_min_nmatch = 1000
        short_qlen_frac = 0.40
        short_min_floor = 200
        min_match_ratio = 0.70
    elif mode == "ont":
        preset = "map-ont"
        base_min_nmatch = 500
        short_qlen_frac = 0.25
        short_min_floor = 150
        min_match_ratio = 0.35
    else:
        return None

    minimap2_extra = ["-m", "300", "-f", "0.005"]
    window_baseline_sha256 = digest(actual_input)
    source_sha256 = fast_digest(source_fasta)
    expected_fields = {
        "schema": "cgat.lr-window-read-prefilter",
        "schema_version": 1,
        "mode": mode,
        "preset": preset,
        "minimap2_flags": list(minimap2_extra),
        "min_nmatch": base_min_nmatch,
        "min_match_ratio": min_match_ratio,
        "max_keep_ratio": LR_WINDOW_PREFILTER_MAX_KEEP_RATIO,
        "window_baseline_sha256": window_baseline_sha256,
        "source_fasta": str(source_fasta),
        "source_sha256": source_sha256,
    }
    reused = _reuse_prior_lr_prefilter(input_directory, expected_fields)
    if reused is not None:
        return reused

    minimap2_bin = _find_prefilter_minimap2()
    if minimap2_bin is None:
        return None

    cmd = [
        minimap2_bin,
        "-x",
        preset,
        "-t",
        str(max(1, threads)),
        "--secondary=no",
        *minimap2_extra,
        str(actual_input),
        str(source_fasta),
    ]
    matched_ids: set[bytes] = set()
    stderr_tail = bytearray()

    def _drain_stderr(stream):
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if len(chunk) >= _LR_PREFILTER_STDERR_LIMIT:
                    stderr_tail[:] = chunk[-_LR_PREFILTER_STDERR_LIMIT:]
                else:
                    stderr_tail.extend(chunk)
                    excess = len(stderr_tail) - _LR_PREFILTER_STDERR_LIMIT
                    if excess > 0:
                        del stderr_tail[:excess]
        finally:
            stream.close()

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    stderr_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
    stderr_thread.start()
    try:
        try:
            for line in proc.stdout:
                stripped = line.rstrip(b"\r\n")
                if not stripped:
                    continue
                cols = stripped.split(b"\t")
                if len(cols) < 11:
                    continue
                qname = cols[0]
                if not qname:
                    continue
                try:
                    qlen = int(cols[1])
                    nmatch = int(cols[9])
                    alen = int(cols[10])
                except ValueError:
                    continue
                if alen <= 0:
                    continue
                req_nmatch = min(base_min_nmatch, max(short_min_floor, int(short_qlen_frac * qlen)))
                if nmatch >= req_nmatch and (nmatch / alen) >= min_match_ratio:
                    matched_ids.add(qname)
        finally:
            proc.stdout.close()
        returncode = proc.wait()
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        stderr_thread.join(timeout=5.0)
        raise
    stderr_thread.join()

    if returncode != 0:
        detail = stderr_tail.decode("utf-8", errors="replace").strip()
        raise ToolError(f"LR window read prefilter minimap2 failed (rc={returncode}): {detail}")

    if not matched_ids:
        print("[LR PREFILTER] 0 reads matched window baseline; falling back to unprefiltered reads", flush=True)
        return None

    output_fasta = input_directory / "lr_prefiltered_reads.fa"
    output_fai = input_directory / "lr_prefiltered_reads.fa.fai"
    nonce = f"{os.getpid()}.{uuid.uuid4().hex}"
    tmp_fasta = input_directory / f".lr_prefiltered_reads.{nonce}.tmp"
    tmp_fai = input_directory / f".lr_prefiltered_reads.fai.{nonce}.tmp"

    total_reads = 0
    kept_reads = 0
    kept_bp = 0
    keep = False
    written_bytes = 0
    fai_valid = True
    rec_name: bytes | None = None
    rec_offset = 0
    rec_len = 0
    rec_bases = 0
    rec_width = 0
    rec_saw_short = False
    fasta_hasher = hashlib.sha256()
    fai_hasher = hashlib.sha256()

    def _flush_fai_record(fai_stream):
        nonlocal fai_valid
        if rec_name is None:
            return
        if rec_len <= 0 or rec_bases <= 0 or rec_width < rec_bases:
            fai_valid = False
            return
        if fai_valid:
            try:
                name_str = rec_name.decode("utf-8")
            except UnicodeDecodeError:
                fai_valid = False
                return
            fai_line = f"{name_str}\t{rec_len}\t{rec_offset}\t{rec_bases}\t{rec_width}\n"
            fai_stream.write(fai_line)
            fai_hasher.update(fai_line.encode("utf-8"))

    try:
        with source_fasta.open("rb") as src, tmp_fasta.open("wb") as fa_out, tmp_fai.open(
            "w", encoding="utf-8", newline="\n"
        ) as fai_out:
            for line in src:
                if line.startswith(b">"):
                    if keep:
                        _flush_fai_record(fai_out)
                    total_reads += 1
                    parts = line[1:].split(None, 1)
                    rid = parts[0] if parts else b""
                    keep = bool(rid) and (rid in matched_ids)
                    if keep:
                        fa_out.write(line)
                        fasta_hasher.update(line)
                        written_bytes += len(line)
                        kept_reads += 1
                        rec_name = rid
                        rec_offset = written_bytes
                        rec_len = 0
                        rec_bases = 0
                        rec_width = 0
                        rec_saw_short = False
                    else:
                        rec_name = None
                elif keep:
                    fa_out.write(line)
                    fasta_hasher.update(line)
                    written_bytes += len(line)
                    stripped = line.rstrip(b"\r\n")
                    clean = line.strip()
                    kept_bp += len(clean)
                    if not stripped or clean != stripped:
                        fai_valid = False
                    else:
                        n_bases = len(stripped)
                        rec_len += n_bases
                        if rec_bases == 0:
                            rec_bases = n_bases
                            rec_width = len(line)
                        elif rec_saw_short or n_bases > rec_bases:
                            fai_valid = False
                        elif n_bases < rec_bases:
                            rec_saw_short = True
                        elif len(line) != rec_width:
                            if len(line) == rec_bases:
                                rec_saw_short = True
                            else:
                                fai_valid = False
            if keep:
                _flush_fai_record(fai_out)

        if kept_reads == 0 or kept_reads >= total_reads or (kept_reads / total_reads) > LR_WINDOW_PREFILTER_MAX_KEEP_RATIO:
            tmp_fasta.unlink(missing_ok=True)
            tmp_fai.unlink(missing_ok=True)
            if kept_reads > 0 and kept_reads < total_reads:
                print(
                    f"[LR PREFILTER] skipped: kept={kept_reads}/{total_reads} "
                    f"({100.0 * kept_reads / total_reads:.1f}% > {100.0 * LR_WINDOW_PREFILTER_MAX_KEEP_RATIO:.0f}%); "
                    "falling back to unprefiltered reads",
                    flush=True,
                )
            return None

        os.replace(tmp_fasta, output_fasta)
        if fai_valid:
            os.replace(tmp_fai, output_fai)
        else:
            tmp_fai.unlink(missing_ok=True)
    except BaseException:
        tmp_fasta.unlink(missing_ok=True)
        tmp_fai.unlink(missing_ok=True)
        raise

    print(
        f"[LR PREFILTER] mode={mode} preset={preset} kept={kept_reads}/{total_reads} reads "
        f"({kept_bp / 1e6:.1f} Mb) -> {output_fasta.name}",
        flush=True,
    )
    receipt_path = input_directory / "lr_window_prefilter.json"
    output_sha256 = fasta_hasher.hexdigest()
    output_fai_sha256 = fai_hasher.hexdigest() if fai_valid else None
    receipt = {
        **expected_fields,
        "output_fasta": "@01_inputs/lr_prefiltered_reads.fa",
        "output_sha256": output_sha256,
        **({"output_fai_sha256": output_fai_sha256} if output_fai_sha256 is not None else {}),
        "total_reads": total_reads,
        "kept_reads": kept_reads,
        "kept_bp": kept_bp,
    }
    atomic_json(receipt_path, receipt)
    return {**receipt, "output_fasta": str(output_fasta), "receipt_path": str(receipt_path)}


def native_baseline(tool, baseline, input_directory):
    mapping = {name: name for name in baseline.records}
    path = baseline.path
    # The LR Perl protocol uses chromosome names as compound interval strings.
    # Rename only when required; source sequences and original names are retained.
    if tool == "lrgapcloser" and any(re.fullmatch(r"[A-Za-z0-9_.]+", name) is None for name in mapping):
        mapping = {name: f"cgat_chr_{index:06d}" for index, name in enumerate(mapping, 1)}
        path = input_directory / "baseline.fa"
        with path.open("xb") as stream:
            for name, alias in mapping.items():
                stream.write(b">" + alias.encode("ascii") + b"\n")
                for block in baseline.blocks(name, 0, baseline.records[name][0]):
                    stream.write(block.upper())
                stream.write(b"\n")
    atomic_json(input_directory / "chromosome_names.json", {"original_to_native": mapping})
    return path, mapping


def sequence_summary(genome):
    summary = {}
    for name, (length, *_) in genome.records.items():
        sha, n = hashlib.sha256(), 0
        for block in genome.blocks(name, 0, length):
            block = block.upper()
            sha.update(block)
            n += block.count(b"N")
        summary[name] = {"length": length, "sha256": sha.hexdigest(), "n_bases": n}
    return summary


def _stage(root, tool, groups, threads, run_id):
    stage_started = time.monotonic()
    stage_started_at = datetime.now(timezone.utc).isoformat()
    root = Path(root).resolve()
    layout = WorkspaceLayout.detect(root)
    if layout.version != 2 or tool not in {"tgsgapcloser", "quartet", "lrgapcloser"}:
        raise ToolError("additional refinement engines require a numbered workspace and a known tool")
    if type(threads) is not int or threads < 1:
        raise ToolError("refinement threads must be positive")
    lock = load_lock()
    runtime = validate_runtime(lock=lock, tool=tool)
    selection = select_reads(tool, groups)
    runtime_identities = {}
    for group in (runtime.get("tools", {}), runtime.get("dependencies", {})):
        for record in group.values():
            if not record.get("name"):
                continue
            for relative, expected in record.get("files_sha256", {}).items():
                path = Path(sys.prefix) / relative
                before = stat_key(path)
                if digest(path) != expected or stat_key(path) != before:
                    raise ToolError("managed runtime changed after verification")
                runtime_identities[path] = before
    if tool == "quartet" and "quartet" in runtime.get("tools", {}):
        source = source_location(Path(sys.prefix), lock["tools"]["quartet"])
        for relative, expected in runtime["tools"]["quartet"].get("files_sha256", {}).items():
            path = source / "source" / relative
            before = stat_key(path)
            if digest(path) != expected or stat_key(path) != before:
                raise ToolError("quarTeT source changed after verification")
            runtime_identities[path] = before
        runtime_identities[source / "quartet_runner.py"] = stat_key(source / "quartet_runner.py")
    adapter_hashes = {}
    for name in ADAPTER_FILES:
        path = Path(__file__).parent / name
        before = stat_key(path)
        adapter_hashes[name] = digest(path)
        if stat_key(path) != before:
            raise ToolError("refinement adapter changed during setup")
        runtime_identities[path] = before
    code = TOOL_DIRECTORIES[tool]
    paths = {name: layout.path(f"04_refinement/{code}/{name}/{run_id}")
             for name in ("01_inputs", "02_jobs", "03_native", "04_accepted", "05_report")}
    if paths["03_native"].exists() or paths["03_native"].is_symlink():
        raise ToolError("native attempt directory already exists; validated resume must be explicit")
    for name in ("01_inputs", "02_jobs", "04_accepted", "05_report"):
        paths[name].mkdir(parents=True, exist_ok=False)
    private = root / ".runtime/refinement" / code / run_id
    catalog = FastaCatalog(root, private / "indexes")
    catalog.load_workspace()
    final_path_file = workspace_join(root, "metadata/grt_final_path.json")
    before_path = stat_key(final_path_file)
    baseline_payload = json.loads(final_path_file.read_text())
    baseline_path = layout.path(baseline_payload["q4_relpath"])
    baseline = IndexedFasta(baseline_path, catalog.index_directory / "baseline.fa")
    gaps = verify_baseline(baseline_payload, catalog, baseline)
    if stat_key(final_path_file) != before_path:
        raise PathError("LGZ baseline Final Path changed during refinement setup")
    identities = {**runtime_identities, final_path_file: before_path, baseline_path: baseline.identity}
    skip = "no_remaining_gaps" if not gaps else "no_eligible_gaps" if tool == "quartet" and not any(g.end - g.start >= 100 for g in gaps) else None
    reads_manifest = []
    for technology, files in selection["selected"].items():
        for raw in files:
            path = Path(raw)
            if skip:
                if not path.is_file():
                    raise ToolError("requested reads input is missing")
                reads_manifest.append({"technology": technology, "path": str(path), "not_consumed": True, "reason": skip})
                continue
            before = stat_key(path)
            sha = fast_digest(path)
            if stat_key(path) != before:
                raise PathError("reads changed while fingerprinting")
            identities[path] = before
            reads_manifest.append({"technology": technology, "path": str(path), "sha256": sha})
    prepared = ({"original_selection": selection, "prepared": selection["selected"], "conversions": {}} if skip
                else prepare_native_reads(tool, groups, shared_cache(layout)))
    for conversion in prepared["conversions"].values():
        parent = Path(conversion["fasta"]).parent
        for relative in (*conversion["outputs"], "conversion.json"):
            identities[parent / relative] = stat_key(parent / relative)
    read_subtraction = {}
    effective_prepared = {kind: list(paths) for kind, paths in prepared["prepared"].items()}
    if tool in {"tgsgapcloser", "lrgapcloser"} and not skip:
        read_subtraction = _prepare_tgs_read_subtraction(root, baseline, baseline_path, prepared, selection, gaps, threads)
        for kind, sub in read_subtraction.items():
            receipt_path = Path(sub["receipt_path"])
            identities[receipt_path] = stat_key(receipt_path)
            for extra_key in ("output_fasta", "output_fai", "subtracted_ids"):
                raw_extra = sub.get(extra_key)
                if raw_extra:
                    extra_path = Path(raw_extra)
                    if extra_path.is_file():
                        identities[extra_path] = stat_key(extra_path)
            out_fa = Path(sub["output_fasta"])
            if out_fa.is_file() and out_fa.stat().st_size > 0:
                effective_prepared[kind] = [str(out_fa)]
    window_plan = None
    windows_file = None
    lr_read_prefilter = None
    if skip:
        actual_input, original_to_native = baseline.path, {name: name for name in baseline.records}
    elif tool in {"tgsgapcloser", "lrgapcloser"}:
        window_plan = plan_tgs_windows(baseline, gaps) if tool == "tgsgapcloser" else plan_lr_windows(baseline, gaps)
        if window_plan is not None:
            actual_input = write_window_baseline(baseline, window_plan, paths["01_inputs"])
            original_to_native = {name: name for name in baseline.records}
            atomic_json(paths["01_inputs"] / "chromosome_names.json", {"original_to_native": original_to_native})
            windows_file = paths["01_inputs"] / ("tgs_windows.json" if tool == "tgsgapcloser" else "lr_windows.json")
            atomic_json(windows_file, window_plan)
            identities[windows_file] = stat_key(windows_file)
            if tool == "lrgapcloser":
                mode_key = selection["mode"]
                if len(effective_prepared.get(mode_key) or ()) == 1:
                    lr_read_prefilter = _prefilter_lr_window_reads(
                        actual_input,
                        Path(effective_prepared[mode_key][0]),
                        mode_key,
                        paths["01_inputs"],
                        threads,
                    )
                    if lr_read_prefilter is not None:
                        effective_prepared[mode_key] = [lr_read_prefilter["output_fasta"]]
                        pref_fa = Path(lr_read_prefilter["output_fasta"])
                        pref_receipt = Path(lr_read_prefilter["receipt_path"])
                        identities[pref_fa] = stat_key(pref_fa)
                        identities[pref_receipt] = stat_key(pref_receipt)
                        pref_fai = Path(str(pref_fa) + ".fai")
                        if pref_fai.is_file():
                            identities[pref_fai] = stat_key(pref_fai)
        else:
            actual_input, original_to_native = native_baseline(tool, baseline, paths["01_inputs"])
    else:
        actual_input, original_to_native = native_baseline(tool, baseline, paths["01_inputs"])
    identities[actual_input] = stat_key(actual_input)
    native_to_original = {value: key for key, value in original_to_native.items()}
    # LR writes split fragments in its cwd; isolate that cwd per attempt too.
    native_directory = paths["03_native"] / "output" if tool == "lrgapcloser" else paths["03_native"]
    if skip:
        definition = lock["tools"][tool]
        invocation = Invocation(tool, (), native_directory, {}, (),
                                {"name": definition["recipe"], "tool": tool, "version": definition["version"],
                                 "revision": definition["revision"], "runtime_sha256": fingerprint(runtime),
                                 "parameters": definition["parameters"], "threads": threads})
    else:
        invocation = make_invocation(tool, actual_input, effective_prepared, native_directory, threads, runtime=runtime, lock=lock, project_root=root, jobs_dir=paths["02_jobs"], read_subtraction=read_subtraction or None)
    recipe = {**invocation.recipe, "original_selection": prepared["original_selection"], "reads": reads_manifest,
              "conversions": {kind: {key: value for key, value in conversion.items() if key != "cache_hit"}
                              for kind, conversion in prepared["conversions"].items()},
              "baseline_source_files": catalog.baseline_bindings(), "baseline_sha256": digest(baseline_path), "baseline_final_path_sha256": digest(final_path_file),
              "native_input_sha256": digest(actual_input), "chromosome_names": original_to_native,
              "adapter_sources": adapter_hashes}
    if read_subtraction:
        recipe["read_subtraction"] = {
            kind: {
                "mode": sub["mode"],
                "receipt_path": sub["receipt_path"],
                "receipt_sha256": sub["receipt_sha256"],
                "output_fasta": sub["output_fasta"],
                "baseline_sha256": sub["baseline_sha256"],
                "motif": sub["motif"],
                "reused_from_step3": sub["reused_from_step3"],
            }
            for kind, sub in sorted(read_subtraction.items())
        }
    if window_plan is not None:
        recipe["tgs_windows" if tool == "tgsgapcloser" else "lr_windows"] = window_plan
    if lr_read_prefilter is not None:
        recipe["lr_read_prefilter"] = lr_read_prefilter
    atomic_json(paths["01_inputs"] / "recipe.json", recipe)
    invocation_record = {"tool": tool, "run_id": run_id, "command": list(invocation.command), "cwd": str(invocation.cwd),
                         "threads": threads, "recipe_sha256": fingerprint(recipe), "status": "running",
                         "timing": {"started_at": stage_started_at}}
    atomic_json(paths["02_jobs"] / "invocation.json", invocation_record)
    native_artifacts, result_file, result_genome = {}, None, None
    native_executed, returncode, completion = False, None, None
    traces = {name: [retained(0, row[0])] for name, row in baseline.records.items()}
    if skip:
        outcome = skip
        receipt = paths["02_jobs"] / "native_noop.json"
        atomic_json(receipt, {"reason": skip, "baseline_sha256": recipe["baseline_sha256"]})
        native_artifacts[receipt.relative_to(root).as_posix()] = digest(receipt)
    else:
        def verify_inputs():
            verify_directory_links(runtime)
            catalog.verify_unchanged()
            if any(stat_key(path) != expected for path, expected in identities.items()):
                raise PathError("refinement inputs, runtime or native evidence changed during execution")
        input_hashes = {row["path"]: row["sha256"] for row in reads_manifest}
        input_hashes[str(actual_input)] = recipe["native_input_sha256"]
        names_file = paths["01_inputs"] / "chromosome_names.json"
        input_hashes[str(names_file)] = digest(names_file)
        identities[names_file] = stat_key(names_file)
        if windows_file is not None:
            input_hashes[str(windows_file)] = digest(windows_file)
        if lr_read_prefilter is not None:
            pref_fa = Path(lr_read_prefilter["output_fasta"])
            pref_receipt = Path(lr_read_prefilter["receipt_path"])
            input_hashes[str(pref_fa)] = lr_read_prefilter["output_sha256"]
            input_hashes[str(pref_receipt)] = digest(pref_receipt)
            pref_fai = Path(str(pref_fa) + ".fai")
            if pref_fai.is_file():
                input_hashes[str(pref_fai)] = lr_read_prefilter.get("output_fai_sha256") or fast_digest(pref_fai)
        for conversion in prepared["conversions"].values():
            parent = Path(conversion["fasta"]).parent
            for relative in (*conversion["outputs"], "conversion.json"):
                file = parent / relative
                input_hashes[str(file)] = fast_digest(file)
        for sub in read_subtraction.values():
            receipt_path = Path(sub["receipt_path"])
            input_hashes[str(receipt_path)] = digest(receipt_path)
            for extra_key in ("output_fasta", "output_fai", "subtracted_ids"):
                raw_extra = sub.get(extra_key)
                if raw_extra:
                    extra_path = Path(raw_extra)
                    if extra_path.is_file():
                        input_hashes[str(extra_path)] = fast_digest(extra_path)
        files = [path for values in effective_prepared.values() for path in values]
        quartet_sources = {}
        if tool == 'quartet':
            for kind, conversion in prepared['conversions'].items():
                for file in prepared['prepared'][kind]:
                    quartet_sources[file] = conversion['fasta']
                    if file != conversion['fasta']:
                        identities[Path(file)] = stat_key(Path(file))
                        input_hashes[file] = fast_digest(Path(file))
        native_chromosomes = ({w["native_name"] for w in window_plan["windows"]} if window_plan is not None
                              else set(original_to_native.values()))
        resolved_prefix = Path(getattr(runtime, "_prefix", None) or sys.prefix).resolve()
        completion = execute_native(root, invocation, recipe, paths, invocation_record, identities, verify_inputs,
                                    chromosomes=native_chromosomes, parameters=lock["tools"][tool]["parameters"],
                                    input_hashes=input_hashes, prepared_files=files, driver_factory=materialize_native_driver,
                                    equivalent_runtime_sha256s=equivalent_tool_runtime_sha256s(resolved_prefix, runtime, tool))
        native_directory = paths["03_native"] / "output" if tool == "lrgapcloser" else paths["03_native"]
        native_artifacts.update(completion["result"]["artifacts"])
        native_executed, returncode = not completion["reused"], completion["execution"]["returncode"]
        outcome = completion["result"]["outcome"]
        if outcome == "completed":
            if tool == "lrgapcloser":
                maximum = lock["tools"][tool]["parameters"]["iterations"]
                iterations = [i for i in range(1, maximum + 1) if (native_directory / f"iteration-{i}/gapclosed.fasta").is_file()]
                if not iterations or iterations != list(range(1, len(iterations) + 1)):
                    raise TraceError("LR_Gapcloser iterations are incomplete")
                row_files = [native_directory / f"iteration-{i}/tmp/info_filter2" for i in iterations]
                for number, row_file in enumerate(row_files, 1):
                    for artifact in (row_file, native_directory / f"iteration-{number}/gapclosed.fasta"):
                        before = stat_key(artifact)
                        relative = artifact.relative_to(root).as_posix()
                        if native_artifacts.get(relative) != digest(artifact) or stat_key(artifact) != before:
                            raise TraceError("LR_Gapcloser evidence changed or was not sealed at native completion")
                        identities.setdefault(artifact, before)
                if window_plan is not None:
                    window_baseline = IndexedFasta(actual_input, catalog.index_directory / "window-baseline.fa")
                    window_names = {w["native_name"]: w["native_name"] for w in window_plan["windows"]}
                    window_traces = {wname: [retained(0, row[0])] for wname, row in window_baseline.records.items()}
                    rounds, lookup = parse_lr_rows(row_files, window_names, files[0])
                    previous = window_baseline
                    final_window_index = None
                    for number, rows in enumerate(rounds, 1):
                        path = native_directory / f"iteration-{number}/gapclosed.fasta"
                        window_round_index = IndexedFasta(path, catalog.index_directory / f"lr-round-{number}.fa")
                        native = NamedGenome(window_round_index, window_names)
                        store = CandidateStore(paths["04_accepted"] / f"native-round-{number}.fa", catalog,
                                               f"native_lr_{run_id}_{number}", tool)
                        try:
                            window_traces = apply_lr_round(window_traces, rows, window_baseline, previous, window_names, lookup, store, number)
                            store.finish()
                        finally:
                            store.close()
                        for wname in window_traces:
                            verify_trace(window_traces[wname], wname, window_baseline, catalog, native)
                        previous, result_file, final_window_index = native, path, window_round_index
                    traces, composite_spans = project_lr_window_traces(window_plan, window_traces, baseline, final_window_index)
                    result_genome = WindowedResultGenome(baseline, final_window_index, composite_spans)
                    for name in traces:
                        verify_trace(traces[name], name, baseline, catalog, result_genome)
                else:
                    rounds, lookup = parse_lr_rows(row_files, native_to_original, files[0])
                    previous = baseline
                    for number, rows in enumerate(rounds, 1):
                        path = native_directory / f"iteration-{number}/gapclosed.fasta"
                        index = IndexedFasta(path, catalog.index_directory / f"lr-round-{number}.fa")
                        native = NamedGenome(index, original_to_native)
                        store = CandidateStore(paths["04_accepted"] / f"native-round-{number}.fa", catalog,
                                               f"native_lr_{run_id}_{number}", tool)
                        try:
                            traces = apply_lr_round(traces, rows, baseline, previous, native_to_original, lookup, store, number)
                            store.finish()
                        finally:
                            store.close()
                        for name in traces:
                            verify_trace(traces[name], name, baseline, catalog, native)
                        previous, result_file, result_genome = native, path, native
            elif tool == "tgsgapcloser" and window_plan is not None:
                result_file = native_directory / invocation.required_outputs[0]
                window_baseline = IndexedFasta(actual_input, catalog.index_directory / "window-baseline.fa")
                window_names = {w["native_name"]: w["native_name"] for w in window_plan["windows"]}
                window_result_index = IndexedFasta(result_file, catalog.index_directory / "native-result.fa")
                window_result_genome = NamedGenome(window_result_index, window_names)
                store = CandidateStore(paths["04_accepted"] / "native-candidates.fa", catalog, f"native_{tool}_{run_id}", tool)
                try:
                    window_traces, window_original_traces = parse_tgs(native_directory, window_baseline, window_names, store)
                    store.finish()
                finally:
                    store.close()
                for wname in window_original_traces:
                    verify_trace(window_original_traces[wname], wname, window_baseline, catalog, window_baseline)
                for wname in window_traces:
                    verify_trace(window_traces[wname], wname, window_baseline, catalog, window_result_genome)
                traces, composite_spans = project_tgs_window_traces(window_plan, window_traces, baseline, window_result_index)
                result_genome = WindowedResultGenome(baseline, window_result_index, composite_spans)
                for name in traces:
                    verify_trace(traces[name], name, baseline, catalog, result_genome)
            else:
                result_file = native_directory / invocation.required_outputs[0]
                result_genome = NamedGenome(IndexedFasta(result_file, catalog.index_directory / "native-result.fa"), original_to_native)
                store = CandidateStore(paths["04_accepted"] / "native-candidates.fa", catalog, f"native_{tool}_{run_id}", tool)
                try:
                    if tool == "tgsgapcloser":
                        traces, original_traces = parse_tgs(native_directory, baseline, native_to_original, store)
                    else:
                        traces = parse_quartet(native_directory, baseline, gaps, native_to_original, files, store,
                                               sources=quartet_sources)
                    store.finish()
                finally:
                    store.close()
                if tool == "tgsgapcloser":
                    for name in original_traces:
                        verify_trace(original_traces[name], name, baseline, catalog, baseline)
                for name in traces:
                    verify_trace(traces[name], name, baseline, catalog, result_genome)
    edits, rejected, withheld, native_summary = [], [], [], {}
    if result_genome is not None:
        dataset = f"native_result_{tool}_{run_id}"
        if window_plan is not None:
            for window in window_plan["windows"]:
                catalog.register(dataset, window["native_name"], result_file, origin="native:" + tool)
            native_summary = _windowed_native_summary(
                baseline_payload, window_plan, result_genome, completion["result"]["native_assembly"]
            )
            edits, rejected = normalized_edits(tool, traces, baseline, result_genome, gaps, native_dataset=dataset,
                                              native_names=original_to_native, job=native_directory.relative_to(root).as_posix())
            edits = rebind_windowed_edits(edits, result_genome, dataset, tool=tool)
        else:
            for original, native_name in original_to_native.items():
                catalog.register(dataset, native_name, result_file, origin="native:" + tool)
            native_summary = {original: completion["result"]["native_assembly"][native_name]
                              for original, native_name in original_to_native.items()}
            edits, rejected = normalized_edits(tool, traces, baseline, result_genome, gaps, native_dataset=dataset,
                                              native_names=original_to_native, job=native_directory.relative_to(root).as_posix())
        edits, withheld = closed_gap_edits(edits, gaps, catalog, tool=tool)
        edits, unanchored = filter_unanchored_lr_edits(edits, tool=tool)
        rejected.extend(unanchored)
        edits, collapsed = filter_tandem_repeat_collapses(edits, baseline, catalog, tool=tool)
        rejected.extend(collapsed)
        edits = materialize_patches(edits, catalog, paths["04_accepted"], tool=tool)
    catalog.verify_unchanged()
    verify_directory_links(runtime)
    if any(stat_key(path) != expected for path, expected in identities.items()):
        raise PathError("refinement inputs/native evidence changed during execution")
    invocation_record["timing"].update(before_publication_seconds=time.monotonic() - stage_started,
                                       admission_finished_at=datetime.now(timezone.utc).isoformat())
    # Preserve the whole-native equality check only where all native changes
    # were admitted. Final Path reconstruction and the sealed native trace are
    # still validated independently when CGAT retains a changed original flank.
    retained_flank_chromosomes = sorted({edit.chromosome for edit in edits if edit.evidence.get("flank_decisions")})
    execution = {**invocation_record, "status": "success", "baseline_sha256": recipe["baseline_sha256"],
                 "native_executed": native_executed, "native_returncode": returncode, "native_outcome": outcome,
                 "native_assembly": native_summary, "require_native_equality": not rejected and result_genome is not None,
                 "retained_flank_chromosomes": retained_flank_chromosomes,
                 "recipe": recipe, "artifacts": native_artifacts}
    execution.update(gap_policy=CLOSED_GAP_POLICY, withheld_candidates=withheld)
    atomic_json(paths["02_jobs"] / "execution.json", execution)
    staging = private / "final"
    provenance = prepare_publication(staging, baseline_payload, baseline_path, catalog, edits, execution, rejected)
    verify_directory_links(runtime)
    if any(stat_key(path) != expected for path, expected in identities.items()):
        raise PathError("refinement inputs/native evidence changed during final reconstruction")
    atomic_json(paths["05_report"] / "report.json", provenance)
    atomic_json(paths["02_jobs"] / "invocation.json", {**invocation_record, "status": "staged", "native_outcome": outcome,
                "provenance_sha256": digest(staging / "provenance.json")})
    return {"tool": tool, "run_id": run_id, "staging": str(staging), "provenance": provenance}


def stage_refinement(root, tool, groups, threads, *, run_id=None):
    if tool == "degap":
        return stage_degap(root, groups, threads, run_id=run_id)
    if tool not in TOOL_DIRECTORIES:
        raise ToolError("unknown refinement tool")
    run_id = run_id or uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ToolError("invalid refinement attempt identity")
    receipt = automatic_dir(root, tool) / "02_jobs" / run_id / "invocation.json"
    if receipt.parent.exists():
        raise ToolError("refinement attempt already exists")
    try:
        return _stage(root, tool, groups, threads, run_id)
    except BaseException as error:
        if receipt.is_file():
            value = json.loads(receipt.read_text())
            value.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                         error_type=type(error).__name__, error=str(error))
            atomic_json(receipt, value)
        raise
