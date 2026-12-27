"""Construct the default Q0 directly from existing dataset-to-reference PAFs."""
from bisect import bisect_right
import csv
from pathlib import Path
import re
import stat
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from statistics import median

from .common import canonical_json, sha256_bytes, Q_GAP_LENGTH, reverse_complement, stable_id, merged_intervals
from .q0_dataset_backbone import PathScore, guarded_select, select
from .q0_breakpoints import HYBRID_CONSTRUCTION, HYBRID_SELECTOR, arms, clip_hit, CONSTRUCTION, SELECTOR, require
from .q0_sources import merged_intervals as merge_source_intervals
from .q0_sources import Interval, Q0EvidenceError, SourceKey, split_source


MERGE_DIST = 100_000
FOREIGN_BLOCK_MIN_BP = 250_000
FOREIGN_PENALTY_MIN_BP = 1_000_000
FOREIGN_ID_DROP_MAX = 0.04
REDUNDANT_TAIL_MAX_CONTIG_BP = 500_000
REDUNDANT_TAIL_MIN_NEW_REF_BP = 50_000
HYBRID_SLOT_MIN_REF_BP = 1_000_000
HYBRID_SLOT_MIN_GAIN_BP = 500_000
HYBRID_SLOT_MIN_GAIN_FRAC = 0.40
HYBRID_SLOT_MAX_FLANK_OVERLAP_BP = 250_000
HYBRID_SLOT_MAX_FLANK_OVERLAP_FRAC = 0.25
HYBRID_SLOT_GAP_PENALTY_PCT = 1
HYBRID_SLOT_MAX_GAP_PENALTY_PCT = 5
SECONDARY_REF_TOKENS = frozenset(
    {
        'un', 'chrun', 'unplaced', 'alt',
        'mt', 'chrm', 'chrmt', 'mtdna', 'mitochondrion', 'mitochondrial',
        'pt', 'pltd', 'chrc', 'cpdna', 'chloroplast', 'plastid',
    }
)
SECONDARY_REPORT_ROLES = frozenset(
    {'unplaced-scaffold', 'alt-scaffold', 'non-nuclear', 'mitochondrion', 'chloroplast', 'plastid'}
)
SECONDARY_REPORT_LOCATIONS = frozenset(
    {'mitochondrion', 'mitochondrial', 'chloroplast', 'plastid', 'non-nuclear'}
)
SIZE_OUTLIER_MIN_REFS = 4
SIZE_OUTLIER_MIN_MEDIAN_BP = 5_000_000
SIZE_OUTLIER_MAX_LEN_BP = 100_000


def covered_bp(intervals):
    return sum(end - start + 1 for start, end in merged_intervals((s+1, e) for s, e in intervals))


def _merge_half_open(intervals):
    ordered = sorted((s, e) for s, e in intervals if s < e)
    merged = []
    for s, e in ordered:
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def _spans_covered_by(spans, merged_cov):
    if not spans or not merged_cov:
        return False
    starts = [iv[0] for iv in merged_cov]
    any_nonempty = False
    for s, e in spans:
        if s >= e:
            continue
        any_nonempty = True
        idx = bisect_right(starts, s) - 1
        if idx < 0 or e > merged_cov[idx][1]:
            return False
    return any_nonempty


def _uncovered_bp(spans, merged_cov):
    """Return total bp in half-open ``spans`` not covered by sorted disjoint ``merged_cov``."""
    cand_merged = _merge_half_open(spans)
    if not cand_merged:
        return 0
    if not merged_cov:
        return sum(e - s for s, e in cand_merged)
    starts = [iv[0] for iv in merged_cov]
    n_cov = len(merged_cov)
    uncovered = 0
    for s, e in cand_merged:
        cur = s
        idx = max(0, bisect_right(starts, s) - 1)
        while idx < n_cov:
            ms, me = merged_cov[idx]
            if ms >= e:
                break
            if me > cur:
                if ms > cur:
                    uncovered += ms - cur
                cur = me
                if cur >= e:
                    break
            idx += 1
        if cur < e:
            uncovered += e - cur
    return uncovered


def _trusted_hit(mq, is_window=False):
    return (10 <= mq < 255) or (mq == 255 and is_window)


def _foreign_spill_qualifying(trusted, target):
    """Collect on-target query intervals and qualifying collinear foreign blocks per foreign chromosome."""
    on_target = [h for h in trusted if h[3] == target]
    on_q_ivs = [h[:2] for h in on_target]
    on_q_cov = covered_bp(on_q_ivs)
    on_bl = sum(h[9] for h in on_target if len(h) >= 10)
    on_id = (sum(h[8] for h in on_target if len(h) >= 10) / on_bl) if on_bl > 0 else 1.0
    min_id = max(0.0, on_id - FOREIGN_ID_DROP_MAX)
    by_foreign = defaultdict(list)
    for h in trusted:
        if h[3] == target:
            continue
        if len(h) >= 10 and h[9] > 0 and (h[8] / h[9]) < min_id:
            continue
        by_foreign[(h[3], h[2])].append((h[0], h[1], h[4], h[5]))
    qualifying_by_chr = defaultdict(list)
    for (foreign_chr, strand), spans in by_foreign.items():
        for block in merge_collinear_blocks(spans, strand):
            if block[6] >= FOREIGN_BLOCK_MIN_BP:
                qualifying_by_chr[foreign_chr].extend(block[4])
    return on_q_ivs, on_q_cov, dict(qualifying_by_chr)


def _foreign_spill_by_target(trusted, target):
    """Return per-foreign-chromosome qualifying off-target query bases ``{foreign_chr: bp}``."""
    on_q_ivs, on_q_cov, qualifying_by_chr = _foreign_spill_qualifying(trusted, target)
    per_chr = {}
    for foreign_chr, q_ivs in qualifying_by_chr.items():
        bp = covered_bp(on_q_ivs + q_ivs) - on_q_cov
        if bp > 0:
            per_chr[foreign_chr] = bp
    return per_chr


def _foreign_spill_bp(trusted, target):
    """Measure off-target query bases backed by collinear foreign-chromosome blocks.

    Windowed alignments (MAPQ=255) and tandem/pericentromeric satellite repeats
    can produce hundreds of short, lower-identity hits dispersed across many
    chromosomes. Require foreign hits to remain near this contig's own on-target
    alignment identity and form per-(chromosome, strand) collinear blocks of at
    least FOREIGN_BLOCK_MIN_BP before counting query bases outside target.
    """
    on_q_ivs, on_q_cov, qualifying_by_chr = _foreign_spill_qualifying(trusted, target)
    if not qualifying_by_chr:
        return 0
    qualifying = [iv for ivs in qualifying_by_chr.values() for iv in ivs]
    return covered_bp(on_q_ivs + qualifying) - on_q_cov


def _can_merge_blocks(left, right, strand):
    r_gap = right[2] - left[3]
    q_gap = (right[0] - left[1]) if strand == '+' else (left[0] - right[1])
    limit = max(MERGE_DIST, min(left[6], right[6]))
    return r_gap >= -limit and q_gap >= -limit and abs(r_gap - q_gap) <= limit


