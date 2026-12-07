"""Shared pre-filter literal SAM alignment cache for telomere refiners.

Caches the exact ordered literal SAM byte stream emitted by:
    minimap2 -ax map-{hifi|ont} -I 8G <mapping_flags> -t <threads> <ref> <reads>
      | samtools view -h -L <targets.bed> -

Never caches filtered BAMs, never converts BAM->SAM, never normalizes headers,
never reorders records, and never collapses or sorts BED intervals. Every
optional tag, @PG line, and supplementary record is preserved byte-for-byte.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import threading
import uuid
from typing import BinaryIO, Iterator

try:
    from project_minimap import mapping_flags
    from refinement_commit import sync_tree
    from refinement_tools import fingerprint
    from run_orchestration import sha256_file
    from workspace_migration import durable_json, rename_synced, sync_directories
except ModuleNotFoundError:
    from .project_minimap import mapping_flags
    from .refinement_commit import sync_tree
    from .refinement_tools import fingerprint
    from .run_orchestration import sha256_file
    from .workspace_migration import durable_json, rename_synced, sync_directories

KEY_SCHEMA = "cgat.telomere-alignment-cache-key.v1"
RECEIPT_SCHEMA = "cgat.telomere-alignment-producer.v1"
SUPPORTED_PLATFORMS = frozenset({"hifi", "ont"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEADER_TAG_RE = re.compile(rb"^@[A-Z]{2}$")
_CHUNK_SIZE = 256 * 1024
_DEFAULT_MIN_FREE_FLOOR = 16 * 1024 * 1024
_DEFAULT_MIN_FREE_CAP = 512 * 1024 * 1024

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[tuple[str, str], threading.Lock] = {}


class AlignmentCacheError(ValueError):
    """Fail-closed integrity or contract error in the telomere alignment cache."""


class CacheQuotaError(AlignmentCacheError):
    """Insufficient scratch headroom or configured cache quota exceeded."""


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _fingerprint_source(path: Path, label: str, *, allow_symlink: bool = False) -> tuple[tuple[int, int, int, int], str, int]:
    if not allow_symlink and path.is_symlink():
        raise AlignmentCacheError(f"{label} must not be a symlink: {path}")
    if not path.is_file():
        raise AlignmentCacheError(f"{label} is missing or not a regular file: {path}")
    before = _file_identity(path)
    digest = sha256_file(path)
    after = _file_identity(path)
    if after != before:
        raise AlignmentCacheError(f"{label} changed while fingerprinting: {path}")
    return before, digest, before[2]


def _relative_arg(path: Path, cwd: Path) -> str:
    if not path.is_absolute():
        return path.as_posix()
    try:
        return path.relative_to(cwd).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(cwd.resolve()).as_posix()
        except ValueError:
            return str(path)


def _probe_tool_version(binary: Path, args: list[str], env: dict[str, str]) -> str:
    try:
        proc = subprocess.run(
            [str(binary), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    text = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0 or not text:
        return "unknown"
    return text.splitlines()[0].strip()[:200]


def _process_lock_for(cache_root: Path, key: str) -> threading.Lock:
    token = (str(cache_root.resolve()), key)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(token)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[token] = lock
        return lock


class _SamStreamValidator:
    """Constant-memory validator for literal ordered SAM byte streams.

    Accepts header-only alignments (zero alignment records) as long as the
    stream begins with a valid @HD or @SQ header and ends on a newline.
    Never modifies or normalizes any bytes.
    """

    def __init__(self) -> None:
        self.total_bytes = 0
        self.header_lines = 0
        self.alignment_records = 0
        self._in_header = True
        self._line_index = 0
        self._prefix = bytearray()
        self._line_len = 0
        self._line_tabs = 0
        self._last_byte = b""

    def _finish_line(self) -> None:
        self._line_index += 1
        if self._line_len == 0:
            raise AlignmentCacheError("SAM stream contains an empty line")
        if self._line_index == 1:
            if not (self._prefix.startswith(b"@HD\t") or self._prefix.startswith(b"@SQ\t")):
                raise AlignmentCacheError("SAM stream must start with a valid @HD or @SQ header line")
        is_header = self._prefix.startswith(b"@")
        if is_header:
            if not self._in_header:
                raise AlignmentCacheError("SAM header line appeared after alignment records")
            if len(self._prefix) < 3 or not _HEADER_TAG_RE.fullmatch(bytes(self._prefix[:3])):
                raise AlignmentCacheError("SAM stream contains malformed header tag")
            tag = bytes(self._prefix[:3])
            if tag == b"@CO":
                if self._line_len > 3 and self._prefix[3:4] != b"\t":
                    raise AlignmentCacheError("SAM @CO header line must be tab-delimited")
            else:
                if len(self._prefix) < 4 or self._prefix[3:4] != b"\t":
                    raise AlignmentCacheError("SAM header line must be tab-delimited")
            self.header_lines += 1
        else:
            self._in_header = False
            if self._line_tabs < 10:
                raise AlignmentCacheError("SAM alignment record has fewer than 11 mandatory tab-separated fields")
            self.alignment_records += 1
        self._prefix.clear()
        self._line_len = 0
        self._line_tabs = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self._last_byte = chunk[-1:]
        pos = 0
        n = len(chunk)
        while pos < n:
            nl = chunk.find(b"\n", pos)
            end = n if nl == -1 else nl
            segment = chunk[pos:end]
            if len(self._prefix) < 4 and segment:
                need = 4 - len(self._prefix)
                self._prefix.extend(segment[:need])
            self._line_len += len(segment)
            if not self._in_header or (self._prefix and not self._prefix.startswith(b"@")):
                self._line_tabs += segment.count(b"\t")
            if nl != -1:
                self._finish_line()
                pos = nl + 1
            else:
                pos = n

    def finish(self) -> None:
        if self.total_bytes == 0:
            raise AlignmentCacheError("SAM stream is empty")
        if self._last_byte != b"\n" or self._line_len > 0:
            raise AlignmentCacheError("SAM stream is truncated (missing trailing newline)")
        if self.header_lines < 1:
            raise AlignmentCacheError("SAM stream is missing header lines")


class _HashingWriter:
    """Pass-through binary writer that computes SHA-256 and byte count of written bytes."""

    def __init__(self, wrapped: BinaryIO) -> None:
        self._wrapped = wrapped
        self._hasher = hashlib.sha256()
        self.byte_count = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        written = self._wrapped.write(raw)
        if written is None:
            written = len(raw)
        self._hasher.update(raw[:written])
        self.byte_count += written
        return written

    def flush(self) -> None:
        self._wrapped.flush()

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class _HashingReader:
    """Pass-through binary reader that hashes raw stored bytes as they are consumed."""

    def __init__(self, wrapped: BinaryIO) -> None:
        self._wrapped = wrapped
        self._hasher = hashlib.sha256()
        self.byte_count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._wrapped.read(size)
        if data:
            self._hasher.update(data)
            self.byte_count += len(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        fn = getattr(self._wrapped, "read1", self._wrapped.read)
        data = fn(size)
        if data:
            self._hasher.update(data)
            self.byte_count += len(data)
        return data

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        self._wrapped.close()

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class _VerifiedSamStream:
    """Binary stream yielding exact literal SAM bytes and verifying SHA-256 at EOF."""

    def __init__(self, sam_path: Path, *, compressed: bool, expected_uncompressed_sha256: str, expected_stored_sha256: str) -> None:
        if sam_path.is_symlink() or not sam_path.is_file():
            raise AlignmentCacheError(f"cached SAM file is missing or symlinked: {sam_path}")
        self._raw = sam_path.open("rb")
        self._stored_reader = _HashingReader(self._raw)
        try:
            self._stream: BinaryIO = (
                gzip.GzipFile(mode="rb", fileobj=self._stored_reader) if compressed else self._stored_reader  # type: ignore[assignment]
            )
        except BaseException:
            self._raw.close()
            raise
        self._compressed = compressed
        self._expected_uncompressed = expected_uncompressed_sha256
        self._expected_stored = expected_stored_sha256
        self._uncompressed_hasher = hashlib.sha256()
        self._verified = False
        self._closed = False

    def _verify_eof(self) -> None:
        if self._verified:
            return
        # Drain any remaining raw bytes (e.g. gzip trailer / trailing garbage check)
        if self._compressed:
            while self._stored_reader.read(_CHUNK_SIZE):
                pass
        if self._stored_reader.hexdigest() != self._expected_stored:
            raise AlignmentCacheError("cached SAM stored bytes checksum mismatch")
        if self._uncompressed_hasher.hexdigest() != self._expected_uncompressed:
            raise AlignmentCacheError("cached SAM uncompressed bytes checksum mismatch")
        self._verified = True

    def read(self, size: int = -1) -> bytes:
        try:
            data = self._stream.read(size)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise AlignmentCacheError(f"corrupt cached SAM stream: {exc}") from exc
        if data:
            self._uncompressed_hasher.update(data)
            if size is None or size < 0:
                self._verify_eof()
            return data
        if size != 0:
            self._verify_eof()
        return b""

    def __iter__(self) -> Iterator[bytes]:
        while True:
            chunk = self.read(_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                if self._compressed:
                    self._stream.close()
            finally:
                self._raw.close()

    def __enter__(self) -> "_VerifiedSamStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


@dataclass(frozen=True)
class CachedSamResult:
    """Validated handle to a cached pre-filter literal SAM stream."""

    key: str
    sam_path: Path
    compressed: bool
    uncompressed_sha256: str
    stored_sha256: str
    producer_receipt_path: Path
    producer_receipt_sha256: str
    reused: bool
    uncompressed_bytes: int = 0
    stored_bytes: int = 0

    def open_stream(self) -> _VerifiedSamStream:
        """Open a binary stream yielding the exact literal uncompressed SAM bytes."""
        return _VerifiedSamStream(
            self.sam_path,
            compressed=self.compressed,
            expected_uncompressed_sha256=self.uncompressed_sha256,
            expected_stored_sha256=self.stored_sha256,
        )


def validate_producer_receipt(receipt_path: Path, expected_sha256: str) -> dict:
    """Cryptographically validate a producer receipt without requiring scratch SAM bytes on disk.

    Raises ValueError (AlignmentCacheError) on any checksum mismatch, symlink,
    malformed schema, or key/binding inconsistency.
    """
    if not _is_hex64(expected_sha256):
        raise AlignmentCacheError("expected producer receipt SHA-256 must be a 64-char hex digest")
    path = Path(receipt_path)
    if path.is_symlink() or not path.is_file():
        raise AlignmentCacheError(f"producer receipt is missing or symlinked: {path}")
    actual_sha = sha256_file(path)
    if actual_sha != expected_sha256:
        raise AlignmentCacheError(
            f"producer receipt checksum mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AlignmentCacheError(f"invalid producer receipt JSON: {exc}") from exc
    if not isinstance(receipt, dict):
        raise AlignmentCacheError("producer receipt must be a JSON object")
    if receipt.get("schema") != RECEIPT_SCHEMA or receipt.get("schema_version") != 1:
        raise AlignmentCacheError("unsupported producer receipt schema")

    key = receipt.get("key")
    binding = receipt.get("binding")
    if not _is_hex64(key) or not isinstance(binding, dict):
        raise AlignmentCacheError("producer receipt missing valid key or binding")
    if binding.get("schema") != KEY_SCHEMA:
        raise AlignmentCacheError("unsupported producer receipt key binding schema")
    if binding.get("platform") not in SUPPORTED_PLATFORMS:
        raise AlignmentCacheError("producer receipt has unsupported platform")
    for argv_field in ("minimap2_argv", "samtools_argv"):
        argv = binding.get(argv_field)
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise AlignmentCacheError(f"producer receipt has invalid {argv_field}")
    threads = binding.get("threads")
    if type(threads) is not int or threads < 1:
        raise AlignmentCacheError("producer receipt has invalid threads")
    if not isinstance(binding.get("mapper_policy"), dict):
        raise AlignmentCacheError("producer receipt has invalid mapper_policy")
    if not isinstance(binding.get("parent_lineage"), dict):
        raise AlignmentCacheError("producer receipt has invalid parent_lineage")
    target_ends = binding.get("target_ends")
    if not isinstance(target_ends, list) or not all(isinstance(e, str) for e in target_ends):
        raise AlignmentCacheError("producer receipt has invalid target_ends")
    for digest_field in (
        "ref_fasta_sha256",
        "ref_fai_sha256",
        "targets_bed_sha256",
        "converted_fasta_sha256",
        "conversion_binding_sha256",
        "mapper_binary_sha256",
        "samtools_binary_sha256",
    ):
        if not _is_hex64(binding.get(digest_field)):
            raise AlignmentCacheError(f"producer receipt has invalid {digest_field}")
    if fingerprint(binding) != key:
        raise AlignmentCacheError("producer receipt key does not match binding digest")

    artifact = receipt.get("artifact")
    if not isinstance(artifact, dict):
        raise AlignmentCacheError("producer receipt missing artifact section")
    filename = artifact.get("filename")
    compressed = artifact.get("compressed")
    if filename not in {"alignment.sam.gz", "alignment.sam"} or type(compressed) is not bool:
        raise AlignmentCacheError("producer receipt has invalid artifact filename or compression flag")
    if compressed != filename.endswith(".gz"):
        raise AlignmentCacheError("producer receipt compression flag disagrees with filename")
    if not _is_hex64(artifact.get("stored_sha256")) or not _is_hex64(artifact.get("uncompressed_sha256")):
        raise AlignmentCacheError("producer receipt has invalid artifact SHA-256 digests")
    stored_bytes = artifact.get("stored_bytes")
    uncompressed_bytes = artifact.get("uncompressed_bytes")
    header_lines = artifact.get("header_lines")
    alignment_records = artifact.get("alignment_records")
    if (
        type(stored_bytes) is not int
        or stored_bytes <= 0
        or type(uncompressed_bytes) is not int
        or uncompressed_bytes <= 0
        or type(header_lines) is not int
        or header_lines < 1
        or type(alignment_records) is not int
        or alignment_records < 0
    ):
        raise AlignmentCacheError("producer receipt has invalid artifact size or record counts")
    if not compressed and (
        artifact["stored_sha256"] != artifact["uncompressed_sha256"] or stored_bytes != uncompressed_bytes
    ):
        raise AlignmentCacheError("uncompressed producer receipt stored and uncompressed metadata disagree")

    exit_codes = receipt.get("exit_codes")
    if exit_codes != {"minimap2": 0, "samtools": 0}:
        raise AlignmentCacheError("producer receipt does not prove zero exit codes for both subprocesses")

    return receipt


class TelomereAlignmentCache:
    """Single-flight, content-addressed cache for pre-filter telomere SAM streams."""

    def __init__(
        self,
        cache_root: Path,
        *,
        compress: bool = True,
        compresslevel: int = 1,
        min_free_bytes: int | None = None,
        max_cache_bytes: int | None = None,
    ) -> None:
        self.cache_root = Path(cache_root)
        if self.cache_root.is_symlink():
            raise AlignmentCacheError(f"alignment cache root must not be a symlink: {self.cache_root}")
        self.compress = bool(compress)
        self.compresslevel = int(compresslevel)
        if not 1 <= self.compresslevel <= 9:
            raise ValueError("compresslevel must be between 1 and 9")
        self.min_free_bytes = min_free_bytes
        self.max_cache_bytes = max_cache_bytes

    def _ensure_dir_safe(self, path: Path) -> None:
        if path.is_symlink():
            raise AlignmentCacheError(f"alignment cache directory must not be a symlink: {path}")
        if path.is_dir():
            return
        missing: list[Path] = []
        cursor = path
        while not cursor.exists():
            if cursor.is_symlink():
                raise AlignmentCacheError(f"alignment cache ancestor is a broken symlink: {cursor}")
            missing.append(cursor)
            cursor = cursor.parent
        if cursor.is_symlink() or not cursor.is_dir():
            raise AlignmentCacheError(f"alignment cache parent is not a regular directory: {cursor}")
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700, exist_ok=True)
            except FileExistsError:
                pass
            if directory.is_symlink() or not directory.is_dir():
                raise AlignmentCacheError(f"alignment cache path is not a regular directory: {directory}")
            sync_directories(directory.parent)

    def _ensure_root(self) -> None:
        self._ensure_dir_safe(self.cache_root)
        self._ensure_dir_safe(self.cache_root / ".locks")

    @contextmanager
    def _key_lock(self, key: str) -> Iterator[None]:
        self._ensure_root()
        thread_lock = _process_lock_for(self.cache_root, key)
        lock_path = self.cache_root / ".locks" / f"{key}.lock"
        if lock_path.is_symlink():
            raise AlignmentCacheError(f"alignment cache lock file must not be a symlink: {lock_path}")
        with thread_lock:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _cleanup_interrupted_staging(self, key: str) -> None:
        prefix = f".staging-{key}-"
        for child in list(self.cache_root.iterdir()):
            if child.name.startswith(prefix):
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
        sync_directories(self.cache_root)

    def _check_quota(self, estimated_input_bytes: int) -> None:
        self._ensure_root()
        usage = shutil.disk_usage(self.cache_root)
        if self.min_free_bytes is not None:
            required = self.min_free_bytes
        else:
            required = max(_DEFAULT_MIN_FREE_FLOOR, min(estimated_input_bytes, _DEFAULT_MIN_FREE_CAP))
        if usage.free < required:
            raise CacheQuotaError(
                f"insufficient free space for telomere alignment cache: free={usage.free} < required={required}"
            )
        if self.max_cache_bytes is not None:
            used = 0
            for root_dir, _, files in os.walk(self.cache_root, followlinks=False):
                for name in files:
                    p = Path(root_dir) / name
                    if not p.is_symlink():
                        try:
                            used += p.stat().st_size
                        except FileNotFoundError:
                            pass
            if used >= self.max_cache_bytes:
                raise CacheQuotaError(
                    f"telomere alignment cache size quota reached: used={used} >= max={self.max_cache_bytes}"
                )

    def _validate_entry(self, entry_dir: Path, expected_key: str, expected_binding: dict, *, reused: bool) -> CachedSamResult:
        if entry_dir.is_symlink() or not entry_dir.is_dir():
            raise AlignmentCacheError(f"cached alignment entry is invalid or symlinked: {entry_dir}")
        receipt_path = entry_dir / "producer.json"
        if receipt_path.is_symlink() or not receipt_path.is_file():
            raise AlignmentCacheError(f"cached alignment entry missing producer receipt: {entry_dir}")
        receipt_sha = sha256_file(receipt_path)
        receipt = validate_producer_receipt(receipt_path, receipt_sha)
        if receipt["key"] != expected_key or receipt["binding"] != expected_binding:
            raise AlignmentCacheError("cached alignment producer receipt does not match requested cache key")

        artifact = receipt["artifact"]
        sam_name = artifact["filename"]
        expected_entries = {"producer.json", sam_name}
        actual_entries = {p.name for p in entry_dir.iterdir()}
        if actual_entries != expected_entries:
            raise AlignmentCacheError(
                f"cached alignment entry contains unexpected or missing files: {sorted(actual_entries)}"
            )
        sam_path = entry_dir / sam_name
        if sam_path.is_symlink() or not sam_path.is_file():
            raise AlignmentCacheError(f"cached SAM artifact is missing or symlinked: {sam_path}")

        compressed = artifact["compressed"]
        validator = _SamStreamValidator()
        uncompressed_hasher = hashlib.sha256()
        try:
            with sam_path.open("rb") as raw:
                stored_reader = _HashingReader(raw)
                stream: BinaryIO = (
                    gzip.GzipFile(mode="rb", fileobj=stored_reader) if compressed else stored_reader  # type: ignore[assignment]
                )
                try:
                    while True:
                        chunk = stream.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        uncompressed_hasher.update(chunk)
                        validator.feed(chunk)
                    if compressed:
                        # Drain trailing bytes so stored_reader hashes the entire file.
                        while stored_reader.read(_CHUNK_SIZE):
                            pass
                finally:
                    if compressed:
                        stream.close()
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise AlignmentCacheError(f"cached SAM artifact failed decompression/read: {exc}") from exc

        validator.finish()
        actual_stored_sha = stored_reader.hexdigest()
        actual_uncompressed_sha = uncompressed_hasher.hexdigest()
        if (
            actual_stored_sha != artifact["stored_sha256"]
            or stored_reader.byte_count != artifact["stored_bytes"]
            or actual_uncompressed_sha != artifact["uncompressed_sha256"]
            or validator.total_bytes != artifact["uncompressed_bytes"]
            or validator.header_lines != artifact["header_lines"]
            or validator.alignment_records != artifact["alignment_records"]
        ):
            raise AlignmentCacheError("cached SAM artifact integrity check failed (tampered or corrupt bytes)")

        return CachedSamResult(
            key=expected_key,
            sam_path=sam_path,
            compressed=compressed,
            uncompressed_sha256=actual_uncompressed_sha,
            stored_sha256=actual_stored_sha,
            producer_receipt_path=receipt_path,
            producer_receipt_sha256=receipt_sha,
            reused=reused,
            uncompressed_bytes=validator.total_bytes,
            stored_bytes=stored_reader.byte_count,
        )

    def _produce_into_stage(
        self,
        *,
        stage_dir: Path,
        key: str,
        binding: dict,
        minimap2_argv: list[str],
        samtools_argv: list[str],
        mapper: Path,
        samtools: Path,
        cwd: Path,
        log_path: Path,
        proc_env: dict[str, str],
    ) -> None:
        sam_name = "alignment.sam.gz" if self.compress else "alignment.sam"
        sam_stage = stage_dir / sam_name
        mm_err_path = stage_dir / ".minimap2.stderr"
        st_err_path = stage_dir / ".samtools.stderr"

        p_mm: subprocess.Popen[bytes] | None = None
        p_st: subprocess.Popen[bytes] | None = None
        validator = _SamStreamValidator()
        uncompressed_hasher = hashlib.sha256()

        try:
            with mm_err_path.open("wb") as mm_err, st_err_path.open("wb") as st_err:
                p_mm = subprocess.Popen(
                    minimap2_argv,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=mm_err,
                    env=proc_env,
                )
                assert p_mm.stdout is not None
                p_st = subprocess.Popen(
                    samtools_argv,
                    cwd=cwd,
                    stdin=p_mm.stdout,
                    stdout=subprocess.PIPE,
                    stderr=st_err,
                    env=proc_env,
                )
                # Close parent reference to minimap2 stdout so SIGPIPE propagates if samtools exits.
                p_mm.stdout.close()
                assert p_st.stdout is not None

                with sam_stage.open("xb") as raw_out:
                    stored_writer = _HashingWriter(raw_out)
                    if self.compress:
                        gz_out = gzip.GzipFile(
                            filename="",
                            mode="wb",
                            fileobj=stored_writer,  # type: ignore[arg-type]
                            mtime=0,
                            compresslevel=self.compresslevel,
                        )
                        try:
                            while True:
                                chunk = p_st.stdout.read(_CHUNK_SIZE)
                                if not chunk:
                                    break
                                uncompressed_hasher.update(chunk)
                                validator.feed(chunk)
                                gz_out.write(chunk)
                        finally:
                            gz_out.close()
                    else:
                        while True:
                            chunk = p_st.stdout.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            uncompressed_hasher.update(chunk)
                            validator.feed(chunk)
                            stored_writer.write(chunk)
                    stored_writer.flush()
                    raw_out.flush()
                    os.fsync(raw_out.fileno())

                p_st.stdout.close()
                rc_st = p_st.wait()
                rc_mm = p_mm.wait()
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise CacheQuotaError("ran out of disk space while caching telomere SAM stream") from exc
            raise
        finally:
            for proc in (p_st, p_mm):
                if proc is not None:
                    for pipe in (proc.stdout, proc.stdin, proc.stderr):
                        if pipe is not None and not pipe.closed:
                            try:
                                pipe.close()
                            except OSError:
                                pass
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=5)
                        except (OSError, subprocess.TimeoutExpired):
                            try:
                                proc.kill()
                                proc.wait(timeout=5)
                            except (OSError, subprocess.SubprocessError):
                                pass
            # Append producer command line and captured stderrs to caller's log for diagnostics.
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("ab") as log_out:
                    header_cmd = (
                        f"# [telomere-alignment-cache] key={key}\n"
                        + shlex.join(minimap2_argv)
                        + " | "
                        + shlex.join(samtools_argv)
                        + "\n"
                    )
                    log_out.write(header_cmd.encode("utf-8"))
                    for err_file in (mm_err_path, st_err_path):
                        if err_file.is_file():
                            data = err_file.read_bytes()
                            if data:
                                log_out.write(data)
                                if not data.endswith(b"\n"):
                                    log_out.write(b"\n")
                    log_out.flush()
            finally:
                mm_err_path.unlink(missing_ok=True)
                st_err_path.unlink(missing_ok=True)

        if rc_mm != 0:
            raise RuntimeError(f"telomere alignment cache producer minimap2 failed with exit code {rc_mm}")
        if rc_st != 0:
            raise RuntimeError(f"telomere alignment cache producer samtools failed with exit code {rc_st}")

        validator.finish()
        uncompressed_sha = uncompressed_hasher.hexdigest()
        stored_sha = stored_writer.hexdigest()

        receipt = {
            "schema": RECEIPT_SCHEMA,
            "schema_version": 1,
            "key": key,
            "binding": binding,
            "tool_versions": {
                "minimap2": _probe_tool_version(mapper, ["--version"], proc_env),
                "samtools": _probe_tool_version(samtools, ["--version"], proc_env),
            },
            "artifact": {
                "filename": sam_name,
                "compressed": self.compress,
                "stored_sha256": stored_sha,
                "stored_bytes": stored_writer.byte_count,
                "uncompressed_sha256": uncompressed_sha,
                "uncompressed_bytes": validator.total_bytes,
                "header_lines": validator.header_lines,
                "alignment_records": validator.alignment_records,
            },
            "exit_codes": {
                "minimap2": rc_mm,
                "samtools": rc_st,
            },
        }
        durable_json(stage_dir / "producer.json", receipt)
        for product in stage_dir.iterdir():
            product.chmod(product.stat().st_mode & ~0o222)
        sync_tree(stage_dir)

    def get_or_produce(
        self,
        *,
        ref_fasta: Path,
        ref_fai: Path,
        targets_bed: Path,
        converted_fasta: Path,
        conversion_binding: dict,
        platform: str,
        mapper: Path,
        samtools: Path,
        mapper_policy: dict,
        threads: int,
        parent_lineage: dict,
        target_ends: list[str],
        cwd: Path,
        log_path: Path,
        env: dict[str, str] | None = None,
    ) -> CachedSamResult:
        """Return a verified CachedSamResult, running the producer once on cache miss."""
        if self.cache_root.is_symlink():
            raise AlignmentCacheError(f"alignment cache root must not be a symlink: {self.cache_root}")
        if platform not in SUPPORTED_PLATFORMS:
            raise AlignmentCacheError(f"unsupported telomere alignment platform: {platform!r}")
        if type(threads) is not int or threads < 1:
            raise AlignmentCacheError(f"threads must be a positive integer, got {threads!r}")
        if not isinstance(conversion_binding, dict):
            raise AlignmentCacheError("conversion_binding must be a dict")
        if not isinstance(mapper_policy, dict):
            raise AlignmentCacheError("mapper_policy must be a dict")
        if not isinstance(parent_lineage, dict):
            raise AlignmentCacheError("parent_lineage must be a dict")
        if not isinstance(target_ends, (list, tuple)) or not all(isinstance(e, str) for e in target_ends):
            raise AlignmentCacheError("target_ends must be a sequence of strings")

        ref_fasta = Path(ref_fasta)
        ref_fai = Path(ref_fai)
        targets_bed = Path(targets_bed)
        converted_fasta = Path(converted_fasta)
        mapper = Path(mapper)
        samtools = Path(samtools)
        cwd = Path(cwd)
        log_path = Path(log_path)

        source_specs = [
            ("ref_fasta", ref_fasta, False),
            ("ref_fai", ref_fai, False),
            ("targets_bed", targets_bed, False),
            ("converted_fasta", converted_fasta, False),
            ("mapper", mapper, True),
            ("samtools", samtools, True),
        ]
        identities: dict[str, tuple[Path, tuple[int, int, int, int]]] = {}
        digests: dict[str, str] = {}
        sizes: dict[str, int] = {}
        for label, path, allow_symlink in source_specs:
            ident, sha, size = _fingerprint_source(path, label, allow_symlink=allow_symlink)
            identities[label] = (path, ident)
            digests[label] = sha
            sizes[label] = size

        def verify_sources_unchanged(phase: str) -> None:
            for label, (path, expected_ident) in identities.items():
                if not path.is_file() or _file_identity(path) != expected_ident:
                    raise AlignmentCacheError(f"{label} changed during {phase}: {path}")
            # Re-verify tiny critical metadata files by content digest too.
            if sha256_file(targets_bed) != digests["targets_bed"]:
                raise AlignmentCacheError(f"targets_bed content changed during {phase}")
            if sha256_file(ref_fai) != digests["ref_fai"]:
                raise AlignmentCacheError(f"ref_fai content changed during {phase}")

        ref_arg = _relative_arg(ref_fasta, cwd)
        bed_arg = _relative_arg(targets_bed, cwd)
        reads_arg = str(converted_fasta)
        policy_flags = mapping_flags(mapper_policy)
        minimap2_argv = [
            str(mapper),
            "-ax",
            "map-" + platform,
            "-I",
            "8G",
            *policy_flags,
            "-t",
            str(threads),
            ref_arg,
            reads_arg,
        ]
        samtools_argv = [str(samtools), "view", "-h", "-L", bed_arg, "-"]

        binding = {
            "schema": KEY_SCHEMA,
            "platform": platform,
            "minimap2_argv": minimap2_argv,
            "samtools_argv": samtools_argv,
            "threads": threads,
            "mapper_policy": dict(mapper_policy),
            "ref_fasta_sha256": digests["ref_fasta"],
            "ref_fai_sha256": digests["ref_fai"],
            "targets_bed_sha256": digests["targets_bed"],
            "converted_fasta_sha256": digests["converted_fasta"],
            "conversion_binding_sha256": fingerprint(conversion_binding),
            "mapper_binary_sha256": digests["mapper"],
            "samtools_binary_sha256": digests["samtools"],
            "parent_lineage": dict(parent_lineage),
            "target_ends": list(target_ends),
        }
        key = fingerprint(binding)
        entry_dir = self.cache_root / key

        # Fast path: already published.
        if entry_dir.exists() or entry_dir.is_symlink():
            result = self._validate_entry(entry_dir, key, binding, reused=True)
            verify_sources_unchanged("cache hit validation")
            return result

        proc_env = dict(os.environ) if env is None else dict(env)

        with self._key_lock(key):
            # Re-check after acquiring the single-flight lock (another worker may have published it).
            if entry_dir.exists() or entry_dir.is_symlink():
                result = self._validate_entry(entry_dir, key, binding, reused=True)
                verify_sources_unchanged("cache hit validation")
                return result

            # Safe to clean any dead/interrupted staging dirs for this exact key while holding its lock.
            self._cleanup_interrupted_staging(key)
            self._check_quota(sizes["ref_fasta"] + sizes["converted_fasta"])
            verify_sources_unchanged("pre-production check")

            stage_dir = self.cache_root / f".staging-{key}-{os.getpid()}-{uuid.uuid4().hex}"
            stage_dir.mkdir(mode=0o700, exist_ok=False)
            published = False
            try:
                self._produce_into_stage(
                    stage_dir=stage_dir,
                    key=key,
                    binding=binding,
                    minimap2_argv=minimap2_argv,
                    samtools_argv=samtools_argv,
                    mapper=mapper,
                    samtools=samtools,
                    cwd=cwd,
                    log_path=log_path,
                    proc_env=proc_env,
                )
                verify_sources_unchanged("alignment production")
                if entry_dir.exists() or entry_dir.is_symlink():
                    raise AlignmentCacheError("cache entry appeared unexpectedly under single-flight lock")
                rename_synced(stage_dir, entry_dir)
                published = True
            finally:
                if not published and stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

            result = self._validate_entry(entry_dir, key, binding, reused=False)
            verify_sources_unchanged("post-publish validation")
            return result
