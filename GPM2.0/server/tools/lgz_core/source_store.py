"""Read-only FASTA random access. Coordinates here are Python (zero-based, half-open)."""

from __future__ import annotations

import hashlib
import re
import operator
import os
import stat
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from weakref import finalize

from .common import fail, reverse_complement, read_fasta, sha256_interval

CHUNK = 1 << 20


try:
    from runtime_verification import stat_identity, strict_verify
except ModuleNotFoundError:
    from ..runtime_verification import stat_identity, strict_verify


def _entry(st):
    return stat_identity(st), st.st_nlink, st.st_mode


def _stamp(path):
    return _entry(path.lstat()), _entry(path.stat())


def _same_entry(before, after):
    if before == after:
        return True
    # Parallel hardlink/unlink (os.link/os.unlink) on an immutable sealed FASTA
    # updates st_ctime_ns and st_nlink on the shared inode without altering bytes.
    # An in-place overwrite with restored mtime on an unshared file keeps st_nlink==1
    # unchanged, and a symlink swap changes lstat mode/inode; both remain rejected.
    b_id, b_nlink, b_mode = before
    a_id, a_nlink, a_mode = after
    return (
        stat.S_ISREG(b_mode)
        and b_mode == a_mode
        and b_id[:4] == a_id[:4]
        and (b_nlink != a_nlink or b_nlink > 1)
    )


def _same_stamp(before, after):
    return _same_entry(before[0], after[0]) and _same_entry(before[1], after[1])


@dataclass(frozen=True)
class FaiRecord:
    fasta_path: Path
    length: int
    offset: int
    linebases: int
    linewidth: int
    file_stat: tuple
    digest: bytes | None
    # Only needed for non-faidx-compatible (irregularly wrapped) inputs.
    runs: tuple = ()

    def check(self):
        try:
            if _same_stamp(self.file_stat, _stamp(self.fasta_path)):
                return
        except OSError:
            pass
        fail(f"source FASTA changed: {self.fasta_path}")


def _readline(handle, path):
    line = handle.readline(CHUNK)
    # Keep a CRLF split by the size bound together. Reject a standalone CR,
    # including one in a header, rather than silently swallowing records.
    if line.endswith(b"\r") and handle.peek(1)[:1] == b"\n":
        line += handle.read(1)
    if line.count(b"\r") > int(line.endswith(b"\r\n")):
        fail(f"unsupported standalone CR in FASTA: {path}")
    return line


def _scan(path, handle, stat):
    """Bound even readline on unwrapped chromosome records. Coalesce regular lines."""
    name, length, runs, digest = None, 0, [], None

    def record():
        _, offset, bases, width = runs[0] if runs else (0, handle.tell(), 0, 0)
        return name, FaiRecord(
            path,
            length,
            offset,
            bases,
            width,
            stat,
            digest.digest() if digest is not None else None,
            tuple(runs) if len(runs) > 1 else (),
        )

    while True:
        start = handle.tell()
        line = _readline(handle, path)
        if not line:
            break
        if line.lstrip().startswith(b">"):
            if name is not None:
                yield record()
            header = line.lstrip()[1:].split()
            if not header:
                fail(f"empty FASTA ID: {path}")
            name, length, runs = header[0].decode(), 0, []
            if len(line) == CHUNK and not line.endswith(b"\n"):
                if not line.lstrip()[1:].lstrip()[len(header[0]) :]:
                    fail(f"oversized FASTA ID: {path}")
                # Ignore the rest of the description, not the rest of the file.
                while len(line) == CHUNK and not line.endswith(b"\n"):
                    line = _readline(handle, path)
            digest = hashlib.sha256() if strict_verify() else None
            continue
        # Strip outer whitespace just as the eager FASTA reader does. Track
        # the first and last non-whitespace bytes without retaining the line.
        first = last = pending = None
        while line:
            bases = line.lstrip() if first is None else line
            content = bases.rstrip()
            if digest is not None:
                # Whitespace at a block edge may turn out to be internal. A
                # speculative hash state avoids buffering an unbounded suffix.
                if content:
                    digest = pending if pending is not None else digest
                    pending = None
                    digest.update(content.upper())
                if (
                    len(bases) != len(content)
                    and len(line) == CHUNK
                    and not line.endswith(b"\n")
                ):
                    if pending is None:
                        pending = digest.copy()
                    pending.update(bases[len(content) :])
            if content:
                if first is None:
                    first = handle.tell() - len(line.lstrip())
                last = handle.tell() - len(line) + len(line.rstrip())
            if len(line) < CHUNK or line.endswith(b"\n"):
                break
            line = _readline(handle, path)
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


