"""Source-aware support for structural edits, independent of dataset order.

MUMmer hulls classify candidates; they do not establish that self context is
independent evidence or that identical repeats occupy the same reference locus.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
import re

from .common import reverse_complement, sha256_bytes
from .q0_sources import Interval, SourceKey
from .source_intervals import source_spans
from .reference_rows import ReferenceRows
from .stage_io import path_sequence

POLICY = {
    "version": "source_structural_support_v1", "flank_bp": 100,
    "guide_identity": .95, "kmer_size": 15,
    "minimum_distinct_kmer_fraction": .5, "minimum_base_entropy": 1.2,
    "left_trim": "never_without_independent_variant_evidence",
    "self_guide": "same_source_or_equivalent_sequence_context_is_not_an_edit",
}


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
        self.oriented = {}

    def sequence(self, key, orientation):
        cache_key = (*key, orientation)
        if cache_key not in self.oriented:
            text = self.sources[key]
            self.oriented[cache_key] = text if orientation == "+" else reverse_complement(text)
        return self.oriented[cache_key]

    def prove(self, left, right, overlap, candidate):
        proof = {"policy": POLICY, "overlap_bp": overlap, "status": "rejected"}
        def reject(reason):
            proof["reason"] = reason
            return proof
        left_seq = path_sequence([left], self.sources)
        right_seq = path_sequence([right], self.sources)
        flank = POLICY["flank_bp"]
        if len(left_seq) < overlap + flank or len(right_seq) < overlap + flank:
            return reject("missing_outer_flanks")
        common = right_seq[:overlap]
        before, after = left_seq[-overlap-flank:-overlap], right_seq[overlap:overlap+flank]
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
        if guide_key not in self.sources:
            return reject("missing_sequence_guide")
        orientation = str(candidate.get("orientation", "+"))
        guide = self.sequence(guide_key, orientation)
        left_pos, right_pos = _unique_position(guide, before), _unique_position(guide, after)
        if left_pos is None or right_pos is None:
            return reject("nonunique_or_missing_guide_flanks")
        if right_pos != left_pos + flank + overlap:
            return reject("guide_flank_geometry_disagrees")
        middle = guide[left_pos+flank:right_pos]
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
                     guide_sequence_sha256=sha256_bytes(guide[left_pos:right_pos+flank].encode("ascii")),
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
        if paired == hi - lo:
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
            return dict(row=j,projected=points,secondary_limit=secondary_limit)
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
                return dict(row=j, projected=points, unique_words=words)
    return None


def _reference_score(hit, source, reference, lo, hi):
    """Score aligned columns in a reference-axis window (not the whole PAF hull)."""
    q = hit['a'] if hit['strand'] == '+' else hit['b']
    pos = hit['c']
    matches = paired = columns = 0
    for n, op in hit['ops']:
        if op == 'I':
            columns += n if lo < pos < hi else 0
        else:
            a, b = max(lo, pos), min(hi, pos+n)
            if b > a:
                columns += b-a
                if op != 'D':
                    seq = (source[q+a-pos:q+b-pos] if hit['strand'] == '+' else
                           reverse_complement(source[q-(b-pos):q-(a-pos)]))
                    matches += sum(x == y and x in 'ACGT' for x, y in zip(seq, reference[a:b]))
                    paired += b-a
            pos += n
        if op != 'D':
            q += n if hit['strand'] == '+' else -n
        if pos >= hi:
            break
    return paired, matches, columns


def _rival_chains(records):
    """Original rows plus contiguous paths on *both* forward target and oriented query.

    Keep different contigs, datasets, strands and placements apart. At a branch
    with multiple routes to the same endpoint, a continuous path exists, but
    no single transcript is justified: keep its reach as an unscorable rival.
    """
    groups = defaultdict(list)
    for owner, h in records:
        yield owner, h
        groups[owner, h['q'], h['t'], h['qn'], h['tn'], h['strand']].append(h)
    for (owner, _, _, _, _, strand), rows in groups.items():
        if len(rows) < 2:
            continue
        # Follow exact endpoint edges in target order. Paths with different
        # starting loci never share a score, even if they reach the same end.
        paths = defaultdict(dict)
        seen = set()
        starts = set()
        for h in sorted(rows, key=lambda h: h['c']):
            qa, qb = (h['a'], h['b']) if strand == '+' else (h['b'], h['a'])
            start, end = (h['c'], qa), (h['d'], qb)
            edge = (start, end, tuple(h['ops']))
            if edge in seen:
                continue  # Duplicate PAF records are not competing transcripts.
            seen.add(edge)
            starts.add(start)
            incoming = paths.get(start)
            for first, (prev, _) in (incoming or {start: ((), False)}).items():
                # Transcripts are linked in target order, without copying prefixes.
                chain = (h['ops'], prev) if h['ops'] and prev is not None else None
                joined = bool(incoming)
                if first in paths[end]:
                    chain = None  # same endpoints, ambiguous edit transcript
                    joined |= paths[end][first][1]
                paths[end][first] = chain, joined
        for end in paths.keys() - starts:
            for first, (chain, joined) in paths[end].items():
                if not joined:
                    continue  # already yielded as an original row
                parts = []
                while chain:
                    ops, chain = chain
                    parts.append(ops)
                a, b = sorted((first[1], end[1]))
                yield owner, dict(q=rows[0]['q'], t=rows[0]['t'], qn=rows[0]['qn'], tn=rows[0]['tn'],
                                  strand=strand, a=a, b=b, c=first[0], d=end[0],
                                  ops=[op for part in reversed(parts) for op in part])


def _incident_rivals(rows, endpoint, other_endpoint, lo, hi):
    """Normalize both PAF directions to distinct-source query vs selected target."""
    for qkey, tkey, h in rows:
        if endpoint not in (qkey, tkey) or other_endpoint in (qkey, tkey) or qkey == tkey:
            continue
        if qkey == endpoint:
            ops = h['ops'] if h['strand'] == '+' else reversed(h['ops'])
            h = dict(h, q=h['t'], t=h['q'], qn=h['tn'], tn=h['qn'], a=h['c'], b=h['d'],
                     c=h['a'], d=h['b'], ops=[(n, {'I':'D', 'D':'I'}.get(op, op)) for n, op in ops])
            qkey = tkey
        if h['c'] < hi and lo < h['d']:
            yield qkey, h


def competing_placement(selected, placements, sources, reference, lo, hi, outer_left, excluded):
    """A distinct frozen source can rival either endpoint even with a different name/strand."""
    key, hit = selected
    baseline = None
    nearby = ((other, row) for other, row in placements if other not in excluded
              and row['t'] == hit['t'] and row['c'] < hi + 2000 and lo - 2000 < row['d'])
    for other, row in _rival_chains(nearby):
        # A rival needs the overlap and independent continuation on this side.
        if (min(hi, row['d']) - max(lo, row['c'])) * 10 < 9 * (hi-lo):
            continue
        if (lo-row['c'] if outer_left else row['d']-hi) < 2000:
            continue
        if not row['ops']:
            return True  # a plausible but unscorable competing placement is not proof of uniqueness
        if baseline is None:
            _, m, cols = _reference_score(hit, sources[key], reference, lo, hi)
            baseline = m, cols
        m, cols = baseline
        n, rm, rc = _reference_score(row, sources[other], reference, lo, hi)
        if 10*n >= 9*(hi-lo) and rc and 200*rm*cols >= (200*m-cols)*rc:
            return True
    return False


def verify_dovetail(left, right, *, pair_hits, ref_hits, sources, reference, chromosome, secondary_limit=0, rival_hits=None, incident_hits=()):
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
        if any(k != key and 10 * x >= 9 * m and 200 * x * B >= (200 * m - B) * y for k, x, y in competitors):
            return None
        for index, endpoint in enumerate(sources_lr):
            lo, hi = key[:2] if index == 0 else key[2:4]
            nearby = _incident_rivals(distinct, endpoint, sources_lr[1-index], lo, hi)
            for qkey, h in _rival_chains(nearby):
                if 10 * (min(hi, h['d']) - max(lo, h['c'])) < 9 * (hi-lo):
                    continue
                qs, ts = sources[qkey], sources[endpoint]
                if len(qs) != h['qn'] or len(ts) != h['tn']:
                    raise ValueError('competing pair differs from frozen source lengths')
                if max(h['d']-h['c'], h['b']-h['a']) > 400000 or not h['ops']:
                    return None  # bounded replay cannot exclude this rival
                qs = qs[h['a']:h['b']]
                score = pair_concordance(qs if h['strand'] == '+' else reverse_complement(qs),
                                         ts[h['c']:h['d']], h['ops'])
                if score is None or (10 * score['matches'] >= 9*m and
                                     200 * score['matches'] * B >= (200*m-B) * score['columns']):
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
            selected_keys = [(seg['dataset_name'], seg['contig_name']) for seg in (left, right)]
            placements = (rival_hits if rival_hits is not None else
                          [((left['dataset_name'], name), h) for name, hits in ref_hits.items() for h in hits])
            for key_id, hit, outer_left, proof in zip(selected_keys, (lh, rh), (True, False), proofs):
                lo, last = sorted(proof['projected'])
                if competing_placement((key_id, hit), placements, sources, reference[chromosome],
                                       lo, last + 1, outer_left, selected_keys):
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
            )
    return None
