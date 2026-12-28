"""Bounded-memory, row-exact Step2 flank evidence and donor interval checks."""
from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict
from bisect import bisect_left
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from tempfile import TemporaryFile
from weakref import finalize

from .common import has_n_run, iter_n_runs

_NON_ACGT_RE = re.compile(r"[^ACGTacgt]+")
_ACGT_DELETE = str.maketrans("", "", "ACGTacgt")


class DonorGaps:
    """Adaptive N{100,} slice check: slice-first for sparse targets, O(log N) index for hot targets."""
    def __init__(self, records):
        self.records = records
        self.runs = {}
        self._queried = {}

    def crosses(self, target, start, end):  # zero-based half-open
        if end - start < 100:
            return False
        if target not in self.runs:
            seq = self.records[target]
            if hasattr(seq, "__getitem__") and hasattr(seq, "__len__"):
                queried = self._queried.get(target, 0) + (end - start)
                self._queried[target] = queried
                if queried < len(seq) // 2:
                    return has_n_run(seq[start:end], 100)
            starts, ends = [], []
            for pos, stop in iter_n_runs(seq, 100):
                starts.append(pos)
                ends.append(stop)
            self.runs[target] = starts, ends
        starts, ends = self.runs[target]
        i = bisect_left(ends, start + 100)
        return i < len(starts) and starts[i] <= end - 100


class DonorNonACGT:
    """Adaptive non-ACGT slice check: slice-first for sparse targets, O(log N) index for hot targets."""
    def __init__(self, records):
        self.records = records
        self.runs = {}
        self._queried = {}

    def has(self, target, start, end):  # zero-based half-open
        if start >= end:
            return False
        if target not in self.runs:
            seq = self.records[target]
            if hasattr(seq, "__getitem__") and hasattr(seq, "__len__"):
                queried = self._queried.get(target, 0) + (end - start)
                self._queried[target] = queried
                if queried < len(seq) // 2:
                    return bool(seq[start:end].translate(_ACGT_DELETE))
            starts, ends = [], []
            chunks = seq.iter_chunks() if hasattr(seq, "iter_chunks") else (seq,)
            offset = 0
            for chunk in chunks:
                if chunk.translate(_ACGT_DELETE):
                    for m in _NON_ACGT_RE.finditer(chunk):
                        s, e = offset + m.start(), offset + m.end()
                        if ends and ends[-1] == s:
                            ends[-1] = e
                        else:
                            starts.append(s)
                            ends.append(e)
                offset += len(chunk)
            self.runs[target] = starts, ends
        starts, ends = self.runs[target]
        i = bisect_left(ends, start + 1)
        return i < len(starts) and starts[i] < end


def tsv(values):
    text = io.StringIO(newline="")
    csv.writer(text, delimiter="\t", lineterminator="\n").writerow(values)
    return text.getvalue().encode("utf-8")


class RejectionTable:
    """Append-only in legacy order. Named tables are the final stage artifact."""
    def __init__(self, fields, path: Path | None = None, *, compact=False):
        self.compact = compact
        self.fields = fields
        self.normalized = "candidate_id" in fields
        self.path = path
        self.count = 0
        self._scratch = TemporaryFile() if path is None else None
        if self._scratch is not None:
            finalize(self, self._scratch.close)
        with self.open("wb") as out:
            if compact:
                out.write(PAIR_SCHEMA)
            self.literal(out, tsv(fields))

    @contextmanager
    def open(self, mode):
        if self.path is not None:
            with self.path.open(mode) as f:
                yield f
        else:
            f = self._scratch
            f.seek(0, 2 if mode == "ab" else 0)
            yield f

    def __len__(self):
        return self.count

    def __iter__(self):
        with self.open("rb") as f:
            for row in csv.DictReader((line.decode("utf-8") for line in iter_legacy_rejections(f)), delimiter="\t"):
                for k in ("left_paf_line", "right_paf_line", "left_line", "right_line"):
                    if row.get(k):
                        row[k] = int(row[k])
                yield row

    def __getitem__(self, i):
        if i < 0:
            i += len(self)
        if not 0 <= i < len(self):
            raise IndexError(i)
        return next(islice(self, i, None))

    def literal(self, out, line):
        if self.compact:
            _write_record(out, 'literal', line.decode())
        else:
            out.write(line)

    @contextmanager
    def append_late(self):
        with self.open("ab") as f:
            def emit(row):
                self.literal(f, tsv([row[k] for k in self.fields]))
                self.count += 1
            yield emit

    def prefix(self, stage, chrom, obj):
        fields = [stage, chrom, obj]
        if self.normalized:
            fields.append("")
        return tsv(fields)[:-1] + b"\t"


