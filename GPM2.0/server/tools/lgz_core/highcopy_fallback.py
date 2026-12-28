"""Provisional Step 2 bridges. Never an LGZ edit, proof, or refinement admission."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import tempfile

from .common import compose_orientation, iter_n_runs, reverse_complement, sha256_ascii, sha256_file
from .flank_pairs import DonorNonACGT
from .stage_alignment import REANCHOR_POLICY, member_source_interval, wide_anchor_ok
from .source_store import IndexedSourceCatalog
from .stage_io import slice_path
from .structural_support import cigar_ops, project_edge

SIDECAR = 'highcopy_fallback_candidates.json'
SCHEMA = 'lgz_highcopy_fallback_v1'
TIER = 'provisional_high_copy_fallback'
NOTE = 'reference_span_guided_high_copy_tandem_fallback'
ACCEPTED = 'accepted_highcopy_fallback'
SUPERSEDED = 'superseded_by_refinement'
CHANGED = 'skipped_flank_changed'
ANCHOR = 500
LOCAL = 'local_divergence_fallback'
RETRIM = 'distant_anchor_retrim_fallback'
PRIORITY = (LOCAL, RETRIM, 'medium_copy_rival', 'high_copy_rival', 'high_copy_dense_array')
_AMBIGUOUS = object()


def _project(hits, chrom, base, strand, near=None, *, ambiguous=None):
    """Actual paired bases only (up to near_cut_bp inward). Never extrapolate."""
    max_delta = REANCHOR_POLICY['near_cut_bp']
    points = defaultdict(set)
    for h in hits:
        if (h['t'] != chrom or h['strand'] != strand or not h['ops'] or h['secondary']
                or h['window'] or not 0 <= h['mq'] <= 254):
            continue
        edge = min(max(base, h['a']), h['b'] - 1)
        delta = abs(edge - base)
        if delta > max_delta:
            continue
        pos = project_edge(h, edge)
        if pos is not None:
            points[delta, h['mq'] < 30].add(pos)
    if points:
        rank = min(points)
        choices = points[rank]
        if len(choices) == 1:
            return next(iter(choices))
        if near is not None and not rank[0]:
            return min(choices, key=lambda p: (abs(p-near), p))
        return ambiguous
    return None


def _span_tolerance(delta):
    return max(5000, int(.50 * delta))


def _nearest(coords, pos, delta, limit, allowed):
    """At fixed left cut, clean/local inserts form a prefix of increasing spans."""
    tol = _span_tolerance(delta)
    goal = pos + delta
    lo = bisect_left(coords, max(pos + 1, goal - tol))
    hi = bisect_right(coords, min(pos + limit, goal + tol))
    if lo >= hi:
        return
    i = bisect_left(coords, goal, lo, hi)
    if i < hi and allowed(coords[i]):
        yield coords[i]
        if coords[i] == goal:
            return
    if i > lo:
        if allowed(coords[i-1]):
            yield coords[i-1]
            return
        # A dirty slice or a foreign arm may still leave a shorter legal fill.
        first, hi = lo, i-1
        while lo < hi:
            mid = (lo+hi)//2
            if allowed(coords[mid]):
                lo = mid+1
            else:
                hi = mid
        if lo > first:
            yield coords[lo-1]


def _right_index(rows, left, dense, width, distance, tolerance):
    """Filter before bisect, including projection conflicts and duplicate cuts."""
    def quality(hit):
        return hit['identity'], hit['block_length'], -hit['copies']

    tiers = defaultdict(dict)
    for right, stop, dist in rows:
        if not dense and not (left['rival'] or right['rival']):
            continue
        if not wide_anchor_ok(left, right, width):
            continue
        if dist is not None and distance is not None and max(dist, distance) > tolerance:
            continue
        rivals = left['copies'] * right['copies'] - 1
        tier = ('high_copy_dense_array' if dense else
                'high_copy_rival' if rivals > REANCHOR_POLICY['max_copy_disambig_rivals'] else 'medium_copy_rival')
        index = tiers[tier]
        old = index.get(stop)
        if old is None or quality(right) > quality(old):
            index[stop] = right
    return [(tier, sorted(index), index) for tier, index in tiers.items()]


def _overlap_cut(hit, length, at_end):
    """Walk k donor bases inward from the gap, counting query bases independently."""
    if not hit.get('cg'):
        return hit['trim'] + length  # symmetric estimate still needs both outer seams
    ops = cigar_ops(hit['cg'])
    cut = hit['trim']
    for n, op in reversed(ops) if at_end else ops:
        if op != 'D':
            cut += n if op == 'I' else min(n, length)
        if op != 'I':
            length -= n
            if length <= 0:
                return cut if op != 'D' else None
    return None


def _outer_seams(seq, x, y, donor, lo, hi, plus):
    before, after = donor[lo-ANCHOR:lo], donor[hi:hi+ANCHOR]
    if not plus:
        before, after = reverse_complement(after), reverse_complement(before)
    return all(sum(p == q for p, q in zip(arm, flank)) >= .95 * ANCHOR
               for arm, flank in ((before, seq[x-ANCHOR:x]), (after, seq[y:y+ANCHOR])))


def _unique_pair(left, right, width, limit, seq, a, b, donor, local, dirty):
    """Normalize a non-rival pair into one donor slice and two retained Q2 cuts."""
    if not wide_anchor_ok(left, right, width):
        return
    plus = left['strand'] == '+'
    lower, upper = (left, right) if plus else (right, left)
    # PAF endpoints are half-open: negative span means two copies of [lo, hi).
    length = upper['tstart'] - lower['tend']
    lt, rt = left['trim'], right['trim']
    trim = max(lt, rt)
    distant = trim > 5000
    if (not length or length > limit or length < -50000
            or (length > 0 and trim <= 100) or (length < 0 and trim > 1000)
            or (distant and width not in REANCHOR_POLICY['flank_bp'])):
        return
    if (distant or length < 0) and any(h['paired'] < 5000 or h['identity'] < .97
                                      for h in (left, right)):
        return
    lo, hi = sorted((lower['tend'], upper['tstart']))
    mq = min(h.get('mapq', 0) if h.get('mapq') != 255 else 0 for h in (left, right))
    extra = dict(flank_width=width, min_mapq=mq)
    if length < 0:
        if upper['tstart'] < lower['tstart'] or upper['tend'] < lower['tend']:
            return
        extra.update(overlap_bp=-length, raw_trim_left=lt, raw_trim_right=rt)
        lt = _overlap_cut(left, -length, plus)
        rt = _overlap_cut(right, -length, not plus)
        if (lt is None or rt is None or max(lt, rt) > 55000
                or lo < ANCHOR or hi+ANCHOR > len(donor)):
            return
    x, y = a-lt, b+rt
    if (x < ANCHOR or y+ANCHOR > len(seq) or 'N' in seq[x-ANCHOR:a] or 'N' in seq[b:y+ANCHOR]):
        return
    pad = ANCHOR if length < 0 else 0
    target = left['target']
    if (not local(lo, hi) or not local(min(lower['tstart'], lo-pad), max(upper['tend'], hi+pad))
            or dirty.has(target, lo-pad, hi+pad)):
        return
    if length < 0 and not _outer_seams(seq, x, y, donor, lo, hi, plus):
        return
    return (RETRIM if distant else LOCAL), lo, hi, lt, rt, extra


def _consistent_projection(points, bases, project, delta, tier):
    """Missing evidence can be rescued for a sample insertion; contradictions cannot."""
    if _AMBIGUOUS in points:
        return False
    tolerance = max(5000, int(.05 * (delta or 0))) if tier == RETRIM else _span_tolerance(delta or 0)
    actual = [project(base, p, _AMBIGUOUS) for base, p in zip(bases, points)]
    if _AMBIGUOUS in actual or (None not in actual and actual[1] <= actual[0]):
        return False
    return all(p is None or v is None or abs(v-p) <= tolerance for p, v in zip(points, actual))


def _valid_span(row):
    tier = row.get('fallback_tier', row.get('rival_tier'))
    delta, err, length = row['ref_delta'], row['span_err'], row['fill_length']
    trim = max(row['trim_left'], row['trim_right'])
    if (tier not in PRIORITY or tier != row['rival_tier'] or length <= 0
            or err != (None if delta is None else abs(length-delta))):
        return False
    if tier == LOCAL and row.get('overlap_bp'):
        return (length == row['overlap_bp'] <= 50000
                and (delta is None or delta >= 0)
                and all(0 <= row['raw_trim_'+side] <= 1000 and row['raw_trim_'+side] < row['trim_'+side]
                        for side in ('left', 'right')))
    if tier == LOCAL and not 100 < trim <= 5000:
        return False
    if delta is None:
        return tier == LOCAL
    if delta <= 0:
        return False
    if tier == RETRIM:
        return (row['flank_width'] in REANCHOR_POLICY['flank_bp'] and 5000 < trim <= 50000
                and err <= max(2000, int(.05 * delta)))
    return err <= _span_tolerance(delta)


def _supported(row, peers=None):
    """Count independent libraries only after all per-pair vetoes, across passes."""
    tier = row['fallback_tier']
    if row['dense_array'] or row['rivals']:
        return False
    if row.get('overlap_bp') or (tier == LOCAL and row['ref_delta'] is not None) or 20 <= row['min_mapq'] < 255:
        return True
    if peers is not None:
        tol = max(1000, int(.02 * (row['ref_delta'] or row['fill_length'])))
        row['support_datasets'] = sorted({other['source_dataset'] for other in peers
                                          if abs(row['fill_length'] - other['fill_length']) <= tol})
    support = set(row.get('support_datasets', ()))
    return row['source_dataset'] in support and len(support) >= 2


def _best_bridge(attempts, chrom, path, seq, a, b, policy, members, donors, limit, dirty):
    locality = policy.locality()
    alignments = lru_cache(None)(policy.locus.alignments)

    @lru_cache(None)
    def expected(left, trim):
        cut = a-trim-1 if left else b+trim
        seg, = slice_path(path, cut, cut+1)
        if seg['segment_kind'] == 'source':
            hits = alignments(seg['dataset_name'], seg['contig_name'])
            return _project(hits, chrom, seg['source_start']-1, seg['orientation'], ambiguous=_AMBIGUOUS)

    @lru_cache(None)
    def span(lt, rt):
        x, y = expected(True, lt), expected(False, rt)
        return None if None in (x, y) or _AMBIGUOUS in (x, y) else y-x-1

    @lru_cache(None)
    def owned(target):
        m = members[target]
        profile = policy.profiles.get((m['dataset_name'], m['contig_name']), {})
        return any((t.get('target') if isinstance(t, dict) else t) == chrom
                   for t in profile.get('targets', ()))

    @lru_cache(None)
    def query_digest(side, n):
        return sha256_ascii(seq[b:b+n] if side else seq[max(0, a-n):a])

    def unique_hits(hits, side):
        return [h for h in hits if not h['rival'] and h.get('paired', 0) >= 3000 and h['identity'] >= .95
                and ('query_sha256' not in h or h['query_sha256'] == query_digest(side, h['qlen']))]

    def offer(tier, left, right, lo, hi, lt, rt, delta, **extra):
        nonlocal best
        start, end = member_source_interval(m, lo+1, hi)
        identity = (left['identity'] + right['identity']) / 2
        aligned = left['block_length'] + right['block_length']
        err = None if delta is None else abs(hi-lo-delta)
        unique = tier in (LOCAL, RETRIM)
        rivals = 0 if unique else left['copies'] * right['copies'] - 1
        rank = (PRIORITY.index(tier), float('inf') if err is None else err, -identity, -aligned,
                ds, contig, start, end, orientation, lt, rt, -extra.get('min_mapq', 0), width, rivals,
                left['trim'], right['trim'])
        if best and rank >= best[0]:
            return
        row = dict(source_dataset=ds, source_contig=contig, source_start=start, source_end=end,
                   orientation=orientation, trim_left=lt, trim_right=rt, fill_length=hi-lo,
                   ref_delta=delta, span_err=err, identity=identity, aligned_length=aligned,
                   dense_array=bool(dense), rivals=rivals,
                   rival_tier=tier, fallback_tier=tier, evidence_note=tier if unique else NOTE, **extra)
        candidate = rank, target, lo, hi, strand, row
        if not unique:
            best = candidate
        elif _valid_span(row):
            pending[tier, lt, rt, bool(row.get('overlap_bp'))].append(candidate)

    best = None
    pending = defaultdict(list)
    for dense, width, axes in attempts:
        groups = defaultdict(lambda: ([], []))
        for side, hits in enumerate(axes):
            for h in hits:
                if 0 <= h['trim'] <= 50000 and owned(h['target']):
                    groups[h['target'], h['strand']][side].append(h)
        for (target, strand), (lefts, rights) in groups.items():
            if not lefts or not rights:
                continue
            m = members[target]
            ds, contig = m['dataset_name'], m['contig_name']
            orientation = compose_orientation(m['orientation'], strand)
            plus = strand == '+'
            size = len(donors[target])

            def local(lo, hi):
                start, end = member_source_interval(m, lo+1, hi)
                decision = locality.authorize_donor_interval(ds, contig, start-1, end, chrom, 'addition')
                return decision.status != 'rejected'

            def donor_point(base, near, ambiguous=None):
                src = member_source_interval(m, base, base)[0]-1
                return _project(alignments(ds, contig), chrom, src, orientation, near, ambiguous=ambiguous)

            if not dense:
                clean_rights = unique_hits(rights, 1)
                for left in unique_hits(lefts, 0):
                    for right in clean_rights:
                        pair = _unique_pair(left, right, width, limit, seq, a, b, donors[target], local, dirty)
                        if not pair:
                            continue
                        tier, lo, hi, lt, rt, extra = pair
                        delta = span(lt, rt)
                        points = expected(True, lt), expected(False, rt)
                        bases = (lo, hi+1) if plus else (hi+1, lo)
                        if not _consistent_projection(points, bases, donor_point, delta, tier):
                            continue
                        offer(tier, left, right, lo, hi, lt, rt, delta, **extra)

            # The repeat index sees only the original <=100 bp axes. Never
            # enumerate pairs of rival or dense-array hits.
            lefts, rights = ([h for h in hits if h['trim'] <= 100] for hits in (lefts, rights))
            if not lefts or not rights or not (dense or any(h['rival'] for h in lefts + rights)):
                continue

            left_trims = {h['trim'] for h in lefts}
            right_trims = {h['trim'] for h in rights}
            if not any((span(lt, rt) or 0) > 0 for lt in left_trims for rt in right_trims):
                continue

            def edges(hits, left):
                # Signed donor axis increases in working-chromosome direction on both strands.
                for h in hits:
                    point = expected(left, h['trim'])
                    if point is None or point is _AMBIGUOUS:
                        continue
                    at_end = left == plus
                    pos = h['tend'] if at_end else h['tstart']
                    if not 0 < pos < size:
                        continue
                    # Include the seam itself so even a zero-width junction is fenced.
                    if not local(h['tstart'] - int(not at_end), h['tend'] + int(at_end)):
                        continue
                    base = pos if at_end else pos+1
                    actual = donor_point(base, point)
                    yield h, pos if plus else -pos, None if actual is None else abs(actual-point)

            by_trim = defaultdict(list)
            for edge in edges(rights, False):
                by_trim[edge[0]['trim']].append(edge)
            indexes = {}
            for left, pos, distance in edges(lefts, True):
                lt = left['trim']
                for rt, rows in by_trim.items():
                    delta = span(lt, rt)
                    if delta is None or delta <= 0:
                        continue
                    tolerance = max(50000, delta//2)
                    # At most 101 trims per side. Copies per target have just two
                    # values (competitive offsets, optionally plus this hit).
                    key = (lt, rt, distance is None, distance is not None and distance > tolerance,
                           left['copies'], left['rival'], wide_anchor_ok(left, {'qend': 0}, width))
                    if key not in indexes:
                        indexes[key] = _right_index(rows, left, dense, width, distance, tolerance)

                    def allowed(stop):
                        lo, hi = (pos, stop) if plus else (-stop, -pos)
                        return local(lo, hi) and not dirty.has(target, lo, hi)

                    for tier, coords, index in indexes[key]:
                        for stop in _nearest(coords, pos, delta, limit, allowed):
                            lo, hi = (pos, stop) if plus else (-stop, -pos)
                            offer(tier, left, index[stop], lo, hi, lt, rt, delta)
    for peers in pending.values():
        for candidate in peers:
            if (not best or candidate[0] < best[0]) and _supported(candidate[-1], (p[-1] for p in peers)):
                best = candidate
    if best:
        _, target, lo, hi, strand, row = best
        fill = donors[target][lo:hi].upper()
        row['fill_sha256'] = sha256_ascii(fill if strand == '+' else reverse_complement(fill))
        return row


def collect_highcopy_fallbacks(observations, paths, records, members, donors, policy, max_fill_length, q2_sha256):
    """Rebind rejected axes to surviving Q2 origins only, after both rounds and pruning."""
    doc = dict(schema=SCHEMA, q2_sha256=q2_sha256, candidates=[])
    if not observations or not policy or not policy.locus:
        return doc
    dirty = DonorNonACGT(donors)
    for chrom, path in paths.items():
        if chrom not in policy.axes:
            continue
        seq = records[chrom]
        # A single N run can include several source-backed and connector segments.
        origins = defaultdict(list)
        cursor = 0
        for seg in path:
            end = cursor + seg['length']
            ids = seg.get('origin_object_ids', ())
            if ids and ids[0] in observations:
                origins[ids[0]].append((cursor, end))
            cursor = end
        for obj, intervals in origins.items():
            a, b = intervals[0][0], intervals[-1][1]
            if (a < ANCHOR or len(seq)-b < ANCHOR or seq[a-1] == 'N' or seq[b] == 'N'
                    or seq.count('N', a, b) != b-a):
                continue
            attempts = [(dense, width, hits) for left, right, dense, width, hits in observations[obj]
                        if seq[max(0, a-600):a] == left and seq[b:b+600] == right]
            if not attempts:
                continue
            row = _best_bridge(attempts, chrom, path, seq, a, b, policy, members, donors, max_fill_length, dirty)
            if not row:
                continue
            x, y = a-row['trim_left'], b+row['trim_right']
            left, right = seq[max(0, x-ANCHOR):x], seq[y:y+ANCHOR]
            if min(len(left), len(right)) < ANCHOR or 'N' in seq[x-ANCHOR:a] or 'N' in seq[b:y+ANCHOR]:
                continue
            row.update(object_id=obj, chr=chrom, q2_start0=a, q2_end0=b, tier=TIER,
                       left_anchor_len=len(left), right_anchor_len=len(right),
                       left_anchor_sha256=sha256_ascii(left), right_anchor_sha256=sha256_ascii(right),
                       trimmed_sha256=sha256_ascii(seq[x:a]+seq[b:y]),
                       left_anchor=left, right_anchor=right)
            doc['candidates'].append(row)
    return doc


def _locate(seq, runs, row, mode):
    lt, rt = row['trim_left'], row['trim_right']
    nl, nr = row['left_anchor_len'], row['right_anchor_len']
    limit = 55000 if row.get('fallback_tier') in (LOCAL, RETRIM) else 100
    if not (0 <= lt <= limit and 0 <= rt <= limit and nl == nr == ANCHOR):
        return CHANGED
    matches = []
    for a, b in runs:
        x, y = a-lt, b+rt
        if (x >= nl and y+nr <= len(seq) and sha256_ascii(seq[x-nl:x]) == row['left_anchor_sha256']
                and sha256_ascii(seq[y:y+nr]) == row['right_anchor_sha256']
                and sha256_ascii(seq[x:a]+seq[b:y]) == row['trimmed_sha256']):
            matches.append((x, y))
    if len(matches) == 1:
        return matches[0]
    if mode == 'post_refinement' and not matches:
        # A displaced, closed locus is not the same as a changed open seam.
        if not runs:
            return SUPERSEDED
        left, right = row['left_anchor'], row['right_anchor']
        start = seq.find(left)
        end = seq.find(right, start+nl)
        if (start >= 0 and end >= 0 and seq.find('N', start+nl, end) < 0
                and seq.find(left, start+1) < 0 and seq.find(right, end+1) < 0):
            return SUPERSEDED
    return CHANGED


def _verified_fill(row, sources):
    start, end = row['source_start']-1, row['source_end']
    tier = row.get('fallback_tier')
    note = tier if tier in (LOCAL, RETRIM) else NOTE
    if (not 0 <= start < end or end-start != row['fill_length'] or not _valid_span(row)
            or (tier in (LOCAL, RETRIM) and not _supported(row))
            or row['orientation'] not in ('+', '-') or row['tier'] != TIER or row['evidence_note'] != note):
        raise ValueError('invalid high-copy fallback interval')
    fill = sources[row['source_dataset'], row['source_contig']][start:end].upper()
    if row['orientation'] == '-':
        fill = reverse_complement(fill)
    if len(fill) != end-start or not re.fullmatch('[ACGT]+', fill) or sha256_ascii(fill) != row['fill_sha256']:
        raise ValueError('high-copy fallback fill integrity failure')
    return fill


def resolve_highcopy_fallbacks(genome_records, fallback_doc, source_catalog, *, mode):
    """Return a separate record mapping and ledger. Coordinates refer to the unmodified input."""
    if mode not in ('lgz_only', 'post_refinement') or fallback_doc.get('schema') != SCHEMA:
        raise ValueError('invalid high-copy fallback mode or schema')
    records = dict(genome_records)
    ledger = []
    by_chr = defaultdict(list)
    for row in fallback_doc['candidates']:
        by_chr[row['chr']].append(row)
    for chrom, rows in by_chr.items():
        seq = records.get(chrom, '')
        runs = list(iter_n_runs(seq, 1)) if any('_lift' not in r for r in rows) else []
        edits = []
        for row in rows:
            # The publication hook also requires a retained Final Path lift;
            # standalone callers without path metadata need a unique anchor pair.
            bound = row.get('_lift')
            if bound in (SUPERSEDED, CHANGED):
                result = bound
            elif bound is not None:
                a, b = bound
                intact = (0 < a < b < len(seq) and seq[a-1] != 'N' and seq[b] != 'N'
                          and seq.count('N', a, b) == b-a)
                result = _locate(seq, [bound], row, 'lgz_only') if intact else CHANGED
            else:
                result = _locate(seq, runs, row, mode) if seq else CHANGED
            entry = dict(chr=chrom, object_id=row['object_id'], tier=TIER)
            ledger.append(entry)
            if isinstance(result, str):
                entry['outcome'] = result
                continue
            x, y = result
            edits.append((x, y, row, entry))
        edits.sort(key=lambda edit: edit[:2])
        cursor, parts = 0, []
        for i, (x, y, row, entry) in enumerate(edits):
            if (i and edits[i-1][1] > x) or (i+1 < len(edits) and edits[i+1][0] < y):
                entry['outcome'] = CHANGED
                continue
            fill = _verified_fill(row, source_catalog)
            parts.extend((seq[cursor:x], fill))
            cursor = y
            entry.update(outcome=ACCEPTED, start0=x, end0=y, fill_sha256=row['fill_sha256'])
        if parts:
            parts.append(seq[cursor:])
            records[chrom] = ''.join(parts)
    return records, ledger


def load_sidecar(layout):
    """Require the Step 2 output seal and continuity into this workspace's Q3."""
    logical = 'grt/evidence/step2/' + SIDECAR
    path = layout.path(logical)
    step2_path = layout.path('grt/checkpoints/step2.json')
    if not path.exists() and not path.is_symlink() and not step2_path.exists():
        return None
    step2, step3 = (json.loads(layout.path(f'grt/checkpoints/{stage}.json').read_bytes())
                    for stage in ('step2', 'step3'))
    hashes = step2['output_hashes']
    expected = hashes.get(logical, hashes.get(layout.relative(logical)))
    if not expected and not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError('unsealed or stale high-copy fallback sidecar')
    data = path.read_bytes()
    digest = sha256(data).hexdigest()
    doc = json.loads(data)
    q2 = hashes.get('grt/q/q2.fa', hashes.get(layout.relative('grt/q/q2.fa')))
    q3 = step3['output_hashes'].get('grt/q/q3.fa', step3['output_hashes'].get(layout.relative('grt/q/q3.fa')))
    if (step2['status'] != 'success' or step3['status'] != 'success'
            or expected != digest
            or doc['schema'] != SCHEMA or q2 != doc['q2_sha256'] or not q3
            or step3['fingerprint_payload']['q2_sha256'] != doc['q2_sha256']):
        raise ValueError('unsealed or stale high-copy fallback sidecar')
    return doc, digest, q3


