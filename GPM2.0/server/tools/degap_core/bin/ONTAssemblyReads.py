"""Recover genuine ONT qualities with O(1) random-access indexed lookup.

Small inputs (<= FULL_INDEX_MAX_BYTES) keep a full compressed SQLite lookup.
Large uncompressed FASTQ inputs build a one-time byte-offset SQLite index and
seek directly to selected reads in O(K) time.
Large compressed FASTQ (.gz/.bgz) inputs build a one-time chunked-zlib random-
access quality sidecar (optionally subsetted to working_fasta, e.g. CGAT's
pre-subtracted filtered_ont.fa) and seek directly to compressed blocks in O(K)
time, with per-block SHA-256 authentication and defensive streaming fallback for
any read outside a subsetted index.
No made-up qualities or ID-only joins.
"""
import contextlib
import errno
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import zlib

from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqIO.QualityIO import FastqGeneralIterator

from ExtensionFamilies import atomic_json, fingerprint
from FamilyTools import (
    content_hash as true_content_hash,
    drop_file_cache,
    file_stat_identity,
    read_digest as content_hash,
)

# Below this total source byte size, build a full SQLite index once (fast and
# convenient for small datasets/tests). Above it, use O(1) random-access index.
FULL_INDEX_MAX_BYTES = 64 * 1024 * 1024
QBLOCK_RECORDS = 128
QBLOCK_MAX_RAW_BYTES = 4 * 1024 * 1024
_QBLOCK_MAGIC = b"DEGAPQBLK\x00\x00\x00\x00\x00\x00\x01"
_SQL_IN_BATCH = 500
_SQL_INSERT_BATCH = 50_000
_PLAIN_KEEP_MEM_LIMIT = 50_000
_BAD_QUAL_BYTES = re.compile(rb"[^\x21-\x7e]")
_BAD_QUAL_STR = re.compile(r"[^\x21-\x7e]")


def _strict_verify():
    return os.environ.get("CGAT_STRICT_VERIFY") == "1"


def _canonical_positive_int(text):
    if not text or not text.isascii() or not text.isdigit() or text[0] == "0":
        return None
    return int(text)


def _canonical_positive_int_bytes(raw):
    if not raw or not raw.isascii() or not raw.isdigit() or raw[0] == 48:
        return None
    return int(raw)


def source_contract(sources):
    if isinstance(sources, (str, Path)):
        sources = [sources]
    out = []
    for p in (sources or []):
        resolved = Path(p).resolve()
        out.append({
            "path": str(resolved),
            "sha256": content_hash(resolved),
            "stat": file_stat_identity(resolved),
        })
    return out


def _verify_sources(contract, label="Original ONT FASTQ changed"):
    for source in contract:
        path = source["path"]
        if content_hash(path) != source["sha256"]:
            raise ValueError(f"{label}: {path}")
        if "stat" in source and file_stat_identity(path) != source["stat"]:
            raise ValueError(f"{label}: {path}")


def original_ont(base):
    info = dict(getattr(base, "original_reads_info", None) or {})
    info.update(getattr(base, "reads_info", None) or {})
    return info.get("original_ont")


def working_ont(base):
    info = dict(getattr(base, "original_reads_info", None) or {})
    info.update(getattr(base, "reads_info", None) or {})
    path = info.get("working_ont")
    if path and Path(path).is_file():
        return str(Path(path).resolve())
    return None


def resolve_quality_cache_dir(base=None, default_out=None):
    """Resolve ONT quality cache directory in precedence order:
    explicit base.ont_quality_cache -> DEGAP_ONT_QUALITY_CACHE env var -> <out>/ont-quality-cache.
    Refuses symlinked cache directories before resolving.
    """
    explicit = getattr(base, "ont_quality_cache", None) if base is not None else None
    if explicit:
        raw = Path(explicit)
        if raw.is_symlink():
            raise ValueError("Refusing symlinked ONT quality cache directory: " + str(raw))
        return raw.resolve()
    env_dir = (os.environ.get("DEGAP_ONT_QUALITY_CACHE") or "").strip()
    if env_dir:
        raw = Path(env_dir)
        if raw.is_symlink():
            raise ValueError("Refusing symlinked ONT quality cache directory: " + str(raw))
        return raw.resolve()
    out_dir = getattr(base, "out", None) if base is not None else None
    if not out_dir:
        out_dir = default_out
    if not out_dir:
        raise ValueError("Cannot resolve ONT quality cache directory without base.out or DEGAP_ONT_QUALITY_CACHE")
    raw_out = Path(out_dir)
    if raw_out.is_symlink():
        raise ValueError("Refusing symlinked ONT quality cache directory: " + str(raw_out))
    candidate = raw_out.resolve() / "ont-quality-cache"
    if candidate.is_symlink():
        raise ValueError("Refusing symlinked ONT quality cache directory: " + str(candidate))
    return candidate


