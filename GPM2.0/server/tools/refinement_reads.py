"""Content-bound FASTA preparation for tools that do not consume FASTQ.

All four automatic refinement tools reuse these conversions across
runs; FASTA/FASTQ (plain or gzip) and wrapping are detected from content. No read
correction, filtering or sequence trimming is performed. Reversible record IDs
avoid cross-file collisions in native tools that use FASTA names as map keys.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import subprocess

try:
    from run_orchestration import sha256_file
    from refinement_tools import ToolError, fingerprint
except ModuleNotFoundError:
    from .run_orchestration import sha256_file
    from .refinement_tools import ToolError, fingerprint

RECIPE = "cgat.reads-to-fasta.v2"
_FAST_STAT_MIN_BYTES = 1024 * 1024  # 1 MiB
_PIGZ_MIN_INPUT_BYTES = 64 * 1024  # 64 KiB: avoid subprocess fork overhead on tiny fixtures
_IO_BUFFER_BYTES = 4 * 1024 * 1024  # 4 MiB
_BAD_SEQ_STR = re.compile(r"[^ACGTRYSWKMBDHVN]")
_BAD_QUAL_STR = re.compile(r"[^\x21-\x7e]")
_BAD_SEQ_BYTES = re.compile(rb"[^ACGTRYSWKMBDHVN]")
_BAD_QUAL_BYTES = re.compile(rb"[^\x21-\x7e]")


def _strict_verify() -> bool:
    return os.environ.get("CGAT_STRICT_VERIFY") == "1"


def _stat_entry(path: Path) -> dict:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _fast_digest(path: Path) -> str:
    st = path.stat()
    if _strict_verify() or st.st_size < _FAST_STAT_MIN_BYTES:
        return sha256_file(path)
    return hashlib.sha256(f"stat-v1:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()


def _check_artifact_fast(path: Path, expected_stat: dict | None = None) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    st = path.stat()
    if st.st_size <= 0:
        return False
    if expected_stat and (st.st_size != expected_stat.get("size") or st.st_mtime_ns != expected_stat.get("mtime_ns")):
        return False
    suffix = path.suffix.lower()
    if suffix in (".fa", ".fasta", ".fna"):
        with path.open("rb") as stream:
            return stream.read(1) == b">"
    if suffix == ".gz":
        with path.open("rb") as stream:
            return stream.read(2) == b"\x1f\x8b"
    return True


def _find_fast_existing(paths: list[Path], destination_root: Path) -> dict | None:
    if not destination_root.is_dir():
        return None
    wanted_paths = [str(p) for p in paths]
    current_stats = {str(p): _stat_entry(p) for p in paths}
    for candidate in sorted(destination_root.iterdir()):
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        receipt_path = candidate / "conversion.json"
        if receipt_path.is_symlink() or not receipt_path.is_file():
            continue
        try:
            saved = json.loads(receipt_path.read_text())
        except (OSError, ValueError):
            continue
        binding = saved.get("binding") or {}
        if (
            saved.get("schema") != "cgat.refinement-reads"
            or saved.get("schema_version") != 1
            or binding.get("recipe") != RECIPE
            or binding.get("id_recipe") != "cgat_<binding16>_<input_index>_<record_index>"
            or saved.get("reads", 0) <= 0
            or saved.get("bases", 0) <= 0
        ):
            continue
        entries = binding.get("inputs") or []
        if [e.get("path") for e in entries] != wanted_paths:
            continue
        saved_in_stats = saved.get("input_stats") or {}
        if any(saved_in_stats.get(p) and saved_in_stats[p] != current_stats[p] for p in wanted_paths):
            continue
        key = fingerprint(binding)
        if candidate.name != key:
            continue
        fasta_name = "reads_" + key[:16] + ".fa"
        index_name = fasta_name + ".fai"
        outputs = saved.get("outputs") or {}
        if set(outputs) != {fasta_name, index_name, "read_ids.tsv.gz"}:
            continue
        saved_out_stats = saved.get("output_stats") or {}
        if all(_check_artifact_fast(candidate / name, saved_out_stats.get(name)) for name in (fasta_name, index_name, "read_ids.tsv.gz")):
            return {**saved, "fasta": str(candidate / fasta_name), "cache_hit": True}
    return None


def file_identity(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def open_reads(path):
    with path.open("rb") as stream:
        magic = stream.read(2)
    return gzip.open(path, "rt", encoding="utf-8", newline=None) if magic == b"\x1f\x8b" else path.open("r", encoding="utf-8", newline=None)


@contextmanager
def _open_reads_binary(path: Path):
    with path.open("rb") as probe:
        magic = probe.read(2)
    if magic == b"\x1f\x8b":
        decompressor = shutil.which("pigz") or shutil.which("gzip")
        if decompressor:
            proc = subprocess.Popen(
                [decompressor, "-dc", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=_IO_BUFFER_BYTES,
            )
            finished_cleanly = False
            try:
                assert proc.stdout is not None
                yield proc.stdout
                finished_cleanly = True
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()
                if not finished_cleanly and proc.poll() is None:
                    proc.terminate()
                stderr_data = proc.stderr.read() if proc.stderr is not None else b""
                if proc.stderr is not None:
                    proc.stderr.close()
                rc = proc.wait()
                if finished_cleanly and rc != 0:
                    msg = stderr_data.decode("utf-8", errors="replace").strip()
                    raise ToolError(f"failed to decompress gzip reads ({path}): {msg or f'exit {rc}'}")
            return
        with gzip.open(path, "rb") as stream:
            yield io.BufferedReader(stream, buffer_size=_IO_BUFFER_BYTES)
        return
    with path.open("rb", buffering=_IO_BUFFER_BYTES) as stream:
        yield stream


def checked_sequence(lines):
    sequence = "".join(line.rstrip("\r\n") for line in lines).upper()
    if not sequence or _BAD_SEQ_STR.search(sequence):
        raise ToolError("reads must contain nonempty IUPAC DNA sequences without whitespace")
    return sequence


def _checked_sequence_bytes(seq_bytes: bytes) -> bytes:
    seq = seq_bytes.upper()
    if not seq or _BAD_SEQ_BYTES.search(seq):
        raise ToolError("reads must contain nonempty IUPAC DNA sequences without whitespace")
    return seq


def _read_records_binary(stream):
    readline = stream.readline
    header = readline()
    while header and not header.strip():
        header = readline()
    if header.startswith(b">"):
        lines = []
        while True:
            line = readline()
            if not line or line.startswith(b">"):
                identifier = header[1:].strip().split()
                if not identifier:
                    raise ToolError("empty FASTA read identifier")
                seq_raw = lines[0].rstrip(b"\r\n") if len(lines) == 1 else b"".join(l.rstrip(b"\r\n") for l in lines)
                yield identifier[0].decode("utf-8"), _checked_sequence_bytes(seq_raw)
                if not line:
                    break
                header, lines = line, []
            elif line.strip():
                lines.append(line)
    elif header.startswith(b"@"):
        while header:
            if not header.startswith(b"@"):
                raise ToolError("invalid FASTQ read header")
            hdr_stripped = header[1:].strip()
            if not hdr_stripped:
                raise ToolError("invalid FASTQ read header")
            ident_bytes = hdr_stripped.split(None, 1)[0]
            seq_first = readline()
            if not seq_first:
                raise ToolError("FASTQ sequence is missing its + separator")
            if seq_first.startswith(b"+"):
                raise ToolError("reads must contain nonempty IUPAC DNA sequences without whitespace")
            next_line = readline()
            if not next_line:
                raise ToolError("FASTQ sequence is missing its + separator")
            if next_line.startswith(b"+"):
                # Fast path: standard 4-line unwrapped FASTQ record.
                if len(next_line) > 2:
                    rep = next_line[1:].strip().split(None, 1)
                    if rep and rep[0] != ident_bytes:
                        raise ToolError("FASTQ + separator disagrees with its read header")
                sequence = _checked_sequence_bytes(seq_first.rstrip(b"\r\n"))
            else:
                lines = [seq_first, next_line]
                while True:
                    line = readline()
                    if not line:
                        raise ToolError("FASTQ sequence is missing its + separator")
                    if line.startswith(b"+"):
                        if len(line) > 2:
                            rep = line[1:].strip().split(None, 1)
                            if rep and rep[0] != ident_bytes:
                                raise ToolError("FASTQ + separator disagrees with its read header")
                        break
                    lines.append(line)
                sequence = _checked_sequence_bytes(b"".join(l.rstrip(b"\r\n") for l in lines))
            seq_len = len(sequence)
            qual_line = readline()
            if not qual_line:
                raise ToolError("truncated FASTQ quality")
            qual = qual_line.rstrip(b"\r\n")
            if len(qual) == seq_len:
                if _BAD_QUAL_BYTES.search(qual):
                    raise ToolError("invalid FASTQ quality character")
            else:
                if _BAD_QUAL_BYTES.search(qual):
                    raise ToolError("invalid FASTQ quality character")
                quality_length = len(qual)
                while quality_length < seq_len:
                    qline = readline()
                    if not qline:
                        raise ToolError("truncated FASTQ quality")
                    qchunk = qline.rstrip(b"\r\n")
                    if _BAD_QUAL_BYTES.search(qchunk):
                        raise ToolError("invalid FASTQ quality character")
                    quality_length += len(qchunk)
                if quality_length != seq_len:
                    raise ToolError("FASTQ sequence and quality lengths differ")
            yield ident_bytes.decode("utf-8"), sequence
            header = readline()
    else:
        raise ToolError("reads file is empty or not FASTA/FASTQ")


def read_records(stream):
    header = stream.readline()
    while header and not header.strip():
        header = stream.readline()
    if header.startswith(">"):
        lines = []
        while True:
            line = stream.readline()
            if not line or line.startswith(">"):
                identifier = header[1:].strip().split()
                if not identifier:
                    raise ToolError("empty FASTA read identifier")
                yield identifier[0], checked_sequence(lines)
                if not line:
                    break
                header, lines = line, []
            elif line.strip():
                lines.append(line)
    elif header.startswith("@"):
        while header:
            if not header.startswith("@") or not header[1:].strip():
                raise ToolError("invalid FASTQ read header")
            identifier = header[1:].strip().split()[0]
            lines = []
            while True:
                line = stream.readline()
                if not line:
                    raise ToolError("FASTQ sequence is missing its + separator")
                if line.startswith("+"):
                    repeated_id = line[1:].strip().split()
                    if repeated_id and repeated_id[0] != identifier:
                        raise ToolError("FASTQ + separator disagrees with its read header")
                    break
                lines.append(line)
            sequence = checked_sequence(lines)
            quality_length = 0
            while quality_length < len(sequence):
                line = stream.readline()
                if not line:
                    raise ToolError("truncated FASTQ quality")
                quality = line.rstrip("\r\n")
                if _BAD_QUAL_STR.search(quality):
                    raise ToolError("invalid FASTQ quality character")
                quality_length += len(quality)
            if quality_length != len(sequence):
                raise ToolError("FASTQ sequence and quality lengths differ")
            yield identifier, sequence
            header = stream.readline()
    else:
        raise ToolError("reads file is empty or not FASTA/FASTQ")


def _pigz_writer_threads(threads: int | None = None) -> int:
    if threads is not None:
        detected = int(threads)
    else:
        raw_granted = (os.environ.get("CGAT_REFINE_GRANTED_CPU") or "").strip()
        if raw_granted.isascii() and raw_granted.isdecimal() and int(raw_granted) >= 1:
            detected = int(raw_granted)
        else:
            try:
                detected = len(os.sched_getaffinity(0))
            except (AttributeError, OSError):
                detected = os.cpu_count() or 1
    return max(1, min(detected, 4))


@contextmanager
def _open_gzip_writer(path: Path, *, threads: int | None = None, use_pigz: bool = True):
    """Stream-compress into a deterministic gzip file using pigz -1 -n when available."""
    pigz = shutil.which("pigz") if use_pigz else None
    with path.open("xb", buffering=_IO_BUFFER_BYTES) as raw_mapping:
        if pigz:
            pigz_threads = _pigz_writer_threads(threads)
            proc = subprocess.Popen(
                [pigz, "-1", "-n", "-p", str(pigz_threads)],
                stdin=subprocess.PIPE,
                stdout=raw_mapping,
                stderr=subprocess.PIPE,
                bufsize=_IO_BUFFER_BYTES,
            )
            assert proc.stdin is not None
            finished_cleanly = False
            try:
                yield proc.stdin
                if not proc.stdin.closed:
                    proc.stdin.flush()
                finished_cleanly = True
            finally:
                try:
                    if not proc.stdin.closed:
                        proc.stdin.close()
                except OSError:
                    pass
                if not finished_cleanly and proc.poll() is None:
                    proc.terminate()
                stderr_data = proc.stderr.read() if proc.stderr is not None else b""
                if proc.stderr is not None:
                    proc.stderr.close()
                rc = proc.wait()
                if finished_cleanly and rc != 0:
                    msg = stderr_data.decode("utf-8", errors="replace").strip()
                    raise ToolError(f"failed to compress {path.name} with pigz: {msg or f'exit {rc}'}")
            return
        # Fixed gzip header makes the derived mapping content deterministic.
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_mapping, mtime=0, compresslevel=1) as compressed:
            with io.BufferedWriter(compressed, buffer_size=1 << 20) as buffered:
                yield buffered


def prepare_fasta(inputs: list[str], destination_root: Path, *, threads: int | None = None) -> dict:
    """Combine a selected technology's files once, under the caller's workspace lock.

    Cache identity binds input bytes, paths/order, conversion recipe and outputs.
    Source paths are not copied, renamed, edited, or deleted. Failed temporary
    conversion is removed, while a prior cache with wrong content is rejected.
    """
    paths = [Path(path).resolve(strict=True) for path in inputs]
    if not paths or len(set(paths)) != len(paths):
        raise ToolError("FASTA preparation requires unique input files")
    destination_root = Path(destination_root)
    strict = _strict_verify()
    large_input = (not strict) and any(path.stat().st_size >= _FAST_STAT_MIN_BYTES for path in paths)
    if large_input:
        reused = _find_fast_existing(paths, destination_root)
        if reused is not None:
            return reused
    identities, records, input_stats = {}, [], {}
    for path in paths:
        before = file_identity(path)
        sha256 = sha256_file(path) if strict else _fast_digest(path)
        if file_identity(path) != before:
            raise ToolError("reads changed during input fingerprinting")
        identities[path] = before
        input_stats[str(path)] = _stat_entry(path)
        records.append({"path": str(path), "sha256": sha256})
    binding = {"recipe": RECIPE, "converter_sha256": sha256_file(Path(__file__).resolve()), "inputs": records, "id_recipe": "cgat_<binding16>_<input_index>_<record_index>"}
    key = fingerprint(binding)
    destination = destination_root / key
    fasta_name = "reads_" + key[:16] + ".fa"
    index_name = fasta_name + ".fai"
    if destination.exists() or destination.is_symlink():
        receipt_path = destination / "conversion.json"
        if destination.is_symlink() or receipt_path.is_symlink() or not receipt_path.is_file():
            raise ToolError("incomplete existing reads conversion; preserve it for inspection instead of silently reusing")
        saved = json.loads(receipt_path.read_text())
        saved_out_stats = saved.get("output_stats") or {}
        bad_output = any(
            (destination / name).is_symlink()
            or (
                not _check_artifact_fast(destination / name, saved_out_stats.get(name))
                if (not strict and (destination / name).is_file() and (destination / name).stat().st_size >= _FAST_STAT_MIN_BYTES)
                else sha256_file(destination / name) != digest
            )
            for name, digest in saved.get("outputs", {}).items()
        )
        if (saved.get("binding") != binding or set(saved.get("outputs", {})) != {fasta_name, index_name, "read_ids.tsv.gz"} or bad_output):
            raise ToolError("existing reads conversion content changed; not reusable")
        if any(file_identity(path) != expected for path, expected in identities.items()):
            raise ToolError("reads changed while validating converted cache")
        return {**saved, "fasta": str(destination / fasta_name), "cache_hit": True}
    destination_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".reads-", dir=destination_root) as temporary:
        temporary = Path(temporary)
        reads_count, bases = 0, 0
        use_pigz = sum(info["size"] for info in input_stats.values()) >= _PIGZ_MIN_INPUT_BYTES
        with (temporary / fasta_name).open("xb", buffering=_IO_BUFFER_BYTES) as output, (temporary / index_name).open("xb", buffering=_IO_BUFFER_BYTES) as index:
            with _open_gzip_writer(temporary / "read_ids.tsv.gz", threads=threads, use_pigz=use_pigz) as compressed_bin:
                with io.TextIOWrapper(compressed_bin, encoding="utf-8", newline="") as mapping:
                    writer = csv.writer(mapping, delimiter="\t", lineterminator="\n")
                    writer.writerow(("converted_id", "input_index", "record_index", "original_id"))
                    key_prefix = key[:16]
                    offset = 0
                    for input_index, path in enumerate(paths, 1):
                        count = 0
                        with _open_reads_binary(path) as stream:
                            for count, (original_id, sequence) in enumerate(_read_records_binary(stream), 1):
                                record_id = f"cgat_{key_prefix}_{input_index}_{count}"
                                rid_bytes = record_id.encode("ascii")
                                seq_len = len(sequence)
                                hdr_bytes = b">" + rid_bytes + b"\n"
                                output.write(hdr_bytes)
                                offset += len(hdr_bytes)
                                output.write(sequence)
                                output.write(b"\n")
                                index.write(f"{record_id}\t{seq_len}\t{offset}\t{seq_len}\t{seq_len + 1}\n".encode("ascii"))
                                offset += seq_len + 1
                                writer.writerow((record_id, input_index, count, original_id))
                                reads_count += 1
                                bases += seq_len
                        if count == 0:
                            raise ToolError(f"reads file has no records: {path}")
            if output.tell() != offset:
                raise ToolError("internal FASTA offset accounting mismatch")
        if any(file_identity(path) != expected for path, expected in identities.items()):
            raise ToolError("reads changed during conversion")
        receipt = {"schema": "cgat.refinement-reads", "schema_version": 1, "binding": binding,
                   "reads": reads_count, "bases": bases,
                   "input_stats": input_stats,
                   "output_stats": {name: _stat_entry(temporary / name) for name in (fasta_name, index_name, "read_ids.tsv.gz")},
                   "outputs": {name: (sha256_file(temporary / name) if strict else _fast_digest(temporary / name)) for name in (fasta_name, index_name, "read_ids.tsv.gz")}}
        (temporary / "conversion.json").write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        if destination.exists() or destination.is_symlink():
            raise ToolError("reads conversion appeared concurrently; rerun under the workspace lock")
        for product in temporary.iterdir():
            product.chmod(product.stat().st_mode & ~0o222)
        # Move the complete directory as a unit. TemporaryDirectory only cleans up
        # its old path; the published conversion is retained for other tools.
        os.rename(temporary, destination)
    return {**receipt, "fasta": str(destination / fasta_name), "cache_hit": False}


def shared_cache(layout):
    """Keep permanent native evidence in the workspace; relocate only rebuildable inputs."""
    base = os.environ.get('CGAT_REFINEMENT_SCRATCH')
    if base:
        base = Path(base).expanduser().resolve()
        if base.is_relative_to(layout.root):
            raise ToolError('Refinement scratch must be outside the workspace')
        directory = base / ('cgat-refinement-' + fingerprint(str(layout.root))[:24])
    else:
        directory = layout.path('data/reads')
    cache = directory / 'converted'
    if directory.is_symlink() or cache.is_symlink():
        raise ToolError('Refusing redirected shared reads cache')
    return cache


def prepare_ont_quality_cache_dir(ont_conversion: dict) -> Path:
    """Return a validated species-level shared ONT quality cache directory alongside converted ONT FASTA."""
    if not isinstance(ont_conversion, dict) or not ont_conversion.get("fasta"):
        raise ToolError("ONT quality cache requires a converted ONT FASTA record")
    fasta = Path(ont_conversion["fasta"])
    parent = fasta.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ToolError("Refusing linked or missing converted ONT cache directory")
    cache_dir = parent / "ont-quality-cache-v1"
    if cache_dir.is_symlink():
        raise ToolError("Refusing linked ONT quality cache directory")
    if cache_dir.exists() and not cache_dir.is_dir():
        raise ToolError("ONT quality cache path exists and is not a directory")
    cache_dir.mkdir(exist_ok=True)
    if cache_dir.is_symlink() or not cache_dir.is_dir():
        raise ToolError("Refusing linked ONT quality cache directory")
    return cache_dir.resolve()


def prepare_degap_parts_for_pool(
    fasta_path: Path | str,
    reads_count: int,
    seal_sha256: str,
    *,
    expected_fasta_sha: str | None = None,
    cache_dir_name: str = 'degap-parts-v1',
) -> Path | None:
    """Split a sealed FASTA pool into reusable 100k-read DEGAP shards under an exclusive flock."""
    if type(reads_count) is not int or reads_count < 0:
        raise ToolError(f'Invalid DEGAP pool read count: {reads_count!r}')
    if not isinstance(cache_dir_name, str) or not cache_dir_name or Path(cache_dir_name).name != cache_dir_name:
        raise ToolError(f'Invalid DEGAP parts cache directory name: {cache_dir_name!r}')
    fasta = Path(fasta_path)
    if fasta.is_symlink():
        raise ToolError('linked DEGAP pool FASTA')
    if reads_count == 0:
        if fasta.is_file() and fasta.stat().st_size > 0:
            raise ToolError('DEGAP pool reports 0 reads but FASTA is non-empty')
        return None
    if not fasta.is_file() or fasta.stat().st_size <= 0:
        raise ToolError(f'Missing or empty DEGAP pool FASTA: {fasta}')
    parent = fasta.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ToolError('linked DEGAP cache directory')
    destination = parent / cache_dir_name
    lock_path = parent / f'.{cache_dir_name}.lock'
    if destination.is_symlink() or lock_path.is_symlink():
        raise ToolError('linked DEGAP cache directory')

    expected_chunks = (reads_count + 99999) // 100000
    strict = _strict_verify()
    fast_parts = (not strict) and fasta.stat().st_size >= _FAST_STAT_MIN_BYTES

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if destination.is_symlink():
            raise ToolError('linked DEGAP cache directory')
        if not destination.exists():
            with tempfile.TemporaryDirectory(dir=parent, prefix='.split-') as work:
                work = Path(work)
                alias = work / 'reads.fa'
                alias.symlink_to(fasta)
                chunks = work / 'parts'
                subprocess.run(['seqkit', 'split', str(alias), '-O', str(chunks), '--by-size',
                                '100000', '--two-pass', '-w', '0'], check=True)
                files = sorted(chunks.glob('*.fa*'), key=lambda p: int(p.stem.rsplit('_', 1)[1]))
                if len(files) != expected_chunks:
                    raise ToolError('Incomplete DEGAP split')
                outputs = {}
                if fast_parts:
                    for index, path in enumerate(files, 1):
                        name = f'chunk-{index:08d}.fa'
                        target = chunks / name
                        path.rename(target)
                        if not _check_artifact_fast(target):
                            raise ToolError(f'Malformed DEGAP split chunk: {name}')
                        outputs[name] = _fast_digest(target)
                else:
                    combined = hashlib.sha256()
                    for index, path in enumerate(files, 1):
                        sha = hashlib.sha256()
                        with path.open('rb') as stream:
                            for block in iter(lambda: stream.read(4*1024**2), b''):
                                combined.update(block)
                                sha.update(block)
                        name = f'chunk-{index:08d}.fa'
                        path.rename(chunks / name)
                        outputs[name] = sha.hexdigest()
                    if expected_fasta_sha is not None and combined.hexdigest() != expected_fasta_sha:
                        raise ToolError('DEGAP split does not reproduce normalized FASTA')
                receipt = dict(schema='cgat.degap-parts.v1', size=100000, conversion_sha256=seal_sha256, outputs=outputs)
                (chunks / 'parts.json').write_text(json.dumps(receipt, sort_keys=True) + '\n')
                for product in chunks.iterdir():
                    product.chmod(product.stat().st_mode & ~0o222)
                chunks.rename(destination)
        else:
            if not destination.is_dir():
                raise ToolError('Invalid DEGAP parts directory')
            manifest = destination / 'parts.json'
            if manifest.is_symlink() or not manifest.is_file():
                raise ToolError('Invalid DEGAP parts receipt')
            receipt = json.loads(manifest.read_text())
            files = sorted(p for p in destination.iterdir() if p != manifest)
            bad_parts = (
                any(p.is_symlink() or not p.is_file() or p.stat().st_size <= 0 or p.name != f'chunk-{i:08d}.fa'
                    for i, p in enumerate(files, 1))
                if fast_parts
                else (
                    any(p.is_symlink() or not p.is_file() or p.name != f'chunk-{i:08d}.fa'
                        for i, p in enumerate(files, 1))
                    or {p.name: sha256_file(p) for p in files} != receipt['outputs']
                )
            )
            if (receipt.get('schema') != 'cgat.degap-parts.v1' or receipt.get('size') != 100000 or
                    receipt.get('conversion_sha256') != seal_sha256 or len(files) != expected_chunks or
                    set(receipt.get('outputs', {})) != {p.name for p in files} or bad_parts):
                raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        return destination
    finally:
        os.close(fd)


def prepare_degap_parts(conversion):
    fasta = Path(conversion['fasta'])
    seal = sha256_file(fasta.parent / 'conversion.json')
    return prepare_degap_parts_for_pool(
        fasta,
        int(conversion['reads']),
        seal,
        expected_fasta_sha=conversion['outputs'][fasta.name],
        cache_dir_name='degap-parts-v1',
    )


def prepare_degap_parts_for_subtraction(sub_info: dict) -> Path | None:
    """Prepare or reuse cached degap-parts-v1 alongside a verified ReadSubtraction pool."""
    receipt_path = Path(sub_info['receipt_path'])
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise ToolError(f'Missing read-subtraction receipt: {receipt_path}')
    seal = sha256_file(receipt_path)
    if seal != sub_info['receipt_sha256']:
        raise ToolError(f'Tampered read-subtraction receipt: {receipt_path}')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    counts = receipt.get('counts') or {}
    reads_count = int(counts.get('output_reads') or 0)
    expected_sha = (receipt.get('output_fasta') or {}).get('sha256')
    return prepare_degap_parts_for_pool(
        Path(sub_info['output_fasta']),
        reads_count,
        seal,
        expected_fasta_sha=expected_sha,
        cache_dir_name='degap-parts-v1',
    )