def _uniform_record(handle, length, bases, width, digest):
    # Authenticate EVERY physical separator, not just total DNA and file size.
    # Match many complete lines at once on the common wrapped FASTA path.
    full, tail = divmod(length - 1, bases)
    separator = {1: b"\n", 2: b"\r\n"}.get(width - bases)
    if full and separator is None:
        return False

    def letters(n):
        while n:
            block = handle.read(min(CHUNK, n))
            if not block.isalpha():
                return False
            if digest is not None:
                digest.update(block.upper())
            n -= len(block)
        return True

    if full and width <= CHUNK:
        pattern = re.compile(rb"(?:[a-zA-Z]{%d}%s)+" % (bases, separator))
        while full:
            lines = min(full, 4096, CHUNK // width)
            block = handle.read(lines * width)
            if len(block) != lines * width or not pattern.fullmatch(block):
                return False
            if digest is not None:
                digest.update(block.translate(None, b"\r\n").upper())
            full -= lines
    else:
        for _ in range(full):
            if not letters(bases) or handle.read(len(separator)) != separator:
                return False
    return letters(tail + 1)


def _index(path, fai):
    stamp = _stamp(path)
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if not _same_entry(stamp[1], _entry(opened)):
            fail(f"source FASTA changed on open: {path}")
        if fai.is_file():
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
                    header = _readline(handle, path)
                    digest = hashlib.sha256() if strict_verify() else None
                    if (
                        not header.startswith(b">")
                        or not header.endswith(b"\n")
                        or header[1:].split()[:1] != [name.encode()]
                        or handle.tell() != offset
                        or not 0 < b <= length <= opened.st_size
                        or not 0 <= w - b <= 2
                        or not _uniform_record(handle, length, b, w, digest)
                    ):
                        break
                    if handle.tell() < opened.st_size and handle.readline(3) not in (
                        b"\n",
                        b"\r\n",
                    ):
                        break
                    records.append(
                        (
                            name,
                            FaiRecord(
                                path,
                                length,
                                offset,
                                b,
                                w,
                                stamp,
                                digest.digest() if digest is not None else None,
                            ),
                        )
                    )
                else:
                    if records and handle.tell() == opened.st_size:
                        records[0][1].check()
                        yield from records
                        return
            handle.seek(0)
        yield from _scan(path, handle, stamp)
        if not _same_stamp(stamp, _stamp(path)):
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
        if not _same_entry(record.file_stat[1], _entry(os.fstat(handle.fd))):
            fail(f"source FASTA changed on open: {path}")
        whole = start == 0 and end == record.length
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
        if (
            cache
            and whole
            and record.digest is not None
            and bytes.fromhex(sha256_interval(text, 0, end)) != record.digest
        ):
            fail(f"source FASTA digest changed: {path}")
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
        full_digest = self.record.digest if start == 0 and end == len(self) else None
        if strand == "-":
            if full_digest is not None:
                yield from self._verified_reverse(chunk_bytes, full_digest)
                return
            for i in range(end, start, -chunk_bytes):
                yield reverse_complement(
                    self._reader.read(
                        self.record, max(start, i - chunk_bytes), i, cache=False
                    )
                )
            return
        digest = hashlib.sha256() if full_digest is not None else None
        for i in range(start, end, chunk_bytes):
            block = self._reader.read(
                self.record, i, min(i + chunk_bytes, end), cache=False
            )
            if digest is not None:
                digest.update(block.encode("ascii"))
            yield block
        if digest is not None and digest.digest() != full_digest:
            fail(f"source FASTA digest changed: {self.record.fasta_path}")

    def _verified_reverse(self, chunk_bytes, expected):
        # Authenticate forward-ordered DNA, then verify the exact blocks used
        # for reverse output, not just an earlier read. At most one transient
        # 32-byte seal per MiB, even if the caller requests one-base chunks.
        width = max(1, (CHUNK + chunk_bytes - 1) // chunk_bytes) * chunk_bytes
        ends = range(len(self) % width or width, len(self) + 1, width)
        digest, seals = hashlib.sha256(), []
        for end in ends:
            block = self._reader.read(
                self.record, max(0, end - width), end, cache=False
            ).encode("ascii")
            digest.update(block)
            seals.append(hashlib.sha256(block).digest())
        if digest.digest() != expected:
            fail(f"source FASTA digest changed: {self.record.fasta_path}")
        for end, seal in zip(reversed(ends), reversed(seals)):
            text = self._reader.read(self.record, max(0, end - width), end, cache=False)
            if hashlib.sha256(text.encode("ascii")).digest() != seal:
                fail(f"source FASTA digest changed: {self.record.fasta_path}")
            for j in range(len(text), 0, -chunk_bytes):
                yield reverse_complement(text[max(0, j - chunk_bytes) : j])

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
        # strict=True advances the right iterator to EOF as well: its digest
        # check runs *after* the final yield. Never certify an unchecked tail.
        pairs = zip(self.iter_chunks(), blocks, strict=True)
        if self.record.digest is None and not (
            isinstance(other, LazySequence) and other.record.digest is not None
        ):
            return all(a == b for a, b in pairs)
        equal = True
        for a, b in pairs:  # drain both strict streams even on a content mismatch
            if a != b:
                equal = False
        return equal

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

    def count(self, sub, start=0, end=None):
        lo, hi, _ = slice(start, end).indices(len(self))
        if start is not None and start > len(self):
            return 0
        if not sub:
            return max(0, hi - lo) + 1
        if hi - lo < len(sub):
            return 0
        if len(sub) == 1:
            return sum(block.count(sub) for block in self.iter_chunks(start=lo, end=hi))
        total = 0
        carry = ""
        step = len(sub)
        for block in self.iter_chunks(start=lo, end=hi):
            text = carry + block
            pos = 0
            while True:
                hit = text.find(sub, pos)
                if hit < 0:
                    break
                total += 1
                pos = hit + step
            carry = text[max(pos, len(text) - (step - 1)) :]
        return total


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
