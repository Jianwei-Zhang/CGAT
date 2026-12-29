"""Read-only, record-addressed FASTA access. Offsets are always binary offsets."""

import math
import os
import re
import tempfile
from collections import OrderedDict, deque
from collections.abc import Mapping
from pathlib import Path
from threading import RLock
from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqRecord import SeqRecord

_INVALID_SEQ_RE = re.compile(rb"[\s>]")
_FULL_FAI_VALIDATE_MAX_BYTES = 4 << 20
_FAI_SPOT_CHECK_COUNT = 4


class ReadStoreIntegrityError(ValueError):
    """Raised when a FASTA library, its .fai index, or version fence fails integrity checks."""


def identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _strip_eol(line):
    """Strip a single LF or CRLF terminator and reject any bare CR."""
    if line.endswith(b"\r\n"):
        body = line[:-2]
    elif line.endswith(b"\n"):
        body = line[:-1]
    else:
        body = line
    if b"\r" in body:
        raise ReadStoreIntegrityError("Bare carriage return in FASTA")
    return body


def _header(line):
    body = _strip_eol(line)
    if not body.startswith(b">"):
        raise ReadStoreIntegrityError("Not a FASTA header boundary")
    if b"\n" in body:
        raise ReadStoreIntegrityError("Invalid multi-line FASTA header")
    desc = body[1:].rstrip().decode()
    if not desc.split():
        raise ReadStoreIntegrityError("Empty FASTA identifier")
    return desc.split(None, 1)[0], desc


def _scan(f):
    """Yield (id, length, seq offset, line bases, width, header, end, uniform)."""
    line = f.readline()
    while line:
        key, _ = _header(line)
        seq = f.tell()
        start = seq - len(line)
        length = bases = width = 0
        uniform = True
        prev = None
        while True:
            end = f.tell()
            line = f.readline()
            if not line or line.startswith(b">"):
                break
            raw = _strip_eol(line)
            n = len(b"".join(raw.split()))
            if prev is None:
                bases, width = n, len(line)
            elif prev != (bases, width):
                uniform = False
            if prev is not None and line.endswith((b"\r\n", b"\n")) and len(line) - n != width - bases:
                uniform = False
            uniform &= n > 0 and n <= bases and n == len(raw)
            prev = n, len(line)
            length += n
        yield key, length, seq, bases, width, start, end, uniform


def _validate_fai_bytes(seq_raw, key, n, bases, width, *, is_eof):
    """Authenticate exact interior line geometry of one record's sequence span in memory."""
    eol_len = width - bases
    if not 0 <= eol_len <= 2:
        raise ReadStoreIntegrityError("Invalid FASTA index line geometry: " + key)
    if n == 0:
        if bases != 0 or width != 0 or seq_raw:
            raise ReadStoreIntegrityError("Invalid FASTA index empty record: " + key)
        return b""
    if not 0 < bases <= n:
        raise ReadStoreIntegrityError("Invalid FASTA index line bases: " + key)
    lines, tail = divmod(n - 1, bases)
    if lines > 0 and eol_len == 0:
        raise ReadStoreIntegrityError("Invalid FASTA index line width: " + key)
    eol = b"\n" if eol_len == 1 else b"\r\n" if eol_len == 2 else b""
    body_len = lines * width + tail + 1
    if len(seq_raw) < body_len:
        raise ReadStoreIntegrityError("Truncated FASTA record: " + key)
    term = seq_raw[body_len:]
    if term == b"\r\n":
        if eol_len != 2:
            raise ReadStoreIntegrityError("Invalid FASTA index line ending: " + key)
    elif term == b"\n":
        if eol_len != 1:
            raise ReadStoreIntegrityError("Invalid FASTA index line ending: " + key)
    elif term == b"":
        if not is_eof:
            raise ReadStoreIntegrityError("Invalid FASTA index record end: " + key)
    else:
        raise ReadStoreIntegrityError("Invalid FASTA index record end: " + key)
    if lines == 0:
        seg = seq_raw[:body_len]
        if _INVALID_SEQ_RE.search(seg):
            raise ReadStoreIntegrityError("Invalid FASTA index sequence content: " + key)
        return seg
    chunks = []
    for offset in range(0, lines * width, width):
        if seq_raw[offset + bases : offset + width] != eol:
            raise ReadStoreIntegrityError("Invalid FASTA index line geometry: " + key)
        seg = seq_raw[offset : offset + bases]
        if _INVALID_SEQ_RE.search(seg):
            raise ReadStoreIntegrityError("Invalid FASTA index sequence content: " + key)
        chunks.append(seg)
    tail_seg = seq_raw[lines * width : body_len]
    if _INVALID_SEQ_RE.search(tail_seg):
        raise ReadStoreIntegrityError("Invalid FASTA index sequence content: " + key)
    chunks.append(tail_seg)
    return b"".join(chunks)


