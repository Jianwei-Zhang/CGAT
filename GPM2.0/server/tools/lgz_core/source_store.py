"""Read-only FASTA random access. Coordinates here are Python (zero-based, half-open)."""

from __future__ import annotations

import operator
import os
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from weakref import finalize

from .common import fail, reverse_complement, read_fasta, sha256_interval

CHUNK = 1 << 20


def _identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class FaiRecord:
    fasta_path: Path
    length: int
    offset: int
    linebases: int
    linewidth: int
    file_stat: tuple
    # Only needed for non-faidx-compatible (irregularly wrapped) inputs.
    runs: tuple = ()

    def check(self):
        try:
            if _identity(self.fasta_path.stat()) == self.file_stat:
                return
        except OSError:
            pass
        fail(f"source FASTA changed: {self.fasta_path}")


def _scan(path, handle, stat):
    """Bound even readline on unwrapped chromosome records. Coalesce regular lines."""
    name, length, runs = None, 0, []

    def record():
        _, offset, bases, width = runs[0] if runs else (0, handle.tell(), 0, 0)
        return name, FaiRecord(
            path,
            length,
            offset,
            bases,
            width,
            stat,
            tuple(runs) if len(runs) > 1 else (),
        )

    while True:
        start = handle.tell()
        line = handle.readline(CHUNK)
        if not line:
            break
        if line.lstrip().startswith(b">"):
            if name is not None:
                yield record()
            header = line.lstrip()[1:].split()
            if not header:
                fail(f"empty FASTA ID: {path}")
            name, length, runs = header[0].decode(), 0, []
            while len(line) == CHUNK and not line.endswith(b"\n"):
                line = handle.readline(CHUNK)
            continue
        # Strip outer whitespace just as the eager FASTA reader does. Track
        # the first and last non-whitespace bytes without retaining the line.
        first = last = None
        while line:
            if line.strip():
                if first is None:
                    first = handle.tell() - len(line.lstrip())
                last = handle.tell() - len(line) + len(line.rstrip())
            if len(line) < CHUNK or line.endswith(b"\n"):
                break
            line = handle.readline(CHUNK)
        if first is None:
            continue
        if name is None:
            fail(f"sequence appears before FASTA header: {path}")
        bases, width = last - first, handle.tell() - start
        if runs:
            pos, offset, b, w = runs[-1]
            continuous = (length - pos) % b == 0 and first == offset + (
                length - pos
            ) // b * w
        if not runs or not continuous or (b, w) != (bases, width):
            runs.append((length, first, bases, width))
        length += bases
    if name is None:
        fail(f"FASTA has no records: {path}")
    yield record()


def _index(path, fai):
    with path.open("rb") as handle:
        stat = _identity(os.fstat(handle.fileno()))
        if fai.is_file():
            # The sidecar is an accelerator, not authority. Bind its names,
            # offsets and extents to actual FASTA record boundaries in order.
            records = []
            with fai.open(encoding="utf-8") as index:
                for line in index:
                    fields = line.rstrip("\r\n").split("\t")
                    if len(fields) != 5:
                        break
                    name = fields[0]
                    try:
                        length, offset, b, w = map(int, fields[1:])
                    except ValueError:
                        break
                    header = handle.readline(CHUNK)
                    if (
                        not header.startswith(b">")
                        or header[1:].split()[:1] != [name.encode()]
                        or handle.tell() != offset
                        or length <= 0
                        or not 0 < b <= length
                        or not 0 <= w - b <= 2
                    ):
                        break
                    if b < length:
                        handle.seek(offset + b)
                        sep = handle.read(w - b)
                        if sep not in (b"\n", b"\r\n"):
                            break
                    last = length - 1
                    end = offset + last // b * w + last % b + 1
                    if end > stat[2]:
                        break
                    handle.seek(end)
                    if end < stat[2] and handle.readline(3) not in (b"\n", b"\r\n"):
                        break
                    records.append((name, FaiRecord(path, length, offset, b, w, stat)))
                else:
                    if (
                        records
                        and handle.tell() == stat[2]
                        and fai.stat().st_mtime_ns >= stat[3]
                    ):
                        records[0][1].check()
                        yield from records
                        return
            handle.seek(0)
        yield from _scan(path, handle, stat)
        if _identity(path.stat()) != stat:
            fail(f"source FASTA changed while indexing: {path}")


