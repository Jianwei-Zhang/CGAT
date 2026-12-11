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
import stat
import tempfile
import subprocess

try:
    from run_orchestration import sha256_file
    from refinement_tools import ToolError, fingerprint
except ModuleNotFoundError:
    from .run_orchestration import sha256_file
    from .refinement_tools import ToolError, fingerprint

RECIPE = "cgat.reads-to-fasta.v2"
CONVERTER_SHA256 = hashlib.sha256(b"cgat.refinement-reads.converter.v2").hexdigest()
_COMPAT_CONVERTER_SHAS = (
    "9185dc6496a06a4b0287e2f5c1083b92d74b372749dbd447f0ea49d57c1d02f1",  # 2c32af65 refinement_reads.py
)
_FAST_STAT_MIN_BYTES = 1024 * 1024  # 1 MiB
_PIGZ_MIN_INPUT_BYTES = 64 * 1024  # 64 KiB: avoid subprocess fork overhead on tiny fixtures
_IO_BUFFER_BYTES = 4 * 1024 * 1024  # 4 MiB
_BAD_SEQ_STR = re.compile(r"[^ACGTRYSWKMBDHVN]")
_BAD_QUAL_STR = re.compile(r"[^\x21-\x7e]")
_BAD_SEQ_BYTES = re.compile(rb"[^ACGTRYSWKMBDHVN]")
_BAD_QUAL_BYTES = re.compile(rb"[^\x21-\x7e]")
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_STAT_KEYS = frozenset({"size", "mtime_ns", "ctime_ns", "dev", "ino"})


def _is_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _full_stat_identity(path: Path) -> dict:
    st = path.stat()
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "dev": st.st_dev,
        "ino": st.st_ino,
    }


def _is_stat_identity(value) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == _STAT_KEYS
        and all(type(v) is int and v >= 0 for v in value.values())
    )


def _walk_dir_nofollow(raw_path: Path) -> tuple[Path, int]:
    """Walk every component of raw_path from '/' with O_DIRECTORY|O_NOFOLLOW without resolving symlinks."""
    raw_str = os.fspath(raw_path)
    if not raw_str:
        raise ToolError("Empty cache directory path")
    if not os.path.isabs(raw_str):
        raw_str = os.path.join(os.getcwd(), raw_str)
    parts = [p for p in raw_str.split("/") if p and p != "."]
    if not parts:
        raise ToolError("Refusing root directory as cache root")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise ToolError("Refusing linked or invalid ONT quality cache directory") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        return Path(os.path.normpath("/" + "/".join(parts))), cur_fd
    except BaseException:
        if cur_fd >= 0:
            os.close(cur_fd)
        raise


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


