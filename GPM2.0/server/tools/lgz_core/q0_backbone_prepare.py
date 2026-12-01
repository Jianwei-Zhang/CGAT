"""Construct the default Q0 directly from existing dataset-to-reference PAFs."""
import csv
import re
from collections import defaultdict
from dataclasses import dataclass

from .common import Q_GAP_LENGTH, reverse_complement, stable_id, merged_intervals
from .q0_dataset_backbone import PathScore, select
from .q0_sources import Interval, Q0EvidenceError, SourceKey, split_source


def covered_bp(intervals):
    return sum(end - start + 1 for start, end in merged_intervals((s+1, e) for s, e in intervals))


def place_contig(hits, length):
    """Choose a locus by supported query bases; a tied chromosome or strand is unresolved."""
    groups = defaultdict(list)
    for qs, qe, strand, target, start, end, mq in hits:
        if 10 <= mq < 255:
            groups[target, strand].append((qs, qe, start, end))
    if not groups:
        return None
    scores = {key: covered_bp((qs, qe) for qs, qe, _, _ in spans) for key, spans in groups.items()}
    best = max(scores.values())
    winners = [key for key, score in scores.items() if score == best]
    if len(winners) != 1 or 2 * best <= length:
        return None
    target, strand = winners[0]
    spans = groups[target, strand]
    return target, strand, min(s for _, _, s, _ in spans), max(e for _, _, _, e in spans)


def secondary_refs(root, refs):
    roles = {}
    report = root / 'assembly_report.txt'
    if report.is_file():
        with report.open() as stream:
            for row in csv.reader((s for s in stream if s.strip() and not s.startswith('#')), delimiter='\t'):
                for i in (0, 4, 6, 9):
                    if row[i] != 'na':
                        roles[row[i]] = row[1]
    return {r for r in refs if (roles[r] in ('unplaced-scaffold', 'alt-scaffold') if r in roles else
            bool(set(re.split(r'[_.:-]+', r.lower())) & {'un', 'chrun', 'unplaced', 'alt'}))}


def host_intervals(host, candidate, strand, sequence):
    """Project only fully spanned reference holes with unambiguous flanking query ends."""
    left, right = defaultdict(set), defaultdict(set)
    for qs, qe, _, _, start, end, _ in host:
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


def dataset_paths(ds, paf, refs, eligible, sequences, internal=None, row_index=None, informative=None):
    queries = defaultdict(list)
    indexed = defaultdict(list)
    with paf.open('rb') as stream:
        offset = 0
        for raw_line in stream:
            pos = offset
            offset += len(raw_line)
            q, ql, qs, qe, st, t, tl, ts, te, nm, al, mq = (v.decode() for v in raw_line.split(None, 12)[:12])
            if t not in refs or (ds,q) not in eligible:
                continue
            if int(ql) != len(sequences[ds,q]) or int(tl) != refs[t]:
                raise Q0EvidenceError(f'PAF length differs from FASTA: {ds}:{q} vs {t}')
            queries[q].append((int(qs), int(qe), st, t, int(ts), int(te), int(mq)))
            if row_index is not None and 10 <= int(mq) < 255:
                indexed[q,t,st].append((int(qs), int(qe), pos))
    placed = defaultdict(list)
    for q, hits in queries.items():
        location = place_contig(hits, len(sequences[ds, q]))
        if location is not None:
            target, strand, start, end = location
            placed[target].append((start, end, q, strand))
            if row_index is not None:
                row_index[q] = indexed[q,target,strand]
    result = {}
    for t in refs:
        parts, raw, oriented = [], [], []
        previous_end = -1
        for start, end, q, st in sorted(placed[t], key=lambda row: (row[0], -row[1], row[2])):
            if end <= previous_end:
                if internal is not None:
                    parent, direction = parts[-1]
                    def supported(name, strand):
                        return [h for h in queries[name] if (h[3], h[2]) == (t, strand) and 10 <= h[6] < 255]
                    hits = supported(parent, direction)
                    host = [h[4:6] for h in hits]
                    candidate = [h[4:6] for h in supported(q, st)]
                    extra = covered_bp(host + candidate) - covered_bp(host)
                    if extra:
                        internal.append(dict(dataset=ds, chromosome=t, contig=q, orientation=st,
                                             enclosing_contig=parent, additional_ref_bp=extra,
                                             host_intervals=host_intervals(hits, candidate, direction, sequences[ds,parent])))
                continue
            previous_end = end
            parts.append((q, st))
            for hit in queries[q]:
                if hit[3] == t:
                    raw.append(hit[4:6])
                    if hit[2] == st and 10 <= hit[6] < 255:
                        oriented.append(hit[4:6])
        n_gaps = sum(len(informative[ds,q])-1 for q, _ in parts) if informative else 0
        result[t] = PathScore(ds, tuple(parts), covered_bp(raw), covered_bp(oriented), n_gaps)
    return result