def _validate_fai_record_body(f, key, n, seq, bases, width, size):
    eol_len = width - bases
    if not 0 <= eol_len <= 2:
        raise ReadStoreIntegrityError("Invalid FASTA index line geometry: " + key)
    if n == 0:
        if bases != 0 or width != 0:
            raise ReadStoreIntegrityError("Invalid FASTA index empty record: " + key)
        return seq
    if not 0 < bases <= n:
        raise ReadStoreIntegrityError("Invalid FASTA index line bases: " + key)
    lines, tail = divmod(n - 1, bases)
    if lines > 0 and eol_len == 0:
        raise ReadStoreIntegrityError("Invalid FASTA index line width: " + key)
    eol = b"\n" if eol_len == 1 else b"\r\n" if eol_len == 2 else b""
    chunk_lines = max(1, (1 << 20) // width) if width else 1
    rem = lines
    while rem > 0:
        take = min(rem, chunk_lines)
        block = f.read(take * width)
        if len(block) != take * width:
            raise ReadStoreIntegrityError("Truncated FASTA record: " + key)
        for offset in range(0, len(block), width):
            if block[offset + bases : offset + width] != eol:
                raise ReadStoreIntegrityError("Invalid FASTA index line geometry: " + key)
            if _INVALID_SEQ_RE.search(block[offset : offset + bases]):
                raise ReadStoreIntegrityError("Invalid FASTA index sequence content: " + key)
        rem -= take
    tail_bases = tail + 1
    rem_tail = tail_bases
    while rem_tail > 0:
        seg = f.read(min(rem_tail, 1 << 20))
        if not seg:
            raise ReadStoreIntegrityError("Truncated FASTA record: " + key)
        if _INVALID_SEQ_RE.search(seg):
            raise ReadStoreIntegrityError("Invalid FASTA index sequence content: " + key)
        rem_tail -= len(seg)
    end = seq + lines * width + tail_bases
    term = f.read(2)
    if term.startswith(b"\r\n"):
        if eol_len != 2:
            raise ReadStoreIntegrityError("Invalid FASTA index line ending: " + key)
        end += 2
    elif term.startswith(b"\n"):
        if eol_len != 1:
            raise ReadStoreIntegrityError("Invalid FASTA index line ending: " + key)
        end += 1
    elif end != size:
        raise ReadStoreIntegrityError("Invalid FASTA index record end: " + key)
    return end


def _indexed(f, fai, size, *, full_validate=None):
    eager = (size <= _FULL_FAI_VALIDATE_MAX_BYTES) if full_validate is None else bool(full_validate)
    start = 0
    if eager:
        for row in fai:
            parts = row.rstrip("\r\n").split("\t")
            if len(parts) != 5:
                raise ReadStoreIntegrityError("Malformed FASTA index row")
            key, n, seq, bases, width = parts
            try:
                n, seq, bases, width = map(int, (n, seq, bases, width))
            except ValueError as exc:
                raise ReadStoreIntegrityError("Malformed FASTA index row") from exc
            f.seek(start)
            actual, _ = _header(f.readline())
            if actual != key or seq != f.tell() or n < 0:
                raise ReadStoreIntegrityError("Invalid FASTA index entry: " + key)
            end = _validate_fai_record_body(f, key, n, seq, bases, width, size)
            yield key, n, seq, bases, width, start, end, True
            start = end
        if start != size:
            raise ReadStoreIntegrityError("Incomplete FASTA index")
        return

    # Large libraries (>4 MiB): O(N_fai_lines) arithmetic validation + bounded
    # head/tail spot-checks on open; every accessed record is authenticated on read.
    head_sample = []
    tail_sample = deque(maxlen=_FAI_SPOT_CHECK_COUNT)
    for row in fai:
        parts = row.rstrip("\r\n").split("\t")
        if len(parts) != 5:
            raise ReadStoreIntegrityError("Malformed FASTA index row")
        key, n, seq, bases, width = parts
        try:
            n, seq, bases, width = map(int, (n, seq, bases, width))
        except ValueError as exc:
            raise ReadStoreIntegrityError("Malformed FASTA index row") from exc
        eol_len = width - bases
        if n < 0 or not 0 <= eol_len <= 2 or seq <= start or seq - start < len(key.encode()) + 2:
            raise ReadStoreIntegrityError("Invalid FASTA index entry: " + key)
        if n == 0:
            if bases != 0 or width != 0 or seq > size:
                raise ReadStoreIntegrityError("Invalid FASTA index empty record: " + key)
            end = seq
        else:
            if not 0 < bases <= n:
                raise ReadStoreIntegrityError("Invalid FASTA index line bases: " + key)
            lines, tail = divmod(n - 1, bases)
            if lines > 0 and eol_len == 0:
                raise ReadStoreIntegrityError("Invalid FASTA index line width: " + key)
            body_end = seq + lines * width + tail + 1
            if body_end > size:
                raise ReadStoreIntegrityError("Truncated FASTA record: " + key)
            if body_end == size:
                end = size
            elif eol_len > 0:
                end = body_end + eol_len
                if end > size:
                    raise ReadStoreIntegrityError("Invalid FASTA index record end: " + key)
            else:
                raise ReadStoreIntegrityError("Invalid FASTA index line width: " + key)
        sample_item = (key, n, seq, bases, width, start, end)
        if len(head_sample) < _FAI_SPOT_CHECK_COUNT:
            head_sample.append(sample_item)
        else:
            tail_sample.append(sample_item)
        yield key, n, seq, bases, width, start, end, True
        start = end
    if start != size:
        raise ReadStoreIntegrityError("Incomplete FASTA index")
    _check_fai_sample(f, size, (*head_sample, *tail_sample))


def _check_fai_sample(f, size, sample):
    for key, n, seq, bases, width, rec_start, rec_end in sample:
        f.seek(rec_start)
        actual, _ = _header(f.readline())
        if actual != key or seq != f.tell():
            raise ReadStoreIntegrityError("Invalid FASTA index entry: " + key)
        actual_end = _validate_fai_record_body(f, key, n, seq, bases, width, size)
        if actual_end != rec_end:
            raise ReadStoreIntegrityError("Invalid FASTA index record end: " + key)


def _entries(f, path, fai, directory, *, validate_geometry=None):
    link_stamp = identity(os.lstat(path))
    stamp = identity(os.fstat(f.fileno()))
    if identity(os.stat(path)) != stamp:
        raise ReadStoreIntegrityError("Changed FASTA before index construction")
    size = stamp[2]
    if fai.is_file():
        with fai.open() as index:
            yield from _indexed(f, index, size, full_validate=validate_geometry)
        return
    # Publish only valid standard FAI files; irregular records retain exact spans.
    dest = Path(directory) / (path.name + ".fai")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as out:
        try:
            uniform = True
            for entry in _scan(f):
                uniform &= entry[-1]
                print(*entry[:5], sep="\t", file=out)
                yield (*entry[:3], -1, -1, entry[5], entry[6], entry[7])
            out.close()
            if (
                identity(os.lstat(path)) != link_stamp
                or identity(os.stat(path)) != stamp
                or identity(os.fstat(f.fileno())) != stamp
            ):
                raise ReadStoreIntegrityError("Changed FASTA during index construction")
            if uniform:
                os.replace(out.name, dest)
        finally:
            Path(out.name).unlink(missing_ok=True)


def iter_fasta_range(fasta_path, start_offset, end_offset):
    try:
        link_initial = identity(os.lstat(fasta_path))
    except OSError as exc:
        raise ReadStoreIntegrityError("Missing FASTA during range scan: " + str(fasta_path)) from exc
    with open(fasta_path, "rb") as f:
        initial = identity(os.fstat(f.fileno()))
        if identity(os.lstat(fasta_path)) != link_initial or identity(os.stat(fasta_path)) != initial:
            raise ReadStoreIntegrityError("FASTA changed during range scan")
        if not 0 <= start_offset <= end_offset <= initial[2]:
            raise ReadStoreIntegrityError("Range outside FASTA")
        for offset in {start_offset, end_offset} - {initial[2]}:
            f.seek(max(0, offset - 1))
            if f.read(2 if offset else 1) != (b"\n>" if offset else b">"):
                raise ReadStoreIntegrityError("Range not at record boundary")
        f.seek(start_offset)
        while f.tell() < end_offset:
            key, desc = _header(f.readline())
            chunks = []
            while f.tell() < end_offset and f.peek(1)[:1] != b">":
                line = f.readline()
                if not line:
                    raise ReadStoreIntegrityError("Truncated FASTA")
                raw = _strip_eol(line)
                chunks.append(b"".join(raw.split()))
            yield key, desc, b"".join(chunks).decode("ascii")
        try:
            changed = (
                identity(os.lstat(fasta_path)) != link_initial
                or identity(os.stat(fasta_path)) != initial
                or identity(os.fstat(f.fileno())) != initial
            )
        except OSError as exc:
            raise ReadStoreIntegrityError("FASTA changed during range scan") from exc
        if changed:
            raise ReadStoreIntegrityError("FASTA changed during range scan")


class FaiReadStore(Mapping):
    def __init__(
        self, fasta_path, *, fai_path=None, directory=None, cache_bytes=8 << 20, validate_geometry=None
    ):
        self.path = Path(fasta_path).absolute()
        try:
            self._link_identity = identity(os.lstat(self.path))
            self._file = self.path.open("rb")
        except OSError as exc:
            raise ReadStoreIntegrityError("Unable to open FASTA: " + str(self.path)) from exc
        self._identity = identity(os.fstat(self._file.fileno()))
        self._lock = RLock()
        self._rows = {}
        self._cache = OrderedDict()
        self._used = 0
        self._cap = min(cache_bytes, 64 << 20)
        try:
            self._check()
            for key, n, seq, bases, width, start, end, _ in _entries(
                self._file,
                self.path,
                Path(fai_path or (str(self.path) + ".fai")),
                directory or Path.cwd(),
                validate_geometry=validate_geometry,
            ):
                if key in self._rows:
                    raise ReadStoreIntegrityError("Duplicate FASTA identifier: " + key)
                self._rows[key] = (start, seq, end, n, bases, width)
            self._check()
        except BaseException:
            self.close()
            raise

    def _check(self):
        if self._file.closed:
            raise ReadStoreIntegrityError("Closed store or changed FASTA: " + str(self.path))
        try:
            link_now = identity(os.lstat(self.path))
            path_now = identity(os.stat(self.path))
            fd_now = identity(os.fstat(self._file.fileno()))
        except OSError as exc:
            raise ReadStoreIntegrityError("Closed store or changed FASTA: " + str(self.path)) from exc
        if link_now != self._link_identity or path_now != self._identity or fd_now != self._identity:
            raise ReadStoreIntegrityError("Closed store or changed FASTA: " + str(self.path))

    def record_length(self, key):
        self._check()
        return self._rows[key][3]

    def iter_record_lengths(self):
        """Yield (key, length) after a single integrity check (avoids O(N) stat calls)."""
        self._check()
        for key, row in self._rows.items():
            yield key, row[3]

    def __len__(self):
        self._check()
        return len(self._rows)

    def __iter__(self):
        self._check()
        return iter(self._rows)

    def __contains__(self, key):
        self._check()
        return key in self._rows

    def __getitem__(self, key):
        with self._lock:
            self._check()
            start, seq, end, length, bases_per_line, line_width = self._rows[key]
            if key in self._cache:
                desc, bases = self._cache[key]
                self._cache.move_to_end(key)
            else:
                raw = os.pread(self._file.fileno(), end - start, start)
                if len(raw) != end - start:
                    raise ReadStoreIntegrityError("Corrupt FASTA record: " + key)
                actual, desc = _header(raw[: seq - start])
                if actual != key:
                    raise ReadStoreIntegrityError("Corrupt FASTA record: " + key)
                seq_raw = raw[seq - start :]
                if bases_per_line >= 0:
                    bases = _validate_fai_bytes(
                        seq_raw, key, length, bases_per_line, line_width, is_eof=(end == self._identity[2])
                    )
                else:
                    if b"\r" in seq_raw.replace(b"\r\n", b""):
                        raise ReadStoreIntegrityError("Bare carriage return in FASTA: " + key)
                    bases = b"".join(seq_raw.split())
                    if len(bases) != length or b">" in bases:
                        raise ReadStoreIntegrityError("Corrupt FASTA record: " + key)
                self._check()
                cost = len(bases) + len(desc) * 4 + 256
                if cost <= self._cap:
                    while self._used + cost > self._cap:
                        _, (d, b) = self._cache.popitem(last=False)
                        self._used -= len(b) + len(d) * 4 + 256
                    self._cache[key] = desc, bases
                    self._used += cost
            return SeqRecord(Seq(bases), id=key, name=key, description=desc)

    def close(self):
        with self._lock:
            self._file.close()
            self._cache.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def plan_fai_ranges(fasta_path, *, fai_path=None, num_ranges=None, records_per_range=None, directory=None):
    if records_per_range is not None and records_per_range < 1 or num_ranges is not None and num_ranges < 1:
        raise ValueError("Expected positive range size/count")
    with FaiReadStore(fasta_path, fai_path=fai_path, directory=directory) as store:
        count = len(store)
        step = records_per_range or max(1, (count + (num_ranges or 1) - 1) // (num_ranges or 1))
        result = []
        for i, row in enumerate(store._rows.values()):
            lo, hi = row[0], row[2]
            if i % step == 0:
                start = lo
            if (i + 1) % step == 0 or i + 1 == count:
                result.append((len(result), start, hi, i % step + 1))
        return result


class ChangedReadIndex(ReadStoreIntegrityError):
    """The selected index no longer points at the input seen during setup."""


class LazyReadIndex:
    """One end-local handle shared by shallow round copies; never share a file cursor across ends."""
    def __init__(self, path, directory):
        self.path = Path(path)
        self.directory = directory
        self._files = [self.path]
        fai = Path(str(self.path) + ".fai")
        if self.path.suffix != '.idx' and fai.is_file():
            self._files.append(fai)
        self._stamp = self._identity()
        self._store = None
        self._pid = None

    def _identity(self):
        try:
            return [(identity(p.lstat()), identity(p.stat())) for p in self._files]
        except OSError as exc:
            raise ChangedReadIndex("Unavailable input: " + str(self.path)) from exc

    def get(self):
        pid = os.getpid()
        if self._store is not None and self._pid != pid:
            self._store = None
        if self._store is None:
            if self._identity() != self._stamp:
                raise ChangedReadIndex("Changed input before index open: " + str(self.path))
            store = (SeqIO.index_db(str(self.path)) if self.path.suffix == '.idx'
                     else FaiReadStore(self.path, directory=self.directory))
            try:
                if self._identity() != self._stamp:
                    raise ChangedReadIndex("Changed input during index open: " + str(self.path))
            except BaseException:
                store.close()
                raise
            self._store = store
            self._pid = pid
        return self._store

    def close(self):
        if self._store is not None:
            if self._pid == os.getpid():
                self._store.close()
            self._store = None
            self._pid = None


def open_store(path, directory, kind, *, legacy_path=None):
    idx = Path(directory) / (kind + "_reads.idx")
    if not idx.exists() and legacy_path and Path(legacy_path).is_file():
        idx = Path(legacy_path)
    if idx.is_file() or os.environ.get("DEGAP_LEGACY_INDEX_DB") == "1":
        return SeqIO.index_db(str(idx), [str(path)], "fasta")
    prepared = Path(directory).absolute() / "processed_reads"
    index_dir = (
        prepared if Path(path).absolute().parent == prepared and not prepared.is_symlink() else directory
    )
    return FaiReadStore(path, directory=index_dir)


def seed_length_for_max(max_len):
    if max_len <= 0:
        return 1
    a = 10 ** int(math.log(max_len, 10))
    return int(a * (max_len / a + 1))


def _stream_fasta_stats(fasta_path):
    """Exact O(1)-RAM, zero-temp-file streaming FASTA summary."""
    path = Path(fasta_path).absolute()
    try:
        link_stamp = identity(os.lstat(path))
        stream = path.open("rb")
    except OSError as exc:
        raise ReadStoreIntegrityError("Unable to open FASTA: " + str(path)) from exc
    with stream as f:
        stamp = identity(os.fstat(f.fileno()))
        if identity(os.stat(path)) != stamp:
            raise ReadStoreIntegrityError("Changed FASTA before stats scan: " + str(path))
        count = total = max_len = 0
        min_len = None
        for _, length, *_ in _scan(f):
            count += 1
            total += length
            if length > max_len:
                max_len = length
            if min_len is None or length < min_len:
                min_len = length
        try:
            changed = (
                identity(os.lstat(path)) != link_stamp
                or identity(os.stat(path)) != stamp
                or identity(os.fstat(f.fileno())) != stamp
            )
        except OSError as exc:
            raise ReadStoreIntegrityError("Changed FASTA during stats scan: " + str(path)) from exc
        if changed:
            raise ReadStoreIntegrityError("Changed FASTA during stats scan: " + str(path))
    return {
        "Number": count,
        "TolalLenth": total,
        "MinLength": 0 if min_len is None else min_len,
        "MeanLength": (total / count) if count else 0.0,
        "MaxLength": max_len,
        "SeedLength": seed_length_for_max(max_len),
    }


def fasta_stats(fasta_path, *, directory=None, prior_stats=None):
    """Summarize an indexed parent or stream once. Pass prior_stats ({} if
    missing) when a mismatch will publish a new stats file and seed length.
    """
    path = Path(fasta_path).absolute()
    candidates = [Path(str(path) + ".fai")]
    if directory is not None:
        candidates.append(Path(directory) / (path.name + ".fai"))
    fai_path = next((c for c in candidates if c.is_file() and c.stat().st_size > 0), None)
    if fai_path is not None:
        # Keep duplicate detection and the same geometry checks, but no random
        # access row dictionary (six extra integers per read) just to sum lengths.
        link = identity(path.lstat())
        with path.open("rb") as stream, fai_path.open() as index:
            stamp = identity(os.fstat(stream.fileno()))
            index_stamp = identity(os.fstat(index.fileno()))
            keys = set()
            total = 0
            shortest = longest = None
            canonical = True
            for row in _indexed(stream, index, stamp[2]):
                key, length, seq, bases, width, start, _, _ = row
                if key in keys:
                    raise ReadStoreIntegrityError("Duplicate FASTA identifier: " + key)
                keys.add(key)
                total += length
                if longest is None or length > longest[1]:
                    longest = row
                if shortest is None or length < shortest[1]:
                    shortest = row
                # In normalized FASTA, no omitted record or sequence bytes
                # can be hidden inside an arbitrarily long header span.
                if canonical and (seq - start != len(key.encode()) + 2 or bases != length or width != length + 1):
                    canonical = False
            count = len(keys)
            del keys
            max_len = longest[1] if longest else 0
            summary = {
                "Number": count,
                "TolalLenth": total,
                "MinLength": shortest[1] if shortest else 0,
                "MeanLength": (total / count) if count else 0.0,
                "MaxLength": max_len,
                "SeedLength": seed_length_for_max(max_len),
            }
            if (stamp[2] > _FULL_FAI_VALIDATE_MAX_BYTES and prior_stats is not None
                    and not stats_match_parent(prior_stats, summary)):
                from FamilyTools import strict_hashing
                if not canonical or index_stamp[3] < stamp[3] or strict_hashing():
                    # Unusual wrapping, descriptions or stale/untrusted indexes:
                    # retain an independent check rather than publish a bad seed.
                    if _stream_fasta_stats(path) != summary:
                        raise ReadStoreIntegrityError("FASTA index statistics mismatch full parent library")
                else:
                    # Large indexes normally only check the first/last records.
                    # Also authenticate the extrema used for cold publication.
                    _check_fai_sample(stream, stamp[2], (shortest[:7], longest[:7]))
            if (link != identity(path.lstat()) or stamp != identity(path.stat())
                    or stamp != identity(os.fstat(stream.fileno())) or index_stamp != identity(fai_path.stat())
                    or index_stamp != identity(os.fstat(index.fileno()))):
                raise ReadStoreIntegrityError("Changed parent or index during stats scan: " + str(path))
        return summary
    return _stream_fasta_stats(path)


def write_parent_stats(path, expected, *, standalone=False):
    """Serialize the two historical seqkit -T consumers, including their spelling.

    seqkit rounds the nonnegative mean to tenths (half up); the standalone
    writer then truncates that *rounded* value, not the raw quotient.
    """
    mean = math.floor(expected["MeanLength"] * 10 + 0.5) / 10
    stats = dict(expected, MeanLength=mean)
    if standalone:
        stats = {key: stats[key] for key in ("Number", "TolalLenth", "MaxLength", "MeanLength", "SeedLength")}
        stats["MeanLength"] = int(mean)
    with open(path, "w") as out:
        for key, value in stats.items():
            out.write(f"{key}\t{value}\n")
    return stats


def read_stats_file(stats_file):
    stats = {}
    with open(stats_file, "r") as handle:
        for line in handle:
            parts = line.strip().split("\t")
            if len(parts) != 2:
                continue
            key, value = parts
            try:
                stats[key] = float(value) if "." in value else int(value)
            except ValueError:
                stats[key] = value
    return stats


def stats_match_parent(stats, expected):
    if not isinstance(stats, dict) or not stats:
        return False
    try:
        num = int(stats["Number"])
        tot = int(stats.get("TolalLenth", stats.get("TotalLength")))
        max_len = int(stats["MaxLength"])
        seed_len = int(float(stats["SeedLength"]))
    except (KeyError, TypeError, ValueError):
        return False
    return (
        num == expected["Number"]
        and tot == expected["TolalLenth"]
        and max_len == expected["MaxLength"]
        and seed_len == expected["SeedLength"]
    )


def shared_read_paths(root, options):
    """Enumerate known read inputs, never following arbitrary paths from a receipt.

    Receipt checks still run in each consumer (including the full parent and
    baseline checks for native subtraction). Only content_hash is accelerated.
    """
    from GapFillDefaults import enabled, use_kmers
    root = Path(root)
    for kind in ("hifi", "ont"):
        parent = root / "processed_reads" / (kind + "_reads.fa")
        if not parent.is_file():
            continue
        yield parent
        subtraction = root / "read-subtraction" / kind
        if (subtraction / "read-subtraction.json").is_file():
            yield subtraction / "subtracted_ids.txt.gz"
            yield subtraction / "terminal_safe_ids.txt.gz"
        residual = subtraction / ("filtered_" + kind + ".fa")
        pool = residual if residual.is_file() else parent
        if pool != parent:
            yield pool
            yield Path(str(pool) + ".fai")
        policy = use_kmers(options, pool)
        if pool.stat().st_size and enabled(policy, kind):
            yield from (root / (kind + "_reads_part")).glob("*.fa*")


def working_fasta(root, platform):
    """DEGAP's prepared path, or the explicitly produced residual pool."""
    root = Path(root)
    parent = root / "processed_reads" / (platform + "_reads.fa")
    directory = root / "read-subtraction" / platform
    if directory.exists():
        import json
        from ReadSubtraction import verify

        receipt = json.loads((directory / "read-subtraction.json").read_text())
        return Path(verify(receipt, platform=platform, parent=parent))
    return parent