def _shard_stat_digest(path: Path) -> str:
    st = path.stat()
    return hashlib.sha256(
        f"stat-v2:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_dev}:{st.st_ino}".encode()
    ).hexdigest()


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
    binding = {"recipe": RECIPE, "converter_sha256": CONVERTER_SHA256, "inputs": records, "id_recipe": "cgat_<binding16>_<input_index>_<record_index>"}
    key = fingerprint(binding)
    destination = destination_root / key
    fasta_name = "reads_" + key[:16] + ".fa"
    index_name = fasta_name + ".fai"

    def _reuse_if_valid(dest: Path, expected_binding: dict, f_name: str, idx_name: str) -> dict | None:
        if not (dest.exists() or dest.is_symlink()):
            return None
        receipt_path = dest / "conversion.json"
        if dest.is_symlink() or receipt_path.is_symlink() or not receipt_path.is_file():
            raise ToolError("incomplete existing reads conversion; preserve it for inspection instead of silently reusing")
        saved = json.loads(receipt_path.read_text())
        saved_out_stats = saved.get("output_stats") or {}
        bad_output = any(
            (dest / name).is_symlink()
            or (
                not _check_artifact_fast(dest / name, saved_out_stats.get(name))
                if (not strict and (dest / name).is_file() and (dest / name).stat().st_size >= _FAST_STAT_MIN_BYTES)
                else sha256_file(dest / name) != digest
            )
            for name, digest in saved.get("outputs", {}).items()
        )
        if (saved.get("binding") != expected_binding or set(saved.get("outputs", {})) != {f_name, idx_name, "read_ids.tsv.gz"} or bad_output):
            raise ToolError("existing reads conversion content changed; not reusable")
        if any(file_identity(path) != expected for path, expected in identities.items()):
            raise ToolError("reads changed while validating converted cache")
        return {**saved, "fasta": str(dest / f_name), "cache_hit": True}

    reused_primary = _reuse_if_valid(destination, binding, fasta_name, index_name)
    if reused_primary is not None:
        return reused_primary
    for compat_sha in _COMPAT_CONVERTER_SHAS:
        compat_binding = {**binding, "converter_sha256": compat_sha}
        compat_key = fingerprint(compat_binding)
        compat_dest = destination_root / compat_key
        compat_fasta = "reads_" + compat_key[:16] + ".fa"
        reused_compat = _reuse_if_valid(compat_dest, compat_binding, compat_fasta, compat_fasta + ".fai")
        if reused_compat is not None:
            return reused_compat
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


def prepare_ont_quality_cache_dir(ont_conversion: dict, *, cache_root: Path | None = None) -> Path:
    """Return a validated species-level shared ONT quality cache directory anchored at the conversion cache root."""
    if not isinstance(ont_conversion, dict) or not ont_conversion.get("fasta"):
        raise ToolError("ONT quality cache requires a converted ONT FASTA record")
    raw_fasta = os.fspath(ont_conversion["fasta"])
    if not raw_fasta or ".." in Path(raw_fasta).parts:
        raise ToolError("Invalid converted ONT FASTA path")
    fasta = Path(raw_fasta)
    parent = fasta.parent
    trusted_root = Path(cache_root) if cache_root is not None else parent.parent
    if ".." in trusted_root.parts:
        raise ToolError("Invalid converted reads cache root")
    if trusted_root.name == "converted" and trusted_root.parent.is_symlink():
        raise ToolError("Refusing linked shared reads cache directory")
    try:
        rel_parts = parent.relative_to(trusted_root).parts
    except ValueError as exc:
        raise ToolError("Converted ONT directory escapes trusted cache root") from exc
    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        raise ToolError("Invalid converted ONT cache path")

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fds = []
    try:
        lexical_root, root_fd = _walk_dir_nofollow(trusted_root)
        fds.append(root_fd)
        cur_fd = root_fd
        try:
            for part in rel_parts:
                cur_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                fds.append(cur_fd)
            # Verify the converted FASTA itself via the pinned parent dir_fd (no symlink following).
            fasta_st = os.lstat(fasta.name, dir_fd=cur_fd)
            if stat.S_ISLNK(fasta_st.st_mode) or not stat.S_ISREG(fasta_st.st_mode):
                raise ToolError("Refusing linked or missing converted ONT FASTA")
            created = False
            try:
                os.mkdir("ont-quality-cache-v1", 0o700, dir_fd=cur_fd)
                created = True
            except FileExistsError:
                pass
            leaf_fd = os.open("ont-quality-cache-v1", dir_flags, dir_fd=cur_fd)
            fds.append(leaf_fd)
            if created:
                os.fchmod(leaf_fd, 0o700)
        except ToolError:
            raise
        except OSError as exc:
            raise ToolError("Refusing linked or invalid ONT quality cache directory") from exc
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return lexical_root.joinpath(*rel_parts, "ont-quality-cache-v1")