def merge_collinear_blocks(spans, strand):
    """Merge collinear query/reference hits symmetrically on '+' and '-' strands."""
    ordered = sorted(spans, key=lambda row: (row[2], row[3], row[0], row[1]))
    blocks = []  # [qs, qe, rs, re, q_ivs, r_ivs, q_cov]
    for qs, qe, rs, re in ordered:
        cand = [qs, qe, rs, re, [(qs, qe)], [(rs, re)], qe - qs]
        best_idx = None
        best_key = None
        for idx in range(len(blocks) - 1, -1, -1):
            block = blocks[idx]
            if _can_merge_blocks(block, cand, strand):
                r_gap = rs - block[3]
                q_gap = (qs - block[1]) if strand == '+' else (block[0] - qe)
                key = (-block[6], abs(r_gap - q_gap), abs(r_gap))
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
        if best_idx is not None:
            block = blocks[best_idx]
            block[0] = min(block[0], qs)
            block[1] = max(block[1], qe)
            block[2] = min(block[2], rs)
            block[3] = max(block[3], re)
            block[4].append((qs, qe))
            block[5].append((rs, re))
            block[6] = covered_bp(block[4])
        else:
            blocks.append(cand)
    changed = True
    while changed and len(blocks) > 1:
        changed = False
        blocks.sort(key=lambda block: (block[2], -block[3]))
        merged = []
        for block in blocks:
            best_idx = None
            best_key = None
            for idx in range(len(merged) - 1, -1, -1):
                left = merged[idx]
                if _can_merge_blocks(left, block, strand):
                    r_gap = block[2] - left[3]
                    q_gap = (block[0] - left[1]) if strand == '+' else (left[0] - block[1])
                    key = (-left[6], abs(r_gap - q_gap), abs(r_gap))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_idx = idx
            if best_idx is not None:
                left = merged[best_idx]
                left[0] = min(left[0], block[0])
                left[1] = max(left[1], block[1])
                left[2] = min(left[2], block[2])
                left[3] = max(left[3], block[3])
                left[4].extend(block[4])
                left[5].extend(block[5])
                left[6] = covered_bp(left[4])
                changed = True
            else:
                merged.append(block)
        blocks = merged
    return blocks


def place_contig(hits, length):
    """Choose a locus by supported query bases and bound placement to the primary collinear block.

    Evaluates chromosome assignment across both strands combined so single-chromosome
    contigs spanning large cultivar inversions are retained, then selects the dominant
    strand on the winning chromosome (abstaining on exact strand ties).
    """
    groups = defaultdict(list)
    by_target = defaultdict(list)
    for hit in hits:
        qs, qe, strand, target, start, end, mq = hit[:7]
        is_window = bool(hit[7]) if len(hit) > 7 else False
        if _trusted_hit(mq, is_window):
            span = (qs, qe, start, end)
            groups[target, strand].append(span)
            by_target[target].append(span)
    if not groups:
        return None
    target_scores = {
        target: covered_bp((qs, qe) for qs, qe, _, _ in spans)
        for target, spans in by_target.items()
    }
    best_target = max(target_scores.values())
    target_winners = [target for target, score in target_scores.items() if score == best_target]
    if len(target_winners) != 1 or 2 * best_target <= length:
        return None
    target = target_winners[0]
    strand_scores = {
        strand: covered_bp((qs, qe) for qs, qe, _, _ in spans)
        for (tgt, strand), spans in groups.items()
        if tgt == target
    }
    best_strand = max(strand_scores.values())
    strand_winners = [strand for strand, score in strand_scores.items() if score == best_strand]
    if len(strand_winners) != 1:
        return None
    strand = strand_winners[0]
    blocks = merge_collinear_blocks(groups[target, strand], strand)
    primary = max(blocks, key=lambda block: (block[6], covered_bp(block[5]), -block[2], block[3]))
    return target, strand, primary[2], primary[3]


def secondary_refs(root, refs):
    report_excluded = {}
    report = root / 'assembly_report.txt'
    if report.is_file():
        with report.open() as stream:
            for row in csv.reader((s for s in stream if s.strip() and not s.startswith('#')), delimiter='\t'):
                role = row[1].strip().lower() if len(row) > 1 else ''
                loc_type = row[3].strip().lower() if len(row) > 3 else ''
                asm_unit = row[7].strip().lower() if len(row) > 7 else ''
                is_secondary = (
                    role in SECONDARY_REPORT_ROLES
                    or loc_type in SECONDARY_REPORT_LOCATIONS
                    or asm_unit == 'non-nuclear'
                )
                for i in (0, 4, 6, 9):
                    if i < len(row) and row[i] != 'na':
                        report_excluded[row[i]] = is_secondary
    excluded = {
        r
        for r in refs
        if (
            report_excluded[r]
            if r in report_excluded
            else bool(set(re.split(r'[_.:-]+', r.lower())) & SECONDARY_REF_TOKENS)
        )
    }
    if isinstance(refs, dict):
        remaining = [r for r in refs if r not in excluded]
        large_lengths = [int(refs[r]) for r in remaining if int(refs[r]) >= SIZE_OUTLIER_MAX_LEN_BP]
        if len(large_lengths) >= SIZE_OUTLIER_MIN_REFS:
            med = median(large_lengths)
            if med >= SIZE_OUTLIER_MIN_MEDIAN_BP:
                for r in remaining:
                    if r in report_excluded:
                        continue
                    length = int(refs[r])
                    if length < SIZE_OUTLIER_MAX_LEN_BP and length * 200 < med:
                        excluded.add(r)
    return excluded


def host_intervals(host, candidate, strand, sequence):
    """Project only fully spanned reference holes with unambiguous flanking query ends."""
    left, right = defaultdict(set), defaultdict(set)
    for hit in host:
        qs, qe, _, _, start, end = hit[:6]
        left[end].add(qe if strand == '+' else qs)
        right[start].add(qs if strand == '+' else qe)
    union = merged_intervals((h[4] + 1, h[5]) for h in host)
    windows = []
    for (_, lo), (next_start, _) in zip(union, union[1:]):
        hi = next_start - 1
        if not any(s <= lo and hi <= e for s, e in candidate):
            continue
        if len(left[lo]) != 1 or len(right[hi]) != 1:
            continue
        a, b = next(iter(left[lo])), next(iter(right[hi]))
        if strand == '-':
            a, b = b, a
        if a >= b:
            continue
        gaps = [(a+m.start(), a+m.end()) for m in SOURCE_GAP.finditer(sequence[a:b])
                if (not a+m.start() or sequence[a+m.start()-1] != 'N')
                and (a+m.end() == len(sequence) or sequence[a+m.end()] != 'N')]
        windows.append(dict(reference=[lo, hi], source=[a, b], source_gaps=gaps))
    return windows


SOURCE_GAP = re.compile(r'N{%d,}' % Q_GAP_LENGTH)


