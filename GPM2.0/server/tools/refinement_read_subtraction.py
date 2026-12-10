"""Shared CGAT whole-genome ReadSubtraction cache and Step3 -> Step4 safe reuse.

Calls the vendored DEGAP2.0 ``ReadSubtraction.py`` once per
``(conversion_key, baseline_sha256, policy, motif, options)`` under the shared
conversion lock, publishes read-only ``0o444`` outputs atomically, and allows
Step4 ``TelSeeker`` to reuse Step3's verified classification whenever Step4's
baseline differs from Step3's baseline strictly by accepted gap-interior edits
with unchanged chromosome ends and matching telomere motif.
"""
from __future__ import annotations

from collections import Counter, deque
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import refinement_presets as _refinement_presets
    from refinement_recipes import _conversion_flight
    from refinement_tools import ToolError, fingerprint
    from run_orchestration import sha256_file
    from runtime_verification import (
        FAST_STAT_MIN_BYTES,
        output_header,
        read_stage_stamps,
        stat_stamp_matches,
        strict_verify,
    )
    from workspace_layout import WorkspaceLayout
except ModuleNotFoundError:
    from . import refinement_presets as _refinement_presets
    from .refinement_recipes import _conversion_flight
    from .refinement_tools import ToolError, fingerprint
    from .run_orchestration import sha256_file
    from .runtime_verification import (
        FAST_STAT_MIN_BYTES,
        output_header,
        read_stage_stamps,
        stat_stamp_matches,
        strict_verify,
    )
    from .workspace_layout import WorkspaceLayout

READ_SUBTRACTION_MODES = getattr(_refinement_presets, "READ_SUBTRACTION_MODES", ("off", "shadow", "auto"))
DEFAULT_READ_SUBTRACTION_ONT_MIN_TARGETS = getattr(
    _refinement_presets, "DEFAULT_READ_SUBTRACTION_ONT_MIN_TARGETS", 1
)
ENV_READ_SUBTRACTION_HIFI = getattr(
    _refinement_presets, "ENV_READ_SUBTRACTION_HIFI", "CGAT_DEGAP_READ_SUBTRACTION_HIFI"
)
ENV_READ_SUBTRACTION_ONT = getattr(
    _refinement_presets, "ENV_READ_SUBTRACTION_ONT", "CGAT_DEGAP_READ_SUBTRACTION_ONT"
)
ENV_READ_SUBTRACTION_ONT_MIN_TARGETS = getattr(
    _refinement_presets, "ENV_READ_SUBTRACTION_ONT_MIN_TARGETS", "CGAT_DEGAP_READ_SUBTRACTION_ONT_MIN_TARGETS"
)

CACHE_SCHEMA = "cgat.read-subtraction-cache.v1"
DEGAP_CORE_BIN = Path(__file__).resolve().parent / "degap_core" / "bin"
DEFAULT_MIXED_MIN_HIFI_DEPTH = 15.0
DEFAULT_PARALOG_MIN_ALN_BP = 500
DEFAULT_PARALOG_MIN_IDENTITY = 0.85
DEFAULT_TERMINAL_PARALOG_WINDOW_BP = 100_000
DEFAULT_END_UNTOUCHED_BP = 50_000
DEFAULT_MAX_TOTAL_EDIT_FRAC = 0.005


def _load_degap_modules():
    """Import vendored ReadStore and ReadSubtraction from degap_core/bin."""
    bin_dir = str(DEGAP_CORE_BIN)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    read_store = importlib.import_module("ReadStore")
    read_sub = importlib.import_module("ReadSubtraction")
    return read_store, read_sub


def _normalize_motif(motif: str | None) -> str | None:
    if motif is None:
        return None
    cleaned = str(motif).strip().upper()
    if not cleaned:
        return None
    if not re.fullmatch(r"[ACGT]+", cleaned):
        raise ToolError(f"invalid read-subtraction telomere motif: {motif!r}")
    return cleaned


def resolve_workspace_telomere_motif(root: Path) -> str | None:
    """Resolve the unique canonical telomere motif from workspace Q3 census, if available."""
    try:
        layout = WorkspaceLayout.detect(Path(root).resolve())
        rules_path = layout.path("metadata/grt_telomere_rules.tsv")
        status_path = layout.path("grt/evidence/step3/terminal_status.tsv")
        if not rules_path.is_file() or not status_path.is_file():
            return None
        try:
            from lgz_step3 import load_locked_telomere_rules, read_tsv
            from post_lgz_telseeker import plan
        except ModuleNotFoundError:
            from .lgz_step3 import load_locked_telomere_rules, read_tsv
            from .post_lgz_telseeker import plan
        rules = load_locked_telomere_rules(layout.root)
        rows = read_tsv(status_path)
        ends, _, _, _ = plan(rows, rules)
        statuses = {(r["chr"], r["terminal"]): r["final_status"] for r in rows}
        motifs = {r["rule_id"]: r["motif"].upper() for r in rules}
        families: dict[str, str] = {}
        for rid, motif in sorted(motifs.items(), key=lambda row: row[0].endswith("-rc")):
            rc = motif.translate(str.maketrans("ACGT", "TGCA"))[::-1]
            families.setdefault(motif, families.get(rc, motif))
            families.setdefault(rc, families[motif])
        counts: Counter[str] = Counter()
        for row in rows:
            if statuses.get((row["chr"], row["terminal"])) == "unresolved":
                continue
            ids = json.loads(row["matched_rule_ids_json"])
            counts.update({families[motifs[i]] for i in ids if i in motifs})
        if not counts:
            return None
        peak = max(counts.values())
        top = [m for m, n in counts.items() if n == peak]
        return top[0] if len(top) == 1 else None
    except Exception:
        return None


def _read_regular_json(path: Path) -> dict | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _minimap2_identity() -> dict:
    mapper = shutil.which("minimap2")
    if not mapper:
        raise ToolError("minimap2 executable not found on PATH for read subtraction")
    resolved = Path(mapper).resolve(strict=True)
    try:
        version = subprocess.check_output([str(resolved), "--version"], text=True).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"failed to probe minimap2 version: {exc}") from exc
    return {"version": version, "sha256": sha256_file(resolved)}


def _fasta_chromosome_lengths(fasta_path: Path) -> dict[str, int]:
    """Return exact {chrom: length} using validated .fai when available, else streaming scan."""
    path = Path(fasta_path).resolve(strict=True)
    fai = Path(str(path) + ".fai")
    if fai.is_file() and not fai.is_symlink() and fai.stat().st_size > 0:
        try:
            read_store, _ = _load_degap_modules()
            with read_store.FaiReadStore(path, fai_path=fai, directory=path.parent) as store:
                return {key: row[3] for key, row in store._rows.items()}
        except Exception:
            pass
    _, read_sub = _load_degap_modules()
    lengths, _ = read_sub.targets(path)
    return lengths


