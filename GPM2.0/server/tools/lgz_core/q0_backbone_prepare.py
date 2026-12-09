"""Construct the default Q0 directly from existing dataset-to-reference PAFs."""
from bisect import bisect_right
import csv
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from statistics import median

from .common import Q_GAP_LENGTH, reverse_complement, stable_id, merged_intervals
from .q0_dataset_backbone import PathScore, guarded_select
from .q0_breakpoints import arms, clip_hit, CONSTRUCTION, SELECTOR, require
from .q0_sources import merged_intervals as merge_source_intervals
from .q0_sources import Interval, Q0EvidenceError, SourceKey, split_source


MERGE_DIST = 100_000
FOREIGN_BLOCK_MIN_BP = 250_000
FOREIGN_PENALTY_MIN_BP = 1_000_000
FOREIGN_ID_DROP_MAX = 0.04
REDUNDANT_TAIL_MAX_CONTIG_BP = 500_000
REDUNDANT_TAIL_MIN_NEW_REF_BP = 50_000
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
        gaps = [(m.start(), m.end()) for m in SOURCE_GAP.finditer(sequence, a, b)
                if (not m.start() or sequence[m.start()-1] != 'N')
                and (m.end() == len(sequence) or sequence[m.end()] != 'N')]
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
        parts, raw, oriented = [], [], []
        oriented_merged = []
        mounted_blocks = []  # (blk_start, blk_end, parent_key, parent_st)
        spill = penalty = 0
        shadow = []
        previous_end = -1

        def supported(name, strand):
            return [
                h
                for h in queries[name]
                if (h[3], h[2]) == (t, strand) and _trusted_hit(h[6], h[7])
            ]

        for start, end, q, st in sorted(placed[t], key=lambda row: (row[0], -row[1], row[2])):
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
                    if hit[2] == st and _trusted_hit(hit[6], hit[7]):
                        oriented.append(hit[4:6])
            if cand_spans:
                oriented_merged = _merge_half_open(oriented_merged + cand_spans)
        n_gaps = (
            sum(sum(i.start < hi and lo < i.end for i in informative[ds, q]) - 1 for (q, lo, hi), _ in parts)
            if informative
            else 0
        )
        result[t] = PathScore(ds, tuple(parts), covered_bp(raw), covered_bp(oriented), n_gaps, spill, penalty, tuple(shadow))
    return result


def _apply_shared_spill_immunity(pools, spill_details, primary):
    """Exempt multi-assembly confirmed foreign-chromosome spills from path penalties.

    When >= 2 distinct datasets independently exhibit a >= FOREIGN_PENALTY_MIN_BP
    collinear spill from chromosome ``t`` to the same ``foreign_chr`` with sizes
    consistent within 2x, treat that translocation/NOR as a real biological difference
    and exempt it from ``penalty`` while preserving transparent ``spill`` reporting.
    """
    if len(pools) < 2:
        return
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
                    if other_ds == ds:
                        continue
                    b = other_totals.get(f_chr, 0)
                    if b >= FOREIGN_PENALTY_MIN_BP and min(a, b) * 2 >= max(a, b):
                        exempt.add(f_chr)
                        break
            if not exempt:
                continue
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


@dataclass
class Backbone:
    records: dict
    decisions: dict


def build_backbone(
    root, refs, pafs, sequences, eligible, informative=None, *, cuts=None, reviews=(), certificate=None
):
    cuts = cuts or {}
    if informative is None:
        informative = {
            k: tuple(s.interval for s in split_source(SourceKey(*k), sequences[k]).segments) for k in eligible
        }
    eligible = {k for k in eligible if informative[k] and sequences[k].strip("N")}
    excluded = secondary_refs(root, refs)
    primary = {t: n for t, n in refs.items() if t not in excluded}
    internal = []
    indices = {ds: {} for ds in pafs}
    spill_details = {ds: {} for ds in pafs}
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
        )
        for ds, paf in pafs.items()
    ]
    _apply_shared_spill_immunity(pools, spill_details, primary)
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

    for t, length in primary.items():
        p, diagnostics = guarded_select([pool[t] for pool in pools], length)
        slices, joins, pieces = [], [], []
        for q, st in p.components:
            append_component(t, p.ds, q, st, slices, joins)
            seq = sequences[p.ds, q[0]][q[1] : q[2]]
            pieces.append(seq if st == "+" else reverse_complement(seq))
        searches[t] = dict(
            dataset=p.ds,
            selection=diagnostics,
            raw_ref_bp=p.footprint,
            oriented_ref_bp=p.oriented,
            path=dict(slices=slices, joins=joins) if slices else None,
        )
        if pieces:
            records[t] = ("N" * Q_GAP_LENGTH).join(pieces)
    if not records:
        first = next(iter(pafs))
        fallback = []
        for ds, q in sequences:
            if ds == first and (ds, q) not in cuts and (ds, q) in eligible and sequences[ds, q].strip("N"):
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
