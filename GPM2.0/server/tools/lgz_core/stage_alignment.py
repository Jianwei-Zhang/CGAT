from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections import defaultdict
from .splice import anchor_stats, conserved_ends, homologous, repetitive, continuous_overlap, overlap_spans, extra_copy
from pathlib import Path
from typing import Iterable

from .common import *
from .stage_schema import *
from .stage_io import *
from .flank_pairs import DonorGaps, DonorNonACGT, RejectionTable, RightEvidence, PairIndex

LEGACY_REFILL_ADMISSION = dict(policy="paired_cigar_v2", min_identity=0.90, seam_bp=100,
                        max_trim_bp=100, max_trim_fraction=0.01, intact_flush=True)


REFILL_ADMISSION = dict(policy="paired_cigar_v3", min_identity=0.90, seam_bp=100,
                        contiguous=10, seam_identity=0.95, max_indel=10,
                        max_trim_bp=5000, trim_fractions=[0.25, 0.5],
                        displaced_bases="all_tips_anchored_edit_distance_v2", max_overlap_bp=50000,
                        overlap_concordance="continuous_500bp_v1", retained_context_bp=2000,
                        local_copies="seeded_edit_distance_v1", insert_screen="exclusive_foreign_v1",
                        local_repeat_radius=50000, proof="two_discriminating_target_flanks_v2")
REFILL_RANKING = "positive_then_overlap_tier_flush_identity_unique_locus_v3"
MAX_REF_CONSISTENCY_BP = 50000
UNKNOWN_REF_DISTANCE = MAX_REF_CONSISTENCY_BP + 1


def probe_edit(frame, row):
    from copy import copy
    # Test equal rivals against the same live occupancy, without committing
    # either one. Only the append-only ledgers of EditFrame are mutable.
    probe = copy(frame)
    for name in ("edits", "targets", "removals", "additions", "contexts"):
        ledger = getattr(frame, name)
        setattr(probe, name, defaultdict(list, {k: list(v) for k, v in ledger.items()}))
    return probe.try_accept(dict(row))


def paired_cigar(line):
    """Parse one DNA cg tag; PAF endpoints alone cannot authorize a splice."""
    from .structural_support import paf_fields

    if sum(field.startswith("cg:") for field in line.split("\t")[12:]) != 1:
        raise ValueError("missing or duplicate cg")
    h = paf_fields(line)
    exact = sum(n for n, op in h["ops"] if op == "=")
    possible = exact + sum(n for n, op in h["ops"] if op == "M")
    if (h["k"] != sum(n for n, _ in h["ops"]) or not exact <= h["m"] <= possible
            or not any(op in "M=X" for _, op in h["ops"])):
        raise ValueError("inconsistent alignment columns")
    return h


