"""Recover genuine ONT qualities with O(1) random-access indexed lookup.

Small inputs (<= FULL_INDEX_MAX_BYTES) keep a full compressed SQLite lookup.
Large uncompressed FASTQ inputs build a one-time byte-offset SQLite index and
seek directly to selected reads in O(K) time.
Large compressed FASTQ (.gz/.bgz) inputs build a one-time chunked-zlib random-
access quality sidecar (optionally subsetted to working_fasta, e.g. CGAT's
pre-subtracted filtered_ont.fa) and seek directly to compressed blocks in O(K)
time, with defensive streaming fallback for any read outside a subsetted index.
No made-up qualities or ID-only joins.
"""
import contextlib
import fcntl
import gzip
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import zlib

from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqIO.QualityIO import FastqGeneralIterator

from ExtensionFamilies import atomic_json, fingerprint, read_json
from FamilyTools import drop_file_cache, read_digest as content_hash

# Below this total source byte size, build a full SQLite index once (fast and
# convenient for small datasets/tests). Above it, use O(1) random-access index.
FULL_INDEX_MAX_BYTES = 64 * 1024 * 1024
QBLOCK_RECORDS = 128
QBLOCK_MAX_RAW_BYTES = 4 * 1024 * 1024
_QBLOCK_MAGIC = b"DEGAPQBLK\x00\x00\x00\x00\x00\x00\x01"
_SQL_IN_BATCH = 500
_SQL_INSERT_BATCH = 50_000
_BAD_QUAL_BYTES = re.compile(rb"[^\x21-\x7e]")
_BAD_QUAL_STR = re.compile(r"[^\x21-\x7e]")


