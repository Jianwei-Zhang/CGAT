"""Construct the default Q0 directly from existing dataset-to-reference PAFs."""
from bisect import bisect_right
import csv
from pathlib import Path
import re
import stat
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from statistics import median

from .common import Q_GAP_LENGTH, reverse_complement, stable_id, merged_intervals
from .q0_dataset_backbone import PathScore, guarded_select, select
from .q0_breakpoints import HYBRID_CONSTRUCTION, HYBRID_SELECTOR, arms, clip_hit, crosses, CONSTRUCTION, SELECTOR, require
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
            if t not in refs or (ds, q) not in eligible:
                continue
            if runways is not None:
                row = _Runway.parse(raw_line, pos)
                if row.clean:
                    runways[ds, q].append(row)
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
        if seam_panel is None:
            for t, baseline in baselines.items():
                if len(baseline) < 3 or searches[t].get("hybrid_slots"):
                    continue
                baselines[t] = hybrid_span_replacement(
                    t, primary[t], baseline, decisions, runways, slot_catalog, sequences,
                    informative, occupancy, pafs, cuts=cuts,
                    exempt_foreign_by_ds=exempt_foreign_by_ds)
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


RUNWAY = 10_000
GUARD = 35_000
MAX_RUNS = 512
MAX_PLANS = 64
MIN_RUNWAY_BP = 1_000


@dataclass(frozen=True)
class _Runway:
    lo: int
    hi: int
    qlen: int
    strand: str
    chrom: str
    start: int
    end: int
    offset: int
    nm: int
    al: int
    mq: int
    clean: bool

    @classmethod
    def parse(cls, raw, offset):
        f = raw.split(None, 12)
        qlen, lo, hi, rlen, start, end, nm, al, mq = (
            int(f[1]), int(f[2]), int(f[3]),
            int(f[6]), int(f[7]), int(f[8]),
            int(f[9]), int(f[10]), int(f[11]),
        )
        tags = f[12].split() if len(f) > 12 else ()
        has_cg = any(v.startswith(b'cg:Z:') and len(v) > 5 for v in tags)
        is_sec = b'tp:A:S' in tags
        clean = (
            30 <= mq < 255
            and not is_sec
            and has_cg
            and 0 <= lo < hi <= qlen
            and 0 <= start < end <= rlen
            and f[4] in (b'+', b'-')
            and (hi - lo) >= MIN_RUNWAY_BP
            and al >= MIN_RUNWAY_BP
            and nm * 100 >= al * 95
        )
        return cls(lo, hi, qlen, f[4].decode(), f[5].decode(), start, end, offset, nm, al, mq, clean)


def _read_cigar(paf_path, row):
    with paf_path.open("rb") as stream:
        stream.seek(row.offset)
        raw = stream.readline()
    for tok in raw.split()[12:]:
        if tok.startswith(b"cg:Z:"):
            return tok[5:]
    return None


def project_ref_to_query(paf_path, row, target_ref_start, target_ref_end, *, cigar=None):
    """Exact CIGAR projection of [target_ref_start, target_ref_end) onto forward query coordinates."""
    r_lo = max(row.start, target_ref_start)
    r_hi = min(row.end, target_ref_end)
    if r_lo >= r_hi:
        return None
    if cigar is None:
        cigar = _read_cigar(paf_path, row)
    if not cigar:
        return None
    q, p, consumed = 0, row.start, 0
    first_q = last_q = None
    for m in re.finditer(rb"(\d+)([MIDN=X])", cigar):
        n, op = int(m[1]), m[2]
        if m.start() != consumed or n <= 0:
            return None
        consumed = m.end()
        if op in (b"D", b"N"):
            p += n
        elif op == b"I":
            if r_lo < p < r_hi:
                if first_q is None:
                    first_q = q
                last_q = q + n
            q += n
        else:
            ov_lo = p if p >= r_lo else r_lo
            ov_hi = (p + n) if (p + n) <= r_hi else r_hi
            if ov_lo < ov_hi:
                qa = q + (ov_lo - p)
                qb = q + (ov_hi - p)
                if first_q is None:
                    first_q = qa
                last_q = qb
            p += n
            q += n
    if consumed != len(cigar) or (q, p) != (row.hi - row.lo, row.end):
        return None
    if first_q is None or first_q >= last_q:
        return None
    if row.strand == "+":
        return row.lo + first_q, row.lo + last_q
    return row.hi - last_q, row.hi - first_q