def dataset_paths(
    ds,
    paf,
    refs,
    eligible,
    sequences,
    internal=None,
    row_index=None,
    informative=None,
    cuts=None,
    reviews=(),
    spill_details=None,
    slot_catalog=None,
    runways=None,
):
    queries = defaultdict(list)
    indexed = defaultdict(list)
    seen_edges = set()
    split = {
        q: arms(len(sequences[d, q]), boundaries) for (d, q), boundaries in (cuts or {}).items() if d == ds
    }
    with paf.open("rb") as stream:
        offset = 0
        for raw_line in stream:
            pos = offset
            offset += len(raw_line)
            q, ql, qs, qe, st, t, tl, ts, te, nm, al, mq = (v.decode() for v in raw_line.split(None, 12)[:12])
            if runways is not None and (ds, q) in eligible:
                # Include even secondary, low-MAPQ and excluded-axis rows: none
                # of the selector's spill exemptions confer switch authority.
                rows = runways[ds, q]
                if len(rows) < 65:
                    rows.append(_Runway.parse(raw_line, pos))
            if t not in refs or (ds, q) not in eligible:
                continue
            length = len(sequences[ds, q])
            qs, qe = int(qs), int(qe)
            if int(ql) != length or int(tl) != refs[t]:
                raise Q0EvidenceError(f"PAF length differs from FASTA: {ds}:{q} vs {t}")
            hit = qs, qe, st, t, int(ts), int(te), int(mq), b"\tzw:Z:gpm_window_" in raw_line
            hit_stats = (int(nm), int(al))
            trusted = _trusted_hit(hit[6], hit[7])
            if q in split and trusted:
                seen_edges.update(((q, t, st, "left", qe), (q, t, st, "right", qs)))
            cigar = None
            if q in split:
                cigar = next((v[5:] for v in raw_line.split() if v.startswith(b"cg:Z:")), None)
            for arm in split.get(q, (Interval(0, length),)):
                clipped = clip_hit(hit, arm.start, arm.end, cigar)
                if clipped is None:
                    continue
                key = (q, arm.start, arm.end)
                queries[key].append(clipped + hit_stats)
                if row_index is not None and trusted:
                    indexed[key, t, st].append((qs, qe, pos))
    for review in reviews:
        if review["dataset"] == ds and review["status"] == "certified_misjoin" and review["contig"] in split:
            for cut in review["junctions"]:
                for side in ("left", "right"):
                    z = cut[side]
                    require(
                        (review["contig"], z["target"], z["strand"], side, z["edge"]) in seen_edges,
                        "certified edge absent from trusted primary PAF",
                    )
    placed = defaultdict(list)
    for key, hits in queries.items():
        q, lo, hi = key
        if informative is not None and not any(i.start < hi and lo < i.end for i in informative[ds, q]):
            continue
        location = place_contig(hits, hi - lo)
        if location is not None:
            target, strand, start, end = location
            placed[target].append((start, end, key, strand))
            if row_index is not None:
                rows = indexed[key, target, strand]
                if q in split:
                    row_index.setdefault(q, {"arms": []})["arms"].append(
                        dict(lo=lo, hi=hi, target=target, strand=strand, rows=rows)
                    )
                else:
                    row_index[q] = rows
    result = {}
    for t in refs:
        parts, raw, oriented, trusted_any = [], [], [], []
        oriented_merged = []
        mounted_blocks = []  # (blk_start, blk_end, parent_key, parent_st)
        mounted_entries = []  # (start, end, q_key, st, cand_spans)
        spill = penalty = 0
        shadow = []
        previous_end = -1

        def supported(name, strand):
            return [
                h
                for h in queries[name]
                if (h[3], h[2]) == (t, strand) and _trusted_hit(h[6], h[7])
            ]

        ordered_placed = sorted(placed[t], key=lambda row: (row[0], -row[1], row[2]))
        for start, end, q, st in ordered_placed:
            enclosing = None
            if end <= previous_end:
                enclosing = parts[-1]
            else:
                for b_start, b_end, parent, direction in mounted_blocks:
                    if b_start <= start and end <= b_end:
                        enclosing = (parent, direction)
                        break
            if enclosing is not None:
                if internal is not None:
                    parent, direction = enclosing
                    hits = supported(parent, direction)
                    host = [h[4:6] for h in hits]
                    candidate = [h[4:6] for h in supported(q, st)]
                    extra = covered_bp(host + candidate) - covered_bp(host)
                    if extra:
                        internal.append(
                            dict(
                                dataset=ds,
                                chromosome=t,
                                contig=q[0],
                                orientation=st,
                                enclosing_contig=parent[0],
                                additional_ref_bp=extra,
                                host_intervals=host_intervals(
                                    hits, candidate, direction, sequences[ds, parent[0]]
                                ),
                            )
                        )
                continue
            cand_hits = supported(q, st)
            cand_spans = [h[4:6] for h in cand_hits]
            if parts and _spans_covered_by(cand_spans, oriented_merged):
                continue
            if parts and cand_spans and (q[2] - q[1]) < REDUNDANT_TAIL_MAX_CONTIG_BP:
                cand_ref_bp = covered_bp(cand_spans)
                new_ref_bp = _uncovered_bp(cand_spans, oriented_merged)
                if (
                    cand_ref_bp > 0
                    and new_ref_bp < REDUNDANT_TAIL_MIN_NEW_REF_BP
                    and new_ref_bp * 5 < cand_ref_bp
                ):
                    continue
            previous_end = end
            parts.append((q, st))
            if slot_catalog is not None:
                mounted_entries.append((start, end, q, st, cand_spans))
            if cand_hits:
                for blk in merge_collinear_blocks([(h[0], h[1], h[4], h[5]) for h in cand_hits], st):
                    b_start, b_end = blk[2], blk[3]
                    if (b_start, b_end) == (start, end) or covered_bp(blk[5]) * 2 >= max(1, b_end - b_start):
                        mounted_blocks.append((b_start, b_end, q, st))
            trusted = [h for h in queries[q] if _trusted_hit(h[6], h[7])]
            on_q_ivs, on_q_cov, qualifying_by_chr = _foreign_spill_qualifying(trusted, t)
            off = (
                covered_bp(on_q_ivs + [iv for ivs in qualifying_by_chr.values() for iv in ivs]) - on_q_cov
                if qualifying_by_chr
                else 0
            )
            spill += off
            if off >= 250_000 and 20 * off >= q[2] - q[1]:
                shadow.append((q, off))
            if off >= FOREIGN_PENALTY_MIN_BP:
                penalty += off
            if spill_details is not None and qualifying_by_chr:
                per_chr = {
                    f_chr: bp
                    for f_chr, ivs in qualifying_by_chr.items()
                    if (bp := covered_bp(on_q_ivs + ivs) - on_q_cov) > 0
                }
                if per_chr:
                    spill_details.setdefault(t, []).append((on_q_ivs, on_q_cov, qualifying_by_chr, per_chr))
            for hit in queries[q]:
                if hit[3] == t:
                    raw.append(hit[4:6])
                    if _trusted_hit(hit[6], hit[7]):
                        trusted_any.append(hit[4:6])
                        if hit[2] == st:
                            oriented.append(hit[4:6])
            if cand_spans:
                oriented_merged = _merge_half_open(oriented_merged + cand_spans)
        n_gaps = (
            sum(sum(i.start < hi and lo < i.end for i in informative[ds, q]) - 1 for (q, lo, hi), _ in parts)
            if informative
            else 0
        )
        result[t] = PathScore(ds, tuple(parts), covered_bp(raw), covered_bp(oriented), n_gaps, spill, penalty, tuple(shadow))
        if slot_catalog is not None:
            placed_entries = []
            for start, end, q, st in ordered_placed:
                c_hits = supported(q, st)
                c_spans = [h[4:6] for h in c_hits]
                c_raw = [h[4:6] for h in queries[q] if h[3] == t]
                c_trusted = [h for h in queries[q] if _trusted_hit(h[6], h[7])]
                has_foreign = any(h[3] != t for h in c_trusted)
                placed_entries.append((start, end, q, st, c_spans, c_raw, c_trusted if has_foreign else None))
            slot_catalog[t] = dict(
                mounted=mounted_entries,
                placed=placed_entries,
                oriented_merged=oriented_merged,
                trusted_merged=_merge_half_open(oriented_merged + trusted_any),
                raw_spans=raw,
            )
    return result


def _extract_pool_contig_names(pool):
    """Extract unique contig names from a dataset's chromosome path pool."""
    names = []
    seen = set()
    for path in pool.values():
        for comp in path.components:
            if isinstance(comp, tuple) and len(comp) == 2:
                key = comp[0]
                name = key[0] if isinstance(key, tuple) and key else key
            else:
                name = comp
            if isinstance(name, str) and name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