class _File:
    # The pool and active readers share this owning reference. Eviction
    # cannot close a descriptor between another thread's stat and pread.
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY)
        finalize(self, os.close, self.fd)


class _Reader:
    def __init__(self, budget):
        self.budget = budget
        self.files = OrderedDict()
        self.cache = OrderedDict()
        self.size = 0
        self.lock = Lock()
        self.closed = False

    def read(self, record, start, end, *, cache=True):
        record.check()  # also on cache hits, including atomic path replacement
        key = (record.fasta_path, record.offset, start, end)
        with self.lock:
            if self.closed:
                raise ValueError("source catalog is closed")
            if cache and key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            path = record.fasta_path
            if path not in self.files:
                self.files[path] = _File(path)
                if len(self.files) > 8:
                    self.files.popitem(last=False)
            handle = self.files[path]  # strong reference pins fd across eviction
            self.files.move_to_end(path)
        if _identity(os.fstat(handle.fd)) != record.file_stat:
            fail(f"source FASTA changed on open: {path}")
        chunks = []
        runs = record.runs or ((0, record.offset, record.linebases, record.linewidth),)
        i = bisect_right(runs, (start + 1,)) - 1
        while start < end:
            pos, offset, b, w = runs[i]
            stop = min(end, runs[i + 1][0]) if i + 1 < len(runs) else end
            lo, hi = start - pos, stop - pos - 1
            a = offset + lo // b * w + lo % b
            z = offset + hi // b * w + hi % b + 1
            data = os.pread(handle.fd, z - a, a).replace(b"\n", b"").replace(b"\r", b"")
            if len(data) != stop - start:
                fail(f"invalid FASTA line geometry: {path}")
            chunks.append(data.decode("ascii").upper())
            start, i = stop, i + 1
        record.check()
        text = "".join(chunks)
        if cache and 0 < len(text) <= self.budget:
            with self.lock:
                if not self.closed and key not in self.cache:
                    while (
                        self.size + len(text) > self.budget or len(self.cache) >= 8192
                    ):
                        self.size -= len(self.cache.popitem(last=False)[1])
                    self.cache[key] = text
                    self.size += len(text)
        return text

    def close(self):
        with self.lock:
            self.closed = True
            self.files.clear()
            self.cache.clear()
            self.size = 0


