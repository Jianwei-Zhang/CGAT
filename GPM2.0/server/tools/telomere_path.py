"""Disk-backed, case-preserving FASTA views and deterministic terminal splices."""

import hashlib
import mmap
import re
import shutil
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryFile

BLOCK = 1 << 20
INVALID = re.compile(b"[^ACGTRYSWKMBDHVNacgtryswkmbdhvn]")


class Genome(ExitStack):
    def __init__(self, path, scratch):
        super().__init__()
        self.path = Path(path)
        self.records = {}
        try:
            raw, upper = [self.enter_context(TemporaryFile(dir=scratch)) for _ in range(2)]
            head = True
            current = None
            with self.path.open("rb") as src:
                while line := src.readline(BLOCK):
                    if head and line.startswith(b">"):
                        if len(line) == BLOCK or not line[1:].split():
                            raise ValueError("invalid FASTA header")
                        header = line.rstrip(b"\r\n")
                        current = header[1:].split()[0].decode()
                        if current in self.records:
                            raise ValueError("duplicate FASTA chromosome")
                        self.records[current] = [raw.tell(), 0, header]
                    else:
                        seq = line.rstrip(b"\r\n")
                        if current is None or INVALID.search(seq):
                            raise ValueError("invalid FASTA sequence")
                        raw.write(seq)
                        upper.write(seq.upper())
                        self.records[current][1] += len(seq)
                    head = line.endswith(b"\n")
            if not self.records or any(n == 0 for _, n, _ in self.records.values()):
                raise ValueError("empty FASTA chromosome")
            raw.flush()
            upper.flush()
            self.raw, self.upper = [
                self.enter_context(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)) for f in (raw, upper)
            ]
        except BaseException:
            self.close()
            raise

    def seq(self, name, a, b):
        start, n, _ = self.records[name]
        if not 0 <= a <= b <= n:
            raise ValueError("invalid terminal interval")
        return self.raw[start + a : start + b]

    def exact(self, other, name, a, b, offset, *, unique=False):
        start, n, _ = self.records[name]
        p, m, _ = other.records[name]
        if not 0 <= a < b <= n or not 0 <= offset <= m - (b - a):
            return False
        with memoryview(self.upper)[start + a : start + b] as anchor:
            at = p + offset
            if other.upper.find(anchor, at, at + len(anchor)) != at:
                return False
            return not unique or (
                other.upper.find(anchor, p, at + len(anchor) - 1) < 0
                and other.upper.find(anchor, at + 1, p + m) < 0
            )


def write_assembly(parent, additions, output):
    if not additions:
        shutil.copyfile(parent.path, output)
        return
    with open(output, "xb") as out:
        for name, (_, n, header) in parent.records.items():
            out.write(header + b"\n")
            left, right = (additions.get(name + "." + side, b"") for side in "LR")
            if left:
                out.write(left + b"\n")
            for start in range(0, n, 65536):
                out.write(parent.seq(name, start, min(n, start + 65536)) + b"\n")
            if right:
                out.write(right + b"\n")


def write_assembly_and_sha256(parent, additions, output):
    """Write assembly FASTA and compute exact SHA-256 hex digest in one streaming pass."""
    h = hashlib.sha256()
    if not additions:
        with parent.path.open("rb") as src, open(output, "xb") as out:
            while chunk := src.read(BLOCK):
                h.update(chunk)
                out.write(chunk)
        return h.hexdigest()
    with open(output, "xb") as out:
        for name, (_, n, header) in parent.records.items():
            line = header + b"\n"
            h.update(line)
            out.write(line)
            left, right = (additions.get(name + "." + side, b"") for side in "LR")
            if left:
                part = left + b"\n"
                h.update(part)
                out.write(part)
            for start in range(0, n, 65536):
                part = parent.seq(name, start, min(n, start + 65536)) + b"\n"
                h.update(part)
                out.write(part)
            if right:
                part = right + b"\n"
                h.update(part)
                out.write(part)
    return h.hexdigest()
