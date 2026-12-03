"""Bounded-memory, row-exact Step2 flank evidence and donor interval checks."""
from __future__ import annotations

import csv
import io
import re
from bisect import bisect_left
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from tempfile import TemporaryFile
from weakref import finalize

_N_RUN = re.compile("N+")


class DonorGaps:
    """Index maximal N runs once per queried record; match N{100,} *inside* the slice."""
    def __init__(self, records):
        self.records = records
        self.runs = {}

    def crosses(self, target, start, end):  # zero-based half-open
        if end - start < 100:
            return False
        if target not in self.runs:
            seq = self.records[target]
            starts, ends = [], []
            pos = seq.find("N" * 100)
            while pos >= 0:
                stop = _N_RUN.match(seq, pos).end()
                starts.append(pos)
                ends.append(stop)
                pos = seq.find("N" * 100, stop)
            self.runs[target] = starts, ends
        starts, ends = self.runs[target]
        i = bisect_left(ends, start + 100)
        return i < len(starts) and starts[i] <= end - 100


def tsv(values):
    text = io.StringIO(newline="")
    csv.writer(text, delimiter="\t", lineterminator="\n").writerow(values)
    return text.getvalue().encode("utf-8")


class RejectionTable:
    """Append-only in legacy order. Named tables are the final stage artifact."""
    def __init__(self, fields, path: Path | None = None):
        self.fields = fields
        self.normalized = "candidate_id" in fields
        self.path = path
        self.count = 0
        self._scratch = TemporaryFile() if path is None else None
        if self._scratch is not None:
            finalize(self, self._scratch.close)
        with self.open("wb") as out:
            out.write(tsv(fields))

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
            for row in csv.DictReader((line.decode("utf-8") for line in f), delimiter="\t"):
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

    @contextmanager
    def append_late(self):
        with self.open("ab") as f:
            def emit(row):
                f.write(tsv([row[k] for k in self.fields]))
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