class RightEvidence:
    """Default every right to cross-donor. Patch only same-donor slots for one left."""
    def __init__(self, rights):
        self.defaults = [self.suffix(r, "anchors_on_different_donor_members") for r in rights]

    @staticmethod
    def suffix(right, reason):
        return str(right["line_number"]).encode("ascii") + b"\t" + reason.encode("ascii") + b"\n"

    def write(self, out, prefix, overrides):
        # Bound both object count and joined bytes; skip accepted slots (None).
        rows = self.defaults.copy() if overrides else self.defaults
        for i, suffix in overrides:
            rows[i] = suffix
        count = 0
        for i in range(0, len(rows), 2048):
            block = [s for s in rows[i:i + 2048] if s is not None]
            if block:
                out.write(prefix)
                out.write(prefix.join(block))
                count += len(block)
        return count


PAIR_SCHEMA = b'lgz_refill_pairs_v1\tpayload_json\n'


def _write_record(out, kind, value):
    # Keep generic TSV/report readers below their per-field byte limit even
    # when a split index maps a flank tens of thousands of times.
    payload = json.dumps(value, separators=(',', ':'))
    size = 32 << 10
    for i in range(0, len(payload), size):
        out.write(tsv([kind if i + size >= len(payload) else 'more', payload[i:i + size]]))


def _read_records(stream):
    chunks = []
    for kind, text in csv.reader((line.decode() for line in stream), delimiter='\t'):
        chunks.append(text)
        if kind != 'more':
            yield kind, json.loads(''.join(chunks))
            chunks.clear()
    if chunks:
        raise ValueError('truncated rejection record')


def _axis(row, left):
    # A positive length is right_edge - left_edge in oriented coordinates.
    plus = row['strand'] == '+'
    endpoint = row['tend' if left == plus else 'tstart']
    return [row['line_number'], row['target'], row['strand'], int(endpoint) * (1 if plus else -1)]


class PairIndex:
    """Index only geometrically possible pairs. Replay defaults from the two axes."""
    def __init__(self, rights, limit):
        self.rights = rights
        self.limit = limit
        self.index = defaultdict(list)
        self.axes = [_axis(r, False) for r in rights]
        for i, (_, target, strand, edge) in enumerate(self.axes):
            self.index[target, strand].append((edge, i))
        for group in self.index.values():
            group.sort()

    def possible(self, left, *, overlap=0):
        _, target, strand, edge = _axis(left, True)
        group = self.index.get((target, strand), ())
        a = bisect_left(group, (edge-overlap if overlap else edge+1,))
        b = bisect_left(group, (edge + self.limit + 1,))
        for i in sorted(i for p, i in group[a:b] if p != edge):
            yield i, self.rights[i]

    def start(self, out, prefix, lefts, binding):
        totals = Counter(r['target'] for r in self.rights)
        cross = sum(len(self.rights) - totals[l['target']] for l in lefts)
        data = [prefix.decode(), binding, self.limit, self.axes, len(lefts), cross]
        _write_record(out, 'gap', data)

    def write_left(self, out, left, overrides):
        # In range, omission means candidate. No stored Cartesian complement.
        exceptions = {i: reason for i, reason in overrides if reason}
        count = len(self.axes) - len(overrides) + len(exceptions)
        axis = _axis(left, True)
        # Explicit null = accepted negative-span slot. Positive slots retain
        # the v1 omission convention and historical tables need no migration.
        for i, reason in overrides:
            if reason is None and self.axes[i][3] < axis[3]:
                exceptions[i] = None
        data = [axis, exceptions, count]
        _write_record(out, 'left', data)
        return count


def iter_legacy_rejections(stream, *, verify_binding=None):
    """Yield byte-identical legacy TSV (including header), or pass through v2."""
    first = stream.readline()
    if first != PAIR_SCHEMA:
        yield first
        yield from stream
        return
    remaining = cross = 0
    for kind, data in _read_records(stream):
        if kind == 'gap':
            if remaining or cross:
                raise ValueError('incomplete flank axis')
            prefix, binding, limit, rights, remaining, cross = data
            if verify_binding:
                verify_binding(binding)
        elif kind == 'left' and remaining:
            (ln, target, strand, edge), exceptions, count = data
            remaining -= 1
            for i, (rn, rtarget, rstrand, redge) in enumerate(rights):
                if target != rtarget:
                    reason = 'anchors_on_different_donor_members'
                    cross -= 1
                elif strand != rstrand:
                    reason = 'anchor_strands_disagree'
                elif str(i) in exceptions:
                    reason = exceptions[str(i)]
                    if reason is None:
                        if not 0 < edge-redge <= 50000:
                            raise ValueError('invalid overlap exception')
                        continue
                elif edge >= redge:
                    reason = 'empty_or_overlapping_donor_interval'
                elif redge - edge > limit:
                    reason = f'fill_length_gt_{limit}'
                else:
                    continue
                yield f'{prefix}{ln}\t{rn}\t{reason}\n'.encode()
                count -= 1
            if count:
                raise ValueError('flank rejection count mismatch')
        elif kind == 'literal' and not remaining:
            yield data.encode()
        else:
            raise ValueError('unexpected rejection record')
    if remaining or cross:
        raise ValueError('incomplete flank axis')


def expand_rejections(path, output, *, verify_binding=None):
    with Path(path).open('rb') as stream:
        output.writelines(iter_legacy_rejections(stream, verify_binding=verify_binding))
