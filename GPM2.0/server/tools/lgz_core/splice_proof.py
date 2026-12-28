"""Indel-aware assignment witnesses. No inferred endpoints or synthetic mappings."""
from .common import reverse_complement
from .splice import inward_ops, consumed, clean_window, matches, repetitive
from .structural_support import forward_slice, source_bases, project_edge, flank_columns
from .stage_io import slice_path, slice_segment


def _projection_ops(row, lo, hi):
    # Cut out an exact query interval, retaining every intervening deletion.
    plus = row['strand'] == '+'
    a, b = (lo-row['a'], hi-row['a']) if plus else (row['b']-hi, row['b']-lo)
    pos, ops = 0, []
    for n, op in row['ops']:
        if op == 'D':
            if a < pos < b:
                ops.append((n, op))
        else:
            size = min(b, pos+n) - max(a, pos)
            if size > 0:
                ops.append((size, op))
            pos += n
        if pos >= b:
            break
    return ops


def _placement(locus, chrom, seg, seq, percent):
    ds, name = seg['dataset_name'], seg['contig_name']
    rows = locus.alignments(ds, name)
    limit = locus.secondary_limit(ds)
    n = len(seq)
    lo, hi = forward_slice(seg, 0, n)
    if not limit or sum(r['secondary'] for r in rows if r['a'] < hi and lo < r['b']) >= limit:
        return None
    original = locus.sources[ds, name]
    ref = locus.reference
    for i, row in enumerate(rows):
        if (row['secondary'] or row['window'] or row['t'] != chrom or row['strand'] != seg['orientation']
                or not 30 <= row['mq'] <= 254 or row['qn'] != len(original) or row['tn'] != len(ref[chrom])
                or row['q'] != name or row['a'] > lo or row['b'] < hi):
            continue
        ends = [project_edge(row, b) for b in (lo, hi-1)]
        if None in ends:
            continue
        start, stop = min(ends), max(ends)+1
        ops = _projection_ops(row, lo, hi)
        if consumed(ops) != (n, stop-start):
            continue
        target = ref[chrom][start:stop]
        gaps = [size for size, op in ops if op in 'ID']
        m, cols = matches(seq, target, ops), sum(size for size, _ in ops)
        if (max(gaps, default=0) > 10 or sum(gaps) > 30 or set(target)-set('ACGT') or 100*m < percent*cols):
            continue
        for other in rows:
            if 10*(min(hi, other['b'])-max(lo, other['a'])) < 9*n:
                continue
            if (other['t'] == chrom and other['strand'] == row['strand'] and
                    [project_edge(other, b) for b in (lo, hi-1)] == ends):
                continue
            if not other['ops']:
                return None
            paired, om, oc = flank_columns(other, original, ref, lo, hi)
            if (10*paired >= 9*n and (200*om*cols >= (200*m-cols)*oc or
                                      100*om >= 99*oc or 100*other['m'] >= 99*other['k'])):
                return None
        return dict(row=i, projected=[start, stop-1], matches=m, columns=cols,
                    secondary_limit=limit, segment=seg), row
    return None


def _unique(sequences, word):
    # The lazy reference's .find() materializes a whole chromosome. Partition
    # possible word starts instead, retaining the 30-base block overlap.
    found = False
    needles = (word, reverse_complement(word))
    for seq in sequences:
        for start in range(0, len(seq)-30, 1 << 20):
            block = seq[start:start+(1 << 20)+30]
            for needle in needles:
                i = block.find(needle)
                if i >= 0:
                    if found or block.find(needle, i+1) >= 0:
                        return False
                    found = True
    return found