def fallback_summary(layout, batch):
    counts = dict(available=0, accepted_highcopy_fallback=0, superseded_by_refinement=0)
    try:
        sealed = load_sidecar(layout)
        if not sealed:
            return counts
        doc, digest, q3 = sealed
        counts['available'] = len(doc['candidates'])
        result = (batch or {}).get('highcopy_fallback', {})
        if result.get('sidecar_sha256') == digest and result.get('q3_sha256') == q3:
            # Independent tools can disagree. Count each object once per outcome,
            # never multiply availability by the number of published versions.
            for status in (ACCEPTED, SUPERSEDED):
                counts[status] = len({e['object_id'] for v in result['versions'].values()
                                      for e in v['ledger'] if e['outcome'] == status})
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        # Historical or incomplete workspace: no unsealed evidence in the report.
        pass
    return counts


def _lift_candidates(doc, baseline, final):
    """Never transplant a closed gap's fill to another copy with identical flanks."""
    try:
        from refinement_path import lift_interval
    except ModuleNotFoundError:
        from ..refinement_path import lift_interval
    by_chr = defaultdict(list)
    for g in final['original_gaps']:
        by_chr[g['chromosome']].append((g['start'], g['end']))
    paths = {c['chr']: c for c in final['chromosomes']}
    closed = {gid for e in final['edits'] for gid in e['gap_ids']}
    closed_runs = {(g['chromosome'], g['start'], g['end']) for g in final['original_gaps'] if g['gap_id'] in closed}
    rows = []
    for row in doc['candidates']:
        chrom = row['chr']
        cuts = _locate(baseline['q3', chrom], by_chr[chrom], row, 'lgz_only')
        bound = CHANGED
        if not isinstance(cuts, str):
            a, b = cuts[0]+row['trim_left'], cuts[1]-row['trim_right']
            if (chrom, a, b) in closed_runs:
                bound = SUPERSEDED
            else:
                bound = lift_interval(paths[chrom], a, b) or CHANGED
        rows.append(dict(row, _lift=bound))
    return dict(doc, candidates=rows)