def _placement(chrom, component):
    ds, (q, lo, hi), st = component
    return [chrom, ds, q, lo, hi, st]


def _runs(n):
    # Longest terminal runs first, then longest interiors. No quadratic list.
    for size in range(n - 1, 1, -1):
        yield 0, size
        yield n - size, n
    for size in range(n - 2, 1, -1):
        for i in range(1, n - size):
            yield i, i + size


def hybrid_span_replacement(
    chrom,
    ref_len,
    baseline,
    decisions,
    runways,
    catalog,
    sequences,
    informative,
    occupancy,
    pafs,
    *,
    cuts=None,
    exempt_foreign_by_ds=None,
):
    """Replace one fragmented multi-contig baseline run with a single cleaner complementary span."""
    policy = decisions['hybrid_policy']
    reads = bool(policy.get('reads_present'))
    search = decisions['searches'][chrom]
    primary_ds = search['dataset']
    dataset_order = decisions['dataset_order']
    diagnostics = search['replacement_review'] = dict(examined=0, rejected={}, capped=False)

    def reject(reason):
        counts = diagnostics['rejected']
        counts[reason] = counts.get(reason, 0) + 1

    blocked = {tuple(k) for k in policy.get('blocked', ())}
    trimmed_keys = {(t['dataset'], t['contig']) for t in decisions.get('placement_trims', ())}
    protected = {
        (r['dataset'], r['contig']): r['junctions']
        for r in decisions['breakpoint_reviews']
        if r['status'] == 'protected'
    }
    cuts = cuts or {}
    exempt_foreign_by_ds = exempt_foreign_by_ds or {}

    # Local per-component baseline mapping (never veto the whole chromosome on overlaps/indels).
    placed_lookup = {}
    for ds in dataset_order:
        for start, end, q_key, st, c_spans, c_raw, c_trusted in catalog.get(ds, {}).get(chrom, {}).get('placed', ()):
            placed_lookup[ds, q_key, st] = (start, end, c_spans, c_raw, c_trusted)
    base_info = []
    base_raw = []
    for comp in baseline:
        entry = placed_lookup.get(comp)
        if entry is not None:
            base_info.append((entry[0], entry[1], entry[2]))
            base_raw.append(entry[3] or entry[2])
            continue
        ds, (q, lo, hi), st = comp
        matching = [
            r for r in runways.get((ds, q), ())
            if r.clean and (r.chrom, r.strand) == (chrom, st) and lo < r.hi and r.lo < hi
        ]
        if matching:
            spans = [(r.start, r.end) for r in matching]
            base_info.append((min(r.start for r in matching), max(r.end for r in matching), spans))
            base_raw.append(spans)
        else:
            base_info.append(None)
            base_raw.append([])

    # Candidate arms from complementary datasets (plus protected contigs when reads are present).
    candidates = []
    seen_arms = set()
    for ds in dataset_order:
        if ds == primary_ds:
            continue
        aux_exempt = exempt_foreign_by_ds.get(ds, {}).get(chrom, set())
        for _, _, (q, q_lo, q_hi), st, c_spans, c_raw, c_trusted in catalog.get(ds, {}).get(chrom, {}).get('placed', ()):
            key = (ds, q)
            if key in blocked or key in trimmed_keys:
                continue
            seen_arms.add((key, q_lo, q_hi, st))
            _, unexempt_spill = _component_unexempt_spill(c_trusted, chrom, aux_exempt)
            for row in runways.get(key, ()):
                if row.clean and (row.chrom, row.strand) == (chrom, st) and q_lo < row.hi and row.lo < q_hi:
                    candidates.append((key, q_lo, q_hi, st, unexempt_spill, c_spans, c_raw, row))
        if reads:
            for (p_ds, q) in sorted(protected):
                if p_ds != ds:
                    continue
                key = (ds, q)
                if key in blocked or key in trimmed_keys or key in cuts or key not in sequences:
                    continue
                qlen = len(sequences[key])
                rows = [r for r in runways.get(key, ()) if r.clean]
                on_chr = [r for r in rows if r.chrom == chrom]
                if not on_chr:
                    continue
                foreign_bp = covered_bp(
                    [(r.lo, r.hi) for r in rows if r.chrom != chrom and r.chrom not in aux_exempt]
                )
                for row in on_chr:
                    if (key, 0, qlen, row.strand) in seen_arms:
                        continue
                    candidates.append((key, 0, qlen, row.strand, foreign_bp, [], [], row))

    if not candidates:
        return baseline

    cigar_cache = {}

    def get_cigar(ds, row):
        ck = (ds, row.offset)
        if ck not in cigar_cache:
            cigar_cache[ck] = _read_cigar(pafs[ds], row)
        return cigar_cache[ck]

    ids = [_placement(chrom, c) for c in baseline]
    min_span = min(500_000, max(20_000, ref_len // 20))
    proposals = []

    for n, (i, j) in enumerate(_runs(len(baseline))):
        if n >= MAX_RUNS or diagnostics['examined'] >= MAX_PLANS:
            diagnostics['capped'] = True
            break
        if any(base_info[k] is None for k in range(i, j)):
            reject('missing_span')
            continue
        if (i > 0 and base_info[i - 1] is None) or (j < len(baseline) and base_info[j] is None):
            reject('missing_span')
            continue
        run_start = min(base_info[k][0] for k in range(i, j))
        run_end = max(base_info[k][1] for k in range(i, j))
        run_span = run_end - run_start
        if run_span <= 0:
            continue
        displaced_spans = [sp for k in range(i, j) for sp in base_info[k][2]]
        displaced_merged = _merge_half_open(displaced_spans)
        displaced_oriented_bp = sum(e - s for s, e in displaced_merged)
        if displaced_oriented_bp <= 0:
            continue
        displaced_internal_gaps = sum(
            _component_internal_gaps(baseline[k][0], baseline[k][1], informative)
            for k in range(i, j)
        )
        displaced_gaps = (j - i - 1) + displaced_internal_gaps
        edge_slack = min(50_000, max(1_000, run_span // 10))
        max_flank = min(500_000, max(50_000, run_span // 4))
        is_terminal = i == 0 or j == len(baseline)
        prev_bounds = (base_info[i - 1][0], base_info[i - 1][1]) if i > 0 else None
        next_bounds = (base_info[j][0], base_info[j][1]) if j < len(baseline) else None

        def neighbor_ok(r_start, r_end):
            if prev_bounds is not None:
                if r_start < prev_bounds[0] or max(0, prev_bounds[1] - r_start) > max_flank:
                    return False
            if next_bounds is not None:
                if r_end > next_bounds[1] or max(0, r_end - next_bounds[0]) > max_flank:
                    return False
            return True

        def _retained_and_run_cov(inc_spans):
            merged_inc = _merge_half_open(inc_spans)
            retained = sum(
                max(0, min(e, me) - max(s, ms))
                for s, e in merged_inc
                for ms, me in displaced_merged
            )
            in_run = sum(
                max(0, min(e, run_end) - max(s, run_start))
                for s, e in merged_inc
            )
            return retained, in_run

        for key, q_lo, q_hi, st, unexempt_spill, c_spans, c_raw, row in candidates:
            if not (row.start <= run_start + edge_slack and row.end >= run_end - edge_slack):
                continue
            if diagnostics['examined'] >= MAX_PLANS:
                diagnostics['capped'] = True
                break
            diagnostics['examined'] += 1
            ds, q = key
            qlen = len(sequences[key])
            if unexempt_spill >= FOREIGN_PENALTY_MIN_BP:
                reject('foreign_spill')
                continue

            domain = None
            trimmed = False
            clipped_ref_start = clipped_ref_end = 0
            inc_oriented_spans = None
            retained_bp = 0
            incoming_ref_cov_in_run = 0
            cigar = None

            # Case A: Untrimmed whole arm (non-protected, within neighbor bounds)
            if key not in protected:
                arm_dom = Interval(q_lo, q_hi)
                if not any(arm_dom.intersection(iv) for iv in occupancy.get(key, ())) and not crosses(
                    arm_dom.start, arm_dom.end, cuts.get(key, ())
                ):
                    if q_lo <= row.lo and row.hi <= q_hi:
                        hit_q_bp = row.hi - row.lo
                        r_s, r_e = row.start, row.end
                    else:
                        cigar = get_cigar(ds, row)
                        hit = (
                            clip_hit(
                                (row.lo, row.hi, row.strand, row.chrom, row.start, row.end, row.mq, False),
                                arm_dom.start,
                                arm_dom.end,
                                cigar,
                            )
                            if cigar
                            else None
                        )
                        if hit is not None:
                            hit_q_bp = hit[1] - hit[0]
                            r_s, r_e = hit[4], hit[5]
                        else:
                            hit_q_bp = 0
                            r_s, r_e = 0, 0
                    if hit_q_bp * 100 >= 95 * arm_dom.length and neighbor_ok(r_s, r_e):
                        cand_spans = list(c_spans) if c_spans else [(r_s, r_e)]
                        ret_bp, run_cov_bp = _retained_and_run_cov(cand_spans)
                        if ret_bp * 100 >= 98 * displaced_oriented_bp:
                            domain = arm_dom
                            trimmed = False
                            clipped_ref_start, clipped_ref_end = r_s, r_e
                            inc_oriented_spans = cand_spans
                            retained_bp = ret_bp
                            incoming_ref_cov_in_run = run_cov_bp

            # Case B: Clean prefix or suffix trim on terminal run (uncut parent contig only)
            if domain is None:
                if not is_terminal or key in cuts or q_lo != 0 or q_hi != qlen:
                    reject('untrimmed_ineligible' if is_terminal else 'interior_trim_disallowed')
                    continue
                if occupancy.get(key):
                    reject('occupied')
                    continue
                if run_span < min_span:
                    reject('below_min_span')
                    continue
                if key in protected:
                    if not reads:
                        reject('protected_no_reads')
                        continue
                    juncs = protected[key]
                    if any(
                        ev.get('shared_junction')
                        or ((ev.get('assay') or {}).get('powered') and (ev.get('assay') or {}).get('credible_spans', 0) > 0)
                        for ev in juncs
                    ):
                        reject('protected_biological_sv')
                        continue
                if cigar is None:
                    cigar = get_cigar(ds, row)
                if not cigar:
                    reject('missing_cigar')
                    continue
                if i == 0:
                    proj = project_ref_to_query(pafs[ds], row, row.start, run_end, cigar=cigar)
                    if proj is None:
                        reject('projection_failed')
                        continue
                    dom_lo, dom_hi = (0, proj[1]) if st == '+' else (proj[0], qlen)
                else:
                    proj = project_ref_to_query(pafs[ds], row, run_start, row.end, cigar=cigar)
                    if proj is None:
                        reject('projection_failed')
                        continue
                    dom_lo, dom_hi = (proj[0], qlen) if st == '+' else (0, proj[1])

                if key in protected:
                    j_spans = [
                        (min(ev['left']['edge'], ev['right']['edge']), max(ev['left']['edge'], ev['right']['edge']))
                        for ev in protected[key]
                    ]
                    if j_spans:
                        if dom_lo == 0:
                            dom_hi = min(dom_hi, min(jl - GUARD for jl, _ in j_spans))
                        else:
                            dom_lo = max(dom_lo, max(jr + GUARD for _, jr in j_spans))
                        if not (0 <= dom_lo < dom_hi <= qlen) or not all(
                            dom_hi <= jl - GUARD or dom_lo >= jr + GUARD for jl, jr in j_spans
                        ):
                            reject('protected_guard_violation')
                            continue

                if not (0 <= dom_lo < dom_hi <= qlen) or not (dom_lo == 0 or dom_hi == qlen):
                    reject('invalid_trim_domain')
                    continue
                if (dom_lo, dom_hi) == (0, qlen):
                    reject('protected' if key in protected else 'untrimmed_ineligible')
                    continue
                cand_dom = Interval(dom_lo, dom_hi)
                if cand_dom.length < min_span:
                    reject('below_min_span')
                    continue
                if crosses(cand_dom.start, cand_dom.end, cuts.get(key, ())):
                    reject('crosses_cut')
                    continue
                hit = clip_hit(
                    (row.lo, row.hi, row.strand, row.chrom, row.start, row.end, row.mq, False),
                    cand_dom.start,
                    cand_dom.end,
                    cigar,
                )
                if hit is None or (hit[1] - hit[0]) * 100 < 95 * cand_dom.length:
                    reject('trim_low_alignment_coverage')
                    continue
                r_s, r_e = hit[4], hit[5]
                if not neighbor_ok(r_s, r_e):
                    reject('neighbor_encroachment')
                    continue
                ret_bp, run_cov_bp = _retained_and_run_cov([(r_s, r_e)])
                if ret_bp * 100 < 98 * displaced_oriented_bp:
                    reject('insufficient_coverage')
                    continue
                domain = cand_dom
                trimmed = True
                clipped_ref_start, clipped_ref_end = r_s, r_e
                inc_oriented_spans = [(r_s, r_e)]
                retained_bp = ret_bp
                incoming_ref_cov_in_run = run_cov_bp

            spans = [v for original in informative[key] if (v := original.intersection(domain)) is not None]
            if not spans:
                reject('no_informative_sequence')
                continue
            incoming_internal_gaps = len(spans) - 1
            removed_gaps = displaced_gaps - incoming_internal_gaps
            if removed_gaps <= 0:
                reject('no_gap_reduction')
                continue
            component = (ds, (q, domain.start, domain.end), st)
            rank = (
                -removed_gaps,
                int(trimmed),
                -incoming_ref_cov_in_run,
                dataset_order.index(ds),
                q,
                domain.start,
                domain.end,
                st,
            )
            proposals.append(
                (
                    rank, i, j, component, row, trimmed, incoming_ref_cov_in_run,
                    retained_bp, displaced_oriented_bp, clipped_ref_start, clipped_ref_end,
                    inc_oriented_spans, c_raw,
                )
            )

    if not proposals:
        return baseline

    (
        _, i, j, component, row, trimmed, incoming_ref_cov_in_run,
        retained_bp, displaced_oriented_bp, clipped_ref_start, clipped_ref_end,
        inc_oriented_spans, c_raw,
    ) = min(proposals, key=lambda p: p[0])
    ds, (q, lo, hi), st = component
    occupancy[ds, q].append(Interval(lo, hi))
    paired_gain_bp = incoming_ref_cov_in_run - retained_bp
    paired_loss_bp = displaced_oriented_bp - retained_bp
    search['hybrid_span_replacement'] = dict(
        baseline=ids,
        replaced=ids[i:j],
        incoming=_placement(chrom, component),
        seams=[],
        joins_removed=j - i - 1,
        paired_gain_bp=paired_gain_bp,
        paired_loss_bp=paired_loss_bp,
        paf_offsets=[row.offset],
    )
    new_oriented_spans = [
        sp for k in range(len(baseline)) if not (i <= k < j) and base_info[k] is not None for sp in base_info[k][2]
    ] + list(inc_oriented_spans)
    search['oriented_ref_bp'] = covered_bp(new_oriented_spans)
    new_raw_spans = [
        sp for k in range(len(baseline)) if not (i <= k < j) for sp in base_raw[k]
    ] + ([(clipped_ref_start, clipped_ref_end)] if trimmed else (c_raw or [(clipped_ref_start, clipped_ref_end)]))
    search['raw_ref_bp'] = covered_bp(new_raw_spans)
    if trimmed:
        decisions['placement_trims'].append(dict(
            chromosome=chrom,
            dataset=ds,
            contig=q,
            strand=st,
            parent_domain=dict(start=0, end=len(sequences[ds, q])),
            trimmed_domain=dict(start=lo, end=hi),
            reason=('protected_anomaly_outside_placement' if (ds, q) in protected else 'complementary_span_trim'),
            seam_proof_sha256=None,
        ))
        decisions['reference_row_index'][ds][q] = {
            'arms': [dict(lo=lo, hi=hi, target=chrom, strand=st, rows=[(row.lo, row.hi, row.offset)])]
        }
    return [*baseline[:i], component, *baseline[j:]]