@contextlib.contextmanager
def _open_cache_dir(directory):
    """Ensure cache directory exists, refuse symlinks, and yield (resolved_path, dir_fd)."""
    raw = Path(directory)
    if raw.is_symlink():
        raise ValueError("Refusing symlinked ONT quality cache directory: " + str(raw))
    if not raw.exists():
        if raw.parent.is_symlink():
            raise ValueError("Refusing symlinked ONT quality cache parent directory: " + str(raw.parent))
        raw.mkdir(parents=True, exist_ok=True)
    if raw.is_symlink():
        raise ValueError("Refusing symlinked ONT quality cache directory: " + str(raw))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        dir_fd = os.open(raw, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Refusing symlinked or non-directory ONT quality cache: " + str(raw)) from exc
        raise
    try:
        yield raw.resolve(), dir_fd
    finally:
        os.close(dir_fd)


@contextlib.contextmanager
def _open_lock_nofollow(dir_fd, name):
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("Refusing symlinked ONT quality cache lock: " + name) from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ValueError("Refusing non-regular ONT quality cache lock: " + name)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with os.fdopen(fd, "r+") as lock_file:
        yield lock_file


def _exists_regular_nofollow(dir_fd, name):
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("ONT quality cache changed: " + name)
    return True


def _read_json_nofollow(dir_fd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("ONT quality cache changed: " + name)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            return json.load(stream)
    except (OSError, ValueError) as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    finally:
        if fd >= 0:
            os.close(fd)


@contextlib.contextmanager
def _open_ro_nofollow(dir_fd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ValueError("ONT quality cache changed: " + name)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with os.fdopen(fd, "rb") as stream:
        yield stream


def _connect_sqlite_ro_nofollow(dir_fd, directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("ONT quality cache changed: " + name) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("ONT quality cache changed: " + name)
        path = directory / name
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise ValueError("ONT quality cache changed: " + str(path))
    finally:
        os.close(fd)
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _prepare_staging_dir(directory, identity):
    """Create a clean identity-specific staging dir under LOCK_EX, reclaiming only prior crashes of this identity."""
    staging = directory / f".staging-{identity}"
    if staging.is_symlink():
        raise ValueError("Refusing symlinked ONT staging directory: " + str(staging))
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o700)
    return staging


def _atomic_json_via_staging(staging, target, payload):
    tmp_receipt = staging / "receipt.json"
    with open(tmp_receipt, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp_receipt, target)


def _total_source_bytes(contract):
    return sum(Path(source["path"]).stat().st_size for source in contract)


def _is_compressed_path(path):
    return str(path).lower().endswith((".gz", ".bgz"))


@contextlib.contextmanager
def _open_fastq_binary(path):
    """Stream raw FASTQ bytes using multi-threaded pigz when available."""
    path_str = str(path)
    if _is_compressed_path(path_str):
        pigz = shutil.which("pigz")
        gzip_bin = shutil.which("gzip")
        cmd = None
        if pigz:
            threads = str(max(1, min(8, os.cpu_count() or 1)))
            cmd = [pigz, "-dc", "-p", threads, path_str]
        elif gzip_bin:
            cmd = [gzip_bin, "-dc", path_str]
        if cmd is not None:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=4 * 1024 * 1024)
            early_stop = [False]
            exc_raised = False
            try:
                yield proc.stdout, early_stop
            except BaseException:
                exc_raised = True
                raise
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
                if (early_stop[0] or exc_raised) and proc.poll() is None:
                    proc.terminate()
                stderr = b""
                try:
                    stderr = proc.stderr.read()
                    proc.stderr.close()
                except OSError:
                    pass
                code = proc.wait()
                if not early_stop[0] and not exc_raised and code != 0:
                    detail = stderr.decode("utf-8", errors="replace").strip()
                    raise ValueError(f"Failed to decompress ONT FASTQ {path_str}: {detail or f'exit {code}'}")
            return
        with gzip.open(path_str, "rb") as stream:
            yield stream, [False]
    else:
        with open(path_str, "rb", buffering=4 * 1024 * 1024) as stream:
            yield stream, [False]


def _validate_fastq_record_bytes(header, seq, plus, qual, path):
    if not header.startswith(b"@") or not plus.startswith(b"+") or not seq or len(seq) != len(qual) or _BAD_QUAL_BYTES.search(qual):
        raise ValueError("ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): " + str(path))


def _parse_fai_line(line):
    parts = line.rstrip(b"\r\n").split(b"\t")
    if len(parts) != 5 or not parts[0]:
        return None
    try:
        seq_len = int(parts[1])
        offset = int(parts[2])
        linebases = int(parts[3])
        linewidth = int(parts[4])
    except ValueError:
        return None
    if seq_len <= 0 or offset <= 0 or linebases <= 0 or linewidth < linebases:
        return None
    nl_len = linewidth - linebases
    if nl_len not in (1, 2):
        return None
    return parts[0], seq_len, offset, linebases, linewidth


def _fai_record_header_matches(wf_stream, name, offset):
    if offset <= len(name) + 1:
        return False
    probe_start = max(0, offset - len(name) - 1024)
    wf_stream.seek(probe_start)
    chunk = wf_stream.read(offset - probe_start)
    gt = chunk.rfind(b">")
    if gt < 0:
        return False
    header_line = chunk[gt + 1 :].splitlines()[0] if chunk[gt + 1 :] else b""
    tokens = header_line.split(None, 1)
    return bool(tokens) and tokens[0] == name


def _validated_fai_path(wf):
    """Return sibling .fai path only if fresh, well-formed, and spot-checked against working_fasta EOF."""
    wf_stat = wf.stat()
    if wf_stat.st_size <= 0:
        return None
    fai = Path(str(wf) + ".fai")
    if fai.is_symlink() or not fai.is_file():
        return None
    fai_stat = fai.stat()
    if fai_stat.st_size <= 0 or fai_stat.st_mtime_ns < wf_stat.st_mtime_ns:
        return None
    try:
        with fai.open("rb") as f_stream:
            first_line = f_stream.readline()
            first = _parse_fai_line(first_line)
            if first is None:
                return None
            tail_start = max(0, fai_stat.st_size - 8192)
            f_stream.seek(tail_start)
            tail_lines = [ln for ln in f_stream.read().splitlines() if ln]
            if not tail_lines:
                return None
            last = _parse_fai_line(tail_lines[-1])
            if last is None:
                return None
        last_name, seq_len, offset, linebases, linewidth = last
        nl_len = linewidth - linebases
        full_lines, rem = divmod(seq_len, linebases)
        expected_with_nl = offset + full_lines * linewidth + (rem + nl_len if rem else 0)
        expected_no_nl = offset + full_lines * linewidth + rem
        if wf_stat.st_size not in (expected_with_nl, expected_no_nl):
            return None
        with wf.open("rb") as wf_stream:
            if not _fai_record_header_matches(wf_stream, first[0], first[2]):
                return None
            if not _fai_record_header_matches(wf_stream, last_name, offset):
                return None
        return fai
    except OSError:
        return None


def _iter_working_fasta_ids(wf):
    """Yield retained read ID bytes from working_fasta (preferring validated sibling .fai)."""
    wf = Path(wf).resolve()
    if wf.stat().st_size == 0:
        return
    fai = _validated_fai_path(wf)
    if fai is not None:
        valid_fai = True
        with fai.open("rb", buffering=4 * 1024 * 1024) as stream:
            for line in stream:
                tab = line.find(b"\t")
                if tab <= 0:
                    valid_fai = False
                    break
                yield line[:tab]
        if valid_fai:
            return
    with wf.open("rb", buffering=4 * 1024 * 1024) as stream:
        for line in stream:
            if line.startswith(b">"):
                rest = line[1:].strip()
                if rest:
                    yield rest.split(None, 1)[0]
    drop_file_cache(wf)


class _WorkingFastaFilter:
    """Memory-bounded working_fasta membership filter (bytearray bitsets for prefixed, disk SQLite spill for plain)."""

    def __init__(self, working_fasta_path, contract, staging_dir):
        self.bitsets = {}
        self.max_ordinals = {}
        self._plain_mem = None
        self._plain_db = None
        self._plain_conn = None

        prefixed_tags = []
        has_plain = False
        for input_index, source in enumerate(contract, 1):
            prefix = source.get("id_prefix")
            if prefix is not None:
                tag_bytes = f"{prefix}_{input_index}_".encode("utf-8")
                prefixed_tags.append((input_index, tag_bytes, len(tag_bytes)))
                self.bitsets[input_index] = bytearray()
                self.max_ordinals[input_index] = 0
            else:
                has_plain = True

        plain_batch = []
        if has_plain:
            self._plain_mem = set()

        for rid_b in _iter_working_fasta_ids(working_fasta_path):
            matched_prefixed = False
            for input_index, tag_bytes, tag_len in prefixed_tags:
                if rid_b.startswith(tag_bytes):
                    ord_idx = _canonical_positive_int_bytes(rid_b[tag_len:])
                    if ord_idx is not None:
                        bs = self.bitsets[input_index]
                        byte_idx = ord_idx >> 3
                        if byte_idx >= len(bs):
                            bs.extend(b"\x00" * (byte_idx - len(bs) + 1))
                        bs[byte_idx] |= (1 << (ord_idx & 7))
                        if ord_idx > self.max_ordinals[input_index]:
                            self.max_ordinals[input_index] = ord_idx
                        matched_prefixed = True
                        break
            if has_plain and not matched_prefixed:
                if self._plain_mem is not None:
                    self._plain_mem.add(rid_b)
                    if len(self._plain_mem) > _PLAIN_KEEP_MEM_LIMIT:
                        self._spill_plain_to_disk(staging_dir)
                else:
                    plain_batch.append((rid_b.decode("utf-8", errors="surrogateescape"),))
                    if len(plain_batch) >= _SQL_INSERT_BATCH:
                        self._plain_conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", plain_batch)
                        plain_batch.clear()

        if self._plain_conn is not None:
            if plain_batch:
                self._plain_conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", plain_batch)
                plain_batch.clear()
            self._plain_conn.commit()

    def _spill_plain_to_disk(self, staging_dir):
        self._plain_db = staging_dir / "keep_ids.sqlite"
        conn = sqlite3.connect(self._plain_db)
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = FILE")
        conn.execute("PRAGMA cache_size = -16384")
        conn.execute("CREATE TABLE keep_ids (id TEXT PRIMARY KEY)")
        batch = []
        for item in self._plain_mem:
            batch.append((item.decode("utf-8", errors="surrogateescape"),))
            if len(batch) >= _SQL_INSERT_BATCH:
                conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", batch)
                batch.clear()
        if batch:
            conn.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", batch)
            batch.clear()
        conn.commit()
        self._plain_mem.clear()
        self._plain_mem = None
        self._plain_conn = conn

    def has_ordinal(self, input_index, rec_idx):
        max_ord = self.max_ordinals.get(input_index, 0)
        if rec_idx > max_ord or rec_idx <= 0:
            return False
        bs = self.bitsets[input_index]
        return bool(bs[rec_idx >> 3] & (1 << (rec_idx & 7)))

    def max_ordinal(self, input_index):
        return self.max_ordinals.get(input_index, 0)

    def has_plain(self, rid_b):
        if self._plain_mem is not None:
            return rid_b in self._plain_mem
        if self._plain_conn is not None:
            key = rid_b.decode("utf-8", errors="surrogateescape")
            return self._plain_conn.execute("SELECT 1 FROM keep_ids WHERE id = ?", (key,)).fetchone() is not None
        return False

    def close(self):
        self.bitsets.clear()
        self.max_ordinals.clear()
        if self._plain_mem is not None:
            self._plain_mem.clear()
            self._plain_mem = None
        if self._plain_conn is not None:
            try:
                self._plain_conn.close()
            finally:
                self._plain_conn = None
        if self._plain_db is not None and self._plain_db.exists():
            try:
                self._plain_db.unlink()
            except OSError:
                pass
            self._plain_db = None


def _quality_index(contract, directory):
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        source_stats = [file_stat_identity(s["path"]) for s in contract]
        identity = fingerprint({"schema": 1, "sources": contract, "source_stats": source_stats})
        db_name = identity + ".sqlite"
        receipt_name = identity + ".json"
        lock_name = identity + ".lock"
        database = cache_dir / db_name
        receipt = cache_dir / receipt_name
        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _verify_sources(contract)
            if _exists_regular_nofollow(dir_fd, receipt_name):
                saved = _read_json_nofollow(dir_fd, receipt_name)
                if (
                    saved.get("sources") != contract
                    or saved.get("source_stats") != source_stats
                    or not _exists_regular_nofollow(dir_fd, db_name)
                    or saved.get("sha256") != content_hash(database)
                ):
                    raise ValueError("ONT quality cache changed: " + str(database))
                return database
            staging = _prepare_staging_dir(cache_dir, identity)
            temporary = staging / "qualities.sqlite"
            try:
                connection = sqlite3.connect(temporary)
                try:
                    connection.execute("CREATE TABLE reads (id TEXT PRIMARY KEY, record BLOB NOT NULL)")
                    count = 0
                    for input_index, source in enumerate(contract, 1):
                        path = source["path"]
                        opener = gzip.open if _is_compressed_path(path) else open
                        with opener(path, "rt") as stream:
                            try:
                                for index, (title, sequence, quality) in enumerate(FastqGeneralIterator(stream), 1):
                                    if not sequence or _BAD_QUAL_STR.search(quality):
                                        raise ValueError("Invalid ONT sequence or Phred+33 quality: " + title)
                                    read_id = (
                                        f"{source['id_prefix']}_{input_index}_{index}"
                                        if "id_prefix" in source
                                        else title.split()[0]
                                    )
                                    payload = zlib.compress((sequence + "\n" + quality).encode("ascii"))
                                    try:
                                        connection.execute("INSERT INTO reads VALUES (?, ?)", (read_id, payload))
                                    except sqlite3.IntegrityError as error:
                                        raise ValueError("Duplicate ONT read ID across original inputs: " + read_id) from error
                                    count += 1
                            except ValueError as error:
                                raise ValueError("ONT-only assembly requires valid original FASTQ with genuine "
                                                 "qualities (not FASTA): " + path + ": " + str(error)) from error
                        if content_hash(path) != source["sha256"] or file_stat_identity(path) != source_stats[input_index - 1]:
                            raise ValueError("Original ONT FASTQ changed while indexing: " + path)
                    if not count:
                        raise ValueError("Original ONT FASTQ is empty")
                    connection.commit()
                finally:
                    connection.close()
                os.replace(temporary, database)
                _atomic_json_via_staging(
                    staging,
                    receipt,
                    {
                        "sources": contract,
                        "source_stats": source_stats,
                        "sha256": content_hash(database),
                        "reads": count,
                    },
                )
            finally:
                if staging.exists() and not staging.is_symlink():
                    shutil.rmtree(staging, ignore_errors=True)
    return database


def _build_offset_index(contract, source_stats, directory, identity, database, receipt):
    """One-time linear binary pass recording read_id -> (source_idx, byte_offset) for uncompressed FASTQ."""
    staging = _prepare_staging_dir(directory, identity)
    temporary = staging / "offset.sqlite"
    try:
        connection = sqlite3.connect(temporary)
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            connection.execute("PRAGMA temp_store = FILE")
            connection.execute("PRAGMA cache_size = -16384")
            connection.execute(
                "CREATE TABLE offsets (id TEXT NOT NULL, source_idx INTEGER NOT NULL, byte_offset INTEGER NOT NULL)"
            )
            count = 0
            batch = []
            source_content_shas = []
            for source_idx, source in enumerate(contract):
                input_index = source_idx + 1
                path = source["path"]
                prefix = source.get("id_prefix")
                rec_idx = 0
                byte_offset = 0
                src_hasher = hashlib.sha256()
                with open(path, "rb", buffering=4 * 1024 * 1024) as stream:
                    readline = stream.readline
                    while True:
                        rec_offset = byte_offset
                        header = readline()
                        if not header:
                            break
                        seq_line = readline()
                        plus = readline()
                        qual_line = readline()
                        if not (seq_line and plus and qual_line):
                            raise ValueError(
                                "ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): "
                                + path
                            )
                        src_hasher.update(header)
                        src_hasher.update(seq_line)
                        src_hasher.update(plus)
                        src_hasher.update(qual_line)
                        seq = seq_line.rstrip(b"\r\n")
                        qual = qual_line.rstrip(b"\r\n")
                        _validate_fastq_record_bytes(header, seq, plus, qual, path)
                        rec_idx += 1
                        if prefix is not None:
                            read_id = f"{prefix}_{input_index}_{rec_idx}"
                        else:
                            parts = header[1:].split(None, 1)
                            if not parts or not parts[0]:
                                raise ValueError(
                                    "ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): "
                                    + path
                                )
                            read_id = parts[0].decode("utf-8")
                        batch.append((read_id, source_idx, rec_offset))
                        if len(batch) >= _SQL_INSERT_BATCH:
                            connection.executemany("INSERT INTO offsets VALUES (?, ?, ?)", batch)
                            batch.clear()
                        byte_offset += len(header) + len(seq_line) + len(plus) + len(qual_line)
                count += rec_idx
                source_content_shas.append(src_hasher.hexdigest())
                drop_file_cache(path)
                if content_hash(path) != source["sha256"] or file_stat_identity(path) != source_stats[source_idx]:
                    raise ValueError("Original ONT FASTQ changed while indexing: " + path)
            if batch:
                connection.executemany("INSERT INTO offsets VALUES (?, ?, ?)", batch)
                batch.clear()
            if not count:
                raise ValueError("Original ONT FASTQ is empty")
            try:
                connection.execute("CREATE UNIQUE INDEX idx_offsets_id ON offsets(id)")
            except sqlite3.IntegrityError as error:
                raise ValueError("Duplicate ONT read ID across original inputs") from error
            connection.commit()
        finally:
            connection.close()
        db_sha256 = true_content_hash(temporary)
        os.replace(temporary, database)
        db_stat = file_stat_identity(database)
        _atomic_json_via_staging(
            staging,
            receipt,
            {
                "schema": 4,
                "mode": "offset",
                "sources": contract,
                "source_stats": source_stats,
                "source_content_sha256": source_content_shas,
                "db_sha256": db_sha256,
                "db_stat": db_stat,
                "reads": count,
            },
        )
    finally:
        if staging.exists() and not staging.is_symlink():
            shutil.rmtree(staging, ignore_errors=True)


def _offset_index_lookup(selected_ids, contract, directory):
    """O(K) direct-seek lookup for uncompressed FASTQ sources."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    strict = _strict_verify()
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        source_stats = [file_stat_identity(s["path"]) for s in contract]
        identity = fingerprint({"schema": 4, "mode": "offset", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".offset.sqlite"
        receipt_name = identity + ".offset.json"
        lock_name = identity + ".offset.lock"
        database = cache_dir / db_name
        receipt = cache_dir / receipt_name

        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _verify_sources(contract)
            if not _exists_regular_nofollow(dir_fd, receipt_name):
                fcntl.flock(lock, fcntl.LOCK_UN)
                fcntl.flock(lock, fcntl.LOCK_EX)
                _verify_sources(contract)
                if not _exists_regular_nofollow(dir_fd, receipt_name):
                    _build_offset_index(contract, source_stats, cache_dir, identity, database, receipt)
            saved = _read_json_nofollow(dir_fd, receipt_name)
            if (
                saved.get("schema") != 4
                or saved.get("mode") != "offset"
                or saved.get("sources") != contract
                or saved.get("source_stats") != source_stats
                or not _exists_regular_nofollow(dir_fd, db_name)
                or saved.get("db_stat") != file_stat_identity(database)
            ):
                raise ValueError("ONT quality cache changed: " + str(database))
            if strict:
                if saved.get("db_sha256") != true_content_hash(database):
                    raise ValueError("ONT quality cache changed: " + str(database))
                src_shas = saved.get("source_content_sha256")
                if not isinstance(src_shas, list) or len(src_shas) != len(contract):
                    raise ValueError("ONT quality cache changed: " + str(database))
                for idx, source in enumerate(contract):
                    if true_content_hash(source["path"]) != src_shas[idx]:
                        raise ValueError("Original ONT FASTQ changed: " + source["path"])

            by_source = {}
            found_ids = set()
            connection = _connect_sqlite_ro_nofollow(dir_fd, cache_dir, db_name)
            try:
                unique_ids = list(dict.fromkeys(selected_ids))
                for i in range(0, len(unique_ids), _SQL_IN_BATCH):
                    chunk = unique_ids[i : i + _SQL_IN_BATCH]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = connection.execute(
                        f"SELECT id, source_idx, byte_offset FROM offsets WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for rid, source_idx, byte_offset in rows:
                        found_ids.add(rid)
                        by_source.setdefault(source_idx, []).append((byte_offset, rid))
            except sqlite3.DatabaseError as error:
                raise ValueError("ONT quality cache changed: " + str(database)) from error
            finally:
                connection.close()

            for rid in selected_ids:
                if rid not in found_ids:
                    raise ValueError("Selected ONT read missing from original FASTQ: " + rid)

            resolved = {}
            for source_idx, entries in by_source.items():
                if not (0 <= source_idx < len(contract)):
                    raise ValueError("ONT quality cache changed: " + str(database))
                source = contract[source_idx]
                path = source["path"]
                has_prefix = "id_prefix" in source
                entries.sort(key=lambda item: item[0])
                with open(path, "rb") as stream:
                    for byte_offset, rid in entries:
                        if byte_offset < 0:
                            raise ValueError("ONT quality cache changed: " + str(database))
                        stream.seek(byte_offset)
                        header = stream.readline()
                        seq_line = stream.readline()
                        plus = stream.readline()
                        qual_line = stream.readline()
                        if not (header and seq_line and plus and qual_line):
                            raise ValueError("ONT quality cache changed: " + str(database))
                        seq = seq_line.rstrip(b"\r\n")
                        qual = qual_line.rstrip(b"\r\n")
                        _validate_fastq_record_bytes(header, seq, plus, qual, path)
                        if not has_prefix:
                            parts = header[1:].split(None, 1)
                            if not parts or parts[0].decode("utf-8") != rid:
                                raise ValueError("ONT quality cache changed: " + str(database))
                        resolved[rid] = (seq.decode("ascii"), qual.decode("ascii"))
    return resolved


def _build_qblocks_sidecar(
    contract,
    source_stats,
    directory,
    identity,
    bin_path,
    db_path,
    receipt,
    *,
    working_fasta_spec=None,
):
    """One-time streaming build of chunked-zlib random-access quality sidecar for .fastq.gz/.bgz inputs."""
    staging = _prepare_staging_dir(directory, identity)
    tmp_bin = staging / "qblocks.bin"
    tmp_db = staging / "qblocks.sqlite"
    wf_filter = None
    try:
        if working_fasta_spec is not None:
            wf_filter = _WorkingFastaFilter(working_fasta_spec["path"], contract, staging)

        connection = sqlite3.connect(tmp_db)
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            connection.execute("PRAGMA temp_store = FILE")
            connection.execute("PRAGMA cache_size = -16384")
            connection.execute(
                "CREATE TABLE blocks ("
                "block_offset INTEGER PRIMARY KEY, "
                "block_len INTEGER NOT NULL, "
                "block_sha256 BLOB NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE reads ("
                "id TEXT NOT NULL, "
                "block_offset INTEGER NOT NULL, "
                "block_len INTEGER NOT NULL, "
                "item_idx INTEGER NOT NULL)"
            )
            sql_batch = []
            block_batch = []
            block_items = []
            block_raw_bytes = 0
            block_count = 0
            kept_count = 0
            total_count = 0
            bin_hasher = hashlib.sha256()

            with open(tmp_bin, "wb", buffering=4 * 1024 * 1024) as bin_stream:
                bin_stream.write(_QBLOCK_MAGIC)
                bin_hasher.update(_QBLOCK_MAGIC)
                bin_offset = len(_QBLOCK_MAGIC)

                def flush_block():
                    nonlocal block_raw_bytes, block_count, bin_offset
                    if not block_items:
                        return
                    raw = bytearray()
                    for rid_b, seq_b, qual_b in block_items:
                        raw += struct.pack("<II", len(rid_b), len(seq_b))
                        raw += rid_b
                        raw += seq_b
                        raw += qual_b
                    compressed = zlib.compress(raw, level=1)
                    comp_len = len(compressed)
                    block_sha = hashlib.sha256(compressed).digest()
                    offset = bin_offset
                    bin_stream.write(compressed)
                    bin_hasher.update(compressed)
                    bin_offset += comp_len
                    block_batch.append((offset, comp_len, block_sha))
                    for item_idx, (rid_b, _, _) in enumerate(block_items):
                        sql_batch.append((rid_b.decode("utf-8"), offset, comp_len, item_idx))
                    if len(block_batch) >= 1000:
                        connection.executemany("INSERT INTO blocks VALUES (?, ?, ?)", block_batch)
                        block_batch.clear()
                    if len(sql_batch) >= _SQL_INSERT_BATCH:
                        connection.executemany("INSERT INTO reads VALUES (?, ?, ?, ?)", sql_batch)
                        sql_batch.clear()
                    block_items.clear()
                    block_raw_bytes = 0
                    block_count += 1

                for input_index, source in enumerate(contract, 1):
                    path = source["path"]
                    prefix = source.get("id_prefix")
                    is_prefixed = prefix is not None
                    max_ordinal = wf_filter.max_ordinal(input_index) if (is_prefixed and wf_filter is not None) else None

                    with _open_fastq_binary(path) as (stream, early_stop):
                        readline = stream.readline
                        rec_idx = 0
                        while True:
                            header = readline()
                            if not header:
                                break
                            seq_line = readline()
                            plus = readline()
                            qual_line = readline()
                            if not (seq_line and plus and qual_line) or not header.startswith(b"@") or not plus.startswith(b"+"):
                                raise ValueError(
                                    "ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): "
                                    + path
                                )
                            rec_idx += 1
                            if rec_idx == 1:
                                _validate_fastq_record_bytes(
                                    header, seq_line.rstrip(b"\r\n"), plus, qual_line.rstrip(b"\r\n"), path
                                )

                            if is_prefixed:
                                if wf_filter is not None:
                                    if not wf_filter.has_ordinal(input_index, rec_idx):
                                        if rec_idx >= max_ordinal:
                                            early_stop[0] = True
                                            break
                                        continue
                                rid_b = f"{prefix}_{input_index}_{rec_idx}".encode("utf-8")
                            else:
                                parts = header[1:].split(None, 1)
                                if not parts or not parts[0]:
                                    raise ValueError(
                                        "ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): "
                                        + path
                                    )
                                rid_b = parts[0]
                                if wf_filter is not None and not wf_filter.has_plain(rid_b):
                                    continue

                            seq = seq_line.rstrip(b"\r\n")
                            qual = qual_line.rstrip(b"\r\n")
                            _validate_fastq_record_bytes(header, seq, plus, qual, path)
                            block_items.append((rid_b, seq, qual))
                            block_raw_bytes += 8 + len(rid_b) + len(seq) + len(qual)
                            kept_count += 1
                            if len(block_items) >= QBLOCK_RECORDS or block_raw_bytes >= QBLOCK_MAX_RAW_BYTES:
                                flush_block()
                            if is_prefixed and wf_filter is not None and rec_idx >= max_ordinal:
                                early_stop[0] = True
                                break

                        total_count += rec_idx

                    if content_hash(path) != source["sha256"] or file_stat_identity(path) != source_stats[input_index - 1]:
                        raise ValueError("Original ONT FASTQ changed while indexing: " + path)

                flush_block()

            if total_count == 0:
                raise ValueError("Original ONT FASTQ is empty")

            if block_batch:
                connection.executemany("INSERT INTO blocks VALUES (?, ?, ?)", block_batch)
                block_batch.clear()
            if sql_batch:
                connection.executemany("INSERT INTO reads VALUES (?, ?, ?, ?)", sql_batch)
                sql_batch.clear()

            # Free working_fasta filter memory BEFORE SQLite builds the unique index.
            if wf_filter is not None:
                wf_filter.close()
                wf_filter = None

            try:
                connection.execute("CREATE UNIQUE INDEX idx_reads_id ON reads(id)")
            except sqlite3.IntegrityError as error:
                raise ValueError("Duplicate ONT read ID across original inputs") from error
            connection.commit()
        finally:
            connection.close()

        if working_fasta_spec is not None:
            if (
                content_hash(working_fasta_spec["path"]) != working_fasta_spec["sha256"]
                or file_stat_identity(working_fasta_spec["path"]) != working_fasta_spec["stat"]
            ):
                raise ValueError("Working ONT FASTA changed while indexing: " + working_fasta_spec["path"])

        bin_sha256 = bin_hasher.hexdigest()
        db_sha256 = true_content_hash(tmp_db)

        os.replace(tmp_bin, bin_path)
        os.replace(tmp_db, db_path)
        drop_file_cache(bin_path)
        bin_stat = file_stat_identity(bin_path)
        db_stat = file_stat_identity(db_path)
        _atomic_json_via_staging(
            staging,
            receipt,
            {
                "schema": 5,
                "mode": "qblocks",
                "sources": contract,
                "source_stats": source_stats,
                "working_fasta": working_fasta_spec,
                "bin_sha256": bin_sha256,
                "bin_stat": bin_stat,
                "db_sha256": db_sha256,
                "db_stat": db_stat,
                "reads": kept_count,
                "total_source_reads": total_count,
                "blocks": block_count,
            },
        )
    finally:
        if wf_filter is not None:
            wf_filter.close()
        if staging.exists() and not staging.is_symlink():
            shutil.rmtree(staging, ignore_errors=True)


def _qblocks_lookup(selected_ids, contract, directory, *, working_fasta=None):
    """O(K) random-access lookup from chunked-zlib quality sidecar, with streaming fallback for subset misses."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    strict = _strict_verify()
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        source_stats = [file_stat_identity(s["path"]) for s in contract]
        working_fasta_spec = None
        if working_fasta:
            wf_path = Path(working_fasta).resolve()
            if wf_path.is_file():
                working_fasta_spec = {
                    "path": str(wf_path),
                    "sha256": content_hash(wf_path),
                    "stat": file_stat_identity(wf_path),
                }

        fp_payload = {"schema": 5, "mode": "qblocks", "sources": contract, "source_stats": source_stats}
        if working_fasta_spec is not None:
            fp_payload["working_fasta"] = working_fasta_spec
        identity = fingerprint(fp_payload)
        bin_name = identity + ".qblocks.bin"
        db_name = identity + ".qblocks.sqlite"
        receipt_name = identity + ".qblocks.json"
        lock_name = identity + ".qblocks.lock"
        bin_path = cache_dir / bin_name
        db_path = cache_dir / db_name
        receipt = cache_dir / receipt_name

        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _verify_sources(contract)
            if not _exists_regular_nofollow(dir_fd, receipt_name):
                fcntl.flock(lock, fcntl.LOCK_UN)
                fcntl.flock(lock, fcntl.LOCK_EX)
                _verify_sources(contract)
                if not _exists_regular_nofollow(dir_fd, receipt_name):
                    _build_qblocks_sidecar(
                        contract,
                        source_stats,
                        cache_dir,
                        identity,
                        bin_path,
                        db_path,
                        receipt,
                        working_fasta_spec=working_fasta_spec,
                    )
            saved = _read_json_nofollow(dir_fd, receipt_name)
            if (
                saved.get("schema") != 5
                or saved.get("mode") != "qblocks"
                or saved.get("sources") != contract
                or saved.get("source_stats") != source_stats
                or saved.get("working_fasta") != working_fasta_spec
                or not _exists_regular_nofollow(dir_fd, bin_name)
                or not _exists_regular_nofollow(dir_fd, db_name)
                or saved.get("bin_stat") != file_stat_identity(bin_path)
                or saved.get("db_stat") != file_stat_identity(db_path)
            ):
                raise ValueError("ONT quality cache changed: " + str(db_path))
            if strict:
                if (
                    saved.get("bin_sha256") != true_content_hash(bin_path)
                    or saved.get("db_sha256") != true_content_hash(db_path)
                ):
                    raise ValueError("ONT quality cache changed: " + str(db_path))

            blocks = {}
            block_hashes = {}
            connection = _connect_sqlite_ro_nofollow(dir_fd, cache_dir, db_name)
            try:
                unique_ids = list(dict.fromkeys(selected_ids))
                for i in range(0, len(unique_ids), _SQL_IN_BATCH):
                    chunk = unique_ids[i : i + _SQL_IN_BATCH]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = connection.execute(
                        f"SELECT r.id, r.block_offset, r.block_len, r.item_idx, b.block_sha256 "
                        f"FROM reads r JOIN blocks b ON r.block_offset = b.block_offset AND r.block_len = b.block_len "
                        f"WHERE r.id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for rid, block_offset, block_len, item_idx, block_sha in rows:
                        key = (block_offset, block_len)
                        blocks.setdefault(key, []).append((item_idx, rid))
                        block_hashes[key] = bytes(block_sha)
            except sqlite3.DatabaseError as error:
                raise ValueError("ONT quality cache changed: " + str(db_path)) from error
            finally:
                connection.close()

            resolved = {}
            if blocks:
                with _open_ro_nofollow(dir_fd, bin_name) as bin_stream:
                    if bin_stream.read(len(_QBLOCK_MAGIC)) != _QBLOCK_MAGIC:
                        raise ValueError("ONT quality cache changed: " + str(bin_path))
                    for (block_offset, block_len) in sorted(blocks):
                        if block_offset < len(_QBLOCK_MAGIC) or block_len <= 0:
                            raise ValueError("ONT quality cache changed: " + str(bin_path))
                        bin_stream.seek(block_offset)
                        compressed = bin_stream.read(block_len)
                        if len(compressed) != block_len:
                            raise ValueError("ONT quality cache changed: " + str(bin_path))
                        expected_sha = block_hashes.get((block_offset, block_len))
                        if not expected_sha or hashlib.sha256(compressed).digest() != expected_sha:
                            raise ValueError("ONT quality cache changed: " + str(bin_path))
                        try:
                            raw = zlib.decompress(compressed)
                        except zlib.error as error:
                            raise ValueError("ONT quality cache changed: " + str(bin_path)) from error
                        wanted = dict(blocks[(block_offset, block_len)])
                        max_idx = max(wanted)
                        pos = 0
                        raw_len = len(raw)
                        cur_idx = 0
                        while cur_idx <= max_idx:
                            if pos + 8 > raw_len:
                                raise ValueError("ONT quality cache changed: " + str(bin_path))
                            rid_len, seq_len = struct.unpack_from("<II", raw, pos)
                            pos += 8
                            rec_end = pos + rid_len + 2 * seq_len
                            if seq_len <= 0 or rec_end > raw_len:
                                raise ValueError("ONT quality cache changed: " + str(bin_path))
                            if cur_idx in wanted:
                                expected_rid = wanted[cur_idx]
                                rid_b = raw[pos : pos + rid_len]
                                if rid_b.decode("utf-8", errors="replace") != expected_rid:
                                    raise ValueError("ONT quality cache changed: " + str(bin_path))
                                seq_b = raw[pos + rid_len : pos + rid_len + seq_len]
                                qual_b = raw[pos + rid_len + seq_len : rec_end]
                                if _BAD_QUAL_BYTES.search(qual_b):
                                    raise ValueError("ONT quality cache changed: " + str(bin_path))
                                resolved[expected_rid] = (seq_b.decode("ascii"), qual_b.decode("ascii"))
                            pos = rec_end
                            cur_idx += 1

    missing = [rid for rid in selected_ids if rid not in resolved]
    if missing:
        if working_fasta_spec is not None:
            fetched = _stream_missing_reads(contract, missing)
            for rid in missing:
                if rid not in fetched:
                    raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
            resolved.update(fetched)
        else:
            raise ValueError("Selected ONT read missing from original FASTQ: " + missing[0])
    return resolved


def _stream_missing_reads(contract, missing_ids):
    """Stream large FASTQ sources once and extract requested read IDs with strict canonical & uniqueness checks."""
    found = {}
    requested = set(missing_ids)
    wanted_plain_bytes = {rid.encode("utf-8"): rid for rid in requested}

    # Pre-parse strict canonical positive-integer (input_index, record_index) targets for prefixed sources.
    prefixed_targets = {}
    for input_index, source in enumerate(contract, 1):
        prefix = source.get("id_prefix")
        if prefix:
            tag = f"{prefix}_{input_index}_"
            tag_len = len(tag)
            targets = {}
            for rid in requested:
                if rid.startswith(tag):
                    ord_idx = _canonical_positive_int(rid[tag_len:])
                    if ord_idx is not None:
                        targets[ord_idx] = rid
            prefixed_targets[input_index] = targets

    total_records_seen = 0
    scanned_all = True
    for input_index, source in enumerate(contract, 1):
        path = source["path"]
        is_prefixed = input_index in prefixed_targets
        if is_prefixed:
            targets = prefixed_targets[input_index]
            if not targets:
                scanned_all = False
                continue
            max_index = max(targets)
        else:
            targets = None
            max_index = None
            if not wanted_plain_bytes:
                scanned_all = False
                continue

        with _open_fastq_binary(path) as (stream, early_stop):
            readline = stream.readline
            index = 0
            while True:
                header = readline()
                if not header:
                    break
                seq_line = readline()
                plus = readline()
                qual_line = readline()
                if not (seq_line and plus and qual_line) or not header.startswith(b"@") or not plus.startswith(b"+"):
                    raise ValueError("ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): " + path)
                index += 1
                if index == 1:
                    _validate_fastq_record_bytes(header, seq_line.rstrip(b"\r\n"), plus, qual_line.rstrip(b"\r\n"), path)

                matched_id = None
                if is_prefixed:
                    matched_id = targets.get(index)
                else:
                    raw_id = header[1:].split(None, 1)[0] if header.startswith(b"@") else b""
                    matched_id = wanted_plain_bytes.get(raw_id)

                if matched_id is not None:
                    seq = seq_line.rstrip(b"\r\n")
                    qual = qual_line.rstrip(b"\r\n")
                    _validate_fastq_record_bytes(header, seq, plus, qual, path)
                    if matched_id in found:
                        raise ValueError("Duplicate ONT read ID across original inputs: " + matched_id)
                    found[matched_id] = (seq.decode("ascii"), qual.decode("ascii"))
                    if is_prefixed and index >= max_index:
                        early_stop[0] = True
                        break
                elif is_prefixed and index >= max_index:
                    early_stop[0] = True
                    break

            total_records_seen += index

        if content_hash(path) != source["sha256"]:
            raise ValueError("Original ONT FASTQ changed while indexing: " + path)
        if "stat" in source and file_stat_identity(path) != source["stat"]:
            raise ValueError("Original ONT FASTQ changed while indexing: " + path)

    if scanned_all and total_records_seen == 0:
        raise ValueError("Original ONT FASTQ is empty")

    return found


def _streaming_quality_lookup(selected_ids, contract, directory):
    """Return {read_id: (seq, qual)} using an incremental tiny SQLite cache."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    with _open_cache_dir(directory) as (cache_dir, dir_fd):
        source_stats = [file_stat_identity(s["path"]) for s in contract]
        identity = fingerprint({"schema": 2, "mode": "streaming", "sources": contract, "source_stats": source_stats})
        db_name = identity + ".sqlite"
        receipt_name = identity + ".json"
        lock_name = identity + ".lock"
        database = cache_dir / db_name
        receipt = cache_dir / receipt_name
        resolved = {}
        with _open_lock_nofollow(dir_fd, lock_name) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _verify_sources(contract)
            if _exists_regular_nofollow(dir_fd, receipt_name):
                saved = _read_json_nofollow(dir_fd, receipt_name)
                if (
                    saved.get("sources") != contract
                    or saved.get("source_stats") != source_stats
                    or not _exists_regular_nofollow(dir_fd, db_name)
                    or saved.get("sha256") != content_hash(database)
                ):
                    raise ValueError("ONT quality cache changed: " + str(database))
                connection = _connect_sqlite_ro_nofollow(dir_fd, cache_dir, db_name)
                try:
                    for rid in selected_ids:
                        row = connection.execute("SELECT record FROM reads WHERE id=?", (rid,)).fetchone()
                        if row is not None:
                            seq, qual = zlib.decompress(row[0]).decode("ascii").split("\n")
                            resolved[rid] = (seq, qual)
                finally:
                    connection.close()
            missing = [rid for rid in selected_ids if rid not in resolved]
            if missing:
                fetched = _stream_missing_reads(contract, missing)
                for rid in missing:
                    if rid not in fetched:
                        raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
                resolved.update(fetched)
                staging = _prepare_staging_dir(cache_dir, identity)
                temporary = staging / "streaming.sqlite"
                try:
                    if database.is_file():
                        shutil.copyfile(database, temporary)
                    connection = sqlite3.connect(temporary)
                    try:
                        connection.execute("CREATE TABLE IF NOT EXISTS reads (id TEXT PRIMARY KEY, record BLOB NOT NULL)")
                        for rid, (seq, qual) in fetched.items():
                            payload = zlib.compress((seq + "\n" + qual).encode("ascii"))
                            connection.execute("INSERT OR REPLACE INTO reads VALUES (?, ?)", (rid, payload))
                        connection.commit()
                    finally:
                        connection.close()
                    os.replace(temporary, database)
                    _atomic_json_via_staging(
                        staging,
                        receipt,
                        {
                            "sources": contract,
                            "source_stats": source_stats,
                            "mode": "streaming",
                            "sha256": content_hash(database),
                        },
                    )
                finally:
                    if staging.exists() and not staging.is_symlink():
                        shutil.rmtree(staging, ignore_errors=True)
    return resolved


def _selected_quality(selected, original, quality, read_id):
    # Preserve the selected sequence and order, not just the source read ID.
    selected, original = selected.upper(), original.upper()
    reverse = str(Seq(original).reverse_complement())
    if selected == original:
        return quality
    if selected == reverse:
        return quality[::-1]
    matches = []
    for sequence, scores in ((original, quality), (reverse, quality[::-1])):
        start = sequence.find(selected)
        if start >= 0:
            if sequence.find(selected, start + 1) >= 0:
                raise ValueError("Ambiguous ONT read trimming: " + read_id)
            matches.append(scores[start:start + len(selected)])
    if len(matches) != 1:
        raise ValueError("Selected ONT sequence mismatches source or has ambiguous trimming: " + read_id)
    return matches[0]


def restore_fastq(selected_fasta, contract, output_fastq, cache_directory, *, working_fasta=None):
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    _verify_sources(contract)
    selected_records = []
    seen = set()
    with open(selected_fasta) as handle:
        for record in SeqIO.parse(handle, "fasta"):
            if record.id in seen or not len(record):
                raise ValueError("Duplicate or empty selected ONT read: " + record.id)
            seen.add(record.id)
            selected_records.append((record.id, str(record.seq)))
    if not selected_records:
        raise ValueError("Selected ONT reads are empty")

    output = Path(output_fastq)
    output.parent.mkdir(parents=True, exist_ok=True)
    use_indexed = _total_source_bytes(contract) > FULL_INDEX_MAX_BYTES

    if use_indexed:
        selected_ids = [rid for rid, _ in selected_records]
        all_uncompressed = all(not _is_compressed_path(source["path"]) for source in contract)
        if all_uncompressed:
            resolved = _offset_index_lookup(selected_ids, contract, cache_directory)
        else:
            resolved = _qblocks_lookup(selected_ids, contract, cache_directory, working_fasta=working_fasta)
        fd, temporary = tempfile.mkstemp(prefix=".ont-selected-", dir=output.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                for rid, seq in selected_records:
                    original, quality = resolved[rid]
                    scores = _selected_quality(seq, original, quality, rid)
                    stream.write("@" + rid + "\n" + seq + "\n+\n" + scores + "\n")
            os.replace(temporary, output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return str(output)

    database = _quality_index(contract, cache_directory)
    fd, temporary = tempfile.mkstemp(prefix=".ont-selected-", dir=output.parent)
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            with os.fdopen(fd, "w") as stream:
                for rid, seq in selected_records:
                    row = connection.execute("SELECT record FROM reads WHERE id=?", (rid,)).fetchone()
                    if row is None:
                        raise ValueError("Selected ONT read missing from original FASTQ: " + rid)
                    original, quality = zlib.decompress(row[0]).decode("ascii").split("\n")
                    scores = _selected_quality(seq, original, quality, rid)
                    stream.write("@" + rid + "\n" + seq + "\n+\n" + scores + "\n")
            os.replace(temporary, output)
        finally:
            connection.close()
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return str(output)


def prepare_ont_fastq(selected_fasta, base, output_fastq):
    contract = getattr(base, "ont_quality_sources", None)
    if contract is None:
        contract = source_contract(original_ont(base))
    cache = resolve_quality_cache_dir(base)
    return restore_fastq(selected_fasta, contract, output_fastq, cache, working_fasta=working_ont(base))