def source_contract(sources):
    if isinstance(sources, (str, Path)):
        sources = [sources]
    return [{"path": str(Path(p).resolve()), "sha256": content_hash(p)} for p in (sources or [])]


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
    """
    explicit = getattr(base, "ont_quality_cache", None) if base is not None else None
    if explicit:
        return Path(explicit).resolve()
    env_dir = (os.environ.get("DEGAP_ONT_QUALITY_CACHE") or "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    out_dir = getattr(base, "out", None) if base is not None else None
    if not out_dir:
        out_dir = default_out
    if not out_dir:
        raise ValueError("Cannot resolve ONT quality cache directory without base.out or DEGAP_ONT_QUALITY_CACHE")
    return Path(out_dir).resolve() / "ont-quality-cache"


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


def _load_working_fasta_ids(working_fasta_path):
    """Return set of read ID bytes retained in working_fasta (prefers sibling .fai)."""
    wf = Path(working_fasta_path).resolve()
    wf_stat = wf.stat()
    ids = set()
    if wf_stat.st_size == 0:
        return ids
    fai = Path(str(wf) + ".fai")
    if (
        fai.is_file()
        and not fai.is_symlink()
        and fai.stat().st_size > 0
        and fai.stat().st_mtime_ns >= wf_stat.st_mtime_ns
    ):
        with fai.open("rb", buffering=4 * 1024 * 1024) as stream:
            for line in stream:
                tab = line.find(b"\t")
                if tab > 0:
                    ids.add(line[:tab])
        if ids:
            return ids
    with wf.open("rb", buffering=4 * 1024 * 1024) as stream:
        for line in stream:
            if line.startswith(b">"):
                rest = line[1:].strip()
                if rest:
                    ids.add(rest.split(None, 1)[0])
    drop_file_cache(wf)
    return ids


def _quality_index(contract, directory):
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    identity = fingerprint({"schema": 1, "sources": contract})
    database = directory / (identity + ".sqlite")
    receipt = directory / (identity + ".json")
    with (directory / (identity + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source in contract:
            if content_hash(source["path"]) != source["sha256"]:
                raise ValueError("Original ONT FASTQ changed: " + source["path"])
        if receipt.exists():
            saved = read_json(receipt)
            if saved.get("sources") != contract or saved.get("sha256") != content_hash(database):
                raise ValueError("ONT quality cache changed: " + str(database))
            return database
        fd, temporary = tempfile.mkstemp(prefix=".ont-qualities-", dir=directory)
        os.close(fd)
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
                                read_id = (f"{source['id_prefix']}_{input_index}_{index}" if 'id_prefix' in source else title.split()[0])
                                payload = zlib.compress((sequence + "\n" + quality).encode("ascii"))
                                try:
                                    connection.execute("INSERT INTO reads VALUES (?, ?)", (read_id, payload))
                                except sqlite3.IntegrityError as error:
                                    raise ValueError("Duplicate ONT read ID across original inputs: " + read_id) from error
                                count += 1
                        except ValueError as error:
                            raise ValueError("ONT-only assembly requires valid original FASTQ with genuine "
                                             "qualities (not FASTA): " + path + ": " + str(error)) from error
                    if content_hash(path) != source["sha256"]:
                        raise ValueError("Original ONT FASTQ changed while indexing: " + path)
                if not count:
                    raise ValueError("Original ONT FASTQ is empty")
                connection.commit()
            finally:
                connection.close()
            os.replace(temporary, database)
            atomic_json(receipt, {"sources": contract, "sha256": content_hash(database), "reads": count})
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return database


def _build_offset_index(contract, directory, database, receipt):
    """One-time linear binary pass recording read_id -> (source_idx, byte_offset) for uncompressed FASTQ."""
    fd, temporary = tempfile.mkstemp(prefix=".ont-offset-", dir=directory)
    os.close(fd)
    try:
        connection = sqlite3.connect(temporary)
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute(
                "CREATE TABLE offsets (id TEXT NOT NULL, source_idx INTEGER NOT NULL, byte_offset INTEGER NOT NULL)"
            )
            count = 0
            batch = []
            for source_idx, source in enumerate(contract):
                input_index = source_idx + 1
                path = source["path"]
                prefix = source.get("id_prefix")
                rec_idx = 0
                byte_offset = 0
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
                if rec_idx == 0:
                    raise ValueError("Original ONT FASTQ is empty")
                count += rec_idx
                drop_file_cache(path)
                if content_hash(path) != source["sha256"]:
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
        os.replace(temporary, database)
        atomic_json(
            receipt,
            {
                "schema": 3,
                "mode": "offset",
                "sources": contract,
                "db_sha256": content_hash(database),
                "reads": count,
            },
        )
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _offset_index_lookup(selected_ids, contract, directory):
    """O(K) direct-seek lookup for uncompressed FASTQ sources."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    identity = fingerprint({"schema": 3, "mode": "offset", "sources": contract})
    database = directory / (identity + ".offset.sqlite")
    receipt = directory / (identity + ".offset.json")
    lock_path = directory / (identity + ".offset.lock")

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        for source in contract:
            if content_hash(source["path"]) != source["sha256"]:
                raise ValueError("Original ONT FASTQ changed: " + source["path"])
        if not receipt.exists():
            fcntl.flock(lock, fcntl.LOCK_UN)
            fcntl.flock(lock, fcntl.LOCK_EX)
            for source in contract:
                if content_hash(source["path"]) != source["sha256"]:
                    raise ValueError("Original ONT FASTQ changed: " + source["path"])
            if not receipt.exists():
                _build_offset_index(contract, directory, database, receipt)
        saved = read_json(receipt)
        if (
            saved.get("schema") != 3
            or saved.get("mode") != "offset"
            or saved.get("sources") != contract
            or database.is_symlink()
            or not database.is_file()
            or saved.get("db_sha256") != content_hash(database)
        ):
            raise ValueError("ONT quality cache changed: " + str(database))

        by_source = {}
        found_ids = set()
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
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