def publish_fallbacks(layout, batch, inputs):
    """Separate, batch-scoped FASTAs only. The sealed baseline and tool sets stay immutable."""
    from .common import write_fasta_and_sha256
    from .stage_io import source_catalog, atomic_write_json

    sealed = load_sidecar(layout)
    if not sealed or not sealed[0]['candidates']:
        return
    doc, digest, q3 = sealed
    mode = 'post_refinement' if batch['tools'] else 'lgz_only'
    baseline = layout.path('grt/q/q3.fa')
    if mode == 'lgz_only':
        inputs = {'lgz': (baseline, None)}
    if not inputs:
        return
    result = dict(sidecar_sha256=digest, q3_sha256=q3, mode=mode, versions={})
    target = layout.path('05_final/highcopy_fallback/' + batch['batch_id'])
    target.parent.mkdir(parents=True, exist_ok=True)
    if sha256_file(baseline) != q3:
        raise ValueError('high-copy fallback Q3 binding changed')
    sources = source_catalog(layout.root)
    try:
        with tempfile.TemporaryDirectory(dir=target.parent) as stage, IndexedSourceCatalog([('q3', baseline, None)]) as base:
            for name, (path, provenance) in inputs.items():
                expected, candidates = q3, doc
                if mode == 'post_refinement':
                    seals = provenance['artifacts']
                    expected = seals['assembly.fa']
                    final = path.with_name('final_path.json')
                    if (provenance['baseline']['assembly_sha256'] != q3 or sha256_file(path) != expected
                            or sha256_file(final) != seals['final_path.json']):
                        raise ValueError('high-copy fallback refinement binding changed')
                    candidates = _lift_candidates(doc, base, json.loads(final.read_bytes()))
                with IndexedSourceCatalog([('input', path, None)]) as genome:
                    records, ledger = resolve_highcopy_fallbacks(
                        {c: genome[ds, c] for ds, c in genome}, candidates, sources, mode=mode)
                    version = dict(input_sha256=expected, ledger=ledger)
                    if any(e['outcome'] == ACCEPTED for e in ledger):
                        filename = name + '.provisional.fa'
                        version['fasta'] = (target / filename).relative_to(layout.root).as_posix()
                        version['sha256'] = write_fasta_and_sha256(Path(stage) / filename, records.items())
                    result['versions'][name] = version
                    del records
            atomic_write_json(Path(stage) / 'resolution.json', result)
            backup = None
            if target.exists():
                backup = Path(tempfile.mkdtemp(prefix='.old-', dir=target.parent))
                backup.rmdir()
                target.rename(backup)
            try:
                Path(stage).rename(target)
            except BaseException:
                if backup is not None and backup.exists() and not target.exists():
                    backup.rename(target)
                raise
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
    finally:
        if hasattr(sources, 'close'):
            sources.close()
    print(f'[PROVISIONAL HIGH-COPY FALLBACK] {target}', flush=True)
    return result