@dataclass
class Backbone:
    records: dict
    decisions: dict


def build_backbone(root, refs, pafs, sequences, eligible, informative=None):
    if informative is None:
        informative = {k: tuple(s.interval for s in split_source(SourceKey(*k), sequences[k]).segments) for k in eligible}
    eligible = {k for k in eligible if informative[k] and sequences[k].strip('N')}
    excluded = secondary_refs(root, refs)
    primary = {t:n for t,n in refs.items() if t not in excluded}
    internal = []
    indices = {ds: {} for ds in pafs}
    pools = [dataset_paths(ds, paf, primary, eligible, sequences, internal, indices[ds], informative) for ds,paf in pafs.items()]
    records, searches, occupied = {}, {}, []
    decisions = dict(schema='lgz_q0_dataset_backbone_v1', selector_identity='cgat-coverage-backbone-v1',
                     excluded_references=sorted(excluded), internal_candidates=internal,
                     searches=searches, occupied_intervals=occupied, reference_row_index=indices,
                     evidence={ds:{'artifact':p.relative_to(root).as_posix()} for ds,p in pafs.items()})
    def occupy(ds, q):
        source = dict(dataset=ds, contig=q)
        interval = dict(start=0, end=len(sequences[ds,q]))
        occupied.append(dict(source=source, intervals=[interval]))
        return source, interval
    def append_component(t, ds, q, st, slices, joins):
        source, whole = occupy(ds, q)
        spans = informative[ds,q]
        if slices:
            joins.append(dict(kind='reference_unknown', join_id=[t, slices[-1]['source'], source], n_bp=Q_GAP_LENGTH))
        # End runs have no neighbour beyond the end. Keep them in the outer
        # slice (and therefore in the original FASTA); only internal runs join slices.
        for i, span in enumerate(spans if st == '+' else reversed(spans)):
            lo = 0 if span == spans[0] else span.start
            hi = whole['end'] if span == spans[-1] else span.end
            if i:
                a,b = (previous.end,span.start) if st == '+' else (span.end,previous.start)
                joins.append(dict(kind='input_assembly_gap', join_id=[t,ds,q,a,b], n_bp=b-a,
                                  gap_source=source, gap_interval=dict(start=a,end=b)))
            slices.append(dict(source=source, interval=dict(start=lo,end=hi), placement_id=[t,ds,q], orientation=st))
            previous = span

    for t, length in primary.items():
        p = select([pool[t] for pool in pools], length)
        slices, joins, pieces = [], [], []
        for q, st in p.components:
            append_component(t,p.ds,q,st,slices,joins)
            seq = sequences[p.ds,q]
            pieces.append(seq if st == '+' else reverse_complement(seq))
        searches[t] = dict(dataset=p.ds, raw_ref_bp=p.footprint, oriented_ref_bp=p.oriented,
                           path=dict(slices=slices, joins=joins) if slices else None)
        if pieces:
            records[t] = ('N'*Q_GAP_LENGTH).join(pieces)
    if not records:
        first = next(iter(pafs))
        fallback = []
        for ds,q in sequences:
            if ds == first and (ds,q) in eligible and sequences[ds,q].strip('N'):
                name = stable_id('q0-primary', [ds,q])
                slices, joins = [], []
                append_component(name,ds,q,'+',slices,joins)
                fallback.append(dict(record=name, source=slices[0]['source'], length=len(sequences[ds,q]),
                                     path=dict(slices=slices, joins=joins)))
                records[name] = sequences[ds,q]
        if not fallback:
            raise Q0EvidenceError('no usable primary assembly records for Q0')
        decisions['primary_fallback'] = dict(dataset=first, records=fallback, reason='no_supported_chromosome_path')
    return Backbone(records, decisions)