def _build_qblocks_sidecar(contract, directory, bin_path, db_path, receipt, *, working_fasta_spec=None):
    """One-time streaming build of chunked-zlib random-access quality sidecar for .fastq.gz inputs."""
    keep_ids = _load_working_fasta_ids(working_fasta_spec["path"]) if working_fasta_spec is not None else None

    fd_bin, tmp_bin = tempfile.mkstemp(prefix=".ont-qblocks-bin-", dir=directory)
    os.close(fd_bin)
    fd_db, tmp_db = tempfile.mkstemp(prefix=".ont-qblocks-db-", dir=directory)
    os.close(fd_db)
    try:
        connection = sqlite3.connect(tmp_db)
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute(
                "CREATE TABLE reads ("
                "id TEXT NOT NULL, "
                "block_offset INTEGER NOT NULL, "
                "block_len INTEGER NOT NULL, "
                "item_idx INTEGER NOT NULL)"
            )
            sql_batch = []
            block_items = []
            block_raw_bytes = 0
            block_count = 0
            kept_count = 0
            total_count = 0

            with open(tmp_bin, "wb", buffering=4 * 1024 * 1024) as bin_stream:
                bin_stream.write(_QBLOCK_MAGIC)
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
                    offset = bin_offset
                    bin_stream.write(compressed)
                    bin_offset += comp_len
                    for item_idx, (rid_b, _, _) in enumerate(block_items):
                        sql_batch.append((rid_b.decode("utf-8"), offset, comp_len, item_idx))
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
                    target_ordinals = None
                    max_ordinal = None
                    if is_prefixed and keep_ids is not None:
                        tag_bytes = f"{prefix}_{input_index}_".encode("utf-8")
                        tag_len = len(tag_bytes)
                        target_ordinals = set()
                        for rid_b in keep_ids:
                            if rid_b.startswith(tag_bytes):
                                suffix = rid_b[tag_len:]
                                if suffix.isdigit():
                                    target_ordinals.add(int(suffix))
                        max_ordinal = max(target_ordinals) if target_ordinals else 0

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
                                if target_ordinals is not None:
                                    if rec_idx not in target_ordinals:
                                        if rec_idx >= max_ordinal:
                                            early_stop[0] = True
                                            break
                                        continue
                                    rid_b = f"{prefix}_{input_index}_{rec_idx}".encode("utf-8")
                                else:
                                    rid_b = f"{prefix}_{input_index}_{rec_idx}".encode("utf-8")
                            else:
                                parts = header[1:].split(None, 1)
                                if not parts or not parts[0]:
                                    raise ValueError(
                                        "ONT-only assembly requires valid original FASTQ with genuine qualities (not FASTA): "
                                        + path
                                    )
                                rid_b = parts[0]
                                if keep_ids is not None and rid_b not in keep_ids:
                                    continue

                            seq = seq_line.rstrip(b"\r\n")
                            qual = qual_line.rstrip(b"\r\n")
                            _validate_fastq_record_bytes(header, seq, plus, qual, path)
                            block_items.append((rid_b, seq, qual))
                            block_raw_bytes += 8 + len(rid_b) + len(seq) + len(qual)
                            kept_count += 1
                            if len(block_items) >= QBLOCK_RECORDS or block_raw_bytes >= QBLOCK_MAX_RAW_BYTES:
                                flush_block()
                            if is_prefixed and target_ordinals is not None and rec_idx >= max_ordinal:
                                early_stop[0] = True
                                break

                        if rec_idx == 0:
                            raise ValueError("Original ONT FASTQ is empty")
                        total_count += rec_idx

                    if content_hash(path) != source["sha256"]:
                        raise ValueError("Original ONT FASTQ changed while indexing: " + path)

                flush_block()

            if sql_batch:
                connection.executemany("INSERT INTO reads VALUES (?, ?, ?, ?)", sql_batch)
                sql_batch.clear()
            try:
                connection.execute("CREATE UNIQUE INDEX idx_reads_id ON reads(id)")
            except sqlite3.IntegrityError as error:
                raise ValueError("Duplicate ONT read ID across original inputs") from error
            connection.commit()
        finally:
            connection.close()

        if working_fasta_spec is not None and content_hash(working_fasta_spec["path"]) != working_fasta_spec["sha256"]:
            raise ValueError("Working ONT FASTA changed while indexing: " + working_fasta_spec["path"])

        os.replace(tmp_bin, bin_path)
        os.replace(tmp_db, db_path)
        drop_file_cache(bin_path)
        atomic_json(
            receipt,
            {
                "schema": 4,
                "mode": "qblocks",
                "sources": contract,
                "working_fasta": working_fasta_spec,
                "bin_sha256": content_hash(bin_path),
                "db_sha256": content_hash(db_path),
                "reads": kept_count,
                "total_source_reads": total_count,
                "blocks": block_count,
            },
        )
    finally:
        for tmp_path in (tmp_bin, tmp_db):
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