def _assembler_metadata_by_ds(root):
    """Best-effort read of explicit ``assembler`` metadata from ``datasets.tsv``."""
    try:
        root_path = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return {}
    try:
        from workspace_layout import LayoutError, workspace_join
    except (ImportError, ModuleNotFoundError):
        try:
            from ..workspace_layout import LayoutError, workspace_join
        except (ImportError, ModuleNotFoundError):
            LayoutError = ValueError
            workspace_join = None
    if workspace_join is not None:
        try:
            datasets_tsv = workspace_join(root_path, "metadata", "datasets.tsv")
        except (LayoutError, OSError, ValueError):
            return {}
    else:
        datasets_tsv = root_path / "metadata" / "datasets.tsv"
    try:
        rel_parts = datasets_tsv.relative_to(root_path).parts
    except ValueError:
        return {}
    cur = root_path
    for part in rel_parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return {}
        except OSError:
            return {}
    try:
        if not stat.S_ISREG(datasets_tsv.lstat().st_mode):
            return {}
        if not datasets_tsv.resolve().is_relative_to(root_path):
            return {}
    except (OSError, RuntimeError):
        return {}
    assemblers = {}
    try:
        with datasets_tsv.open("r", encoding="utf-8", newline="") as stream:
            def _clean_lines():
                for line in stream:
                    if "\x00" in line:
                        raise csv.Error("NUL byte in datasets.tsv")
                    if line.strip() and not line.lstrip().startswith("#"):
                        yield line

            for row in csv.DictReader(_clean_lines(), delimiter="\t"):
                ds = (row.get("dataset_name") or "").strip()
                asm = (row.get("assembler") or "").strip()
                if ds and asm:
                    assemblers[ds] = asm
    except (OSError, UnicodeError, csv.Error):
        return {}
    return assemblers


def _apply_shared_spill_immunity(
    pools,
    spill_details,
    primary,
    *,
    contig_names_by_ds=None,
    assembler_by_ds=None,
):
    """Exempt multi-assembly confirmed foreign-chromosome spills from path penalties.

    When >= 2 datasets from distinct normalized assembler methods independently exhibit
    a >= FOREIGN_PENALTY_MIN_BP collinear spill from chromosome ``t`` to the same
    ``foreign_chr`` with sizes consistent within 2x, treat that translocation/NOR as a
    real biological difference and exempt it from ``penalty`` while preserving
    transparent ``spill`` reporting.
    """
    exempt_by_ds = {pool[next(iter(primary))].ds: {} for pool in pools} if primary else {}
    if len(pools) < 2 or not primary:
        return exempt_by_ds
    # Local import avoids circular import with q0_chimera_assay (which imports helpers from this module).
    from .q0_chimera_assay import infer_assembler_method

    first_t = next(iter(primary))
    asm_map = assembler_by_ds or {}
    ds_method = {}
    for pool in pools:
        ds = pool[first_t].ds
        asm = asm_map.get(ds, "")
        supplied_cnames = contig_names_by_ds.get(ds) if contig_names_by_ds is not None else None
        if supplied_cnames:
            method = infer_assembler_method(
                ds,
                assembler=asm,
                contig_names=list(supplied_cnames),
            )
            if method != "hifiasm":
                pool_cnames = _extract_pool_contig_names(pool)
                if pool_cnames and infer_assembler_method(
                    ds,
                    assembler=asm,
                    contig_names=pool_cnames,
                ) == "hifiasm":
                    method = "hifiasm"
        else:
            method = infer_assembler_method(
                ds,
                assembler=asm,
                contig_names=_extract_pool_contig_names(pool),
            )
        ds_method[ds] = method
    if len(set(ds_method.values())) < 2:
        return exempt_by_ds
    for t in primary:
        ds_chr_bp = {}
        for pool in pools:
            ds = pool[t].ds
            totals = defaultdict(int)
            for _, _, _, per_chr in spill_details[ds].get(t, ()):
                for f_chr, bp in per_chr.items():
                    if bp >= FOREIGN_PENALTY_MIN_BP:
                        totals[f_chr] += bp
            ds_chr_bp[ds] = totals
        for pool in pools:
            ds = pool[t].ds
            entries = spill_details[ds].get(t)
            if not entries:
                continue
            exempt = set()
            for f_chr, a in ds_chr_bp[ds].items():
                if a < FOREIGN_PENALTY_MIN_BP:
                    continue
                for other_ds, other_totals in ds_chr_bp.items():
                    if other_ds == ds or ds_method[other_ds] == ds_method[ds]:
                        continue
                    b = other_totals.get(f_chr, 0)
                    if b >= FOREIGN_PENALTY_MIN_BP and min(a, b) * 2 >= max(a, b):
                        exempt.add(f_chr)
                        break
            if not exempt:
                continue
            exempt_by_ds.setdefault(ds, {})[t] = exempt
            new_penalty = 0
            for on_q_ivs, on_q_cov, qualifying_by_chr, _ in entries:
                remaining_ivs = [
                    iv for f_chr, ivs in qualifying_by_chr.items() if f_chr not in exempt for iv in ivs
                ]
                rem_off = (
                    covered_bp(on_q_ivs + remaining_ivs) - on_q_cov if remaining_ivs else 0
                )
                if rem_off >= FOREIGN_PENALTY_MIN_BP:
                    new_penalty += rem_off
            if new_penalty != pool[t].penalty:
                pool[t] = replace(pool[t], penalty=new_penalty)
    return exempt_by_ds


def _component_internal_gaps(ds, q_key, informative):
    if not informative:
        return 0
    q, lo, hi = q_key
    return max(0, sum(i.start < hi and lo < i.end for i in informative[ds, q]) - 1)


def _component_unexempt_spill(trusted_hits, target, exempt_foreign):
    if not trusted_hits:
        return 0, 0
    on_q_ivs, on_q_cov, qualifying_by_chr = _foreign_spill_qualifying(trusted_hits, target)
    if not qualifying_by_chr:
        return 0, 0
    all_ivs = [iv for ivs in qualifying_by_chr.values() for iv in ivs]
    total_off = covered_bp(on_q_ivs + all_ivs) - on_q_cov
    rem_ivs = [iv for f_chr, ivs in qualifying_by_chr.items() if f_chr not in exempt_foreign for iv in ivs]
    rem_off = (covered_bp(on_q_ivs + rem_ivs) - on_q_cov) if rem_ivs else 0
    return total_off, rem_off