def refill_flank_rejection(row, query, donor, *, strict=False):
    """Replay a flank in increasing donor coordinates, checking the actual cut base."""
    try:
        h = paired_cigar(row.get("raw", ""))
    except ValueError:
        return "refill_cigar_invalid"
    if ((h["q"], h["t"], h["qn"], h["tn"], h["strand"], h["a"], h["b"], h["c"], h["d"]) !=
            (row["query"], row["target"], len(query), len(donor), row["strand"],
             row["qstart"], row["qend"], row["tstart"], row["tend"])):
        return "refill_cigar_invalid"
    left = row["side"] == "L"
    trim = len(query) - h["b"] if left else h["a"]
    if trim > 5000 or trim * (4 if trim <= 500 else 2) > len(query):
        return "refill_excessive_flank_trim"
    if strict and trim:
        return "refill_nonflush_crossing_gap"
    minimum = 1000 if not trim else (3000 if trim > 500 else min(3000, max(1000, len(query)//2)))
    percent = 90 if trim <= 100 else 95
    if 100*h['m'] < percent*h['k']:
        return "refill_low_identity"
    at_end = left == (h['strand'] == '+')
    paired, m, clean = anchor_stats(h, query, donor, at_end)
    if paired < minimum:
        return "refill_insufficient_paired_columns"
    if not clean:
        return "refill_seam_mismatch"
    if m != h['m'] or row.get('block_length', h['k']) != h['k'] or row.get('qlen', h['qn']) != h['qn']:
        return "refill_cigar_invalid"
    row.update(paired=paired, identity=m/h['k'], trim=trim, mapq=h['mq'])
    return ""


def _offset(row):
    # Compare cut-side diagonals. End clipping on the same diagonal is not
    # another repeat copy; a different cut with the same outer start can be.
    left = row['side'].startswith('L')
    at_end = left == (row['strand'] == '+')
    clip = row['qlen']-row['qend'] if left else row['qstart']
    edge = row['tend']+clip if at_end else row['tstart']-clip
    return row['target'], row['strand'], edge


def _competition(rows, observations, dataset_by_target=None, *, legacy=False):
    groups = defaultdict(list)
    by_dataset = defaultdict(list)
    for hit in observations:
        groups[hit['target']].append(hit)
        ds = dataset_by_target.get(hit['target'], '') if dataset_by_target else ''
        by_dataset[ds].append(hit)

    def _trim(r):
        return (r['qlen'] - r['qend']) if r['side'].startswith('L') else r['qstart']

    def competitive(hits):
        if legacy:
            best = max(hits, key=lambda r: (r['block_length'], r['identity']))
            return {_offset(r) for r in hits if 100*r['block_length'] >= 85*best['block_length']
                    and r['identity'] >= best['identity'] - .02}
        # Prefer a substantive flush anchor (>=50% of max length, trim <= 100)
        # over a deeply clipped nested-TE hit (trim > 500), while preventing a
        # short flush junk fragment from outranking a long clipped anchor.
        max_len = max(r['block_length'] for r in hits)
        best = max(hits, key=lambda r: (
            _trim(r) <= 100 and 100 * r['block_length'] >= 50 * max_len,
            r['block_length'],
            r['identity'],
        ))
        flush_best = _trim(best) <= 100
        return {_offset(r) for r in hits
                if 100*r['block_length'] >= 85*best['block_length']
                and r['identity'] >= best['identity'] - .02
                and (not flush_best or _trim(r) <= 500)}

    local = {target: competitive(hits) for target, hits in groups.items()}
    dataset_offsets = {ds: competitive(hits) for ds, hits in by_dataset.items()}
    dataset_targets = {ds: {t for t, _, _ in offs} for ds, offs in dataset_offsets.items()}
    for row in rows:
        ds = dataset_by_target.get(row['target'], '') if dataset_by_target else ''
        where = _offset(row)
        offsets = local[row['target']]
        # Only nearby alternative cuts (<=50 kb tandem radius) are an
        # unconditional local tandem veto. Distant segmental duplications
        # (>50 kb, e.g. 158 kb paralogs) are disambiguated by reference locus.
        row['rival'] = (offsets != {where} if legacy else
                        any(other != where and abs(other[2]-where[2]) <= 50000 for other in offsets))
        row['offsets'] = offsets if where in offsets else offsets | {where}
        row['multi'] = len(by_dataset) > 1
        row['ds_targets'] = dataset_targets[ds]
        row['global_rival'] = dataset_offsets[ds] != {where}
        row['other_target'] = any(t != row['target'] for t, _, _ in dataset_offsets[ds])


def refill_consistency(left, right, gap, member, start, stop, spans, policy, path, limit, *, cache=None):
    """Rank by both retained edges on the frozen reference, never raw Q offsets.

    A distant single hit is harmless. A second feasible pair on this same
    source needs positive locus evidence within MAX_REF_CONSISTENCY_BP, even
    if its MAPQ is lower. Non-competing fills are ranked by distance without
    false-rejecting natural sample-vs-reference structural indels (>1 kb).
    """
    from .stage_io import slice_path
    from .structural_support import project_edge
    strand = left['strand']
    chosen = _offset(left), _offset(right)
    alternative = any(
        a[1] == b[1] and (a, b) != chosen and
        -REFILL_ADMISSION['max_overlap_bp'] <= (b[2]-a[2]) * (1 if a[1] == '+' else -1) <= limit
        for a in left['offsets'] for b in right['offsets'])
    chrom = gap['chr']
    require_locus = alternative
    if spans[0] and (left['other_target'] or right['other_target']):
        # An unplaced source is not a chromosome witness just because the
        # workspace has an assignment policy. It needs both projected cuts.
        key = member['dataset_name'], member['contig_name']
        if not policy or not policy.profiles[key]['targets']:
            require_locus = True
    unknown = None if require_locus else UNKNOWN_REF_DISTANCE
    if not policy or not policy.locus or not path or not any(
            h['global_rival'] or h['multi'] for h in (left, right)):
        return unknown

    pos_cache = cache.setdefault('pos', {}) if cache is not None else None
    seg_cache = cache.setdefault('seg', {}) if cache is not None else None

    def position(seg, base, orientation, *, allow_low_mq=False, near=None):
        ckey = (seg['dataset_name'], seg['contig_name'], base, orientation, allow_low_mq, near)
        if pos_cache is not None and ckey in pos_cache:
            return pos_cache[ckey]
        hits = policy.locus.alignments(seg['dataset_name'], seg['contig_name'])
        points = {project_edge(h, base) for h in hits if h['ops'] and h['t'] == chrom
                  and h['strand'] == orientation and not h['secondary'] and not h['window']
                  and 30 <= h['mq'] <= 254 and h['a'] <= base < h['b']}
        val = points.pop() if len(points) == 1 else (
            min(points, key=lambda p: abs(p - near)) if points and near is not None else None
        )
        if val is None and allow_low_mq:
            # In segmental duplications or polyploid homeologs, primary reference
            # hits on the target chromosome can carry MAPQ < 30; still use them
            # to project cut edges and pick the copy closest to the reference.
            lo_pts = {project_edge(h, base) for h in hits if h['ops'] and h['t'] == chrom
                      and h['strand'] == orientation and not h['secondary'] and not h['window']
                      and 0 <= h['mq'] <= 254 and h['a'] <= base < h['b']}
            val = lo_pts.pop() if len(lo_pts) == 1 else (
                min(lo_pts, key=lambda p: abs(p - near)) if lo_pts and near is not None else None
            )
        if pos_cache is not None:
            pos_cache[ckey] = val
        return val

    total_len = cache.get('path_len') if cache is not None else None
    if total_len is None:
        total_len = sum(seg['length'] for seg in path)
        if cache is not None:
            cache['path_len'] = total_len

    cuts = (gap['start0']-left['trim']-spans[0]-1, gap['end0']+right['trim']+spans[1])
    edges = (start-1, stop) if strand == '+' else (stop, start-1)
    orientation = compose_orientation(member['orientation'], strand)
    expected_pts = []
    distances = []
    for cut, edge in zip(cuts, edges):
        if cut < 0 or cut >= total_len:
            expected_pts.append(None)
            continue
        if seg_cache is not None and cut in seg_cache:
            seg = seg_cache[cut]
        else:
            seg, = slice_path(path, cut, cut+1)
            if seg_cache is not None:
                seg_cache[cut] = seg
        if seg['segment_kind'] != 'source':
            expected_pts.append(None)
            continue
        expected = position(seg, seg['source_start']-1, seg['orientation'], allow_low_mq=True)
        expected_pts.append(expected)
        base = member_source_interval(member, edge+1, edge+1)[0]-1
        actual = position(member, base, orientation, allow_low_mq=True, near=expected)
        if expected is not None and actual is not None:
            distances.append(abs(actual-expected))
    span_err = None
    if (len(expected_pts) == 2 and expected_pts[0] is not None
            and expected_pts[1] is not None and expected_pts[1] >= expected_pts[0]):
        span_err = abs((stop - start) - (expected_pts[1] - expected_pts[0] - 1))
    if require_locus:
        if len(distances) == 2:
            combined = max(max(distances), span_err) if span_err is not None else max(distances)
            return combined if combined <= MAX_REF_CONSISTENCY_BP else None
        # When competing copies on a placed donor differ by a repeat unit (e.g.
        # 158 kb segmental dup), the expected reference span between retained cuts
        # directly identifies the reference-consistent copy.
        placed = bool(policy.profiles.get((member['dataset_name'], member['contig_name']), {}).get('targets'))
        if span_err is not None and span_err <= MAX_REF_CONSISTENCY_BP and (not spans[0] or placed):
            return span_err
        return None
    if len(distances) == 2:
        return max(max(distances), span_err) if span_err is not None else max(distances)
    return span_err if span_err is not None else unknown


def _reused_working_anchor(hit, gap, query, working, *, check_copy=True, anchor_cache=None):
    """A unique donor diagonal need not identify a unique local Q copy.

    A neighboring component can contain the same long tract (and the
    donor can skip the only unique tip). Check the aligned tract, excluding
    the unaligned tip, in bounded context on both strands, once per unique
    (side, qstart, qend) slice per gap.
    """
    key = (hit['side'], hit['qstart'], hit['qend'])
    rep_cache = anchor_cache.setdefault('repeat', {}) if anchor_cache is not None else None
    wrk_cache = anchor_cache.setdefault('working_rival', {}) if anchor_cache is not None else None
    if 'repeat' not in hit and rep_cache is not None and key in rep_cache:
        hit['repeat'] = rep_cache[key]
    if 'working_rival' not in hit and wrk_cache is not None and key in wrk_cache:
        hit['working_rival'] = wrk_cache[key]
    if 'repeat' in hit and (hit['repeat'] or not check_copy):
        return hit['repeat']
    if 'repeat' in hit and 'working_rival' in hit:
        return hit['working_rival']
    anchor = query[hit['qstart']:hit['qend']].upper()
    if 'repeat' not in hit:
        hit['repeat'] = repetitive(anchor)
        if rep_cache is not None:
            rep_cache[key] = hit['repeat']
    if hit['repeat'] or not check_copy:
        return hit['repeat']
    if working is None:
        return False
    origin = gap['start0']-len(query) if hit['side']=='L' else gap['end0']
    position = origin+hit['qstart']
    radius = REFILL_ADMISSION['local_repeat_radius']
    lo = max(0, position-radius)
    seq = working[gap['chr']][lo:position+len(anchor)+radius].upper()
    hit['working_rival'] = extra_copy(anchor, seq, (position-lo,))
    if wrk_cache is not None:
        wrk_cache[key] = hit['working_rival']
    return hit['working_rival']


def _overlap_rival(ql, qr, donor, start, stop, left, right, spans, *, historical=False, legacy=False):
    k = stop-start
    # Coordinates below are relative to the first base of the shared tract.
    # Discount only the expected copies on each side of the join.
    x, y = spans
    witnesses = [(ql[-x:], 0)]
    for hit, seq in ((left, ql), (right, qr)):
        n = hit['qend']-hit['qstart']
        if n != k:
            witnesses.append((seq[-n:], k-n) if hit is left else (seq[:n], 0))
    spaces = [(ql, len(ql)-x), (qr, 0)]
    ambiguous = (min(left['mapq'], right['mapq']) == 0 if legacy else
                 any(h['trim'] for h in (left, right)))
    # An internal hit cannot witness its junction, even at high MAPQ.
    internal = any(start <= h['tstart'] and h['tend'] <= stop for h in (left, right))
    if ambiguous or (internal and not historical):
        arms = [(ql[-x-2000:-x], -2000), (qr[y:y+2000], k)]
        radius = max(30000, 2*k+10000) if ambiguous or not legacy else 2200
        lo = max(0, start-radius)
        window = donor[lo:stop+radius].upper()
        cut = start-lo
        if left['strand'] == '-':
            cut = len(window)-(stop-lo)
            window = reverse_complement(window)
        # A lone shared unit is not evidence for either junction. Verify
        # both 2 kb arms outward from the oriented donor boundaries.
        if (cut < 2000 or len(window)-cut-k < 2000 or
                not homologous(arms[0][0][::-1], window[max(0,cut-2200):cut][::-1]) or
                not homologous(arms[1][0], window[cut+k:cut+k+2200])):
            return True
        if ambiguous or not legacy:
            # Require both arms to discriminate local copies.
            if any(repetitive(arm) for arm, _ in arms):
                return True
            witnesses.extend(arms)
            spaces.append((window, cut))
    return any(extra_copy(word, seq, (origin+offset,)) for word, offset in witnesses for seq, origin in spaces)


def _refill_pair(left, right, gap, queries, donor, start, stop, overlap, working, *,
                 historical=False, legacy=False, reference=False, spans=None, anchor_cache=None):
    if left['rival'] or right['rival']:
        return 'refill_ambiguous_rival_locus'
    # Block high-copy repeat arrays (e.g. 45S rDNA / centromeric satellites)
    # where BOTH flanks co-occur on >=16 targets in the same dataset, without
    # false-rejecting a unique pair where one flank hits a dispersed TE/LINE-1.
    if not legacy and len(left.get('ds_targets', ()) & right.get('ds_targets', ())) >= 16:
        return 'refill_ambiguous_rival_locus'
    l, r = left['trim'], right['trim']
    ql, qr = queries[left['query']], queries[right['query']]
    if not overlap:
        # MAPQ from concatenated assemblies does not measure local uniqueness.
        # Clipped/partial anchors still need the full working-copy search.
        if legacy:
            check_copy = l or r or (not historical and min(left['mapq'], right['mapq']) == 0)
        else:
            check_copy = l or r or left['qstart'] or right['qend'] < len(qr)
        if (check_copy or not legacy) and any(
                _reused_working_anchor(h, gap, q, working, check_copy=check_copy, anchor_cache=anchor_cache)
                for h, q in ((left, ql), (right, qr))):
            return 'refill_ambiguous_rival_locus'
        if not (l or r):
            return ''
        if stop-start < (l if l > 100 else 0)+(r if r > 100 else 0):
            return 'refill_unverified_flank_loss'
        fill = donor[start:stop]
        if left['strand'] == '-':
            fill = reverse_complement(fill)
        return '' if conserved_ends(ql[len(ql)-l:], qr[:r], fill) else 'refill_unverified_flank_loss'
    k = stop-start
    # For an overlap of length k, an alternative cut on the same donor within
    # k + 50 kb is a repeat copy at the overlap's own scale.
    if not legacy:
        scale = max(50000, k + 50000)
        for hit in (left, right):
            where = _offset(hit)
            if any(other != where and other[0] == where[0] and abs(other[2] - where[2]) <= scale
                   for other in hit['offsets']):
                return 'refill_ambiguous_rival_locus'
    rival_key = 'global_rival' if legacy else 'other_target'
    if not reference and any(h[rival_key] for h in (left, right)):
        return 'refill_ambiguous_rival_locus'
    for hit, query in ((left, ql), (right, qr)):
        if hit['paired'] < 5000 or hit['identity'] < .97 or hit['trim'] > 1000:
            return 'refill_overlap_weak_anchor'
        if '_overlap_anchor_ok' not in hit:
            hit['_overlap_anchor_ok'] = anchor_stats(
                paired_cigar(hit['raw']), query, donor,
                (hit['side'] == 'L') == (hit['strand'] == '+'), exact=10)[2]
        if not hit['_overlap_anchor_ok']:
            return 'refill_overlap_weak_anchor'
    if k < (l if l > 100 else 0)+(r if r > 100 else 0):
        return 'refill_unverified_flank_loss'
    # For an overlap, displaced tips > 100 bp correspond to the opposite
    # retained side; raw broken-contig overhangs <= 100 bp are exempt.
    if l > 100 or r > 100:
        before, after = donor[max(0,start-1100):start], donor[stop:stop+1100]
        if left['strand'] == '-':
            before, after = reverse_complement(after), reverse_complement(before)
        if ((l > 100 and not homologous(ql[-l:], after)) or
                (r > 100 and not homologous(qr[:r][::-1], before[::-1]))):
            return 'refill_unverified_flank_loss'
    # Sound 450 bp cut-side pre-screen before slicing up to 2.5 MB of working/donor
    # sequence: any valid overlap has <=50 edits in its first 500 columns, so
    # its first 450 bases must align within 50 edits to the 500 bp working edge.
    if not legacy and k > 2000:
        from .splice import _edit_block
        if working is not None:
            wseq = working[gap['chr']]
            wa, wb = gap['start0']-l, gap['end0']+r
            ql_head = wseq[max(0, wa-500):wa].upper()
            qr_head = wseq[wb:wb+500].upper()
        else:
            ql_head = ql[max(0, len(ql)-l-500):len(ql)-l].upper()
            qr_head = qr[r:r+500].upper()
        if left['strand'] == '+':
            z_head = donor[start:start+450].upper()
            z_tail = donor[stop-450:stop].upper()
        else:
            z_head = reverse_complement(donor[stop-450:stop].upper())
            z_tail = reverse_complement(donor[start:start+450].upper())
        if not _edit_block(z_head, qr_head, True) or not _edit_block(z_tail[::-1], ql_head[::-1], True):
            return 'refill_overlap_discordant'
    # The mapping queries are capped at 10 kb. Read larger witnesses from
    # the SAME working chromosome; the frame checks actual component bounds.
    if working is not None:
        seq = working[gap['chr']]
        a, b = gap['start0']-l, gap['end0']+r
        radius = max(30000, 2*k+10000)
        ql, qr = seq[max(0,a-radius):a].upper(), seq[b:b+radius].upper()
    else:
        ql, qr = ql[:len(ql)-l], qr[r:]
    z = donor[start:stop]
    if left['strand'] == '-':
        z = reverse_complement(z)
    copies = (k, k) if legacy else overlap_spans(ql, qr, z)
    if not copies:
        return 'refill_overlap_discordant'
    nx, ny = copies
    if len(ql)-nx < 2000 or len(qr)-ny < 2000:
        return 'refill_overlap_insufficient_retained_context'
    if ((l > 100 and not homologous(queries[left['query']][-l:], qr[ny:])) or
            (r > 100 and not homologous(queries[right['query']][:r][::-1], ql[:-nx][::-1]))):
        return 'refill_unverified_flank_loss'
    x, y = ql[-nx:], qr[:ny]
    if legacy and not continuous_overlap(x, y, z, legacy=True):
        return 'refill_overlap_discordant'
    if (any(repetitive(w) for w in (ql[-nx-2000:], qr[:ny+2000])) or
            any(repetitive(w) for w in (x,y,z) if k >= 20) or
            _overlap_rival(ql, qr, donor, start, stop, left, right, copies, historical=historical, legacy=legacy) or
            (4 <= k < 20 and any(z[p:] == z[:-p] for p in range(1,k//2+1)))):
        return 'refill_overlap_repetitive'
    if spans is not None:
        spans[:] = copies
    return ''


def flush_only_gap(gap):
    origin = gap.get('origin', {})
    return bool(gap.get('crossing_alignment') or origin.get('coalesced_object_ids')
                or origin.get('crossing_alignment'))


def build_flanks(
    q_version: str,
    chromosome_order: list[str],
    records: dict[str, str],
) -> tuple[list[tuple[str, str]], list[dict[str, object]], dict[str, tuple[dict[str, object], str]]]:
    fasta_records: list[tuple[str, str]] = []
    gaps: list[dict[str, object]] = []
    query_map: dict[str, tuple[dict[str, object], str]] = {}
    for chromosome in chromosome_order:
        sequence = records[chromosome]
        runs = gap_objects(chromosome, q_version, sequence)
        for i, gap in enumerate(runs):
            start, end = gap["start0"], gap["end0"]
            lower = runs[i - 1]["end0"] if i else 0
            upper = runs[i + 1]["start0"] if i + 1 < len(runs) else len(sequence)
            left = sequence[max(lower, start - FLANK_LENGTH):start]
            right = sequence[end:min(upper, end + FLANK_LENGTH)]
            invalid_reason = ""
            if not left or not right:
                invalid_reason = "missing_terminal_flank"
            elif (i and start - lower < MIN_ALIGNMENT_LENGTH) or (
                    i + 1 < len(runs) and upper - end < MIN_ALIGNMENT_LENGTH):
                invalid_reason = "neighbor_gap_in_flank"
            gap["invalid_flank_reason"] = invalid_reason
            gaps.append(gap)
            if invalid_reason:
                continue
            for side, flank in (("L", left), ("R", right)):
                query_name = f"flank__{gap['object_id']}__{side}"
                fasta_records.append((query_name, flank))
                query_map[query_name] = (gap, side)
    return fasta_records, gaps, query_map

def iter_paf(
    path: Path,
    query_map: dict[str, tuple[dict[str, object], str]],
    target_lengths: dict[str, int],
) -> Iterable[dict[str, object]]:
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\n")
            if not line:
                continue
            fields = line.split("\t")
            if len(fields) < 12:
                fail(f"invalid Step1 PAF row at {path}:{line_number}")
            query, strand, target = fields[0], fields[4], fields[5]
            if query not in query_map:
                fail(f"Step1 PAF has unknown flank query at {path}:{line_number}: {query}")
            if target not in target_lengths:
                fail(f"Step1 PAF has unknown D0 target at {path}:{line_number}: {target}")
            if strand not in {"+", "-"}:
                fail(f"Step1 PAF has invalid strand at {path}:{line_number}")
            try:
                qlen, qstart, qend = map(int, (fields[1], fields[2], fields[3]))
                tlen, tstart, tend = map(int, (fields[6], fields[7], fields[8]))
                matches, block_length, mapq = map(int, (fields[9], fields[10], fields[11]))
            except ValueError:
                fail(f"Step1 PAF has non-integer core fields at {path}:{line_number}")
            if not (0 <= qstart < qend <= qlen and 0 <= tstart < tend <= tlen):
                fail(f"Step1 PAF has invalid coordinates at {path}:{line_number}")
            if tlen != target_lengths[target] or block_length < 1 or matches < 0 or matches > block_length:
                fail(f"Step1 PAF has inconsistent lengths at {path}:{line_number}")
            gap, side = query_map[query]
            if not gap.get("refill_admission") and not any(field.startswith("cg:Z:") for field in fields[12:]):
                fail(f"Step1 PAF row lacks the required -c CIGAR tag at {path}:{line_number}")
            yield {
                "line_number": line_number,
                "raw": line,
                "query": query,
                "side": side,
                "object_id": gap["object_id"],
                "chr": gap["chr"],
                "qlen": qlen,
                "qstart": qstart,
                "qend": qend,
                "strand": strand,
                "target": target,
                "tstart": tstart,
                "tend": tend,
                "matches": matches,
                "block_length": block_length,
                "mapq": mapq,
                "identity": matches / block_length,
            }

def validate_paf(path, query_map, target_lengths):
    for _ in iter_paf(path, query_map, target_lengths):
        pass

def parse_paf(path, query_map, target_lengths) -> list[dict[str, object]]:
    return list(iter_paf(path, query_map, target_lengths))

def member_source_interval(member: dict[str, str], local_start: int, local_end: int) -> tuple[int, int]:
    if member["orientation"] == "+":
        return int(member["source_start"]) + local_start - 1, int(member["source_start"]) + local_end - 1
    return int(member["source_end"]) - local_end + 1, int(member["source_end"]) - local_start + 1

def build_candidates(
    stage: str,
    paf_rows: list[dict[str, object]],
    gaps: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    donor_records: dict[str, str],
    fragments_by_record: dict[str, list[dict[str, str]]] | None = None,
    *,
    max_fill_length: int = MAX_FILL_LENGTH,
    rejection_table: RejectionTable | None = None,
    defer_fills: bool = False,
    refill_queries: dict[str, str] | None = None,
    candidate_sink=None, paf_bindings=None, working_records=None, assignment_policy=None,
    corrected_gap_ids: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, object]], RejectionTable]:
    """Keep legacy encounter order without allocating a dictionary per rejected pair.

    Production passes the stage-owned evidence file and defers sequence copies
    until arbitration. Direct callers can still request concrete candidate bases.
    """
    table = rejection_table if rejection_table is not None else RejectionTable(REJECTION_FIELDS)
    candidates = []
    with table.open("ab") as out:
        groups = defaultdict(list) if candidate_sink is None else candidate_sink
        blocked = {g['object_id'] for g in gaps if flush_only_gap(g)}
        for row in paf_rows:
            if refill_queries is not None:
                # A competitor need not itself pass the seam/clip gate.
                observation = {k: row[k] for k in ('object_id','side','target','strand','qlen','qstart','qend',
                                                    'tstart','tend','block_length','identity')}
                observation['side'] += '_all'
                if candidate_sink is None:
                    groups[row['object_id'], observation['side']].append(observation)
                else:
                    candidate_sink.add_hit(observation)
            if int(row["block_length"]) < MIN_ALIGNMENT_LENGTH:
                reason = "alignment_length_lt_1000"
            elif float(row["identity"]) < MIN_IDENTITY:
                reason = "alignment_identity_lt_0.40"
            elif refill_queries is not None:
                reason = refill_flank_rejection(
                    row, refill_queries[row["query"]], donor_records[row["target"]],
                    strict=row["object_id"] in blocked,
                )
            else:
                reason = ""
            if not reason:
                if candidate_sink is None:
                    groups[str(row["object_id"]), str(row["side"])].append(row)
                else:
                    candidate_sink.add_hit(row)
                continue
            left = row["line_number"] if row["side"] == "L" else ""
            right = row["line_number"] if row["side"] == "R" else ""
            prefix = table.prefix(stage, row["chr"], row["object_id"])
            table.literal(out, prefix + f"{left}\t{right}\t{reason}\n".encode("ascii"))
            table.count += 1
        donor_gaps = DonorGaps(donor_records)
        donor_non_acgt = DonorNonACGT(donor_records)
        for object_id, gap in {str(g["object_id"]): g for g in gaps}.items():
            rights = groups.get((object_id, "R"), [])
            if not rights:
                continue
            lefts = groups.get((object_id, "L"), [])
            if not lefts:
                continue
            reference = assignment_policy is not None and gap['chr'] in assignment_policy.axes
            rescue = refill_queries is not None and object_id not in blocked
            if refill_queries is not None:
                dataset_by_target = {t: m["dataset_name"] for t, m in members_by_record.items()}
                for side, hits in [('L', lefts), ('R', rights)]:
                    _competition(hits, groups.get((object_id, side+'_all'), []), dataset_by_target)
            by_target = defaultdict(list)
            prefix = table.prefix(stage, gap["chr"], object_id)
            if table.compact:
                index = PairIndex(rights, max_fill_length)
                index.start(out, prefix, lefts, paf_bindings[gap["chr"]])
            else:
                for i, right in enumerate(rights):
                    by_target[right["target"]].append((i, right))
                evidence = RightEvidence(rights)
            ref_cache = {}
            anchor_cache = {}
            for left in lefts:
                overrides = []
                limit = REFILL_ADMISSION['max_overlap_bp'] if rescue else 0
                pairs = index.possible(left, overlap=limit) if table.compact else by_target.get(left["target"], ())
                for i, right in pairs:
                    target = str(left["target"])
                    lower, upper = (left, right) if left["strand"] == "+" else (right, left)
                    local_start, local_end = int(lower["tend"]) + 1, int(upper["tstart"])
                    span = local_end-local_start+1
                    overlap = -limit <= span < 0
                    if overlap:
                        local_start, local_end = local_end+1, local_start-1
                    fragment = None
                    spans = [-span, -span] if overlap else [0, 0]
                    distance = UNKNOWN_REF_DISTANCE
                    if left["strand"] != right["strand"]:
                        reason = "anchor_strands_disagree"
                    elif local_start > local_end:
                        reason = "empty_or_overlapping_donor_interval"
                    elif not overlap and span > max_fill_length:
                        reason = f"fill_length_gt_{max_fill_length}"
                    else:
                        if fragments_by_record is not None:
                            fragment = next((row for row in fragments_by_record.get(target, ())
                                             if int(row["fragment_start"]) <= local_start
                                             and local_end <= int(row["fragment_end"])), None)
                        if fragments_by_record is not None and fragment is None:
                            reason = "donor_interval_not_within_fragment"
                        elif donor_gaps.crosses(target, local_start - 1, local_end):
                            reason = "donor_interval_crosses_unresolved_gap"
                        elif (refill_queries is not None and (object_id not in corrected_gap_ids or overlap
                              or left["trim"] or right["trim"])
                              and donor_non_acgt.has(target, local_start - 1, local_end)):
                            reason = "refill_ambiguous_insert"
                        elif refill_queries is not None:
                            reason = _refill_pair(left, right, gap, refill_queries, donor_records[target],
                                                  local_start-1, local_end, overlap, working_records,
                                                  reference=reference, spans=spans, anchor_cache=anchor_cache)
                            if not reason and (reference or len(left['offsets']) + len(right['offsets']) > 2):
                                distance = refill_consistency(
                                    left, right, gap, members_by_record[target], local_start-1, local_end, spans,
                                    assignment_policy if reference else None,
                                    (assignment_policy.paths or {}).get(gap['chr']) if reference else None,
                                    max_fill_length, cache=ref_cache)
                                if distance is None:
                                    reason = 'refill_ambiguous_rival_locus'
                        else:
                            reason = ""
                    if reason:
                        overrides.append((i, reason if table.compact else evidence.suffix(right, reason)))
                        continue
                    overrides.append((i, None))
                    member = members_by_record[target]
                    source_start, source_end = member_source_interval(member, local_start, local_end)
                    orientation = compose_orientation(member["orientation"], str(left["strand"]))
                    trim_left = int(left["qlen"]) - int(left["qend"])
                    trim_right = int(right["qstart"])
                    identity = (float(left["identity"]) + float(right["identity"])) / 2
                    payload = {
                        "stage": stage,
                        "object_id": object_id,
                        "member_id": member["member_id"],
                        "source_start": source_start,
                        "source_end": source_end,
                        "orientation": orientation,
                        "left_line": left["line_number"],
                        "right_line": right["line_number"],
                        "fragment_id": "" if fragment is None else fragment["fragment_id"],
                    }
                    candidate = {
                        "candidate_id": stable_id("candidate", payload, 24),
                        "stage": stage,
                        "chr": gap["chr"],
                        "object_id": object_id,
                        "target_start": int(gap["start0"]) + 1,
                        "target_end": int(gap["end0"]),
                        "member_id": member["member_id"],
                        "source_dataset": member["dataset_name"],
                        "source_contig": member["contig_name"],
                        "anchor_source_interval": member_source_interval(member,
                            min(int(left["tstart"]),int(right["tstart"]))+1,
                            max(int(left["tend"]),int(right["tend"]))),
                        "source_start": source_start,
                        "source_end": source_end,
                        "orientation": orientation,
                        "trim_left": trim_left,
                        "trim_right": trim_right,
                        "fill_length": local_end - local_start + 1,
                        "identity": identity,
                        "aligned_length": int(left["block_length"]) + int(right["block_length"]),
                        "mapq": min(int(left["mapq"]), int(right["mapq"])),
                        "left_paf_line": left["line_number"],
                        "right_paf_line": right["line_number"],
                        "fragment_id": "" if fragment is None else fragment["fragment_id"],
                        "donor_reuse": False,
                        "donor_reuse_of": "",
                    }
                    if refill_queries is not None:
                        candidate['reference_distance'] = distance
                        candidate['anchor_lines'] = [left['raw'], right['raw']]
                        candidate['overlap_bp'] = -span if overlap else 0
                        if overlap:
                            # Both verified copies out, a single donor copy in.
                            candidate['copy_spans'] = spans
                            candidate['trim_left'] += spans[0]
                            candidate['trim_right'] += spans[1]
                    candidate["_fill_slice"] = (target, local_start - 1, local_end, left["strand"])
                    if not defer_fills:
                        materialize_fill(candidate, donor_records)
                    if candidate_sink is None:
                        candidates.append(candidate)
                    else:
                        candidate_sink.add(candidate)
                if table.compact:
                    table.count += index.write_left(out, left, overrides)
                    continue
                table.count += evidence.write(out, prefix + f"{left['line_number']}\t".encode("ascii"), overrides)
    return candidates, table


def materialize_fill(candidate, records):
    """Only a selected refill needs bases for replay and the replacement digest."""
    target, start, end, strand = candidate.pop("_fill_slice")
    seq = records[target][start:end]
    candidate["fill_sequence"] = seq if strand == "+" else reverse_complement(seq)


def arbitrate_candidates(
    candidates: list[dict[str, object]],
    consumed: list[dict[str, object]],
) -> list[dict[str, object]]:
    ordered = sorted(
        candidates,
        key=lambda row: (
            -float(row["identity"]),
            -int(row["aligned_length"]),
            -int(row["mapq"]),
            str(row["source_dataset"]),
            str(row["source_contig"]),
            int(row["source_start"]),
            int(row["source_end"]),
            str(row["chr"]),
            str(row["object_id"]),
            str(row["candidate_id"]),
        ),
    )
    accepted_gaps: set[str] = set()
    occupied = [dict(row) for row in consumed]
    for candidate in ordered:
        object_id = str(candidate["object_id"])
        if object_id in accepted_gaps:
            candidate["outcome"] = "rejected"
            candidate["reason"] = "lower_ranked_candidate_for_gap"
            continue
        collision = next(
            (
                row
                for row in occupied
                if (row["source_dataset"], row["source_contig"])
                == (candidate["source_dataset"], candidate["source_contig"])
                and intervals_overlap(
                    int(row["source_start"]),
                    int(row["source_end"]),
                    int(candidate["source_start"]),
                    int(candidate["source_end"]),
                )
            ),
            None,
        )
        collision_same_object = (
            collision is not None
            and collision.get("object_id")
            and str(collision.get("object_id")) == object_id
        )
        collision_orientation_conflict = (
            collision is not None
            and collision.get("orientation")
            and str(collision.get("orientation")) != str(candidate.get("orientation"))
        )
        if collision is not None and (collision_same_object or collision_orientation_conflict):
            candidate["outcome"] = "conflicted"
            candidate["reason"] = (
                "source_interval_reuse_orientation_conflict"
                if collision_orientation_conflict
                else f"source_interval_consumed_by:{collision['candidate_id']}"
            )
            continue
        candidate["outcome"] = "accepted"
        candidate["reason"] = (
            f"accepted_with_donor_reuse_of:{collision['candidate_id']}"
            if collision is not None
            else "accepted_by_global_interval_arbitration"
        )
        if collision is not None:
            candidate["donor_reuse"] = True
            candidate["donor_reuse_of"] = collision.get("candidate_id", "")
        accepted_gaps.add(object_id)
        occupied.append(candidate)
    return ordered