def _qblocks_lookup(selected_ids, contract, directory, *, working_fasta=None):
    """O(K) random-access lookup from chunked-zlib quality sidecar, with streaming fallback for subset misses."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)

    working_fasta_spec = None
    if working_fasta:
        wf_path = Path(working_fasta).resolve()
        if wf_path.is_file():
            working_fasta_spec = {"path": str(wf_path), "sha256": content_hash(wf_path)}

    fp_payload = {"schema": 4, "mode": "qblocks", "sources": contract}
    if working_fasta_spec is not None:
        fp_payload["working_fasta"] = working_fasta_spec
    identity = fingerprint(fp_payload)
    bin_path = directory / (identity + ".qblocks.bin")
    db_path = directory / (identity + ".qblocks.sqlite")
    receipt = directory / (identity + ".qblocks.json")
    lock_path = directory / (identity + ".qblocks.lock")

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        for source in contract:
            if content_hash(source["path"]) != source["sha256"]:
                raise ValueError("Original ONT FASTQ changed: " + source["path"])
        if not receipt.exists():
            fcntl.flock(lock, fcntl.LOCK_UN)
            fcntl.flock(lock, fcntl.LOCK_EX)
            for source in contract:
                if content_hash(source["path"]) != source["sha256"]:
                    raise ValueError("Original ONT FASTQ changed: " + source["path"])
            if not receipt.exists():
                _build_qblocks_sidecar(
                    contract, directory, bin_path, db_path, receipt, working_fasta_spec=working_fasta_spec
                )
        saved = read_json(receipt)
        if (
            saved.get("schema") != 4
            or saved.get("mode") != "qblocks"
            or saved.get("sources") != contract
            or saved.get("working_fasta") != working_fasta_spec
            or bin_path.is_symlink()
            or not bin_path.is_file()
            or db_path.is_symlink()
            or not db_path.is_file()
            or saved.get("bin_sha256") != content_hash(bin_path)
            or saved.get("db_sha256") != content_hash(db_path)
        ):
            raise ValueError("ONT quality cache changed: " + str(db_path))

        blocks = {}
        connection = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        try:
            unique_ids = list(dict.fromkeys(selected_ids))
            for i in range(0, len(unique_ids), _SQL_IN_BATCH):
                chunk = unique_ids[i : i + _SQL_IN_BATCH]
                placeholders = ",".join("?" for _ in chunk)
                rows = connection.execute(
                    f"SELECT id, block_offset, block_len, item_idx FROM reads WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for rid, block_offset, block_len, item_idx in rows:
                    blocks.setdefault((block_offset, block_len), []).append((item_idx, rid))
        except sqlite3.DatabaseError as error:
            raise ValueError("ONT quality cache changed: " + str(db_path)) from error
        finally:
            connection.close()

        resolved = {}
        if blocks:
            with open(bin_path, "rb") as bin_stream:
                if bin_stream.read(len(_QBLOCK_MAGIC)) != _QBLOCK_MAGIC:
                    raise ValueError("ONT quality cache changed: " + str(bin_path))
                for (block_offset, block_len) in sorted(blocks):
                    if block_offset < len(_QBLOCK_MAGIC) or block_len <= 0:
                        raise ValueError("ONT quality cache changed: " + str(bin_path))
                    bin_stream.seek(block_offset)
                    compressed = bin_stream.read(block_len)
                    if len(compressed) != block_len:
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
    """Stream large FASTQ sources once and extract only the requested read IDs."""
    found = {}
    remaining = set(missing_ids)

    # Pre-parse exact (input_index, record_index) targets when normalized IDs are in use.
    prefixed_targets = {}
    plain_sources = []
    for input_index, source in enumerate(contract, 1):
        prefix = source.get("id_prefix")
        if prefix:
            tag = f"{prefix}_{input_index}_"
            targets = {}
            for rid in remaining:
                if rid.startswith(tag):
                    suffix = rid[len(tag):]
                    if suffix.isdigit():
                        targets[int(suffix)] = rid
            prefixed_targets[input_index] = targets
        else:
            plain_sources.append(input_index)

    for input_index, source in enumerate(contract, 1):
        path = source["path"]
        is_prefixed = input_index in prefixed_targets
        if is_prefixed:
            targets = prefixed_targets[input_index]
            if not targets:
                continue
            max_index = max(targets)
            wanted_bytes = None
        else:
            targets = None
            max_index = None
            wanted_bytes = {rid.encode("utf-8"): rid for rid in remaining}
            if not wanted_bytes:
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
                    matched_id = wanted_bytes.get(raw_id)

                if matched_id is not None:
                    seq = seq_line.rstrip(b"\r\n")
                    qual = qual_line.rstrip(b"\r\n")
                    _validate_fastq_record_bytes(header, seq, plus, qual, path)
                    if matched_id in found:
                        raise ValueError("Duplicate ONT read ID across original inputs: " + matched_id)
                    found[matched_id] = (seq.decode("ascii"), qual.decode("ascii"))
                    remaining.discard(matched_id)
                    if is_prefixed:
                        if index >= max_index:
                            early_stop[0] = True
                            break
                    else:
                        del wanted_bytes[raw_id]
                        if not wanted_bytes:
                            early_stop[0] = True
                            break
                elif is_prefixed and index >= max_index:
                    early_stop[0] = True
                    break

            if index == 0:
                raise ValueError("Original ONT FASTQ is empty")

        if content_hash(path) != source["sha256"]:
            raise ValueError("Original ONT FASTQ changed while indexing: " + path)

    return found


def _streaming_quality_lookup(selected_ids, contract, directory):
    """Return {read_id: (seq, qual)} using an incremental tiny SQLite cache."""
    if not contract:
        raise ValueError("ONT-only assembly requires original FASTQ with genuine qualities; "
                         "ONT FASTA alone is not supported. Supply --ont reads.fastq[.gz].")
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    identity = fingerprint({"schema": 2, "mode": "streaming", "sources": contract})
    database = directory / (identity + ".sqlite")
    receipt = directory / (identity + ".json")
    resolved = {}
    with (directory / (identity + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source in contract:
            if content_hash(source["path"]) != source["sha256"]:
                raise ValueError("Original ONT FASTQ changed: " + source["path"])
        if receipt.exists():
            saved = read_json(receipt)
            if saved.get("sources") != contract or not database.is_file() or saved.get("sha256") != content_hash(database):
                raise ValueError("ONT quality cache changed: " + str(database))
            connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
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
            fd, temporary = tempfile.mkstemp(prefix=".ont-qualities-", dir=directory)
            os.close(fd)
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
                atomic_json(receipt, {"sources": contract, "mode": "streaming", "sha256": content_hash(database)})
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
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
    for source in contract:
        if content_hash(source["path"]) != source["sha256"]:
            raise ValueError("Original ONT FASTQ changed: " + source["path"])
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