def _probe_slots(zone):
    """Try the old extreme-inclusive positions first for stable replay.

    Partition at their midpoints. An ineligible center can fall back within
    its own stratum, never borrowing a second global scan from a neighbor.
    """
    if len(zone) <= 8:
        yield from enumerate(zone)
        return
    centers = [i*(len(zone)-1)//7 for i in range(8)]
    for center in centers:
        yield center, zone[center]
    bounds = [0, *((a+b)//2+1 for a,b in zip(centers, centers[1:])), len(zone)]
    for center, start, end in zip(centers, bounds, bounds[1:]):
        for j in range(start, end):
            if j != center:
                yield center, zone[j]


def _words(locus, chrom, placements, seqs, ops):
    # Scan only concordant, reference-projected words. Cache full-reference
    # counts across arbitration and replay of the same locus.
    cache = locus.__dict__.setdefault('_unique_words', {})
    offsets = []
    a = b = paired = 0
    for n, op in ops:
        if op in 'M=X':
            for j in range(n-30):
                if paired+j <= 969 or paired+j >= 2000:
                    offsets.append((paired+j, a+j, b+j))
            paired += n
        a += 0 if op == 'D' else n
        b += 0 if op == 'I' else n
    seeds = []
    for last in (False, True):
        zone = [item for item in offsets if (item[0] >= 2000) == last]
        chosen = set()
        for center, (_, x, y) in _probe_slots(zone):
            if center in chosen:
                continue
            word = seqs[0][x:x+31]
            if word != seqs[1][y:y+31]:
                continue
            points = []
            for offset, (placement, row) in zip((x,y), placements):
                lo, hi = forward_slice(placement['segment'], offset, offset+31)
                ends = [project_edge(row, p) for p in (lo, hi-1)]
                if None in ends or abs(ends[0]-ends[1]) != 30:
                    break
                points.append(min(ends))
            if len(points) != 2 or points[0] != points[1] or locus.reference[chrom][points[0]:points[0]+31] != word:
                continue
            chosen.add(center)
            if any(not _unique([locus.sources[p['segment']['dataset_name'], p['segment']['contig_name']]], word)
                   for p, _ in placements):
                continue
            if word not in cache:
                cache[word] = _unique(locus.reference.values(), word)
            if cache[word]:
                seeds.append([x,y,points[0],word])
                break
    return seeds if len(seeds) == 2 else None


def witnesses(locus, c, path, terminal):
    from .stage_alignment import paired_cigar
    lines = [c['terminal_alignment']] if terminal else c.get('anchor_lines')
    if not lines or len(lines) != (1 if terminal else 2) or not all(lines) or c.get('overlap_bp'):
        return None
    name = c['source_dataset'], c['source_contig']
    length = len(locus.sources[name])
    donor = dict(dataset_name=name[0], contig_name=name[1], length=length, source_start=1,
                 source_end=length, orientation=c['orientation'], segment_kind='source', evidence_ids=[])
    prefix = 'used_' if terminal else ''
    lo, hi = int(c[prefix+'source_start'])-1, int(c[prefix+'source_end'])
    if c['orientation'] == '-':
        lo, hi = length-hi, length-lo
    total = sum(s['length'] for s in path)
    results = []
    for i, line in enumerate(lines):
        try:
            h = paired_cigar(line)
        except ValueError:
            return None
        # Step 1 and terminal queries are oriented donor. Step 2 queries
        # are Q, so swap I/D and account for reverse target traversal.
        reverse = c['terminal'] == '3prime' if terminal else i == 0
        swap = not terminal and bool(c.get('refill_round'))
        if not swap and h['strand'] != '+':
            return None
        ops = inward_ops(h['ops'], 3000, reverse=reverse != (h['strand']=='-'), swap=swap)
        if not ops or sum(n for n,op in ops if op in 'ID') > 30:
            return None
        dn, qn = consumed(ops)
        d = lo-dn if reverse else hi
        if terminal:
            cut = c['q2_cut_after']
            start = h['b']-dn if reverse else h['a']
            offset = c['extract_source_start']-1 if c['orientation']=='+' else length-c['extract_source_end']
            if (h['q'] != c['candidate_id'] or h['qn'] != c['extract_source_end']-c['extract_source_start']+1
                    or offset+start != d or (total-h['tn']+h['d'] if reverse else h['c']) != cut
                    or any(a < start+dn and start < b for a,b in c.get('report_outer_intervals', ()))):
                return None
        else:
            cut = c['input_start']-1 if reverse else c['input_end']
            if swap:
                clip = h['qn']-h['b'] if reverse else h['a']
                if (cut+clip if reverse else cut-clip) != (c['target_start']-1 if reverse else c['target_end']):
                    return None
            elif (h['d'] if reverse else h['c']) != cut:
                return None
        t = cut-qn if reverse else cut
        if d < 0 or t < 0 or d+dn > length or t+qn > total:
            return None
        pieces = slice_path(path, t, t+qn)
        if len(pieces) != 1 or pieces[0]['segment_kind'] != 'source':
            return None
        segments = [slice_segment(donor, d, d+dn), pieces[0]]
        hull = c.get('anchor_source_interval')
        if hull and not (hull[0] <= segments[0]['source_start'] and segments[0]['source_end'] <= hull[1]):
            return None
        seqs = [source_bases(seg, locus.sources, 0, seg['length']) for seg in segments]
        q, target = (s[::-1] if reverse else s for s in seqs)
        # Only a replayed refill has the additional paired-CIGAR seam gate.
        # Two disjoint, globally unique reference words per side are still
        # mandatory, as are unsaturated independent placements of both copies.
        percent = 98 if swap else 99
        if not clean_window(q, target, ops, percent=percent) or any(repetitive(s) for s in seqs):
            return None
        locus._load_reference()
        placements = [_placement(locus, c['chr'], seg, s, percent) for seg,s in zip(segments, seqs)]
        if not all(placements) or any(abs(a-b)>1000 for a,b in zip(*(p['projected'] for p,_ in placements))):
            return None
        seeds = _words(locus, c['chr'], placements, seqs, ops[::-1] if reverse else ops)
        if not seeds:
            c['proof_failure'] = 'proof_v2_seed_exhausted'
            return None
        results.append(dict(placements=[p for p,_ in placements], seeds=seeds, matches=matches(q,target,ops),
                            columns=sum(n for n,_ in ops), consumed=[dn,qn]))
    if not terminal and (len(results) != 2 or any(a['projected'][1] >= b['projected'][0]
                       for a,b in zip(*(r['placements'] for r in results)))):
        return None
    return results


def insert_screen(locus, candidate, flanks=None):
    """Measure exclusive foreign support on the physical insert, not its hull.

    Use the sealed, unfiltered PAF (including sub-floor arms). Competition
    requires actual oriented target pairs, never a core or CIGAR insertion.
    A proof further restricts those pairs to its projected flank boundaries.
    """
    from hashlib import sha256
    from .donor_assignment_policy import snapshot_bytes
    from .reference_locality import union_bp

    lo, hi = candidate['source_start']-1, candidate['source_end']
    chrom = candidate['chr']
    if flanks is not None:
        left, right = (f['placements'][0] if isinstance(f, dict) else f[0]['placement'] for f in flanks)
        lower = left['projected'][1]+1
        upper = right['projected'][0]
    rows = [r for r in locus.alignments(candidate['source_dataset'], candidate['source_contig'])
            if r['a'] < hi and lo < r['b'] and not r['window']]
    foreign, target = [], []
    # Examine foreign rows first. Only pay for local sequence checks when
    # accepting a target placement could cancel an actual contradiction.
    for row in sorted(rows, key=lambda r: r['t'] == chrom):
        if not 20 <= row['mq'] <= 254 or 100*row['m'] < 95*row['k']:
            continue
        local = row['t'] == chrom
        if local and (not foreign or row['strand'] != candidate['orientation']):
            continue
        plus = row['strand'] == '+'
        q, t = row['a'] if plus else row['b'], row['c']
        if not row['ops']:
            # An unprojectable target hull cannot cancel a foreign hit.
            if not local:
                foreign.append((max(lo, row['a']), min(hi, row['b'])))
            continue
        for n, op in row['ops']:
            if op in 'M=X':
                a, b = (max(0, lower-t), min(n, upper-t)) if local and flanks is not None else (0, n)
                start, stop = (q+a, q+b) if plus else (q-b, q-a)
                start, stop = max(start, lo), min(stop, hi)
                if start < stop and not local:
                    foreign.append((start, stop))
                elif start < stop and op != 'X':
                    locus._load_reference()
                    original = locus.sources[candidate['source_dataset'], candidate['source_contig']]
                    axis = t + (start-q if plus else q-stop)
                    seq = original[start:stop] if plus else reverse_complement(original[start:stop])
                    ref = locus.reference[chrom][axis:axis+len(seq)]
                    if 100*sum(x == y and x in 'ACGT' for x,y in zip(seq,ref)) >= 95*len(seq):
                        target.append((start, stop))
            if op != 'D':
                q += n if plus else -n
            if op != 'I':
                t += n
    exclusive = union_bp(foreign+target)-union_bp(target)
    if exclusive >= 5000 or 4*exclusive >= hi-lo:
        return None
    screen = dict(interval=[lo, hi], target=chrom, exclusive_foreign_bp=exclusive)
    if flanks is not None:
        screen['rows_sha256'] = sha256(snapshot_bytes(rows)).hexdigest()
    return screen