def _extract_fasta_slices(fasta_path: Path, slices_by_chr: dict[str, list[tuple[str, int, int]]]) -> list[tuple[str, str]]:
    """Extract requested (label, start, end) slices from a FASTA without loading untouched chromosomes."""
    if not slices_by_chr:
        return []
    out: list[tuple[str, str]] = []
    wanted = set(slices_by_chr)
    cur_name: str | None = None
    cur_chunks: list[str] = []

    def flush() -> None:
        if cur_name is None or cur_name not in wanted:
            return
        seq = "".join(cur_chunks)
        for label, lo, hi in slices_by_chr[cur_name]:
            out.append((label, seq[lo:hi]))

    with Path(fasta_path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith(">"):
                flush()
                cur_name = line[1:].split()[0]
                cur_chunks = []
            elif cur_name in wanted:
                cur_chunks.append(line.strip())
    flush()
    return out


def _validate_terminal_window_bp(terminal_window_bp: int | None) -> int | None:
    if terminal_window_bp is None:
        return None
    if type(terminal_window_bp) is not int or terminal_window_bp <= 0:
        raise ValueError(
            f"terminal_window_bp must be None or a positive integer, got {terminal_window_bp!r}"
        )
    return terminal_window_bp


def _write_terminal_window_targets(
    fasta_path: Path,
    out_path: Path,
    *,
    terminal_window_bp: int,
    pad_bp: int,
) -> dict[str, tuple[str, int, int]]:
    """Stream ``fasta_path`` once and write only chromosome-end slices to ``out_path``.

    Maintains only ``head`` (first ``slice_bp`` bases) and a rolling ``tail`` deque (last
    ``slice_bp`` bases) per chromosome so peak RAM stays O(2 * slice_bp) regardless of
    chromosome length. Returns ``{target_id: (chrom_name, full_tlen, slice_start)}``.
    """
    slice_bp = terminal_window_bp + pad_bp
    double_slice_bp = 2 * slice_bp
    target_map: dict[str, tuple[str, int, int]] = {}
    next_id = 0

    cur_name: str | None = None
    total_len = 0
    head_chunks: list[str] = []
    head_len = 0
    tail_chunks: deque[str] = deque()
    tail_len = 0

    def flush(out_handle) -> None:
        nonlocal next_id
        if cur_name is None or total_len == 0:
            return
        head_str = "".join(head_chunks)
        if total_len <= double_slice_bp:
            if total_len <= slice_bp:
                full_seq = head_str
            else:
                tail_str = "".join(tail_chunks)
                if len(tail_str) > slice_bp:
                    tail_str = tail_str[-slice_bp:]
                overlap = double_slice_bp - total_len
                full_seq = head_str + tail_str[overlap:]
            tid = f"t{next_id}"
            next_id += 1
            target_map[tid] = (cur_name, total_len, 0)
            out_handle.write(f">{tid}\n{full_seq}\n")
        else:
            tail_str = "".join(tail_chunks)
            if len(tail_str) > slice_bp:
                tail_str = tail_str[-slice_bp:]
            left_tid = f"t{next_id}"
            next_id += 1
            target_map[left_tid] = (cur_name, total_len, 0)
            out_handle.write(f">{left_tid}\n{head_str}\n")

            right_tid = f"t{next_id}"
            next_id += 1
            right_start = total_len - slice_bp
            target_map[right_tid] = (cur_name, total_len, right_start)
            out_handle.write(f">{right_tid}\n{tail_str}\n")

    with Path(fasta_path).open("r", encoding="utf-8") as in_handle, out_path.open("w", encoding="utf-8") as out_handle:
        for raw_line in in_handle:
            if raw_line.startswith(">"):
                flush(out_handle)
                header = raw_line[1:].strip()
                if not header:
                    raise ValueError(f"malformed empty FASTA header in {fasta_path}")
                cur_name = header.split()[0]
                total_len = 0
                head_chunks = []
                head_len = 0
                tail_chunks.clear()
                tail_len = 0
                continue
            seq_chunk = raw_line.strip()
            if not seq_chunk:
                continue
            if cur_name is None:
                raise ValueError(f"FASTA sequence data before first header in {fasta_path}")
            chunk_len = len(seq_chunk)
            total_len += chunk_len
            if head_len < slice_bp:
                need = slice_bp - head_len
                if chunk_len <= need:
                    head_chunks.append(seq_chunk)
                    head_len += chunk_len
                else:
                    head_chunks.append(seq_chunk[:need])
                    head_len = slice_bp
            if chunk_len >= slice_bp:
                tail_chunks.clear()
                tail_chunks.append(seq_chunk[-slice_bp:])
                tail_len = slice_bp
            else:
                tail_chunks.append(seq_chunk)
                tail_len += chunk_len
                while tail_len - len(tail_chunks[0]) >= slice_bp:
                    tail_len -= len(tail_chunks.popleft())
        flush(out_handle)

    return target_map


def audit_inserted_sequence_paralogs(
    step3_baseline: Path,
    step4_baseline: Path,
    final_path: dict,
    *,
    threads: int = 8,
    min_aln_bp: int = DEFAULT_PARALOG_MIN_ALN_BP,
    min_identity: float = DEFAULT_PARALOG_MIN_IDENTITY,
    margin_bp: int = 100_000,
    terminal_window_bp: int | None = DEFAULT_TERMINAL_PARALOG_WINDOW_BP,
) -> tuple[bool, list[tuple[str, int, int]]]:
    """Audit Step3->Step4 inserted sequences against B3 (terminal windows by default, or full B3 when ``terminal_window_bp=None``)."""
    terminal_window_bp = _validate_terminal_window_bp(terminal_window_bp)
    slices_by_chr: dict[str, list[tuple[str, int, int]]] = {}
    for chrom in final_path.get("chromosomes") or ():
        cname = chrom.get("chr")
        if not isinstance(cname, str) or not cname:
            continue
        for lift in chrom.get("coordinate_lift") or ():
            if lift.get("kind") != "replacement":
                continue
            os_, oe = lift.get("output_start"), lift.get("output_end")
            if type(os_) is int and type(oe) is int and (oe - os_) >= min_aln_bp:
                eid = str(lift.get("edit_id") or f"{cname}:{os_}-{oe}")
                slices_by_chr.setdefault(cname, []).append((eid, os_, oe))
    if not slices_by_chr:
        return True, []

    mapper = shutil.which("minimap2")
    if not mapper:
        return False, [("missing_minimap2", 0, 0)]

    inserted = _extract_fasta_slices(step4_baseline, slices_by_chr)
    if not inserted:
        return True, []

    paralogs: list[tuple[str, int, int]] = []
    with tempfile.TemporaryDirectory() as work:
        ins_fa = Path(work) / "inserted.fa"
        with ins_fa.open("w", encoding="utf-8") as handle:
            for label, seq in inserted:
                if len(seq) >= min_aln_bp:
                    handle.write(f">{label}\n{seq}\n")
        if ins_fa.stat().st_size == 0:
            return True, []

        target_map: dict[str, tuple[str, int, int]] | None = None
        if terminal_window_bp is not None:
            target_fa = Path(work) / "terminal_targets.fa"
            pad_bp = max(int(min_aln_bp), 10_000)
            try:
                target_map = _write_terminal_window_targets(
                    step3_baseline,
                    target_fa,
                    terminal_window_bp=terminal_window_bp,
                    pad_bp=pad_bp,
                )
            except (OSError, UnicodeDecodeError, ValueError):
                return False, [("step3_baseline_unreadable", 0, 0)]
            if not target_map:
                return False, [("step3_baseline_empty", 0, 0)]
            target_arg = str(target_fa)
        else:
            target_arg = str(step3_baseline)

        cmd = [
            mapper,
            "-x",
            "asm20",
            "--secondary=yes",
            "-N",
            "50",
            "-t",
            str(max(1, min(int(threads), 8))),
            target_arg,
            str(ins_fa),
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        except OSError:
            return False, [("minimap2_exec_error", 0, 0)]
        if proc.returncode != 0:
            return False, [("minimap2_nonzero_exit", proc.returncode, 0)]
        for raw in proc.stdout.splitlines():
            if not raw.strip():
                continue
            cols = raw.split("\t")
            if len(cols) < 12:
                continue
            try:
                tname = cols[5]
                tlen = int(cols[6])
                ts = int(cols[7])
                te = int(cols[8])
                matches = int(cols[9])
                block_len = int(cols[10])
            except ValueError:
                continue
            if block_len > 0 and block_len >= min_aln_bp and (matches / block_len) >= min_identity:
                if target_map is not None:
                    target_info = target_map.get(tname)
                    if target_info is None:
                        return False, [("minimap2_unknown_target", 0, 0)]
                    chrom_name, full_tlen, slice_start = target_info
                    abs_ts = slice_start + ts
                    abs_te = slice_start + te
                    if abs_ts < terminal_window_bp or abs_te > full_tlen - terminal_window_bp:
                        paralogs.append((chrom_name, max(0, abs_ts - margin_bp), min(full_tlen, abs_te + margin_bp)))
                else:
                    paralogs.append((tname, max(0, ts - margin_bp), min(tlen, te + margin_bp)))
    return (len(paralogs) == 0), paralogs


def _resolve_baseline_sha256(baseline_path: Path) -> str:
    """Reuse sealed 64-hex assembly SHA-256 for >=1 MiB baselines when receipts + framing match."""
    p = Path(baseline_path)
    if strict_verify():
        return sha256_file(p)
    try:
        st = p.stat()
    except OSError:
        return sha256_file(p)
    if st.st_size < FAST_STAT_MIN_BYTES:
        return sha256_file(p)
    try:
        output_header(p)
    except (OSError, ValueError):
        return sha256_file(p)

    # 1. Committed LGZ or refinement final publication directory (sibling provenance.json).
    prov = _read_regular_json(p.parent / "provenance.json")
    if isinstance(prov, dict):
        if prov.get("schema") == "cgat.refinement-publication" and prov.get("schema_version") == 1:
            cand = (prov.get("artifacts") or {}).get("assembly.fa")
            if isinstance(cand, str) and len(cand) == 64:
                return cand
        elif prov.get("schema") == "cgat.lgz-baseline" and prov.get("schema_version") == 1:
            cand = (prov.get("binding") or {}).get("assembly_sha256")
            if isinstance(cand, str) and len(cand) == 64:
                for ancestor in p.parents[:4]:
                    ptr = _read_regular_json(ancestor / ".runtime/refinement/lgz_baseline.json")
                    if isinstance(ptr, dict) and ptr.get("schema") == "cgat.lgz-baseline-publication":
                        fstat = ptr.get("fasta_stat")
                        if fstat is not None and not stat_stamp_matches(p, fstat):
                            return sha256_file(p)
                        break
                return cand

    # 2. Published LGZ q3.fa backed by finalize.json checkpoint.
    if p.name == "q3.fa":
        for ancestor in p.parents[:4]:
            for rel in ("grt/checkpoints/finalize.json", "02_lgz/checkpoints/finalize.json"):
                cp_file = ancestor / rel
                cp = _read_regular_json(cp_file)
                if isinstance(cp, dict) and cp.get("status") == "success":
                    cand = (cp.get("output_hashes") or {}).get("grt/q/q3.fa")
                    if isinstance(cand, str) and len(cand) == 64:
                        stamp = (cp.get("output_stamps") or {}).get("grt/q/q3.fa") or read_stage_stamps(
                            ancestor, "finalize", cp_file, hasher=sha256_file
                        ).get("grt/q/q3.fa")
                        if stamp is not None and not stat_stamp_matches(p, stamp):
                            return sha256_file(p)
                        return cand
    return sha256_file(p)


def verify_step3_to_step4_ancestry(
    step4_baseline: Path,
    step3_baseline_sha256: str,
    *,
    step3_baseline: Path | None = None,
    step3_depth_summary: dict | None = None,
    min_untouched_end_bp: int = DEFAULT_END_UNTOUCHED_BP,
    max_total_edit_frac: float = DEFAULT_MAX_TOTAL_EDIT_FRAC,
    audit_paralogs: bool = True,
    terminal_window_bp: int | None = DEFAULT_TERMINAL_PARALOG_WINDOW_BP,
    threads: int = 8,
) -> tuple[bool, str]:
    """Verify Step4 baseline is identical to Step3 baseline or differs ONLY by gap-interior edits.

    Returns ``(True, reason)`` iff Step3's read-subtraction classification is provably safe
    to reuse for Step4 without re-running whole-genome alignment; otherwise ``(False, reason)``.
    """
    terminal_window_bp = _validate_terminal_window_bp(terminal_window_bp)
    baseline = Path(step4_baseline).resolve(strict=True)
    if baseline.is_symlink() or not baseline.is_file():
        return False, "invalid_step4_baseline"
    step4_sha = _resolve_baseline_sha256(baseline)
    if step4_sha == step3_baseline_sha256:
        return True, "identical_baseline"

    parent_dir = baseline.parent
    final_path_file = parent_dir / "final_path.json"
    provenance_file = parent_dir / "provenance.json"
    final_path = _read_regular_json(final_path_file)
    provenance = _read_regular_json(provenance_file)
    if final_path is None or provenance is None:
        return False, "missing_step3_publication_receipts"

    if (
        provenance.get("schema") != "cgat.refinement-publication"
        or provenance.get("schema_version") != 1
        or final_path.get("schema") != "cgat.refined-final-path"
        or final_path.get("schema_version") != 1
    ):
        return False, "unsupported_publication_schema"

    artifacts = provenance.get("artifacts")
    if not isinstance(artifacts, dict):
        return False, "missing_publication_artifacts"
    if (
        artifacts.get("assembly.fa") != step4_sha
        or artifacts.get("final_path.json") != sha256_file(final_path_file)
    ):
        return False, "publication_artifact_digest_mismatch"

    ancestry = final_path.get("baseline")
    if (
        not isinstance(ancestry, dict)
        or ancestry != provenance.get("baseline")
        or ancestry.get("assembly_sha256") != step3_baseline_sha256
    ):
        return False, "baseline_ancestry_mismatch"

    original_gaps = final_path.get("original_gaps")
    edits = final_path.get("edits")
    chromosomes = final_path.get("chromosomes")
    if (
        not isinstance(original_gaps, list)
        or not isinstance(edits, list)
        or not isinstance(chromosomes, list)
        or not chromosomes
    ):
        return False, "malformed_final_path_structure"

    gap_by_id: dict[str, dict] = {}
    for gap in original_gaps:
        if not isinstance(gap, dict) or not isinstance(gap.get("gap_id"), str):
            return False, "malformed_original_gap"
        gap_by_id[gap["gap_id"]] = gap

    edits_by_id: dict[str, dict] = {}
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("edit_id"), str):
            return False, "malformed_edit"
        edits_by_id[edit["edit_id"]] = edit

    seen_edits: set[str] = set()
    expected_b4_lengths: dict[str, int] = {}
    expected_b3_lengths: dict[str, int] = {}
    total_edit_bp = 0
    for chrom in chromosomes:
        if not isinstance(chrom, dict):
            return False, "malformed_chromosome"
        cname = chrom.get("chr")
        out_len = chrom.get("length")
        lifts = chrom.get("coordinate_lift")
        if (
            not isinstance(cname, str)
            or not cname
            or cname in expected_b4_lengths
            or type(out_len) is not int
            or out_len <= 0
            or not isinstance(lifts, list)
            or not lifts
        ):
            return False, "malformed_coordinate_lift"

        b_cur = 0
        o_cur = 0
        for lift in lifts:
            if not isinstance(lift, dict):
                return False, "malformed_lift_entry"
            kind = lift.get("kind")
            bs, be = lift.get("baseline_start"), lift.get("baseline_end")
            os_, oe = lift.get("output_start"), lift.get("output_end")
            if (
                kind not in ("retained", "replacement")
                or any(type(v) is not int for v in (bs, be, os_, oe))
                or bs != b_cur
                or os_ != o_cur
                or be < bs
                or oe < os_
            ):
                return False, "discontinuous_coordinate_lift"
            if kind == "retained" and (be - bs) != (oe - os_):
                return False, "retained_lift_length_mismatch"
            b_cur = be
            o_cur = oe
        if o_cur != out_len or b_cur <= 0:
            return False, "chromosome_length_lift_mismatch"

        expected_b4_lengths[cname] = out_len
        expected_b3_lengths[cname] = b_cur

        # Both chromosome ends MUST be strictly retained (untouched by Step3 edits).
        first, last = lifts[0], lifts[-1]
        if (
            first["kind"] != "retained"
            or first["baseline_start"] != 0
            or first["output_start"] != 0
            or first["baseline_end"] <= 0
        ):
            return False, "left_chromosome_end_modified"
        if (
            last["kind"] != "retained"
            or last["output_end"] != out_len
            or last["baseline_end"] != b_cur
            or last["baseline_end"] <= last["baseline_start"]
        ):
            return False, "right_chromosome_end_modified"
        if min_untouched_end_bp > 0 and b_cur > 2 * min_untouched_end_bp:
            if first["baseline_end"] < min_untouched_end_bp:
                return False, "left_end_within_50kb_modified"
            if (b_cur - last["baseline_start"]) < min_untouched_end_bp:
                return False, "right_end_within_50kb_modified"

        for lift in lifts:
            if lift["kind"] != "replacement":
                continue
            eid = lift.get("edit_id")
            if not isinstance(eid, str) or eid not in edits_by_id or eid in seen_edits:
                return False, "unknown_or_duplicate_replacement_edit"
            seen_edits.add(eid)
            edit = edits_by_id[eid]
            if (
                edit.get("chromosome") != cname
                or edit.get("start") != lift["baseline_start"]
                or edit.get("end") != lift["baseline_end"]
            ):
                return False, "replacement_lift_edit_mismatch"
            if edit["start"] <= 0 or edit["end"] >= b_cur:
                return False, "edit_touches_chromosome_end"
            total_edit_bp += max(edit["end"] - edit["start"], lift["output_end"] - lift["output_start"])
            gids = edit.get("gap_ids")
            if not isinstance(gids, list) or not gids:
                return False, "edit_missing_gap_ids"
            for gid in gids:
                gap = gap_by_id.get(gid)
                if (
                    gap is None
                    or gap.get("chromosome") != cname
                    or type(gap.get("start")) is not int
                    or type(gap.get("end")) is not int
                    or gap["start"] <= 0
                    or gap["end"] >= b_cur
                    or gap["start"] >= gap["end"]
                ):
                    return False, "edit_gap_not_strictly_interior"

    if seen_edits != set(edits_by_id):
        return False, "unaccounted_step3_edits"

    # Cross-check actual Step4 FASTA chromosome names & lengths against final_path.json.
    try:
        actual_b4_lengths = _fasta_chromosome_lengths(baseline)
    except Exception:
        return False, "step4_fasta_unreadable"
    if actual_b4_lengths != expected_b4_lengths:
        return False, "step4_chromosome_inventory_mismatch"

    # Cross-check B3 chromosome names & exact lengths against B3 FASTA / receipt depth summary.
    if step3_baseline is not None:
        b3_path = Path(step3_baseline)
        if b3_path.is_symlink() or not b3_path.is_file():
            return False, "step3_baseline_missing"
        try:
            actual_b3_lengths = _fasta_chromosome_lengths(b3_path)
        except Exception:
            return False, "step3_baseline_unreadable"
        if actual_b3_lengths != expected_b3_lengths:
            return False, "step3_chromosome_inventory_mismatch"
    if isinstance(step3_depth_summary, dict) and step3_depth_summary:
        if set(step3_depth_summary) != set(expected_b3_lengths):
            return False, "step3_depth_summary_chromosome_mismatch"

    total_b3_bp = sum(expected_b3_lengths.values())
    if max_total_edit_frac > 0 and total_b3_bp >= 200_000 and total_edit_bp > max_total_edit_frac * total_b3_bp:
        return False, "step3_edit_fraction_exceeded"

    if audit_paralogs and step3_baseline is not None:
        paralog_ok, _ = audit_inserted_sequence_paralogs(
            Path(step3_baseline),
            baseline,
            final_path,
            threads=threads,
            terminal_window_bp=terminal_window_bp,
        )
        if not paralog_ok:
            return False, "inserted_sequence_paralog_detected"

    return True, "gap_interior_only_edits"


def _set_readonly_tree(directory: Path) -> None:
    for product in directory.iterdir():
        if product.is_file() and not product.is_symlink():
            product.chmod(product.stat().st_mode & ~0o222)


def _verify_dir_no_symlinks(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ToolError(f"invalid read-subtraction cache directory: {directory}")
    for member in directory.iterdir():
        if member.is_symlink():
            raise ToolError(f"refusing symlink in read-subtraction cache: {member}")


def _entry_from_receipt(
    *,
    sub_dir: Path,
    sub_key: str,
    receipt: dict,
    receipt_path: Path,
    cache_hit: bool,
    reused_from_step3: bool,
    reuse_reason: str | None = None,
) -> dict:
    return {
        "schema": CACHE_SCHEMA,
        "mode": receipt["mode"],
        "platform": receipt["platform"],
        "cache_hit": cache_hit,
        "reused_from_step3": reused_from_step3,
        "reuse_reason": reuse_reason,
        "sub_key": sub_key,
        "directory": str(sub_dir),
        "receipt_path": str(receipt_path),
        "receipt_sha256": sha256_file(receipt_path),
        "output_fasta": receipt["output_fasta"]["path"],
        "output_fai": receipt["output_fai"]["path"] if receipt.get("output_fai") else None,
        "parent_fasta": receipt["parent_fasta"]["path"],
        "baseline_fasta": receipt["baseline_fasta"]["path"],
        "baseline_sha256": receipt["baseline_fasta"]["sha256"],
        "subtracted_ids": receipt["subtracted_ids"]["path"],
        "terminal_safe": receipt.get("terminal_safe"),
        "minimap_filter": receipt.get("options", {}).get("minimap_filter"),
        "motif": receipt.get("options", {}).get("motif"),
        "counts": receipt.get("counts", {}),
        "fail_closed_reason": receipt.get("fail_closed_reason"),
    }


def verify_subtraction_entry(entry: dict, *, platform: str, parent_fasta: Path) -> dict:
    """Fail-closed cryptographic verification of a cached ReadSubtraction entry."""
    _, read_sub = _load_degap_modules()
    receipt_path = Path(entry["receipt_path"])
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise ToolError(f"missing read-subtraction receipt: {receipt_path}")
    actual_sha = sha256_file(receipt_path)
    if actual_sha != entry.get("receipt_sha256"):
        raise ToolError(f"tampered read-subtraction receipt: {receipt_path}")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        read_sub.verify(
            receipt,
            platform=platform,
            output=entry["output_fasta"],
            baseline=entry["baseline_fasta"],
            parent=parent_fasta,
            strict=strict_verify(),
        )
    except Exception as exc:
        raise ToolError(f"read-subtraction receipt verification failed: {exc}") from exc
    return receipt


def prepare_read_subtraction(
    conversion: dict,
    baseline: Path,
    platform: str,
    *,
    mode: str = "off",
    threads: int = 1,
    policy: dict | None = None,
    motif: str | None = None,
    edge: int = 500,
    min_gap_dist: int | None = None,
    tel_n: int = 100,
    tel_r: float = 0.6,
    tel_mm: int = 0,
    allow_step3_reuse: bool = False,
) -> dict | None:
    """Run or reuse cached whole-genome ReadSubtraction for one converted read library."""
    if mode == "off":
        return None
    if mode not in ("shadow", "auto"):
        raise ToolError(f"unsupported read_subtraction mode: {mode!r}")
    if platform not in ("hifi", "ont"):
        raise ToolError(f"unsupported read_subtraction platform: {platform!r}")
    if type(threads) is not int or threads < 1:
        raise ToolError("read_subtraction threads must be a positive integer")

    read_store, read_sub = _load_degap_modules()
    parent_fasta = Path(conversion["fasta"]).resolve(strict=True)
    parent_dir = parent_fasta.parent
    conversion_json = parent_dir / "conversion.json"
    if conversion_json.is_symlink() or not conversion_json.is_file():
        raise ToolError(f"missing conversion receipt for read subtraction: {conversion_json}")

    baseline_resolved = Path(baseline).resolve(strict=True)
    if baseline_resolved.is_symlink() or not baseline_resolved.is_file():
        raise ToolError(f"invalid baseline FASTA for read subtraction: {baseline}")

    motif_norm = _normalize_motif(motif)
    parent_stats = read_store.fasta_stats(parent_fasta, directory=parent_dir)
    seed_len = int(parent_stats["SeedLength"])
    normalized_policy = dict(policy) if isinstance(policy, dict) else {}
    raw_filter = normalized_policy.get("minimap_filter")
    minimap_filter_norm = (
        read_sub._normalize_minimap_filter(raw_filter)
        if raw_filter is not None and str(raw_filter).strip()
        else None
    )
    mid_occ_bounds = read_sub._normalize_mid_occ_bounds(platform, minimap_filter_norm, None, None)
    opts = {
        "seed_len": seed_len,
        "edge": int(edge),
        "motif": motif_norm,
        "min_gap_dist": min_gap_dist,
        "tel_n": int(tel_n),
        "tel_r": float(tel_r),
        "tel_mm": int(tel_mm),
    }
    if minimap_filter_norm is not None:
        opts["minimap_filter"] = minimap_filter_norm
    if mid_occ_bounds is not None:
        opts["mid_occ_bounds"] = [mid_occ_bounds[0], mid_occ_bounds[1]]

    conversion_key = parent_dir.name
    conversion_sha = sha256_file(conversion_json)
    baseline_sha = _resolve_baseline_sha256(baseline_resolved)
    engine_sha = sha256_file(DEGAP_CORE_BIN / "ReadSubtraction.py")
    mapper_identity = _minimap2_identity()
    is_strict = strict_verify()

    key_binding = {
        "schema": CACHE_SCHEMA,
        "conversion_key": conversion_key,
        "conversion_sha256": conversion_sha,
        "platform": platform,
        "mode": mode,
        "baseline_path": str(baseline_resolved),
        "baseline_sha256": baseline_sha,
        "policy": normalized_policy,
        "options": opts,
        "engine_sha256": engine_sha,
        "minimap2": mapper_identity,
    }
    sub_key = fingerprint(key_binding)
    sub_root = parent_dir / "subtracted"
    sub_dir = sub_root / sub_key

    if sub_root.is_symlink():
        raise ToolError(f"refusing symlinked read-subtraction cache root: {sub_root}")

    with _conversion_flight(sub_root, [str(parent_fasta), platform, mode]):
        # 1. Exact cache hit (fail-closed on any corruption or tampering).
        if sub_dir.exists() or sub_dir.is_symlink():
            _verify_dir_no_symlinks(sub_dir)
            receipt_path = sub_dir / "read-subtraction.json"
            binding_path = sub_dir / "cache-binding.json"
            if receipt_path.is_symlink() or not receipt_path.is_file():
                raise ToolError(f"incomplete read-subtraction cache entry: {sub_dir}")
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                if receipt.get("mode") != mode or receipt.get("options") != opts:
                    raise ValueError("cached read-subtraction receipt options mismatch")
                read_sub.verify(
                    receipt,
                    platform=platform,
                    parent=parent_fasta,
                    baseline=baseline_resolved,
                    strict=is_strict,
                    verified_baseline_sha256=baseline_sha,
                )
            except Exception as exc:
                raise ToolError(f"existing read-subtraction cache is corrupted or tampered: {exc}") from exc
            if binding_path.exists() or binding_path.is_symlink():
                saved_binding = _read_regular_json(binding_path)
                if (
                    saved_binding is None
                    or saved_binding.get("binding") != key_binding
                    or saved_binding.get("receipt_sha256") != sha256_file(receipt_path)
                ):
                    raise ToolError(f"tampered read-subtraction cache binding: {binding_path}")
            return _entry_from_receipt(
                sub_dir=sub_dir,
                sub_key=sub_key,
                receipt=receipt,
                receipt_path=receipt_path,
                cache_hit=True,
                reused_from_step3=False,
            )

        # 2. Step3 -> Step4 safe reuse: scan sibling entries for the same conversion,
        #    platform, mode, policy, mapper, and motif whose baseline is a verified ancestor.
        if allow_step3_reuse and sub_root.is_dir():
            for cand in sorted(sub_root.iterdir()):
                if cand.name.startswith(".") or cand == sub_dir or cand.is_symlink() or not cand.is_dir():
                    continue
                binding_path = cand / "cache-binding.json"
                receipt_path = cand / "read-subtraction.json"
                saved_binding = _read_regular_json(binding_path)
                cand_receipt_raw = _read_regular_json(receipt_path)
                if saved_binding is not None:
                    b = saved_binding.get("binding") or {}
                    if (
                        b.get("schema") != CACHE_SCHEMA
                        or b.get("conversion_key") != conversion_key
                        or b.get("conversion_sha256") != conversion_sha
                        or b.get("platform") != platform
                        or b.get("mode") != mode
                        or b.get("policy") != normalized_policy
                        or b.get("options") != opts
                        or b.get("engine_sha256") != engine_sha
                        or b.get("minimap2") != mapper_identity
                    ):
                        continue
                    cand_baseline_sha = b.get("baseline_sha256")
                    cand_baseline_raw = b.get("baseline_path")
                else:
                    if (
                        cand_receipt_raw is None
                        or cand_receipt_raw.get("platform") != platform
                        or cand_receipt_raw.get("mode") != mode
                        or cand_receipt_raw.get("options") != opts
                    ):
                        continue
                    mm = cand_receipt_raw.get("minimap2") or {}
                    if mm.get("version") != mapper_identity["version"] or mm.get("sha256") != mapper_identity["sha256"]:
                        continue
                    cand_baseline_sha = (cand_receipt_raw.get("baseline_fasta") or {}).get("sha256")
                    cand_baseline_raw = (cand_receipt_raw.get("baseline_fasta") or {}).get("path")
                if not isinstance(cand_baseline_sha, str) or len(cand_baseline_sha) != 64:
                    continue
                # N3: if the historical Step3 baseline moved/vanished/was replaced at its old path,
                # skip this sibling cleanly and fall back to fresh classification against Step4's baseline.
                cand_b3_path = Path(cand_baseline_raw) if isinstance(cand_baseline_raw, str) and cand_baseline_raw else None
                if cand_b3_path is None or cand_b3_path.is_symlink() or not cand_b3_path.is_file():
                    continue
                try:
                    if _resolve_baseline_sha256(cand_b3_path) != cand_baseline_sha:
                        continue
                except OSError:
                    continue
                ok, reason = verify_step3_to_step4_ancestry(
                    baseline_resolved,
                    cand_baseline_sha,
                    step3_baseline=cand_b3_path,
                    step3_depth_summary=(cand_receipt_raw or {}).get("depth_summary"),
                    threads=threads,
                )
                if not ok:
                    continue
                # Candidate matches ancestry + policy + motif + intact B3: fail-closed verify cache integrity!
                _verify_dir_no_symlinks(cand)
                if receipt_path.is_symlink() or not receipt_path.is_file():
                    raise ToolError(f"missing Step3 read-subtraction receipt: {receipt_path}")
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    if receipt.get("mode") != mode or receipt.get("options") != opts:
                        raise ValueError("Step3 read-subtraction options mismatch")
                    if (receipt.get("baseline_fasta") or {}).get("sha256") != cand_baseline_sha:
                        raise ValueError("Step3 read-subtraction baseline digest mismatch")
                    read_sub.verify(
                        receipt,
                        platform=platform,
                        parent=parent_fasta,
                        baseline=cand_b3_path,
                        strict=is_strict,
                        verified_baseline_sha256=cand_baseline_sha,
                    )
                except Exception as exc:
                    raise ToolError(f"Step3 read-subtraction cache verification failed: {exc}") from exc
                if saved_binding is not None and saved_binding.get("receipt_sha256") != sha256_file(receipt_path):
                    raise ToolError(f"Step3 read-subtraction cache binding tampered: {binding_path}")
                return _entry_from_receipt(
                    sub_dir=cand,
                    sub_key=cand.name,
                    receipt=receipt,
                    receipt_path=receipt_path,
                    cache_hit=True,
                    reused_from_step3=True,
                    reuse_reason=reason,
                )

        # 3. Cache miss: run ReadSubtraction once, publish atomically, seal 0o444.
        sub_root.mkdir(parents=True, exist_ok=True)
        read_sub.run(
            parent_fasta,
            baseline_resolved,
            platform,
            sub_dir,
            mode=mode,
            threads=threads,
            seed_len=seed_len,
            edge=edge,
            motif=motif_norm,
            min_gap_dist=min_gap_dist,
            tel_n=tel_n,
            tel_r=tel_r,
            tel_mm=tel_mm,
            minimap_filter=minimap_filter_norm,
            baseline_sha256=baseline_sha,
            strict=is_strict,
        )
        receipt_path = sub_dir / "read-subtraction.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        read_sub.verify(
            receipt,
            platform=platform,
            parent=parent_fasta,
            baseline=baseline_resolved,
            strict=is_strict,
            verified_baseline_sha256=baseline_sha,
        )
        binding_payload = {
            "schema": CACHE_SCHEMA,
            "binding": key_binding,
            "receipt_sha256": sha256_file(receipt_path),
        }
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=sub_dir, prefix=".cache-binding.", delete=False
        ) as handle:
            tmp_binding = Path(handle.name)
            try:
                handle.write(json.dumps(binding_payload, sort_keys=True, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                os.replace(tmp_binding, sub_dir / "cache-binding.json")
            finally:
                tmp_binding.unlink(missing_ok=True)
        _set_readonly_tree(sub_dir)
        return _entry_from_receipt(
            sub_dir=sub_dir,
            sub_key=sub_key,
            receipt=receipt,
            receipt_path=receipt_path,
            cache_hit=False,
            reused_from_step3=False,
        )


def _read_internal_mode_env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val not in READ_SUBTRACTION_MODES:
        raise ToolError(f"{name}: must be one of {', '.join(READ_SUBTRACTION_MODES)}")
    return val


def _read_internal_min_targets_env() -> int:
    raw = os.environ.get(ENV_READ_SUBTRACTION_ONT_MIN_TARGETS)
    if raw is None or not raw.strip():
        return DEFAULT_READ_SUBTRACTION_ONT_MIN_TARGETS
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ToolError(f"{ENV_READ_SUBTRACTION_ONT_MIN_TARGETS}: invalid integer") from exc
    if parsed < 0:
        raise ToolError(f"{ENV_READ_SUBTRACTION_ONT_MIN_TARGETS}: must be nonnegative")
    return parsed


def _conversion_total_bp(conversion: dict) -> int | None:
    raw = conversion.get("bases")
    if isinstance(raw, int) and raw > 0:
        return raw
    try:
        read_store, _ = _load_degap_modules()
        fasta = Path(conversion["fasta"])
        stats = read_store.fasta_stats(fasta, directory=fasta.parent)
        tot = int(stats.get("TolalLenth") or 0)
        return tot if tot > 0 else None
    except Exception:
        return None


def resolve_platform_subtraction_modes(
    conversions: dict,
    *,
    mode: str = "auto",
    target_count: int | None = None,
    baseline_bp: int | None = None,
    hifi_override: str | None = None,
    ont_override: str | None = None,
    ont_min_targets: int | None = None,
    min_hifi_depth: float = DEFAULT_MIXED_MIN_HIFI_DEPTH,
) -> dict[str, str]:
    """Internal platform-aware ReadSubtraction scheduler.

    Global ``auto`` default:
    - Both ``hifi`` and ``ont`` (across ``hifi``-only, ``ont``-only, and ``mixed``)
      run ``auto`` ReadSubtraction by default so DEGAP gap/telomere extension and
      ``teloclip``/``telocomp`` ``v2`` ``terminal_safe`` caching all reuse one
      subtracted pool per platform.
    - Internal env overrides (``CGAT_DEGAP_READ_SUBTRACTION_{HIFI,ONT}``,
      ``CGAT_DEGAP_READ_SUBTRACTION_ONT_MIN_TARGETS``) remain supported for
      targeted diagnostics/gating.
    """
    if mode not in READ_SUBTRACTION_MODES:
        raise ToolError(f"unsupported read_subtraction mode: {mode!r}")
    hifi_ov = hifi_override if hifi_override is not None else _read_internal_mode_env(ENV_READ_SUBTRACTION_HIFI)
    ont_ov = ont_override if ont_override is not None else _read_internal_mode_env(ENV_READ_SUBTRACTION_ONT)
    for label, val in (("hifi", hifi_ov), ("ont", ont_ov)):
        if val is not None and val not in READ_SUBTRACTION_MODES:
            raise ToolError(f"unsupported read_subtraction_{label} override: {val!r}")
    min_targets = _read_internal_min_targets_env() if ont_min_targets is None else int(ont_min_targets)
    if min_targets < 0:
        raise ToolError("ont_min_targets must be nonnegative")

    platforms = [k for k in conversions if k in ("hifi", "ont")]
    if not platforms:
        return {}
    resolved: dict[str, str] = {}
    for kind in platforms:
        ov = hifi_ov if kind == "hifi" else ont_ov
        if ov is not None:
            resolved[kind] = ov
        elif mode != "auto":
            resolved[kind] = mode
        elif kind == "hifi":
            resolved[kind] = "auto"
        else:
            if target_count is not None and int(target_count) < min_targets:
                resolved[kind] = "off"
            else:
                resolved[kind] = "auto"
    return resolved


def find_verified_terminal_safe_pool(
    conversion: dict | Path | str,
    baseline: Path | str,
    platform: str,
    *,
    policy: dict | None = None,
    allow_step3_reuse: bool = True,
    threads: int = 8,
) -> dict | None:
    """Read-only lookup for a verified ReadSubtraction terminal_safe IDs subset matching ``policy``.

    Returns a verified dict suitable for ``TelomereAlignmentCache.get_or_produce(..., subset_spec=...)``,
    or ``None`` (automatically falling back to full-library v1 cache) on any mismatch or missing entry.
    """
    if platform not in ("hifi", "ont"):
        return None
    try:
        read_store, read_sub = _load_degap_modules()
        raw_parent = conversion["fasta"] if isinstance(conversion, dict) else conversion
        parent_fasta = Path(raw_parent).resolve(strict=True)
        parent_dir = parent_fasta.parent
        conversion_json = parent_dir / "conversion.json"
        parent_fai = Path(str(parent_fasta) + ".fai")
        baseline_resolved = Path(baseline).resolve(strict=True)
        if (
            parent_fasta.is_symlink()
            or not parent_fasta.is_file()
            or conversion_json.is_symlink()
            or not conversion_json.is_file()
            or parent_fai.is_symlink()
            or not parent_fai.is_file()
            or baseline_resolved.is_symlink()
            or not baseline_resolved.is_file()
        ):
            return None
        sub_root = parent_dir / "subtracted"
        if sub_root.is_symlink() or not sub_root.is_dir():
            return None
        normalized_policy = dict(policy) if isinstance(policy, dict) else {}
        raw_filter = normalized_policy.get("minimap_filter")
        want_filter = (
            read_sub._normalize_minimap_filter(raw_filter)
            if raw_filter is not None and str(raw_filter).strip()
            else None
        )
        conversion_key = parent_dir.name
        conversion_sha = sha256_file(conversion_json)
        baseline_sha = _resolve_baseline_sha256(baseline_resolved)
        engine_sha = sha256_file(DEGAP_CORE_BIN / "ReadSubtraction.py")
        mapper_identity = _minimap2_identity()
        is_strict = strict_verify()
    except Exception:
        return None

    # Prefer exact baseline match over Step3->Step4 ancestry match.
    exact_match = None
    ancestry_match = None
    for cand in sorted(sub_root.iterdir()):
        if cand.name.startswith(".") or cand.is_symlink() or not cand.is_dir():
            continue
        binding_path = cand / "cache-binding.json"
        receipt_path = cand / "read-subtraction.json"
        saved_binding = _read_regular_json(binding_path)
        receipt = _read_regular_json(receipt_path)
        if saved_binding is None or receipt is None:
            continue
        b = saved_binding.get("binding") or {}
        if (
            b.get("schema") != CACHE_SCHEMA
            or b.get("conversion_key") != conversion_key
            or b.get("conversion_sha256") != conversion_sha
            or b.get("platform") != platform
            or b.get("mode") != "auto"
            or b.get("policy") != normalized_policy
            or b.get("engine_sha256") != engine_sha
            or b.get("minimap2") != mapper_identity
        ):
            continue
        if receipt.get("mode") != "auto" or receipt.get("index_parts") != 1 or receipt.get("fail_closed_reason") is not None:
            continue
        if "status" in receipt and receipt.get("status") != "completed":
            continue
        if receipt.get("options", {}).get("minimap_filter") != want_filter:
            continue
        ts_info = receipt.get("terminal_safe")
        if not isinstance(ts_info, dict) or not ts_info.get("path") or not ts_info.get("sha256"):
            continue
        ts_path = Path(ts_info["path"])
        if ts_path.is_symlink() or not ts_path.is_file():
            continue
        cand_b_sha = b.get("baseline_sha256")
        cand_b_raw = b.get("baseline_path")
        if not isinstance(cand_b_sha, str) or len(cand_b_sha) != 64:
            continue
        is_exact = cand_b_sha == baseline_sha
        if not is_exact:
            if not allow_step3_reuse or not isinstance(cand_b_raw, str) or not cand_b_raw:
                continue
            cand_b_path = Path(cand_b_raw)
            if cand_b_path.is_symlink() or not cand_b_path.is_file():
                continue
            try:
                if _resolve_baseline_sha256(cand_b_path) != cand_b_sha:
                    continue
            except OSError:
                continue
            ok_anc, _ = verify_step3_to_step4_ancestry(
                baseline_resolved,
                cand_b_sha,
                step3_baseline=cand_b_path,
                step3_depth_summary=receipt.get("depth_summary"),
                min_untouched_end_bp=DEFAULT_END_UNTOUCHED_BP,
                audit_paralogs=True,
                threads=threads,
            )
            if not ok_anc:
                continue
        try:
            _verify_dir_no_symlinks(cand)
            receipt_sha = sha256_file(receipt_path)
            if saved_binding.get("receipt_sha256") != receipt_sha:
                continue
            read_sub.verify(
                receipt,
                platform=platform,
                parent=parent_fasta,
                baseline=baseline_resolved if is_exact else Path(cand_b_raw),
                strict=is_strict,
                verified_baseline_sha256=cand_b_sha,
            )
            spec = {
                "pool_kind": "terminal_safe",
                "ids_gz_path": ts_path,
                "ids_gz_sha256": str(ts_info["sha256"]),
                "parent_fai_path": parent_fai,
                "parent_fai_sha256": sha256_file(parent_fai),
                "read_subtraction_receipt_sha256": receipt_sha,
                "read_subtraction_policy": dict(normalized_policy),
                "reads": int(ts_info.get("reads") or 0),
                "bp": int(ts_info.get("bp") or 0),
            }
        except Exception:
            continue
        if is_exact:
            exact_match = spec
            break
        if ancestry_match is None:
            ancestry_match = spec
    return exact_match or ancestry_match


def find_verified_terminal_safe_residual(
    conversion: dict | Path | str,
    baseline_fasta: Path | str,
    platform: str | None = None,
    *,
    policy: dict | None = None,
    allow_step3_reuse: bool = True,
    threads: int = 8,
) -> dict | None:
    """Strictly read-only lookup for an already-computed verified ReadSubtraction residual FASTA.

    Returns a verified ``pool_kind="filtered"`` spec dict ONLY when an existing
    ``<converted_dir>/subtracted/<key>/read-subtraction.json`` passes all fail-closed checks:
    - ``mode == "auto"`` (never ``shadow`` or ``off``) and not degraded (``index_parts == 1``,
      ``fail_closed_reason is None``; if ``status`` is present it must be ``"completed"``),
    - exact parent converted FASTA & ``conversion.json`` seal match,
    - exact baseline SHA-256 match (or verified Step3->Step4 gap-interior-only ancestry when
      ``allow_step3_reuse=True``),
    - exact mapper policy & binary identity match,
    - non-empty verified residual FASTA (``filtered_<platform>.fa``) + ``.fai``,
    - verified ``terminal_safe`` metadata present on the receipt.

    NOTE: ``filtered_<platform>.fa`` is NOT lossless for secondary terminal alignments
    (``tp:A:S`` within 50 kb of a chromosome end on reads whose primary alignment is deep
    interior). Lossless telomere alignment consumers (``TelomereAlignmentCache``, ``teloclip``,
    ``telocomp``) MUST use :func:`find_verified_terminal_safe_pool` (``pool_kind="terminal_safe"``),
    never this residual FASTA helper.

    Returns ``None`` cleanly (zero errors, zero ReadSubtraction execution) when no matching
    verified residual pool exists.
    """
    if platform is not None and platform not in ("hifi", "ont"):
        return None
    try:
        _, read_sub = _load_degap_modules()
        raw_parent = conversion["fasta"] if isinstance(conversion, dict) else conversion
        parent_fasta = Path(raw_parent).resolve(strict=True)
        parent_dir = parent_fasta.parent
        conversion_json = parent_dir / "conversion.json"
        parent_fai = Path(str(parent_fasta) + ".fai")
        baseline_resolved = Path(baseline_fasta).resolve(strict=True)
        if (
            parent_fasta.is_symlink()
            or not parent_fasta.is_file()
            or conversion_json.is_symlink()
            or not conversion_json.is_file()
            or baseline_resolved.is_symlink()
            or not baseline_resolved.is_file()
        ):
            return None
        sub_root = parent_dir / "subtracted"
        if sub_root.is_symlink() or not sub_root.is_dir():
            return None
        normalized_policy = dict(policy) if isinstance(policy, dict) else {}
        raw_filter = normalized_policy.get("minimap_filter")
        want_filter = (
            read_sub._normalize_minimap_filter(raw_filter)
            if raw_filter is not None and str(raw_filter).strip()
            else None
        )
        conversion_key = parent_dir.name
        conversion_sha = sha256_file(conversion_json)
        baseline_sha = _resolve_baseline_sha256(baseline_resolved)
        engine_sha = sha256_file(DEGAP_CORE_BIN / "ReadSubtraction.py")
        mapper_identity = _minimap2_identity()
        is_strict = strict_verify()
        parent_fai_ok = not parent_fai.is_symlink() and parent_fai.is_file()
        parent_fai_sha = sha256_file(parent_fai) if parent_fai_ok else None
    except Exception:
        return None

    exact_match = None
    ancestry_match = None
    for cand in sorted(sub_root.iterdir()):
        if cand.name.startswith(".") or cand.is_symlink() or not cand.is_dir():
            continue
        binding_path = cand / "cache-binding.json"
        receipt_path = cand / "read-subtraction.json"
        saved_binding = _read_regular_json(binding_path)
        receipt = _read_regular_json(receipt_path)
        if saved_binding is None or receipt is None:
            continue
        b = saved_binding.get("binding") or {}
        cand_platform = b.get("platform")
        if cand_platform not in ("hifi", "ont"):
            continue
        if platform is not None and cand_platform != platform:
            continue
        if (
            b.get("schema") != CACHE_SCHEMA
            or b.get("conversion_key") != conversion_key
            or b.get("conversion_sha256") != conversion_sha
            or b.get("mode") != "auto"
            or b.get("policy") != normalized_policy
            or b.get("engine_sha256") != engine_sha
            or b.get("minimap2") != mapper_identity
        ):
            continue
        if (
            receipt.get("mode") != "auto"
            or receipt.get("platform") != cand_platform
            or receipt.get("index_parts") != 1
            or receipt.get("fail_closed_reason") is not None
        ):
            continue
        if "status" in receipt and receipt.get("status") != "completed":
            continue
        if receipt.get("options", {}).get("minimap_filter") != want_filter:
            continue
        out_info = receipt.get("output_fasta")
        fai_info = receipt.get("output_fai")
        ts_info = receipt.get("terminal_safe")
        if (
            not isinstance(out_info, dict)
            or not out_info.get("path")
            or not isinstance(out_info.get("sha256"), str)
            or len(out_info["sha256"]) != 64
            or not isinstance(fai_info, dict)
            or not fai_info.get("path")
            or not isinstance(fai_info.get("sha256"), str)
            or len(fai_info["sha256"]) != 64
            or not isinstance(ts_info, dict)
            or not ts_info.get("path")
            or not isinstance(ts_info.get("sha256"), str)
            or len(ts_info["sha256"]) != 64
        ):
            continue
        ts_dist = ts_info.get("distance_bp")
        if type(ts_dist) is not int or ts_dist < DEFAULT_END_UNTOUCHED_BP:
            continue
        out_path = Path(out_info["path"])
        fai_path = Path(fai_info["path"])
        ts_path = Path(ts_info["path"])
        if (
            out_path.is_symlink()
            or not out_path.is_file()
            or out_path.stat().st_size <= 0
            or out_path.resolve() == parent_fasta
            or fai_path.is_symlink()
            or not fai_path.is_file()
            or ts_path.is_symlink()
            or not ts_path.is_file()
        ):
            continue
        counts = receipt.get("counts") or {}
        if int(counts.get("output_reads") or 0) <= 0:
            continue
        cand_b_sha = b.get("baseline_sha256")
        cand_b_raw = b.get("baseline_path")
        if not isinstance(cand_b_sha, str) or len(cand_b_sha) != 64:
            continue
        is_exact = cand_b_sha == baseline_sha
        if not is_exact:
            if not allow_step3_reuse or not isinstance(cand_b_raw, str) or not cand_b_raw:
                continue
            cand_b_path = Path(cand_b_raw)
            if cand_b_path.is_symlink() or not cand_b_path.is_file():
                continue
            try:
                if _resolve_baseline_sha256(cand_b_path) != cand_b_sha:
                    continue
            except OSError:
                continue
            ok_anc, _ = verify_step3_to_step4_ancestry(
                baseline_resolved,
                cand_b_sha,
                step3_baseline=cand_b_path,
                step3_depth_summary=receipt.get("depth_summary"),
                min_untouched_end_bp=DEFAULT_END_UNTOUCHED_BP,
                audit_paralogs=True,
                threads=threads,
            )
            if not ok_anc:
                continue
        try:
            _verify_dir_no_symlinks(cand)
            receipt_sha = sha256_file(receipt_path)
            if saved_binding.get("receipt_sha256") != receipt_sha:
                continue
            read_sub.verify(
                receipt,
                platform=cand_platform,
                output=out_path,
                parent=parent_fasta,
                baseline=baseline_resolved if is_exact else Path(cand_b_raw),
                strict=is_strict,
                verified_baseline_sha256=cand_b_sha,
            )
            spec = {
                "pool_kind": "filtered",
                "platform": cand_platform,
                "mode": "auto",
                "output_fasta": out_path,
                "output_fasta_sha256": str(out_info["sha256"]),
                "output_fai": fai_path,
                "output_fai_sha256": str(fai_info["sha256"]),
                "receipt_path": receipt_path,
                "read_subtraction_receipt_sha256": receipt_sha,
                "read_subtraction_policy": dict(normalized_policy),
                "baseline_sha256": cand_b_sha,
                "reused_from_step3": not is_exact,
                "ids_gz_path": ts_path,
                "ids_gz_sha256": str(ts_info["sha256"]),
                "parent_fai_path": parent_fai if parent_fai_ok else None,
                "parent_fai_sha256": parent_fai_sha,
                "reads": int(counts.get("output_reads") or 0),
                "bp": int(counts.get("output_bp") or 0),
                "terminal_safe_reads": int(ts_info.get("reads") or 0),
                "terminal_safe_bp": int(ts_info.get("bp") or 0),
            }
        except Exception:
            continue
        if is_exact:
            exact_match = spec
            break
        if ancestry_match is None:
            ancestry_match = spec
    return exact_match or ancestry_match


def prepare_read_subtraction_for_conversions(
    conversions: dict,
    baseline: Path,
    *,
    mode: str = "auto",
    threads: int = 1,
    policy: dict | None = None,
    motif: str | None = None,
    edge: int = 500,
    min_gap_dist_hifi: int | None = None,
    min_gap_dist_ont: int | None = None,
    tel_n: int = 100,
    tel_r: float = 0.6,
    tel_mm: int = 0,
    allow_step3_reuse: bool = False,
    target_count: int | None = None,
    baseline_bp: int | None = None,
    hifi_override: str | None = None,
    ont_override: str | None = None,
    ont_min_targets: int | None = None,
) -> dict[str, dict]:
    """Run or reuse cached ReadSubtraction for platforms selected by internal scheduling."""
    if not conversions:
        return {}
    if baseline_bp is None and "hifi" in conversions and "ont" in conversions:
        try:
            baseline_bp = sum(_fasta_chromosome_lengths(baseline).values())
        except Exception:
            baseline_bp = None
    platform_modes = resolve_platform_subtraction_modes(
        conversions,
        mode=mode,
        target_count=target_count,
        baseline_bp=baseline_bp,
        hifi_override=hifi_override,
        ont_override=ont_override,
        ont_min_targets=ont_min_targets,
    )
    results: dict[str, dict] = {}
    for kind, conversion in conversions.items():
        if kind not in ("hifi", "ont"):
            continue
        kind_mode = platform_modes.get(kind, "off")
        if kind_mode == "off":
            continue
        min_gap_dist = min_gap_dist_hifi if kind == "hifi" else min_gap_dist_ont
        entry = prepare_read_subtraction(
            conversion,
            baseline,
            kind,
            mode=kind_mode,
            threads=threads,
            policy=policy,
            motif=motif,
            edge=edge,
            min_gap_dist=min_gap_dist,
            tel_n=tel_n,
            tel_r=tel_r,
            tel_mm=tel_mm,
            allow_step3_reuse=allow_step3_reuse,
        )
        if entry is not None:
            results[kind] = entry
    return results
