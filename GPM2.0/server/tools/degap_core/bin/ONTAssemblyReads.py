"""Recover genuine ONT qualities without inflating genome-scale FASTQs into SQLite.

Small inputs keep a full compressed SQLite lookup. Large FASTQ/FASTQ.GZ inputs
stream only the selected target reads on demand (using pigz/gzip when available)
and memoize only fetched reads in a tiny verified SQLite cache. No made-up
qualities or ID-only joins.
"""
import contextlib
import fcntl
import gzip
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import zlib

from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqIO.QualityIO import FastqGeneralIterator

from ExtensionFamilies import atomic_json, fingerprint, read_json
from FamilyTools import read_digest as content_hash

# Below this total source byte size, build a full SQLite index once (fast and
# convenient for small datasets/tests). Above it, stream only selected reads.
FULL_INDEX_MAX_BYTES = 64 * 1024 * 1024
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


def _total_source_bytes(contract):
    return sum(Path(source["path"]).stat().st_size for source in contract)


@contextlib.contextmanager
def _open_fastq_binary(path):
    """Stream raw FASTQ bytes using multi-threaded pigz when available."""
    path_str = str(path)
    if path_str.endswith((".gz", ".bgz")):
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
                    opener = gzip.open if path.endswith((".gz", ".bgz")) else open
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


def restore_fastq(selected_fasta, contract, output_fastq, cache_directory):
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
    use_streaming = _total_source_bytes(contract) > FULL_INDEX_MAX_BYTES

    if use_streaming:
        resolved = _streaming_quality_lookup([rid for rid, _ in selected_records], contract, cache_directory)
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
    cache = Path(getattr(base, "ont_quality_cache", Path(base.out) / "ont-quality-cache"))
    return restore_fastq(selected_fasta, contract, output_fastq, cache)