def hybrid_slot_backfill(
    chrom,
    ref_length,
    primary_path,
    slot_catalog,
    informative,
    exempt_foreign_by_ds=None,
    occupied_by_source=None,
    dataset_order=None,
    *,
    min_slot_ref_bp=HYBRID_SLOT_MIN_REF_BP,
    min_gain_bp=HYBRID_SLOT_MIN_GAIN_BP,
    min_gain_frac=HYBRID_SLOT_MIN_GAIN_FRAC,
):
    """Fill >= min_slot_ref_bp uncovered reference slots in ``primary_path`` from auxiliary datasets.

    Strictly inserts intact auxiliary contigs into open reference slots without splitting or
    replacing any segment covered by ``primary_path``, enforcing slot-margin bounds,
    foreign-spill hygiene, redundant-tail pruning, minimum net Ref gain, and cross-chromosome
    source non-overlap.
    """
    primary_ds = primary_path.ds
    base_components = [(primary_ds, q, st) for q, st in primary_path.components]
    primary_entry = slot_catalog.get(primary_ds, {}).get(chrom)
    if not primary_entry or not primary_entry["mounted"]:
        return base_components, [], primary_path

    mounted = primary_entry["mounted"]
    slots = []  # (insert_idx, slot_kind, slot_start, slot_end, prev_seg_start, next_seg_end)
    if mounted[0][0] >= min_slot_ref_bp:
        slots.append((0, "terminal_left", 0, mounted[0][0], 0, mounted[0][1]))
    running_start, running_end = mounted[0][0], mounted[0][1]
    for idx in range(1, len(mounted)):
        seg_start, seg_end = mounted[idx][0], mounted[idx][1]
        if seg_start - running_end >= min_slot_ref_bp:
            slots.append((idx, "interior", running_end, seg_start, running_start, seg_end))
        if seg_end > running_end:
            running_start, running_end = seg_start, seg_end
    if ref_length - running_end >= min_slot_ref_bp:
        slots.append((len(mounted), "terminal_right", running_end, ref_length, running_start, ref_length))
    if not slots:
        return base_components, [], primary_path

    ordered_ds = list(dataset_order) if dataset_order is not None else list(slot_catalog.keys())
    exempt_foreign_by_ds = exempt_foreign_by_ds or {}
    local_occupied = defaultdict(list)
    if occupied_by_source:
        for key, ivs in occupied_by_source.items():
            local_occupied[key].extend(ivs)
    for _, _, q_key, _, _ in mounted:
        local_occupied[(primary_ds, q_key[0])].append(Interval(q_key[1], q_key[2]))

    cur_oriented_merged = list(primary_entry["oriented_merged"])
    cur_trusted_merged = _merge_half_open(
        list(primary_entry.get("trusted_merged") or cur_oriented_merged)
    )
    cur_raw_spans = list(primary_entry["raw_spans"])
    insertions = defaultdict(list)  # insert_idx -> [(aux_ds, q_key, st), ...]
    hybrid_slots = []
    total_added_internal_gaps = 0
    total_added_spill = 0
    min_gain_pct = int(round(min_gain_frac * 100))

    for insert_idx, slot_kind, slot_start, slot_end, prev_seg_start, next_seg_end in slots:
        slot_width = slot_end - slot_start
        slot_uncovered = _uncovered_bp([(slot_start, slot_end)], cur_trusted_merged)
        if slot_uncovered < min_gain_bp or slot_uncovered * 100 < min_gain_pct * slot_width:
            continue
        max_flank = min(500_000, max(HYBRID_SLOT_MAX_FLANK_OVERLAP_BP, slot_width // 10))
        best_rank = None
        best_payload = None

        for ds_idx, aux_ds in enumerate(ordered_ds):
            if aux_ds == primary_ds:
                continue
            aux_entry = slot_catalog.get(aux_ds, {}).get(chrom)
            if not aux_entry or not aux_entry["placed"]:
                continue
            aux_exempt = exempt_foreign_by_ds.get(aux_ds, {}).get(chrom, set())
            slot_cov = list(cur_trusted_merged)
            chosen = []
            prev_end = -1
            total_overlap_bp = 0
            added_raw = []
            added_oriented = []
            added_internal_gaps = 0
            added_spill = 0

            for c_start, c_end, q_key, st, c_spans, c_raw, c_trusted in aux_entry["placed"]:
                if not c_spans:
                    continue
                dom = Interval(q_key[1], q_key[2])
                if any(dom.intersection(iv) for iv in local_occupied.get((aux_ds, q_key[0]), ())):
                    continue
                left_over = 0 if slot_kind == "terminal_left" else max(0, slot_start - c_start)
                right_over = 0 if slot_kind == "terminal_right" else max(0, c_end - slot_end)
                if left_over > max_flank or right_over > max_flank:
                    continue
                if slot_kind != "terminal_left" and c_start < prev_seg_start:
                    continue
                if slot_kind != "terminal_right" and c_end > next_seg_end:
                    continue
                c_ref_bp = covered_bp(c_spans)
                if c_ref_bp <= 0:
                    continue
                in_slot_spans = [
                    (max(s, slot_start), min(e, slot_end))
                    for s, e in c_spans
                    if min(e, slot_end) > max(s, slot_start)
                ]
                if not in_slot_spans:
                    continue
                in_slot_bp = covered_bp(in_slot_spans)
                outside_slot_bp = c_ref_bp - in_slot_bp
                if outside_slot_bp > c_ref_bp * HYBRID_SLOT_MAX_FLANK_OVERLAP_FRAC:
                    continue
                overlap_with_primary = c_ref_bp - _uncovered_bp(c_spans, cur_trusted_merged)
                if overlap_with_primary > max_flank:
                    continue
                if c_end <= prev_end:
                    continue
                if _spans_covered_by(c_spans, slot_cov):
                    continue
                new_in_slot = _uncovered_bp(in_slot_spans, slot_cov)
                if new_in_slot <= 0:
                    continue
                if (q_key[2] - q_key[1]) < REDUNDANT_TAIL_MAX_CONTIG_BP:
                    new_ref_bp = _uncovered_bp(c_spans, slot_cov)
                    if new_ref_bp < REDUNDANT_TAIL_MIN_NEW_REF_BP and new_ref_bp * 5 < c_ref_bp:
                        continue
                off_bp, unexempt_bp = _component_unexempt_spill(c_trusted, chrom, aux_exempt)
                if unexempt_bp >= FOREIGN_PENALTY_MIN_BP:
                    continue
                prev_end = c_end
                chosen.append((c_start, c_end, q_key, st))
                slot_cov = _merge_half_open(slot_cov + c_spans)
                total_overlap_bp += overlap_with_primary
                added_raw.extend(c_raw)
                added_oriented.extend(c_spans)
                added_internal_gaps += _component_internal_gaps(aux_ds, q_key, informative)
                added_spill += off_bp

            if not chosen:
                continue
            chosen_in_slot = [
                (max(s, slot_start), min(e, slot_end))
                for s, e in added_oriented
                if min(e, slot_end) > max(s, slot_start)
            ]
            slot_gain_bp = _uncovered_bp(chosen_in_slot, cur_trusted_merged)
            if slot_gain_bp < min_gain_bp or slot_gain_bp * 100 < min_gain_pct * slot_width:
                continue
            added_gaps = len(chosen) + added_internal_gaps
            extra_gaps = max(0, added_gaps - 1)
            gap_penalty_bp = (
                min(extra_gaps * HYBRID_SLOT_GAP_PENALTY_PCT, HYBRID_SLOT_MAX_GAP_PENALTY_PCT)
                * slot_width
                // 100
            )
            effective_slot_gain = slot_gain_bp - gap_penalty_bp
            rank = (-effective_slot_gain, added_gaps, len(chosen), -slot_gain_bp, total_overlap_bp, ds_idx)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_payload = (
                    aux_ds,
                    chosen,
                    slot_gain_bp,
                    gap_penalty_bp,
                    effective_slot_gain,
                    added_gaps,
                    added_internal_gaps,
                    added_spill,
                    added_raw,
                    added_oriented,
                )

        if best_payload is None:
            continue
        (
            best_aux_ds,
            chosen,
            slot_gain_bp,
            gap_penalty_bp,
            effective_slot_gain,
            added_gaps,
            added_internal_gaps,
            added_spill,
            added_raw,
            added_oriented,
        ) = best_payload
        for c_start, c_end, q_key, st in chosen:
            insertions[insert_idx].append((best_aux_ds, q_key, st))
            local_occupied[(best_aux_ds, q_key[0])].append(Interval(q_key[1], q_key[2]))
        cur_oriented_merged = _merge_half_open(cur_oriented_merged + added_oriented)
        cur_trusted_merged = _merge_half_open(cur_trusted_merged + added_oriented)
        cur_raw_spans.extend(added_raw)
        total_added_internal_gaps += added_internal_gaps
        total_added_spill += added_spill
        hybrid_slots.append(
            dict(
                slot_kind=slot_kind,
                ref_start=slot_start,
                ref_end=slot_end,
                slot_width_bp=slot_width,
                donor_dataset=best_aux_ds,
                contigs=[
                    dict(
                        contig=q_key[0],
                        start=q_key[1],
                        end=q_key[2],
                        orientation=st,
                        ref_start=c_start,
                        ref_end=c_end,
                    )
                    for c_start, c_end, q_key, st in chosen
                ],
                net_ref_gain_bp=slot_gain_bp,
                gap_penalty_bp=gap_penalty_bp,
                effective_slot_gain_bp=effective_slot_gain,
                added_gaps=added_gaps,
            )
        )

    if not hybrid_slots:
        return base_components, [], primary_path

    merged_components = []
    for idx, comp in enumerate(base_components):
        if idx in insertions:
            merged_components.extend(insertions[idx])
        merged_components.append(comp)
    if len(base_components) in insertions:
        merged_components.extend(insertions[len(base_components)])

    new_oriented = sum(e - s for s, e in cur_oriented_merged)
    new_footprint = covered_bp(cur_raw_spans)
    hybrid_score = PathScore(
        primary_ds,
        tuple((q_key, st) for _, q_key, st in merged_components),
        new_footprint,
        new_oriented,
        primary_path.internal_gaps + total_added_internal_gaps,
        primary_path.spill + total_added_spill,
        primary_path.penalty,
        primary_path.shadow,
    )
    return merged_components, hybrid_slots, hybrid_score


@dataclass
class Backbone:
    records: dict
    decisions: dict


def build_backbone(
    root,
    refs,
    pafs,
    sequences,
    eligible,
    informative=None,
    *,
    cuts=None,
    reviews=(),
    certificate=None,
    assembler_by_ds=None,
    hybrid=None,
    seam_panel=None,
    replay=False,
):
    cuts = cuts or {}
    if informative is None:
        informative = {
            k: tuple(s.interval for s in split_source(SourceKey(*k), sequences[k]).segments) for k in eligible
        }
    eligible = {k for k in eligible if informative[k] and (replay or sequences[k].strip("N"))}
    excluded = secondary_refs(root, refs)
    primary = {t: n for t, n in refs.items() if t not in excluded}
    internal = []
    indices = {ds: {} for ds in pafs}
    spill_details = {ds: {} for ds in pafs}
    slot_catalog = {ds: {} for ds in pafs}
    runways = defaultdict(list) if hybrid is not None else None
    pools = [
        dataset_paths(
            ds,
            paf,
            primary,
            eligible,
            sequences,
            internal,
            indices[ds],
            informative,
            cuts,
            reviews,
            spill_details=spill_details[ds],
            slot_catalog=slot_catalog[ds],
            runways=runways,
        )
        for ds, paf in pafs.items()
    ]
    by_ds_len = {ds: [] for ds in pafs}
    for ds, q in sequences:
        if ds in by_ds_len:
            by_ds_len[ds].append((-len(sequences[ds, q]), q))
    contig_names_by_ds = {ds: [q for _, q in sorted(items)] for ds, items in by_ds_len.items()}
    resolved_assemblers = assembler_by_ds if assembler_by_ds is not None else _assembler_metadata_by_ds(root)
    exempt_foreign_by_ds = _apply_shared_spill_immunity(
        pools,
        spill_details,
        primary,
        contig_names_by_ds=contig_names_by_ds,
        assembler_by_ds=resolved_assemblers,
    )
    dataset_order = list(pafs.keys())
    records, searches, occupied = {}, {}, []
    decisions = dict(
        schema=CONSTRUCTION,
        selector_identity=SELECTOR,
        certificate=certificate,
        breakpoint_reviews=list(reviews),
        excluded_references=sorted(excluded),
        internal_candidates=internal,
        searches=searches,
        occupied_intervals=occupied,
        reference_row_index=indices,
        evidence={ds: {"artifact": p.relative_to(root).as_posix()} for ds, p in pafs.items()},
    )
    occupancy = defaultdict(list)

    def append_component(t, ds, key, st, slices, joins):
        q, start, end = key
        source = dict(dataset=ds, contig=q)
        placement = [t, ds, q, start, end, st]
        domain = Interval(start, end)
        spans = [v for original in informative[ds, q] if (v := original.intersection(domain)) is not None]
        require(spans, "component has no informative sequence")
        occupancy[ds, q].append(domain)
        if slices:
            joins.append(
                dict(
                    kind="reference_unknown",
                    join_id=[t, slices[-1]["placement_id"], placement],
                    n_bp=Q_GAP_LENGTH,
                )
            )
        # End runs have no neighbour beyond the end. Keep them in the outer
        # slice (and therefore in the original FASTA); only internal runs join slices.
        for i, span in enumerate(spans if st == "+" else reversed(spans)):
            lo = start if span == spans[0] else span.start
            hi = end if span == spans[-1] else span.end
            if i:
                a, b = (previous.end, span.start) if st == "+" else (span.end, previous.start)
                joins.append(
                    dict(
                        kind="input_assembly_gap",
                        join_id=[t, ds, q, a, b],
                        n_bp=b - a,
                        gap_source=source,
                        gap_interval=dict(start=a, end=b),
                    )
                )
            slices.append(
                dict(source=source, interval=dict(start=lo, end=hi), placement_id=placement, orientation=st)
            )
            previous = span

    baselines = {}
    for t, length in primary.items():
        raw_candidates = [pool[t] for pool in pools]
        best_raw_oriented = max((cand.oriented for cand in raw_candidates), default=0)
        raw_winner, _ = guarded_select(raw_candidates, length)
        hybrid_plans = {}
        attempted_hybrid: set[str] = set()
        eval_candidates = []
        for cand in raw_candidates:
            if (
                len(pools) >= 2
                and cand.components
                and cand.gaps <= raw_winner.gaps
                and best_raw_oriented > 0
                and cand.oriented * 2 >= best_raw_oriented
            ):
                attempted_hybrid.add(cand.ds)
                merged_comps, h_slots, h_score = hybrid_slot_backfill(
                    t,
                    length,
                    cand,
                    slot_catalog,
                    informative,
                    exempt_foreign_by_ds=exempt_foreign_by_ds,
                    occupied_by_source=occupancy,
                    dataset_order=dataset_order,
                )
                if (
                    h_slots
                    and (h_score.oriented - cand.oriented) < cand.oriented
                    and select([cand, h_score], length) is h_score
                ):
                    hybrid_plans[cand.ds] = (merged_comps, h_slots, h_score)
                    eval_candidates.append(h_score)
                    continue
            eval_candidates.append(cand)

        p, diagnostics = guarded_select(eval_candidates, length)
        if p.ds in hybrid_plans:
            final_components, winner_hybrid_slots, final_score = hybrid_plans[p.ds]
        elif len(pools) >= 2 and p.components and p.ds not in attempted_hybrid:
            final_components, winner_hybrid_slots, final_score = hybrid_slot_backfill(
                t,
                length,
                p,
                slot_catalog,
                informative,
                exempt_foreign_by_ds=exempt_foreign_by_ds,
                occupied_by_source=occupancy,
                dataset_order=dataset_order,
            )
            if winner_hybrid_slots and (
                (final_score.oriented - p.oriented) >= p.oriented
                or select([p, final_score], length) is not final_score
            ):
                final_components = [(p.ds, q, st) for q, st in p.components]
                winner_hybrid_slots = []
                final_score = p
        else:
            final_components = [(p.ds, q, st) for q, st in p.components]
            winner_hybrid_slots = []
            final_score = p

        # Preserve the exact reservation order of guarded_select + slots.
        baselines[t] = final_components
        for ds, (q, a, b), _ in final_components:
            occupancy[ds, q].append(Interval(a, b))
        search_entry = dict(
            dataset=p.ds,
            selection=diagnostics,
            raw_ref_bp=final_score.footprint,
            oriented_ref_bp=final_score.oriented,
            path=None,
        )
        if winner_hybrid_slots:
            search_entry["hybrid_slots"] = winner_hybrid_slots
        searches[t] = search_entry
    if hybrid is not None:
        decisions.update(schema=HYBRID_CONSTRUCTION, selector_identity=HYBRID_SELECTOR,
                         placement_trims=[], hybrid_policy=hybrid,
                         dataset_order=dataset_order, reference_lengths=list(refs.items()))
        for t, baseline in baselines.items():
            if len(baseline) < 3 or searches[t].get("hybrid_slots"):
                continue
            baselines[t] = hybrid_span_replacement(
                t, baseline, decisions, runways, slot_catalog, sequences, occupancy,
                resolved_assemblers, seam_panel)
    occupancy.clear()
    for t, components in baselines.items():
        slices, joins, pieces = [], [], []
        for comp_ds, q, st in components:
            append_component(t, comp_ds, q, st, slices, joins)
            if not replay and seam_panel is None:
                seq = sequences[comp_ds, q[0]][q[1] : q[2]]
                pieces.append(seq if st == "+" else reverse_complement(seq))
        if slices:
            searches[t]["path"] = dict(slices=slices, joins=joins)
        if pieces:
            records[t] = ("N" * Q_GAP_LENGTH).join(pieces)
    if not any(baselines.values()):
        first = next(iter(pafs))
        fallback = []
        for ds, q in sequences:
            if ds == first and (ds, q) not in cuts and (ds, q) in eligible and (replay or sequences[ds, q].strip("N")):
                name = stable_id("q0-primary", [ds, q])
                slices, joins = [], []
                append_component(name, ds, (q, 0, len(sequences[ds, q])), "+", slices, joins)
                fallback.append(
                    dict(
                        record=name,
                        source=slices[0]["source"],
                        length=len(sequences[ds, q]),
                        path=dict(slices=slices, joins=joins),
                    )
                )
                records[name] = sequences[ds, q]
        if not fallback:
            raise Q0EvidenceError("no usable primary assembly records for Q0")
        decisions["primary_fallback"] = dict(
            dataset=first, records=fallback, reason="no_supported_chromosome_path"
        )
    for (ds, q), intervals in sorted(occupancy.items()):
        intervals.sort()
        require(all(a.end <= b.start for a, b in zip(intervals, intervals[1:])), "repeated parent interval")
        occupied.append(
            dict(
                source=dict(dataset=ds, contig=q),
                intervals=[dict(start=i.start, end=i.end) for i in merge_source_intervals(intervals)],
            )
        )
    return Backbone(records, decisions)


# Pilot deliberately accepts only a subset of collinear paths: uninterrupted
# paired CIGARs and exact sequence equivalence on all displaced bases. This is
# stronger than preserving a hull, an aggregate identity or a telomere score.
RUNWAY = 10_000
GUARD = 35_000
MAX_RUNS = 256
MAX_PLANS = 64
MAX_SEAMS = 128


@dataclass(frozen=True)
class _Runway:
    lo: int
    hi: int
    strand: str
    chrom: str
    start: int
    end: int
    offset: int
    clean: bool

    @classmethod
    def parse(cls, raw, offset):
        f = raw.split()
        lo, hi, start, end = map(int, (f[2], f[3], f[7], f[8]))
        cg = [v[5:] for v in f[12:] if v.startswith(b'cg:Z:')]
        clean = (30 <= int(f[11]) < 255 and b'tp:A:S' not in f and len(cg) == 1
                 and re.fullmatch(rb'(?:[1-9]\d*[M=X])+', cg[0]) is not None
                 and sum(map(int, re.findall(rb'\d+', cg[0]))) == hi-lo == end-start
                 and 0 <= lo < hi <= int(f[1]) and 0 <= start < end <= int(f[6])
                 and f[4] in (b'+', b'-'))
        return cls(lo, hi, f[4].decode(), f[5].decode(), start, end, offset, clean)

    def project(self, a, b):
        if self.strand == '+':
            return self.lo+a-self.start, self.lo+b-self.start
        return self.hi-b+self.start, self.hi-a+self.start

    def dna(self, sequence, a, b):
        lo, hi = self.project(a, b)
        piece = sequence[lo:hi]
        return piece if self.strand == '+' else reverse_complement(piece)


def _digest(value):
    return sha256_bytes(canonical_json(value).encode())


def _placement(chrom, component):
    ds, (q, lo, hi), st = component
    return [chrom, ds, q, lo, hi, st]


def _runs(n):
    # Longest terminal runs first, then longest interiors. No quadratic list.
    for size in range(n-1, 1, -1):
        yield 0, size
        yield n-size, n
    for size in range(n-2, 1, -1):
        for i in range(1, n-size):
            yield i, i+size


def _buffered_collapse(rows, junctions, incoming, domain, neighbor, planning):
    if len(rows) != 2 or len(junctions) != 1 or neighbor is None:
        return False
    left, right = sorted(rows, key=lambda r: r.lo)
    if not all(r.clean and (r.chrom, r.strand) == (incoming.chrom, incoming.strand) for r in rows):
        return False
    event = junctions[0]
    if (event.get('kind') != 'internal_collapse_deletion' or
            sorted(event[k]['edge'] for k in ('left', 'right')) != [left.hi, right.lo] or
            not 0 <= right.lo-left.hi <= 75_000):
        return False
    if not planning:
        assay = event['assay']
        # Never trim past a shared SV junction or an anomaly with spanning reads
        # contradicting the baseline allele (including true biological deletions
        # or unreviewed spans). Unpowered/saturated or weak-alt protected
        # collapses with zero spanning reads may be safely left untouched on the
        # baseline neighbor outside the GUARD buffer.
        if event.get('shared_junction') or assay['credible_spans'] > 0:
            return False
    first, second = (left, right) if incoming.strand == '+' else (right, left)
    # Both breakends and their buffers must remain on ONE untouched block.
    return (second.start - first.end >= 1_000_000
            and neighbor.start <= first.end-GUARD and second.start+GUARD <= neighbor.end
            and (domain.end <= left.hi-GUARD or domain.start >= right.lo+GUARD))


def _unique_runway(dna):
    if len(dna) != 2*RUNWAY or set(dna) - set('ACGT'):
        return False
    # Never promote a low complexity or mirrored shoulder on MAPQ alone.
    kmers = [{dna[i:i+15] for i in range(a, a+RUNWAY-14)} for a in (0, RUNWAY)]
    return min(map(len, kmers)) >= 9000 and len(kmers[0] & kmers[1]) < 100


def _seam(chrom, site, dna, parents, units, sequences, methods, occupancy, blocked, digests):
    from .q0_chimera_assay import infer_assembler_method
    parent_ds = {p[1] for p in parents}
    def method(ds):
        return infer_assembler_method(ds, methods.get(ds, '')) if methods.get(ds) else None
    parent_methods = {method(ds) for ds in parent_ds}
    if None in parent_methods or not _unique_runway(dna):
        return None
    witnesses, rivals = [], set()
    for key, row in units:
        if not row.start <= site-RUNWAY or not site+RUNWAY <= row.end:
            continue
        seq = row.dna(sequences[key], site-RUNWAY, site+RUNWAY)
        if seq != dna:
            # Do not break a phase/allele tie by dataset order.
            if seq[:RUNWAY] == dna[:RUNWAY] or seq[RUNWAY:] == dna[RUNWAY:]:
                return None
            rivals.add(seq)
            if len(rivals) > 4:
                return None
            continue
        ds, q = key
        if (key in blocked or occupancy.get(key) or ds in parent_ds or not method(ds)
                or method(ds) in parent_methods or (digests and any(digests[ds] == digests[p] for p in parent_ds))):
            continue
        # An unused, continuous D0 context with room for two anchors and
        # a positive central insert (a flank refill, not a zero-length fill).
        lo, hi = row.project(site-RUNWAY, site+RUNWAY)
        witnesses.append(dict(dataset=ds, contig=q, strand=row.strand, start=lo, end=hi, offset=row.offset))
    if not witnesses:
        return None
    window = dict(chromosome=chrom, site=site, placements=parents, witness=witnesses[0],
                  target_sha256=sha256_bytes(dna.encode()),
                  rivals=sorted(sha256_bytes(seq.encode()) for seq in rivals))
    return window, (dna, *sorted(rivals))


def hybrid_span_replacement(chrom, baseline, decisions, runways, catalog, sequences, occupancy,
                            methods, seam_panel=None):
    """One atomic improvement. Planning collects windows only; it grants no authority."""
    from .q0_chimera_assay import seam_support
    policy = decisions['hybrid_policy']
    reads = policy['reads_present']
    planning = seam_panel is not None
    search = decisions['searches'][chrom]
    diagnostics = search['replacement_review'] = dict(examined=0, rejected={}, capped=False)
    def reject(reason):
        counts = diagnostics['rejected']
        counts[reason] = counts.get(reason, 0)+1
    blocked = {tuple(k) for k in policy.get('blocked', ())}
    protected = {(r['dataset'], r['contig']): r['junctions'] for r in decisions['breakpoint_reviews']
                 if r['status'] == 'protected'}
    units, alternatives, by_component = [], [], {}
    for ds in decisions['dataset_order']:
        for _, _, (q, lo, hi), st, *_ in catalog[ds][chrom]['placed']:
            key = ds, q
            rows = runways[key]
            if key in blocked or len(rows) >= 65:
                continue
            overlapping = [r for r in rows if lo < r.hi and r.lo < hi]
            for row in overlapping:
                if not row.clean or (row.chrom, row.strand) != (chrom, st):
                    continue
                if (row.lo, row.hi) == (lo, hi) and len(overlapping) == 1 and key not in protected:
                    units.append((key, row))
                    by_component[ds, (q, lo, hi), st] = row
                elif not (reads and key in protected and lo == 0 and hi == len(sequences[key])):
                    continue
                if not occupancy.get(key) and ds != search['dataset']:
                    alternatives.append((key, lo, hi, row))
    chain = [by_component.get(c) for c in baseline]
    if any(r is None for r in chain) or any(a.end > b.start for a, b in zip(chain, chain[1:])):
        reject('uncertain_baseline')
        return baseline
    ids = [_placement(chrom, c) for c in baseline]
    proposals = []
    planned = set()
    for n, (i, j) in enumerate(_runs(len(chain))):
        if n >= MAX_RUNS or diagnostics['examined'] >= MAX_PLANS:
            diagnostics['capped'] = True
            break
        start, end = chain[i].start, chain[j-1].end
        if (i > 0 and chain[i-1].end != chain[i].start) or (j < len(chain) and chain[j-1].end != chain[j].start):
            reject('unpaired_boundary')
            continue
        displaced_bp = sum(chain[k].end - chain[k].start for k in range(i, j))
        paired_gain_bp = (end - start) - displaced_bp
        if paired_gain_bp < 0:
            reject('paired_loss')
            continue
        for key, lo, hi, row in alternatives:
            if not row.start <= start < end <= row.end:
                continue
            if diagnostics['examined'] >= MAX_PLANS:
                diagnostics['capped'] = True
                break
            diagnostics['examined'] += 1
            ds, q = key
            domain = Interval(*row.project(start, end))
            trimmed = (domain.start, domain.end) != (lo, hi)
            neighbor = chain[j] if not i else chain[i-1]
            if trimmed and not (reads and (i == 0 or j == len(chain)) and
                    (domain.start == lo or domain.end == hi) and
                    _buffered_collapse(runways[key], protected.get(key, ()), row, domain, neighbor, planning)):
                reject('unproved_trim')
                continue
            if not trimmed and key in protected:
                reject('protected')
                continue
            # Equality checked in bounded chunks across every displaced piece,
            # plus N-free verification across any assembly gap filled between them.
            def identical(k):
                r = chain[k]
                source = sequences[tuple(ids[k][1:3])]
                for a in range(r.start, r.end, 65536):
                    b = min(a+65536, r.end)
                    seq = r.dna(source, a, b)
                    if set(seq)-set('ACGT') or row.dna(sequences[key], a, b) != seq:
                        return False
                return True
            def gap_clean(a0, b0):
                for a in range(a0, b0, 65536):
                    b = min(a+65536, b0)
                    if set(row.dna(sequences[key], a, b)) - set('ACGT'):
                        return False
                return True
            if not all(identical(k) for k in range(i, j)) or not all(
                    gap_clean(chain[k-1].end, chain[k].start)
                    for k in range(i+1, j) if chain[k-1].end < chain[k].start):
                reject('displaced_sequence_conflict')
                continue
            component = ds, (q, domain.start, domain.end), row.strand
            incoming = _placement(chrom, component)
            switches = []
            if i:
                switches.append((start, ids[i-1], incoming, chain[i-1], row))
            if j < len(chain):
                switches.append((end, incoming, ids[j], row, chain[j]))
            proofs = []
            for site, left, right, lr, rr in switches:
                if min(site-lr.start, rr.end-site, left[4]-left[3], right[4]-right[3]) < RUNWAY:
                    break
                dna = (lr.dna(sequences[tuple(left[1:3])], site-RUNWAY, site)
                       + rr.dna(sequences[tuple(right[1:3])], site, site+RUNWAY))
                if trimmed and (not (row.start <= site-RUNWAY and site+RUNWAY <= row.end)
                                or row.dna(sequences[key], site-RUNWAY, site+RUNWAY) != dna):
                    break
                result = _seam(chrom, site, dna, [left, right], units, sequences, methods,
                               occupancy, blocked, policy.get('fasta_hashes'))
                if not result:
                    break
                window, targets = result
                identity = _digest(window)
                if planning:
                    if len(planned) < 8 and len(seam_panel) < MAX_SEAMS:
                        seam_panel.setdefault(identity, targets)
                        planned.add(identity)
                    else:
                        diagnostics['capped'] = True
                    continue
                evidence = policy.get('seams', {}).get(identity) if reads else None
                support = seam_support(identity, targets, evidence) if reads else 0
                if reads and support < 3:
                    break
                proofs.append(dict(window=window, seam_id=identity, support=support,
                                   assay_sha256=_digest(evidence) if evidence else None))
            if planning:
                continue
            if len(proofs) != len(switches):
                reject('missing_or_conflicting_seam')
                continue
            rank = (-(j-i-1), len(proofs), int(trimmed), -min(p['support'] for p in proofs), -paired_gain_bp,
                    decisions['dataset_order'].index(ds), q, domain.start, domain.end, row.strand)
            proposals.append((rank, i, j, component, row, proofs, paired_gain_bp))
    if not proposals:
        return baseline
    rank, i, j, component, row, proofs, paired_gain_bp = min(proposals, key=lambda p: p[0])
    ds, (q, lo, hi), st = component
    occupancy[ds, q].append(Interval(lo, hi))
    for proof in proofs:
        witness = proof['window']['witness']
        occupancy[witness['dataset'], witness['contig']].append(Interval(witness['start'], witness['end']))
    search['hybrid_span_replacement'] = dict(
        baseline=ids, replaced=ids[i:j], incoming=_placement(chrom, component), seams=proofs,
        joins_removed=j-i-1, paired_gain_bp=paired_gain_bp, paired_loss_bp=0, paf_offsets=[row.offset])
    if rank[2]:
        decisions['placement_trims'].append(dict(
            chromosome=chrom, dataset=ds, contig=q, strand=st,
            parent_domain=dict(start=0, end=len(sequences[ds, q])), trimmed_domain=dict(start=lo, end=hi),
            reason='protected_anomaly_outside_placement', seam_proof_sha256=_digest(proofs)))
        decisions['reference_row_index'][ds][q] = {'arms': [dict(
            lo=lo, hi=hi, target=chrom, strand=st, rows=[(row.lo, row.hi, row.offset)])]}
    return [*baseline[:i], component, *baseline[j:]]