def _stream_ordered_shards(files: list[Path], expected_reads: int) -> tuple[str, dict[str, str], int]:
    combined = hashlib.sha256()
    per_shard: dict[str, str] = {}
    total_records = 0
    total_bytes = 0
    expected_chunks = len(files)
    for idx, p in enumerate(files, 1):
        sha = hashlib.sha256()
        rec_count = 0
        prev_nl = True
        first_byte = None
        chunk_bytes = 0
        with p.open('rb') as stream:
            for block in iter(lambda: stream.read(4 * 1024**2), b''):
                if first_byte is None:
                    first_byte = block[:1]
                combined.update(block)
                sha.update(block)
                chunk_bytes += len(block)
                if prev_nl and block[:1] == b'>':
                    rec_count += 1
                rec_count += block.count(b'\n>')
                prev_nl = block.endswith(b'\n')
        if first_byte != b'>' or chunk_bytes <= 0:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        if (idx < expected_chunks and rec_count != 100000) or rec_count <= 0 or rec_count > 100000:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        total_records += rec_count
        total_bytes += chunk_bytes
        per_shard[p.name] = sha.hexdigest()
    if total_records != expected_reads:
        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
    return combined.hexdigest(), per_shard, total_bytes


def _write_parts_receipt_atomic(destination: Path, receipt: dict) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=destination, prefix='.parts-upgrade-', suffix='.json')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        tmp_path.chmod(0o444)
        os.replace(tmp_path, destination / 'parts.json')
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _verify_parts_receipt(
    fasta: Path,
    destination: Path,
    *,
    reads_count: int,
    seal_sha256: str,
    strict: bool,
    expected_fasta_sha: str | None = None,
    allow_legacy_upgrade: bool = False,
) -> None:
    if not destination.is_dir() or destination.is_symlink():
        raise ToolError('Invalid DEGAP parts directory')
    manifest = destination / 'parts.json'
    if manifest.is_symlink() or not manifest.is_file():
        raise ToolError('Invalid DEGAP parts receipt')
    receipt = json.loads(manifest.read_text())
    expected_chunks = (reads_count + 99999) // 100000
    files = sorted(p for p in destination.iterdir() if p != manifest and not p.name.startswith('.parts-upgrade-'))
    outputs = receipt.get('outputs')
    digest_mode = receipt.get('digest_mode')
    if (
        receipt.get('schema') != 'cgat.degap-parts.v1'
        or receipt.get('size') != 100000
        or receipt.get('conversion_sha256') != seal_sha256
        or not isinstance(outputs, dict)
        or digest_mode not in (None, 'sha256', 'stat-v2')
        or len(files) != expected_chunks
        or set(outputs) != {p.name for p in files}
    ):
        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
    if expected_fasta_sha is not None and not _is_hex64(expected_fasta_sha):
        raise ToolError('Invalid expected DEGAP pool SHA-256')
    total_size = 0
    for i, p in enumerate(files, 1):
        if p.is_symlink() or not p.is_file() or p.name != f'chunk-{i:08d}.fa':
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        st = p.stat()
        if st.st_size <= 0:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        with p.open('rb') as stream:
            if stream.read(1) != b'>':
                raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        total_size += st.st_size
    fasta_size = fasta.stat().st_size
    if total_size != fasta_size:
        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
    expected_is_true_sha = (
        expected_fasta_sha is not None
        and (strict or fasta_size < _FAST_STAT_MIN_BYTES or expected_fasta_sha != _fast_digest(fasta))
    )

    pool_sha = receipt.get('pool_sha256')
    pool_stat = receipt.get('pool_stat')
    sha_map = receipt.get('sha256_outputs') if digest_mode == 'stat-v2' else (receipt.get('sha256_outputs') or outputs)
    has_v2_fields = (
        digest_mode in ('sha256', 'stat-v2')
        and _is_hex64(pool_sha)
        and _is_stat_identity(pool_stat)
        and type(receipt.get('total_bytes')) is int
        and receipt['total_bytes'] == fasta_size
        and isinstance(sha_map, dict)
        and set(sha_map) == {p.name for p in files}
        and all(_is_hex64(v) for v in sha_map.values())
        and all(_is_hex64(v) for v in outputs.values())
    )

    if not has_v2_fields:
        # Never grandfather legacy stat-v1 or incomplete parts receipts as content proof:
        # stream-verify exact ordered content and record count against the sealed pool once.
        if 'total_bytes' in receipt and (type(receipt['total_bytes']) is not int or receipt['total_bytes'] != fasta_size):
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        combined_sha, per_shard, streamed_bytes = _stream_ordered_shards(files, reads_count)
        actual_pool_sha = sha256_file(fasta)
        if streamed_bytes != fasta_size or combined_sha != actual_pool_sha:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        if expected_is_true_sha and actual_pool_sha != expected_fasta_sha:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        for p in files:
            recorded = outputs[p.name]
            size = p.stat().st_size
            if digest_mode == 'stat-v2':
                actual_fast = per_shard[p.name] if size < _FAST_STAT_MIN_BYTES else _shard_stat_digest(p)
                if actual_fast != recorded:
                    raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
            elif digest_mode == 'sha256':
                if per_shard[p.name] != recorded:
                    raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
            else:
                if size < _FAST_STAT_MIN_BYTES:
                    if per_shard[p.name] != recorded:
                        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
                elif recorded != _fast_digest(p) and recorded != per_shard[p.name]:
                    raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        if allow_legacy_upgrade:
            fast_parts = (not strict) and fasta_size >= _FAST_STAT_MIN_BYTES
            if fast_parts:
                upgraded_outputs = {
                    p.name: (per_shard[p.name] if p.stat().st_size < _FAST_STAT_MIN_BYTES else _shard_stat_digest(p))
                    for p in files
                }
                upgraded_mode = 'stat-v2'
            else:
                upgraded_outputs = dict(per_shard)
                upgraded_mode = 'sha256'
            upgraded = dict(
                schema='cgat.degap-parts.v1',
                size=100000,
                conversion_sha256=seal_sha256,
                pool_sha256=actual_pool_sha,
                pool_stat=_full_stat_identity(fasta),
                total_bytes=fasta_size,
                reads=reads_count,
                digest_mode=upgraded_mode,
                outputs=upgraded_outputs,
                sha256_outputs=per_shard,
            )
            _write_parts_receipt_atomic(destination, upgraded)
        return

    if expected_is_true_sha and pool_sha != expected_fasta_sha:
        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')

    current_pool_stat = _full_stat_identity(fasta)
    need_full_verify = strict or (pool_stat != current_pool_stat)
    if need_full_verify:
        actual_pool_sha = sha256_file(fasta)
        if actual_pool_sha != pool_sha or (expected_is_true_sha and actual_pool_sha != expected_fasta_sha):
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        combined_sha, per_shard, streamed_bytes = _stream_ordered_shards(files, reads_count)
        if streamed_bytes != fasta_size or combined_sha != actual_pool_sha or per_shard != sha_map:
            raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
        if digest_mode == 'stat-v2':
            refreshed_outputs = {
                p.name: (per_shard[p.name] if p.stat().st_size < _FAST_STAT_MIN_BYTES else _shard_stat_digest(p))
                for p in files
            }
            if allow_legacy_upgrade and (pool_stat != current_pool_stat or refreshed_outputs != outputs):
                # Every shard and the full pool already passed cryptographic SHA-256
                # verification above; refresh node-local stat-v2 metadata (e.g. when
                # shared Lustre/GPFS mounts report different st_dev across compute nodes).
                refreshed = dict(receipt, pool_stat=current_pool_stat, outputs=refreshed_outputs)
                _write_parts_receipt_atomic(destination, refreshed)
    else:
        for p in files:
            recorded = outputs[p.name]
            size = p.stat().st_size
            if digest_mode == 'stat-v2':
                actual = sha256_file(p) if size < _FAST_STAT_MIN_BYTES else _shard_stat_digest(p)
                if actual != recorded:
                    if sha256_file(p) != sha_map[p.name]:
                        raise ToolError('Existing DEGAP parts changed; preserve them for inspection')
            else:
                if sha256_file(p) != recorded:
                    raise ToolError('Existing DEGAP parts changed; preserve them for inspection')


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
    if expected_fasta_sha is not None and not _is_hex64(expected_fasta_sha):
        raise ToolError(f'Invalid expected DEGAP pool SHA-256: {expected_fasta_sha!r}')
    fasta = Path(fasta_path)
    if fasta.is_symlink():
        raise ToolError('linked DEGAP pool FASTA')
    if not fasta.is_file():
        raise ToolError(f'Missing DEGAP pool FASTA: {fasta}')
    if reads_count == 0:
        if fasta.stat().st_size != 0:
            raise ToolError('DEGAP pool reports 0 reads but FASTA is non-empty')
        if expected_fasta_sha is not None:
            if expected_fasta_sha != _EMPTY_SHA256 or sha256_file(fasta) != expected_fasta_sha:
                raise ToolError('Empty DEGAP pool FASTA does not match sealed digest')
        return None
    if fasta.stat().st_size <= 0:
        raise ToolError(f'Empty DEGAP pool FASTA: {fasta}')
    parent = fasta.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ToolError('linked DEGAP cache directory')
    destination = parent / cache_dir_name
    lock_path = parent / f'.{cache_dir_name}.lock'
    if destination.is_symlink() or lock_path.is_symlink():
        raise ToolError('linked DEGAP cache directory')

    expected_chunks = (reads_count + 99999) // 100000
    strict = _strict_verify()

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if destination.is_symlink():
            raise ToolError('linked DEGAP cache directory')
        if not destination.exists():
            pool_stat_before = _full_stat_identity(fasta)
            fast_parts = (not strict) and pool_stat_before['size'] >= _FAST_STAT_MIN_BYTES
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
                combined = hashlib.sha256()
                sha256_outputs = {}
                renamed = []
                total_records = 0
                total_bytes = 0
                for index, path in enumerate(files, 1):
                    sha = hashlib.sha256()
                    rec_count = 0
                    prev_nl = True
                    first_byte = None
                    chunk_bytes = 0
                    with path.open('rb') as stream:
                        for block in iter(lambda: stream.read(4 * 1024**2), b''):
                            if first_byte is None:
                                first_byte = block[:1]
                            combined.update(block)
                            sha.update(block)
                            chunk_bytes += len(block)
                            if prev_nl and block[:1] == b'>':
                                rec_count += 1
                            rec_count += block.count(b'\n>')
                            prev_nl = block.endswith(b'\n')
                    if first_byte != b'>' or chunk_bytes <= 0:
                        raise ToolError(f'Malformed DEGAP split chunk: chunk-{index:08d}.fa')
                    if (index < expected_chunks and rec_count != 100000) or rec_count <= 0 or rec_count > 100000:
                        raise ToolError(f'Unexpected record count {rec_count} in chunk-{index:08d}.fa')
                    total_records += rec_count
                    total_bytes += chunk_bytes
                    name = f'chunk-{index:08d}.fa'
                    target = chunks / name
                    path.rename(target)
                    target.chmod(target.stat().st_mode & ~0o222)
                    sha256_outputs[name] = sha.hexdigest()
                    renamed.append((name, target))
                pool_stat_after = _full_stat_identity(fasta)
                if pool_stat_after != pool_stat_before:
                    raise ToolError('DEGAP pool FASTA changed during split')
                if total_records != reads_count or total_bytes != pool_stat_after['size']:
                    raise ToolError('DEGAP split does not match sealed pool size or record count')
                pool_sha = combined.hexdigest()
                if expected_fasta_sha is not None and (strict or pool_stat_after['size'] < _FAST_STAT_MIN_BYTES or expected_fasta_sha != _fast_digest(fasta)):
                    expected_content_sha = expected_fasta_sha
                else:
                    expected_content_sha = sha256_file(fasta)
                if pool_sha != expected_content_sha:
                    raise ToolError('DEGAP split does not reproduce normalized FASTA')
                if fast_parts:
                    outputs = {
                        name: (sha256_outputs[name] if target.stat().st_size < _FAST_STAT_MIN_BYTES else _shard_stat_digest(target))
                        for name, target in renamed
                    }
                    digest_mode = 'stat-v2'
                else:
                    outputs = dict(sha256_outputs)
                    digest_mode = 'sha256'
                receipt = dict(
                    schema='cgat.degap-parts.v1',
                    size=100000,
                    conversion_sha256=seal_sha256,
                    pool_sha256=pool_sha,
                    pool_stat=pool_stat_after,
                    total_bytes=total_bytes,
                    reads=reads_count,
                    digest_mode=digest_mode,
                    outputs=outputs,
                    sha256_outputs=sha256_outputs,
                )
                receipt_file = chunks / 'parts.json'
                receipt_file.write_text(json.dumps(receipt, sort_keys=True) + '\n')
                receipt_file.chmod(receipt_file.stat().st_mode & ~0o222)
                chunks.rename(destination)
        else:
            _verify_parts_receipt(
                fasta,
                destination,
                reads_count=reads_count,
                seal_sha256=seal_sha256,
                strict=strict,
                expected_fasta_sha=expected_fasta_sha,
                allow_legacy_upgrade=True,
            )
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
    counts = receipt.get('counts')
    if not isinstance(counts, dict) or 'output_reads' not in counts:
        raise ToolError(f'Read-subtraction receipt missing counts.output_reads: {receipt_path}')
    raw_reads = counts['output_reads']
    if type(raw_reads) is not int or raw_reads < 0:
        raise ToolError(f'Invalid read-subtraction counts.output_reads: {raw_reads!r}')
    out_meta = receipt.get('output_fasta')
    if not isinstance(out_meta, dict) or not out_meta.get('path'):
        raise ToolError(f'Read-subtraction receipt missing output_fasta metadata: {receipt_path}')
    expected_sha = out_meta.get('sha256')
    if not _is_hex64(expected_sha):
        raise ToolError(f'Read-subtraction receipt missing or invalid output_fasta.sha256: {receipt_path}')
    size_fields = [k for k in ('size', 'bytes') if k in out_meta]
    if not size_fields:
        raise ToolError(f'Read-subtraction receipt missing output_fasta byte size: {receipt_path}')
    output_fasta = Path(sub_info['output_fasta'])
    if output_fasta.is_symlink() or not output_fasta.is_file():
        raise ToolError(f'Missing or linked read-subtraction output FASTA: {output_fasta}')
    if str(output_fasta.resolve()) != str(Path(out_meta['path']).resolve()):
        raise ToolError(f'Read-subtraction output FASTA does not match receipt: {output_fasta}')
    actual_size = output_fasta.stat().st_size
    for field in size_fields:
        val = out_meta[field]
        if type(val) is not int or val < 0 or val != actual_size:
            raise ToolError(f'Read-subtraction output_fasta.{field} contradicts FASTA size: {receipt_path}')
    if raw_reads == 0:
        if actual_size != 0 or expected_sha != _EMPTY_SHA256 or sha256_file(output_fasta) != _EMPTY_SHA256:
            raise ToolError(f'Empty read-subtraction pool contradicts sealed digest or size: {receipt_path}')
    else:
        if actual_size <= 0 or expected_sha == _EMPTY_SHA256:
            raise ToolError(f'Non-empty read-subtraction pool contradicts empty size or digest: {receipt_path}')
    return prepare_degap_parts_for_pool(
        output_fasta,
        raw_reads,
        seal,
        expected_fasta_sha=expected_sha,
        cache_dir_name='degap-parts-v1',
    )
