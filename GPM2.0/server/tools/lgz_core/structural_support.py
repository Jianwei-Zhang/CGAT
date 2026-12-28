"""Source-aware support for structural edits, independent of dataset order.

MUMmer hulls classify candidates; they do not establish that self context is
independent evidence or that identical repeats occupy the same reference locus.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import heapq
from itertools import groupby
import math
import re

from .common import reverse_complement, sha256_bytes
from .q0_sources import Interval, SourceKey
from .source_intervals import source_spans
from .reference_rows import ReferenceRows

POLICY = {
    "version": "source_structural_support_v2", "flank_bp": 100,
    "decision_policy": "repair_decisions_v23",
    "crossing": "observation_only_always_search_pairs_v1",
    "structural_edit": "flush_independent_exact_junction_only_v1",
    "max_trim_to_n_bp": 0,
    "outer_flank_min_identity_percent": 95,
    "guide_identity": .95, "kmer_size": 15,
    "minimum_distinct_kmer_fraction": .5, "minimum_base_entropy": 1.2,
    "left_trim": "never_without_independent_variant_evidence",
    "self_guide": "same_source_or_equivalent_sequence_context_is_not_an_edit",
}


def incident_sources(paths, gaps):
    """Identify live sources at s-1 and e, including N runs within a segment."""
    from bisect import bisect_right
    spans, _ = source_spans(paths)
    starts, by_chr = defaultdict(list), defaultdict(list)
    for span in spans:
        starts[span.chromosome].append(span.query.start)
        by_chr[span.chromosome].append(span)

    def at(chrom, pos):
        i = bisect_right(starts[chrom], pos) - 1
        if i >= 0 and pos < by_chr[chrom][i].query.end:
            key = by_chr[chrom][i].source
            return key.dataset, key.contig
        return None

    return {g['object_id']: (at(g['chr'], int(g['start0']) - 1), at(g['chr'], int(g['end0'])))
            for g in gaps}


def self_context_lines(alignments, paths, members, *, identity_only=True):
    """Identify alignments whose mapped DNA is already the identical source.

    Coordinates are checked at every live source segment, not only the row's
    endpoints. N gaps are not DNA support. Exact identity requires matching
    original orientation/offsets. Structural eligibility uses identity_only=False:
    another repeat or reordered region of the SAME original source is not an
    independent assembly observation either.
    """
    spans, _ = source_spans(paths)
    by_chr = defaultdict(list)
    for span in spans:
        by_chr[span.chromosome].append(span)
    result = set()
    for row in alignments:
        member = members[str(row["ref_record"])]
        query = Interval(int(row["query_min"]) - 1, int(row["query_max"]))
        if identity_only and query.length != int(row["ref_max"]) - int(row["ref_min"]) + 1:
            continue
        ref_at_start = int(row["ref_min"] if row["orientation"] == "+" else row["ref_max"])
        member_forward = member.get("orientation", "+") == "+"
        source_start = (int(member["source_start"]) + ref_at_start - 2 if member_forward
                        else int(member["source_end"]) - ref_at_start)
        direction = (1 if row["orientation"] == "+" else -1) * (1 if member_forward else -1)
        source = SourceKey(member["dataset_name"], member["contig_name"])
        seen, identical = False, True
        for span in by_chr[str(row["chr"])]:
            shared = span.query.intersection(query)
            if shared is None:
                continue
            seen = True
            projected = span.project(shared)
            actual_start = projected.start if span.orientation == "+" else projected.end - 1
            if (span.source != source or (identity_only and (
                    (1 if span.orientation == "+" else -1) != direction
                    or actual_start != source_start + direction * (shared.start - query.start)))):
                identical = False
                break
        if seen and identical:
            result.add((str(row["chr"]), int(row["line_number"])))
    return result


def equivalent_sequence_context(left, right, member, source_start, source_end, records, sources, cache):
    """Agreement, including differences only in N padding, is not a repair.

    A renamed/copied assembly must not gain editing authority merely by having
    another SourceKey. Compare real oriented sequence context, not hull lengths
    or a similarity percentage. Cache repeated crossing rows used by many gaps.
    """
    rows = [left] if right is None else [left, right]
    chromosome = str(left["chr"])
    start = min(int(row["query_min"]) for row in rows) - 1
    end = max(int(row["query_max"]) for row in rows)
    key = (member["dataset_name"], member["contig_name"])
    orientation = left["orientation"]
    if member.get("orientation", "+") == "-":
        orientation = "+" if orientation == "-" else "-"
    identity = (chromosome, start, end, key, source_start, source_end, orientation)
    if identity not in cache:
        query = records[chromosome][start:end]
        guide = sources[key][source_start - 1:source_end]
        if orientation == "-":
            guide = reverse_complement(guide)
        cache[identity] = re.sub(r"N+", "N", query) == re.sub(r"N+", "N", guide)
    return cache[identity]


class ReferenceSupport:
    """Exact paired reference blocks frozen by the q0 selection, not ref hulls."""
    def __init__(self, placements=(), *, authority="", fences=None):
        self.fences = fences or {}
        self.authority = authority
        self.anchors = defaultdict(list)
        self.rows = placements if isinstance(placements, ReferenceRows) else None
        if self.rows is not None:
            return
        for placement in placements:
            source = SourceKey(**placement["source"])
            for block in placement["reference_blocks"]:
                self.anchors[source].append((Interval(**block["source"]), Interval(**block["reference"]),
                                             placement["chromosome"], placement["orientation"], block["evidence_id"]))

    def _local_blocks(self, segment, size, *, tail):
        forward = segment["orientation"] == "+"
        start, end = int(segment["source_start"]) - 1, int(segment["source_end"])
        if tail == forward:
            matched = Interval(end - size, end)
        else:
            matched = Interval(start, start + size)
        origin = matched.start if forward else matched.end - 1
        source = SourceKey(segment["dataset_name"], segment["contig_name"])
        result = []
        anchors = self.rows.blocks(source, matched) if self.rows is not None else self.anchors[source]
        for interval, reference, chromosome, orientation, evidence_id in anchors:
            shared = matched.intersection(interval)
            if shared is None:
                continue
            offset = shared.start - matched.start if forward else matched.end - shared.end
            ref_direction = 1 if orientation == "+" else -1
            ref_origin = reference.start if orientation == "+" else reference.end - 1
            slope = ref_direction * (1 if forward else -1)
            intercept = ref_origin + ref_direction * (origin - interval.start)
            result.append((Interval(offset, offset + shared.length), chromosome, slope, intercept, evidence_id))
        return result

    def compare(self, left, right, overlap):
        evidence = set()
        right_blocks = self._local_blocks(right, overlap, tail=False)
        for li, lc, ls, lo, le in self._local_blocks(left, overlap, tail=True):
            for ri, rc, rs, ro, re in right_blocks:
                shared = li.intersection(ri)
                if shared is None:
                    continue
                evidence.update((le, re))
                if lc != rc or ls != rs or ls * shared.start + lo != rs * shared.start + ro:
                    return False, sorted(evidence)
        return True, sorted(evidence)


def _complex(sequence):
    if len(sequence) < POLICY["kmer_size"] or set(sequence) - set("ACGT"):
        return False
    entropy = -sum((count / len(sequence)) * math.log2(count / len(sequence)) for count in Counter(sequence).values())
    k = POLICY["kmer_size"]
    distinct = len({sequence[i:i+k] for i in range(len(sequence)-k+1)}) / (len(sequence)-k+1)
    return entropy >= POLICY["minimum_base_entropy"] and distinct >= POLICY["minimum_distinct_kmer_fraction"]


def _unique_position(text, needle):
    position = text.find(needle)
    if position < 0 or text.find(needle, position + 1) >= 0 or reverse_complement(needle) in text:
        return None
    return position


class OverlapSupport:
    def __init__(self, sources, reference=None):
        self.sources = sources
        self.reference = reference or ReferenceSupport()

    def prove(self, left, right, overlap, candidate):
        proof = {"policy": POLICY, "overlap_bp": overlap, "status": "rejected"}
        def reject(reason):
            proof["reason"] = reason
            return proof
        flank = POLICY["flank_bp"]
        left_len = int(left["source_end"]) - int(left["source_start"]) + 1
        right_len = int(right["source_end"]) - int(right["source_start"]) + 1
        if min(left_len, right_len) < overlap + flank:
            return reject("missing_outer_flanks")
        before = source_bases(left, self.sources, left_len-overlap-flank, left_len-overlap)
        prefix = source_bases(right, self.sources, 0, overlap+flank)
        common, after = prefix[:overlap], prefix[overlap:]
        if not all(_complex(sequence) for sequence in (common, before, after)):
            return reject("low_complexity_overlap_or_flank")
        expected = defaultdict(set)
        for segment, tail in ((left, True), (right, False)):
            forward = segment["orientation"] == "+"
            start, end = int(segment["source_start"]) - 1, int(segment["source_end"])
            match_start = end - overlap if tail == forward else start
            expected[(segment["dataset_name"], segment["contig_name"])].add((match_start, segment["orientation"]))
        for key, expected_hits in expected.items():
            # Two disjoint N-split fragments of ONE input ctg are still two
            # candidate components. Permit exactly those nominated copies,
            # not arbitrary extra occurrences elsewhere in the original source.
            actual = set()
            for orientation, needle in (("+", common), ("-", reverse_complement(common))):
                position = self.sources[key].find(needle)
                while position >= 0:
                    actual.add((position, orientation))
                    if len(actual) > len(expected_hits):
                        return reject("repeated_overlap_in_original_source")
                    position = self.sources[key].find(needle, position + 1)
            if actual != expected_hits:
                return reject("repeated_overlap_in_original_source")
        consistent, evidence = self.reference.compare(left, right, overlap)
        proof["reference_evidence_namespace"] = "q0_selection_placement_blocks"
        proof["reference_authorization_id"] = self.reference.authority
        proof["reference_evidence_ids"] = evidence
        if not consistent:
            return reject("different_reference_loci")
        guide_key = (str(candidate.get("source_dataset", "")), str(candidate.get("source_contig", "")))
        if guide_key in expected:
            return reject("incident_source_cannot_be_independent_guide")
        if guide_key not in self.sources:
            return reject("missing_sequence_guide")
        orientation = str(candidate.get("orientation", "+"))
        guide = self.sources[guide_key]
        def oriented_position(needle):
            if orientation == "+":
                return _unique_position(guide, needle)
            pos = _unique_position(guide, reverse_complement(needle))
            return None if pos is None else len(guide) - pos - len(needle)

        def oriented_slice(lo, hi):
            return guide[lo:hi] if orientation == "+" else reverse_complement(guide[len(guide)-hi:len(guide)-lo])

        left_pos, right_pos = oriented_position(before), oriented_position(after)
        if left_pos is None or right_pos is None:
            return reject("nonunique_or_missing_guide_flanks")
        if right_pos != left_pos + flank + overlap:
            return reject("guide_flank_geometry_disagrees")
        middle = oriented_slice(left_pos+flank, right_pos)
        if set(middle) - set("ACGT") or sum(a == b for a, b in zip(middle, common)) / overlap < POLICY["guide_identity"]:
            return reject("guide_does_not_support_shared_overlap")
        start, end = left_pos, right_pos + flank
        if orientation == "-":
            start, end = len(guide) - end, len(guide) - start
        from .q0_breakpoints import crosses
        if crosses(start,end,self.reference.fences.get(SourceKey(*guide_key), ())):
            return reject('guide_crosses_forbidden_junction')
        if start < int(candidate.get("source_start", 0)) - 1 or end > int(candidate.get("source_end", 0)):
            return reject("guide_support_outside_alignment_evidence")
        proof.update(status="supported", guide_source={"dataset": guide_key[0], "contig": guide_key[1]},
                     guide_interval={"start": start, "end": end}, guide_orientation=orientation,
                     guide_sequence_sha256=sha256_bytes(oriented_slice(left_pos, right_pos+flank).encode("ascii")),
                     overlap_sequence_sha256=sha256_bytes(common.encode("ascii")))
        return proof


DOVETAIL = "step2_guideless_dovetail_v1"


def cigar_ops(text):
    """Strict consumption; adjacent identical operations are one run."""
    from .q0_sources import Q0EvidenceError

    ops = []
    pos = 0
    for m in re.finditer(r"([1-9][0-9]*)([M=XID])", text):
        if m.start() != pos:
            raise Q0EvidenceError("unsupported CIGAR in dovetail evidence")
        n, op = int(m[1]), m[2]
        if ops and ops[-1][1] == op:
            n += ops.pop()[0]
        ops.append((n, op))
        pos = m.end()
    if not ops or pos != len(text):
        raise Q0EvidenceError("incomplete CIGAR in dovetail evidence")
    return ops


def paf_fields(line):
    from .q0_sources import Q0EvidenceError

    f = line.rstrip().split("\t")
    q, qn, a, b, strand, t, tn, c, d, m, k, mq = f[:12]
    qn, a, b, tn, c, d, m, k, mq = map(int, (qn, a, b, tn, c, d, m, k, mq))
    if not (
        0 <= a < b <= qn and 0 <= c < d <= tn and strand in {"+", "-"} and 0 <= m <= k and k and 0 <= mq <= 255
    ):
        raise Q0EvidenceError("invalid PAF coordinates")
    cg = next((v[5:] for v in f[12:] if v.startswith("cg:Z:")), None)
    ops = cigar_ops(cg) if cg else []
    if ops and (sum(n for n, op in ops if op != "D") != b - a or sum(n for n, op in ops if op != "I") != d - c):
        raise Q0EvidenceError("PAF CIGAR consumption differs from endpoints")
    return dict(
        q=q,
        qn=qn,
        a=a,
        b=b,
        strand=strand,
        t=t,
        tn=tn,
        c=c,
        d=d,
        m=m,
        k=k,
        mq=mq,
        ops=ops,
        secondary="tp:A:S" in f[12:],
        window=any(v.startswith("zw:Z:gpm_window_") for v in f[12:]),
    )


def project_edge(row, base):
    """Project a base, not an interpolated hull coordinate or deletion boundary."""
    q = row["a"] if row["strand"] == "+" else row["b"] - 1
    step = 1 if row["strand"] == "+" else -1
    r = row["c"]
    for n, op in row["ops"]:
        if op in "M=X" and 0 <= (base - q) * step < n:
            return r + (base - q) * step
        if op != "D":
            q += step * n
        if op != "I":
            r += n
    return None


def forward_slice(segment, a, b):
    return (
        (int(segment["source_start"]) - 1 + a, int(segment["source_start"]) - 1 + b)
        if segment["orientation"] == "+"
        else (int(segment["source_end"]) - b, int(segment["source_end"]) - a)
    )


def source_bases(segment, sources, a, b):
    lo, hi = forward_slice(segment, a, b)
    seq = sources[segment["dataset_name"], segment["contig_name"]][lo:hi]
    return seq if segment["orientation"] == "+" else reverse_complement(seq)


def pair_concordance(q, t, ops):
    """Return true base counts; the PAF match count is not an admission test."""
    from .q0_sources import Q0EvidenceError

    if not ops or set(q + t) - set("ACGT") or ops[0][1] in "ID" or ops[-1][1] in "ID":
        return None
    a = b = m = x = i = d = longest = 0
    for n, op in ops:
        if op in "M=X":
            matches = sum(l == r for l, r in zip(q[a : a + n], t[b : b + n]))
            if (op == "=" and matches != n) or (op == "X" and matches):
                raise Q0EvidenceError("PAF CIGAR contradicts original sequences")
            m += matches
            x += n - matches
        elif op == "I":
            i += n
            longest = max(longest, n)
        else:
            d += n
            longest = max(longest, n)
        a += n if op != "D" else 0
        b += n if op != "I" else 0
    if (a, b) != (len(q), len(t)):
        raise Q0EvidenceError("overlap consumes different source spans")
    return dict(matches=m, mismatches=x, inserted=i, deleted=d, columns=m + x + i + d, max_indel=longest)


def flank_columns(row, seq, reference, lo, hi):
    """Paired bp, true matches and column count on this particular flank."""
    q = row["a"] if row["strand"] == "+" else row["b"]
    r = row["c"]
    count = m = cols = 0
    if row["t"] not in reference or row["tn"] != len(reference[row["t"]]) or row["qn"] != len(seq):
        raise ValueError("reference evidence axes differ from original sequences")
    if any(op in '=X' for _, op in row['ops']):
        _rival_geometry(row['ops'], (r, q), row['strand'], seq, reference[row['t']])
    for size, op in row["ops"]:
        advance = size if row["strand"] == "+" else -size
        if op == "D":
            if lo < q < hi:
                cols += size
        else:
            a, b = max(lo, min(q, q + advance)), min(hi, max(q, q + advance))
            if a < b:
                cols += b - a
                if op != "I":
                    target = r + (a - q if advance > 0 else q - b)
                    part = seq[a:b] if advance > 0 else reverse_complement(seq[a:b])
                    count += b - a
                    m += sum(
                        u == v and u in "ACGT"
                        for u, v in zip(part, reference[row["t"]][target : target + b - a])
                    )
            q += advance
        if op != "I":
            r += size
    return count, m, cols


def unique_projection(lines, segment, chr_name, outer, edges, sources, reference, secondary_limit=0):
    """Require direct flank placement and disjoint unique 31-mers in the full reference.

    The independent word witnesses prevent a primary-only reference PAF from
    being mistaken for a competition-capable search. All reported rivals count.
    """
    lo, hi = forward_slice(segment, *outer)
    flank = source_bases(segment, sources, *outer)
    if len(flank) < 2000 or set(flank) - set("ACGT"):
        return None
    bases = [forward_slice(segment, e, e + 1)[0] for e in edges]
    original = sources[segment["dataset_name"], segment["contig_name"]]
    candidates = []
    for j, row in enumerate(lines):
        if (
            row["window"]
            or row["secondary"]
            or row["t"] != chr_name
            or row["strand"] != segment["orientation"]
            or not 30 <= row["mq"] <= 254
        ):
            continue
        points = [project_edge(row, base) for base in bases]
        start, end = [project_edge(row, p) for p in (lo, hi - 1)]
        if None in (*points, start, end) or abs(start - end) + 1 != hi - lo:
            continue
        paired, m, cols = flank_columns(row, original, reference, lo, hi)
        # MAPQ, unsaturated secondary searches and exact word witnesses do
        # not establish local concordance. Count actual reference bases.
        if paired == hi - lo and cols > 0 and 100 * m >= POLICY["outer_flank_min_identity_percent"] * cols:
            candidates.append((j, row, points, m, cols))
    from fractions import Fraction
    for j, row, points, m, cols in sorted(candidates,key=lambda c:Fraction(c[3],c[4]),reverse=True):
        for other in lines:
            if other == row or 10*(min(other["b"], hi) - max(other["a"], lo)) < 9 * (hi - lo):
                continue
            if other["ops"]:
                paired, other_m, other_cols = flank_columns(other, original, reference, lo, hi)
                if 10 * paired < 9 * (hi - lo) or 200 * other_m * cols < (200 * m - cols) * other_cols:
                    continue
            if (other["t"], other["strand"]) == (row["t"], row["strand"]) and all(
                project_edge(other, b) == project_edge(row, b) for b in (lo, hi - 1)
            ):
                continue
            return None
        if secondary_limit and sum(h["secondary"] for h in lines if h["a"]<hi and lo<h["b"]) < secondary_limit:
            return dict(row=j, projected=points, secondary_limit=secondary_limit, matches=m, columns=cols)
        words = []
        # Check representative disjoint seeds only; insufficient witnesses abstain.
        for offset in range(0, len(flank) - 30, max(31, len(flank) // 8)):
            word = flank[offset : offset + 31]
            rev = reverse_complement(word)
            bp = forward_slice(segment, outer[0] + offset, outer[0] + offset + 31)
            ends = [project_edge(row, p) for p in (bp[0], bp[1] - 1)]
            if (
                None in ends
                or max(ends) - min(ends) != 30
                or reference[chr_name][min(ends) : max(ends) + 1] != word
            ):
                continue
            count = 0
            for ref in reference.values():
                for needle in {word, rev}:
                    pos = ref.find(needle)
                    if pos >= 0:
                        count += 1 + (ref.find(needle, pos + 1) >= 0)
                if count > 1:
                    break
            if count == 1:
                words.append([offset, word, min(ends)])
            if len(words) == 2:
                return dict(row=j, projected=points, unique_words=words, matches=m, columns=cols)
    return None


def _can_span(start, end, lo, hi, outer_left):
    if 10 * (min(hi, end) - max(lo, start)) < 9 * (hi-lo):
        return False
    return outer_left is None or (lo-start if outer_left else end-hi) >= 2000


MAX_LOCUS_TRANSCRIPTS = 64


def _rival_geometry(ops, start, strand, source, target):
    """Check explicit assertions on frozen axes, then canonicalize paired runs."""
    from .q0_sources import Q0EvidenceError

    t, q = start[:2]
    forward = strand == '+'
    runs = []
    for n, op in ops:
        if op in '=X':
            # Include the flank outside the score window. Chunk long placements
            # rather than dropping assertions beyond the bounded incident replay.
            for offset in range(0, n, 65536):
                stop = min(offset + 65536, n)
                x = (source[q+offset:q+stop] if forward else reverse_complement(source[q-stop:q-offset]))
                y = target[t+offset:t+stop]
                if (len(x) != stop-offset or len(y) != len(x) or re.search('[^ACGT]', x)
                        or re.search('[^ACGT]', y)):
                    raise Q0EvidenceError('cannot verify explicit PAF CIGAR against original sequences')
                if (op == '=' and x != y) or (op == 'X' and any(a == b for a, b in zip(x, y))):
                    raise Q0EvidenceError('PAF CIGAR contradicts original sequences')
        if op != 'I':
            t += n
        if op != 'D':
            q += n if forward else -n
        op = 'M' if op in '=X' else op
        if runs and runs[-1][1] == op:
            runs[-1] = runs[-1][0] + n, op
        else:
            runs.append((n, op))
    return tuple(runs)


def _extend_rival_path(nodes, ids, path, ops):
    if path is None or not ops:
        return None  # a witnessed path with missing CIGAR
    for n, op in ops:
        if path and nodes[path][2] == op:
            path, previous, _ = nodes[path]
            n += previous
        node = path, n, op
        path = ids.setdefault(node, len(nodes))
        if path == len(nodes):
            nodes.append(node)
    return path


def _split_geometry(start, ops, vertex, direction):
    """Split a canonical CIGAR at an exact vertex on both axes, including inside I/D."""
    t, q = start
    for index, (n, op) in enumerate(ops):
        dt, dq = vertex[0] - t, direction * (vertex[1] - q)
        k = max(dt, dq)
        if 0 <= k <= n and dt == (0 if op == 'I' else k) and dq == (0 if op == 'D' else k):
            prefix, suffix = ops[:index], ops[index+1:]
            if k:
                prefix += ((k, op),)
            if k < n:
                suffix = ((n-k, op),) + suffix
            return prefix, suffix
        t += 0 if op == 'I' else n
        q += 0 if op == 'D' else direction*n
    return None


def _link_overlapping_rows(edges, strand, source, target, lo, hi, outer_left):
    """Add only the unconsumed suffix of a compatible crossing alignment.

    A private end vertex remembers *which row* supplied the overlap. Two
    discordant rows ending at the same coordinates cannot borrow each other's
    suffix. Exact-endpoint successors still use the ordinary shared vertex.
    """
    rows = sorted((start, end, ops) for start, outgoing in edges.items()
                  for end, spellings in outgoing.items() for ops in spellings)
    direction = 1 if strand == '+' else -1
    if all(ops and all(op in 'M=X' for _, op in ops) for _, _, ops in rows):
        # A diagonal fixes every paired column. Union its intervals in one sweep;
        # even a dense pile of redundant weak hits must not spend a branch budget.
        diagonals = defaultdict(list)
        for start, end, ops in rows:
            diagonals[start[1] - direction*start[0]].append((start, end, ops))
        edges.clear()
        for intervals in diagonals.values():
            a = 0
            while a < len(intervals):
                start, end, _ = intervals[a]
                b = a + 1
                while b < len(intervals) and intervals[b][0][0] <= end[0]:
                    end = max(end, intervals[b][1])
                    b += 1
                if _can_span(start[0], end[0], lo, hi, outer_left):
                    for first, _, ops in intervals[a:b]:
                        if any(op in '=X' for _, op in ops):
                            _rival_geometry(ops, first, strand, source, target)
                    edges[start][end] = {((end[0]-start[0], 'M'),)}
                a = b
        return True
    ports, normalized, links = {}, {}, set()

    def geometry(i):
        if i not in normalized:
            start, _, ops = rows[i]
            normalized[i] = _rival_geometry(ops, start, strand, source, target)
        return normalized[i]

    def port(i):
        return ports.setdefault(i, (*rows[i][1], i))

    # Sweep by start; the heap enumerates proper crossings, not all pairs of
    # nested/adjacent intervals. Only a target-connected component with enough
    # reach is relevant. Bound dense crossing work in addition to the path cap.
    a = 0
    while a < len(rows):
        b, reach = a+1, rows[a][1][0]
        while b < len(rows) and rows[b][0][0] <= reach:
            reach = max(reach, rows[b][1][0])
            b += 1
        if _can_span(rows[a][0][0], reach, lo, hi, outer_left):
            active = []
            budget = (b-a) + MAX_LOCUS_TRANSCRIPTS
            for t, batch in groupby(range(a, b), key=lambda i: rows[i][0][0]):
                batch = list(batch)
                while active and active[0][0] < t:
                    heapq.heappop(active)
                for j in batch:
                    start, end, _ = rows[j]
                    crossed = []
                    while active and active[0][0] < end[0]:
                        budget -= 1
                        if budget < 0:
                            return False
                        item = heapq.heappop(active)
                        crossed.append(item)
                        _, i = item
                        first, seam, _ = rows[i]
                        # At target contact only a shared query insertion can overlap.
                        # Exact two-axis contacts already use the public endpoint.
                        if seam[0] == t and direction*seam[1] <= direction*start[1]:
                            continue
                        if not (direction*first[1] <= direction*start[1] <= direction*seam[1] <= direction*end[1]):
                            continue
                        left, right = geometry(i), geometry(j)
                        x = _split_geometry(first, left, start, direction) if left else None
                        y = _split_geometry(start, right, seam, direction) if right else None
                        if (left and x is None) or (right and y is None) or (x and y and x[1] != y[0]):
                            continue
                        # Absent transcripts remain unscorable, never proof of uniqueness.
                        links.add((port(i), port(j), y[1] if y else ()))
                    for item in crossed:
                        heapq.heappush(active, item)
                for j in batch:
                    heapq.heappush(active, (rows[j][1][0], j))
        a = b

    for i, private in ports.items():
        start, end, ops = rows[i]
        spellings = edges[start][end]
        spellings.remove(ops)
        if not spellings:
            del edges[start][end]
        edges[start][private] = {geometry(i)}
        if end in edges:
            links.add((private, end, None))  # epsilon, not a missing transcript
    for start, end, ops in links:
        edges[start].setdefault(end, set()).add(ops)
    return True


def _rival_chains(records, lo, hi, sources, target, *, outer_left=None):
    """Yield compatible collinear chains; (owner, None) vetoes an unresolved locus."""
    branch_budget = MAX_LOCUS_TRANSCRIPTS
    published = 0
    groups = defaultdict(lambda: defaultdict(dict))
    for owner, h in records:
        group = owner, h["q"], h["t"], h["qn"], h["tn"], h["strand"]
        qa, qb = (h["a"], h["b"]) if h["strand"] == "+" else (h["b"], h["a"])
        groups[group][h["c"], qa].setdefault((h["d"], qb), set()).add(tuple(h["ops"]))

    for (owner, q, t, qn, tn, strand), edges in groups.items():
        # Intern run-length CIGAR prefixes. Whole rows, split rows and repeated
        # edges describing the same path reach exactly the same state. Different
        # transcripts remain scoreable alternatives, not an automatic veto.
        nodes = [None]
        ids = {}

        # Do not expand off-locus branches. The bound follows real endpoint
        # edges; a disconnected hit elsewhere on the chromosome adds no reach.
        if not _link_overlapping_rows(edges, strand, sources[owner], target, lo, hi, outer_left):
            yield owner, None
            return
        # Private endpoints precede public vertices at the same target coordinate.
        ordered = sorted(edges.items(), key=lambda item: (item[0][0], len(item[0]) == 2, item[0]))
        reach = {}
        for start, outgoing in reversed(ordered):
            reach[start] = max(reach.get(end, end[0]) for end in outgoing)
        # Private-to-private links contain a verified crossing. The raw row
        # ending there is a suffix of that path, whose internal spans are scored.
        continued = {end for start, outgoing in ordered if len(start) == 3
                     for end in outgoing if len(end) == 3}
        paths = defaultdict(set)
        live = 0
        for start, outgoing in ordered:
            incoming = paths.pop(start, set())
            live -= len(incoming)
            if len(start) == 3 and not incoming:
                continue
            for end, spellings in outgoing.items():
                if not incoming and end in continued:
                    continue
                viable = [(first, path) for first, path in incoming or ((start, 0),)
                          if _can_span(first[0], reach.get(end, end[0]), lo, hi, outer_left)]
                if not viable:
                    continue
                # Linear input scanning (including equivalent spellings) does
                # not spend the branch budget. Bound the cross-product before
                # interning prefixes, across all owners at this locus.
                geometries = set()
                for ops in spellings:
                    geometries.add(None if ops is None else _rival_geometry(ops, start, strand, sources[owner], target))
                    if len(viable) * len(geometries) > max(1, branch_budget):
                        yield owner, None
                        return
                work = len(viable) * len(geometries)
                if work > 1:
                    branch_budget -= work
                for ops in geometries:
                    for first, path in viable:
                        state = first, path if ops is None else _extend_rival_path(nodes, ids, path, ops)
                        if state not in paths[end]:
                            if live == MAX_LOCUS_TRANSCRIPTS:
                                yield owner, None
                                return
                            paths[end].add(state)
                            live += 1
        for end, alternatives in paths.items():
            for first, path in alternatives:
                if published == MAX_LOCUS_TRANSCRIPTS:
                    yield owner, None
                    return
                published += 1
                ops = []
                while path:
                    path, n, op = nodes[path]
                    ops.append((n, op))
                a, b = sorted((first[1], end[1]))
                yield owner, dict(q=q, t=t, qn=qn, tn=tn, strand=strand, a=a, b=b,
                                  c=first[0], d=end[0], ops=ops[::-1])


def _rival_columns(row, source, target, lo, hi, incident):
    """Yield (covered overlap bases, true matches) per scored CIGAR column."""
    from .q0_sources import Q0EvidenceError

    q = row["a"] if row["strand"] == "+" else row["b"]
    pos = row["c"]
    for n, op in row["ops"]:
        # Reference identity is measured only inside the projection; in
        # particular an insertion exactly on a flank boundary is outside it.
        if op == "I":
            if incident or lo < pos < hi:
                for _ in range(n):
                    yield 0, 0
        else:
            a, b = (pos, pos+n) if incident else (max(pos, lo), min(pos+n, hi))
            if op == "D":
                for i in range(a, b):
                    yield int(incident and lo <= i < hi), 0
            elif a < b:
                seq = (source[q+a-pos:q+b-pos] if row["strand"] == "+" else
                       reverse_complement(source[q-(b-pos):q-(a-pos)]))
                for i, (x, y) in enumerate(zip(seq, target[a:b], strict=True), a):
                    match = x == y and x in "ACGT"
                    if op in "=X" and (x not in "ACGT" or y not in "ACGT" or ((op == "=") != match)):
                        raise Q0EvidenceError("PAF CIGAR contradicts original sequences")
                    yield int(lo <= i < hi), int(match)
            pos += n
        if op != "D":
            q += n if row["strand"] == "+" else -n


def _competitive_subchain(row, source, target, lo, hi, baseline, *, outer_left=None):
    """Test all qualifying contiguous subwindows in one pass, not just PAF boundaries."""
    incident = outer_left is None
    m, cols = baseline
    min_cover = (9 * (hi-lo) + 9) // 10
    min_matches = (9*m + 9) // 10 if incident else 0
    available = min(hi, row["d"]) - max(lo, row["c"])
    if len(source) != row["qn"] or len(target) != row["tn"]:
        raise ValueError("competing alignment differs from frozen source lengths")
    if not row["ops"] or (incident and (
        max(row["d"]-row["c"], row["b"]-row["a"]) > 400000 or
        set(source[row["a"]:row["b"]]) - set("ACGT") or set(target[row["c"]:row["d"]]) - set("ACGT")
    )):
        return True  # geometry qualifies but bounded replay cannot rule it out

    # The identity inequality is additive: a window qualifies iff its ending
    # margin is >= its starting margin. Coverage and matches are monotone, so
    # an earlier start with a lower margin dominates a later one. Only store
    # new minima that still leave enough coverage; advance eligibility once.
    starts = [(0, 0, 0)]
    eligible = -1
    covered = matches = margin = 0
    reward, cost = 200*cols, 200*m - cols
    for coverage, match in _rival_columns(row, source, target, lo, hi, incident):
        covered += coverage
        matches += match
        margin += reward * match - cost
        if outer_left is not True and covered <= available-min_cover and margin < starts[-1][2]:
            starts.append((covered, matches, margin))
        while eligible+1 < len(starts):
            cov, count, _ = starts[eligible+1]
            if covered-cov < min_cover or matches-count < min_matches:
                break
            eligible += 1
        # A reference rival must retain its independent flank. Left-flank
        # chains start at zero; right-flank chains must run through the end.
        if outer_left is not False and eligible >= 0 and margin >= starts[eligible][2]:
            return True
    return eligible >= 0 and margin >= starts[eligible][2]


def _incident_rivals(rows, endpoint, other_endpoint):
    """Normalize both PAF directions to distinct-source query vs selected target."""
    for qkey, tkey, h in rows:
        if endpoint not in (qkey, tkey) or other_endpoint in (qkey, tkey) or qkey == tkey:
            continue
        if qkey == endpoint:
            ops = h['ops'] if h['strand'] == '+' else reversed(h['ops'])
            h = dict(h, q=h['t'], t=h['q'], qn=h['tn'], tn=h['qn'], a=h['c'], b=h['d'],
                     c=h['a'], d=h['b'], ops=[(n, {'I':'D', 'D':'I'}.get(op, op)) for n, op in ops])
            qkey = tkey
        yield qkey, h


def competing_placement(selected, placements, sources, reference, lo, hi, outer_left, excluded):
    """A distinct frozen source can rival either endpoint even with a different name/strand."""
    key, hit = selected
    baseline = None
    nearby = ((other, row) for other, row in placements if other not in excluded
              and row['t'] == hit['t'] and row['c'] < hi + 2000 and lo - 2000 < row['d'])
    for other, row in _rival_chains(nearby, lo, hi, sources, reference, outer_left=outer_left):
        if row is None:
            return True  # unresolved branching is not proof of uniqueness
        if baseline is None:
            matches = columns = 0
            for _, match in _rival_columns(hit, sources[key], reference, lo, hi, incident=False):
                matches += match
                columns += 1
            baseline = matches, columns
        if _competitive_subchain(row, sources[other], reference, lo, hi, baseline, outer_left=outer_left):
            return True
    return False


def _spanning_support(placements, incident, endpoints, hits, sources, reference, lo, hi):
    """A third source corroborates this join only at the same projected copy.

    Require one unbroken reference placement through BOTH independent arms,
    and incident evidence on that very diagonal. One-sided copies, unplaced
    hits and alternative tandem offsets remain competitors.
    """
    from .splice import repetitive
    related = defaultdict(list)
    for index, endpoint in enumerate(endpoints):
        for owner, pair in _incident_rivals(incident, endpoint, endpoints[1-index]):
            related[owner].append((hits[index], pair))
    rows = defaultdict(list)
    for owner, row in placements:
        if owner in related and row['t'] == hits[0]['t'] and row['c'] < hi and row['d'] > lo:
            rows[owner].append(row)
    support = set()
    for owner, group in rows.items():
        if len(group) != 1:
            continue
        h = group[0]
        if (h['secondary'] or h['window'] or not 30 <= h['mq'] <= 254 or
                h['c'] > lo-2000 or h['d'] < hi+2000 or not h['ops']):
            continue
        aligned = False
        for endpoint_hit, pair in related[owner]:
            # Both paths from this source to the reference must agree within
            # small-indel tolerance, while rejecting shifted repeat copies.
            bases = pair['a'], pair['b']-1
            points = [project_edge(pair, x) for x in bases]
            expected = [project_edge(h, x) for x in bases]
            if None in points or None in expected:
                break
            projected = [project_edge(endpoint_hit, x) for x in points]
            if any(p is None or abs(p - e) > 100 for p, e in zip(projected, expected)):
                break
            aligned |= min(expected) <= lo + 100 and max(expected) >= hi - 1 - 100
        else:
            if not aligned or repetitive(reference[lo-2000:hi+2000]):
                continue
            min_pct = POLICY["outer_flank_min_identity_percent"]
            for start, end in ((lo-2000, lo), (lo, hi), (hi, hi+2000)):
                covered = matches = columns = 0
                for cov, match in _rival_columns(h, sources[owner], reference, start, end, False):
                    covered += cov
                    matches += match
                    columns += 1
                if 10 * covered < 9 * (end - start) or not columns or 100 * matches < min_pct * columns:
                    break
            else:
                support.add(owner)
    return support


def verify_dovetail(left, right, *, pair_hits, ref_hits, sources, reference, chromosome, secondary_limit=0, rival_hits=None, incident_hits=(), diagnostics=None):
    """Pair hits use absolute forward source coordinates, irrespective of input windows."""
    if left["dataset_name"] != right["dataset_name"] or left["contig_name"] == right["contig_name"]:
        return None
    ln, rn = left["length"], right["length"]
    candidates = []
    competitors = []
    sources_lr = [(seg['dataset_name'], seg['contig_name']) for seg in (left, right)]
    distinct = list(incident_hits)
    for text in pair_hits:
        h = paf_fields(text)
        swap = h["q"] == right["contig_name"]
        first, second = (right, left) if swap else (left, right)
        if (h["q"], h["t"]) != (first["contig_name"], second["contig_name"]):
            distinct.append(((left['dataset_name'], h['q']), (left['dataset_name'], h['t']), h))
            continue
        if (h["qn"], h["tn"]) != tuple(
            len(sources[s["dataset_name"], s["contig_name"]]) for s in (first, second)
        ):
            raise ValueError("pair PAF lengths differ from frozen source")
        l, r = ((h["c"], h["d"]), (h["a"], h["b"])) if swap else ((h["a"], h["b"]), (h["c"], h["d"]))
        key = (*l, *r, h["strand"])
        # The pair score is not a uniqueness oracle either. Replay non-flush
        # rivals on their own axes; an undecidable rival gets an upper bound.
        rival = None
        if max(h["b"] - h["a"], h["d"] - h["c"]) <= 400000:
            qs = sources[first["dataset_name"], first["contig_name"]][h["a"] : h["b"]]
            ts = sources[second["dataset_name"], second["contig_name"]][h["c"] : h["d"]]
            rival = pair_concordance(qs if h["strand"] == "+" else reverse_complement(qs), ts, h["ops"])
        upper = min(h["b"] - h["a"], h["d"] - h["c"])
        competitors.append((key, rival["matches"], rival["columns"]) if rival else (key, upper, upper))
        nl, nr = l[1] - l[0], r[1] - r[0]
        if (
            not 2000 <= min(nl, nr)
            or max(nl, nr) > 350000
            or ln - nl < 2000
            or rn - nr < 2000
            or (left["orientation"] == right["orientation"]) != (h["strand"] == "+")
            or forward_slice(left, ln - nl, ln) != l
            or forward_slice(right, 0, nr) != r
        ):
            continue
        ops = [(n, {"I": "D", "D": "I"}.get(op, op) if swap else op) for n, op in h["ops"]]
        if second["orientation"] == "-":
            ops.reverse()
        counts = pair_concordance(
            source_bases(left, sources, ln - nl, ln), source_bases(right, sources, 0, nr), ops
        )
        if counts and (
            1000 * counts["matches"] >= 995 * counts["columns"]
            and 1000 * (counts["inserted"] + counts["deleted"]) <= 2 * counts["columns"]
            and counts["max_indel"] <= 50
        ):
            candidates.append((counts["matches"], key, nl, nr, counts, text))
    for m, key, nl, nr, counts, text in sorted(candidates, key=lambda z: (-z[0], z[1])):
        B = counts["columns"]
        # Both source intervals must be remote to exclude another pair hit.
        if any(k != key and any(k[i] <= key[i+1]+200000 and key[i] <= k[i+1]+200000 for i in (0, 2))
               and 10*x >= 9*m and 200*x*B >= (200*m-B)*y for k, x, y in competitors):
            if diagnostics is not None:
                diagnostics['rival'] += 1
            return None
        proofs = []
        for seg, outer, edges in (
            (left, (ln - nl - 2000, ln - nl), (ln - nl, ln - 1)),
            (right, (nr, nr + 2000), (0, nr - 1)),
        ):
            p = unique_projection(
                ref_hits[seg["contig_name"]], seg, chromosome, outer, edges, sources, reference, secondary_limit
            )
            if p is None:
                break
            proofs.append(p)
        if len(proofs) != 2: continue
        lh,rh=(ref_hits[seg['contig_name']][p['row']] for seg,p in zip((left,right),proofs))
        if not lh['c']<rh['c']<lh['d']<rh['d']: continue
        if all(
            abs(a - b) <= 1000 for a, b in zip(proofs[0]["projected"], proofs[1]["projected"])
        ):
            placements = (rival_hits if rival_hits is not None else
                          [((left['dataset_name'], name), h) for name, hits in ref_hits.items() for h in hits])
            lo, hi = min(proofs[0]['projected']), max(proofs[0]['projected'])+1
            support = _spanning_support(placements, distinct, sources_lr, (lh, rh), sources,
                                        reference[chromosome], lo, hi)
            for index, endpoint in enumerate(sources_lr):
                lo, hi = key[:2] if index == 0 else key[2:4]
                nearby = ((k, h) for k, h in _incident_rivals(distinct, endpoint, sources_lr[1-index])
                          if k not in support)
                for qkey, hit in _rival_chains(nearby, lo, hi, sources, sources[endpoint]):
                    if hit is None or _competitive_subchain(hit, sources[qkey], sources[endpoint], lo, hi, (m, B)):
                        if diagnostics is not None:
                            diagnostics['rival'] += 1
                        return None
            for key_id, hit, outer_left, proof in zip(sources_lr, (lh, rh), (True, False), proofs):
                lo, last = sorted(proof['projected'])
                if competing_placement((key_id, hit), placements, sources, reference[chromosome],
                                       lo, last + 1, outer_left, set(sources_lr) | support):
                    if diagnostics is not None:
                        diagnostics['rival'] += 1
                    return None
            return dict(
                schema=DOVETAIL,
                left_span=nl,
                right_span=nr,
                discarded=list(key[2:4]),
                pair_record=text,
                counts=counts,
                outer_flanks=proofs,
                competitors=competitors,
                **({"spanning_support": sorted(support)} if support else {}),
            )
    return None