@dataclass(frozen=True, eq=False)
class LazySequence:
    record: FaiRecord
    _reader: _Reader

    def __len__(self):
        return self.record.length

    def __getitem__(self, index):
        if not isinstance(index, slice):
            i = operator.index(index)
            if i < 0:
                i += len(self)
            if not 0 <= i < len(self):
                raise IndexError("source index out of range")
            return self._reader.read(self.record, i, i + 1)
        start, end, step = index.indices(len(self))
        if abs(step) != 1:
            raise ValueError("source slice requires step 1 or -1")
        if step < 0:
            return self._reader.read(self.record, end + 1, start + 1)[::-1]
        return self._reader.read(self.record, start, end)

    def iter_chunks(self, chunk_bytes=CHUNK, *, start=0, end=None, strand="+"):
        if chunk_bytes < 1:
            raise ValueError("chunk_bytes must be positive")
        start, end, _ = slice(start, end).indices(len(self))
        if start >= end:
            self._reader.read(self.record, start, start, cache=False)
            return
        if strand == "-":
            for i in range(end, start, -chunk_bytes):
                yield reverse_complement(
                    self._reader.read(
                        self.record, max(start, i - chunk_bytes), i, cache=False
                    )
                )
            return
        for i in range(start, end, chunk_bytes):
            yield self._reader.read(
                self.record, i, min(i + chunk_bytes, end), cache=False
            )

    def write_fasta_record(self, handle, record_name, width=80):
        if width <= 0:
            raise ValueError("FASTA width must be positive")
        handle.write(f">{record_name}\n")
        for block in self.iter_chunks(max(1, CHUNK // width) * width):
            handle.write(
                "\n".join(block[i : i + width] for i in range(0, len(block), width))
                + "\n"
            )

    def __str__(self):
        return self[:]

    def upper(self):
        return str(self)

    def __eq__(self, other):
        if not isinstance(other, (str, LazySequence)):
            return NotImplemented
        if len(self) != len(other):
            return False
        blocks = (
            other.iter_chunks()
            if isinstance(other, LazySequence)
            else (other[i : i + CHUNK] for i in range(0, len(other), CHUNK))
        )
        return all(a == b for a, b in zip(self.iter_chunks(), blocks))

    def _search(self, sub, start, end, reverse):
        lo, hi, _ = slice(start, end).indices(len(self))
        if (start is not None and start > len(self)) or hi - lo < len(sub):
            return -1
        if not sub:
            return hi if reverse else lo
        # Partition possible match STARTS; overlap the reads at block edges.
        stop = hi - len(sub) + 1
        starts = range(lo, stop, CHUNK)
        for i in reversed(starts) if reverse else starts:
            block = self[i : min(stop, i + CHUNK) + len(sub) - 1]
            hit = block.rfind(sub) if reverse else block.find(sub)
            if hit >= 0:
                return i + hit
        return -1

    def find(self, sub, start=0, end=None):
        return self._search(sub, start, end, False)

    def rfind(self, sub, start=0, end=None):
        return self._search(sub, start, end, True)

    def __contains__(self, sub):
        return self.find(sub) >= 0

    def _edge(self, sub, start, end, reverse):
        if isinstance(sub, tuple):
            return any(self._edge(s, start, end, reverse) for s in sub)
        lo, hi, _ = slice(start, end).indices(len(self))
        if (start is not None and start > len(self)) or hi - lo < len(sub):
            return False
        return (
            self[hi - len(sub) : hi] if reverse else self[lo : lo + len(sub)]
        ) == sub

    def startswith(self, prefix, start=0, end=None):
        return self._edge(prefix, start, end, False)

    def endswith(self, suffix, start=0, end=None):
        return self._edge(suffix, start, end, True)


class IndexedSourceCatalog(Mapping):
    def __init__(self, datasets):
        """datasets yields (dataset name, FASTA path, optional explicit FAI path)."""
        budget = int(os.environ.get("CGAT_SOURCE_CACHE_MB", "512")) << 20
        if budget < 0:
            fail("CGAT_SOURCE_CACHE_MB must be nonnegative")
        self._reader = _Reader(budget)
        self._records = {}
        for dataset, path, fai in datasets:
            path = Path(path)
            if not path.is_file():
                fail(f"FASTA is missing: {path}")
            index = Path(fai) if fai and Path(fai).is_file() else Path(f"{path}.fai")
            for name, record in _index(path, index):
                key = dataset, name
                if key in self._records:
                    fail(f"duplicate source identity: {dataset}:{name}")
                self._records[key] = LazySequence(record, self._reader)

    def __getitem__(self, key):
        return self._records[key]

    def __iter__(self):
        return iter(self._records)

    def __len__(self):
        return len(self._records)

    def length(self, key):
        return len(self[key])

    def slice(self, key, start, end, strand="+"):
        seq = self[key][start:end]
        if strand not in ("+", "-"):
            raise ValueError("invalid source strand")
        return seq if strand == "+" else reverse_complement(seq)

    def sha256(self, key):
        return sha256_interval(self[key], 0, self.length(key))

    def write_record(self, key, record_name, handle):
        self[key].write_fasta_record(handle, record_name)

    def close(self):
        self._reader.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class LazyDonorRecords(Mapping):
    def __init__(self, sources, members):
        self._sources = sources
        self._keys = {
            r["fasta_record_name"]: (r["dataset_name"], r["contig_name"])
            for r in members
        }

    def __getitem__(self, name):
        return self._sources[self._keys[name]]

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)


def open_sources(datasets, *, eager=False):
    if not eager and os.environ.get("CGAT_EAGER_SOURCE_CATALOG") != "1":
        return IndexedSourceCatalog(datasets)
    sources = {}
    for dataset, path, _ in datasets:
        for name, sequence in read_fasta(path):
            key = (dataset, name)
            if key in sources:
                fail(f"duplicate source identity: {dataset}:{name}")
            sources[key] = sequence
    return sources
