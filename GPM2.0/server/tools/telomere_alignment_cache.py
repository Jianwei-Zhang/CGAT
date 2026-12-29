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
import json
import math
import os

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_verify
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
import weakref
from typing import BinaryIO, Iterator

try:
    from project_minimap import mapping_flags
    from refinement_commit import sync_tree
    from refinement_tools import fingerprint
    from run_orchestration import sha256_file
    from workspace_migration import durable_json, sync_directories
except ModuleNotFoundError:
    from .project_minimap import mapping_flags
    from .refinement_commit import sync_tree
    from .refinement_tools import fingerprint
    from .run_orchestration import sha256_file
    from .workspace_migration import durable_json, sync_directories

KEY_SCHEMA = "cgat.telomere-alignment-cache-key.v1"
KEY_SCHEMA_V2 = "cgat.telomere-alignment-cache-key.v2"
RECEIPT_SCHEMA = "cgat.telomere-alignment-producer.v1"
PIN_SCHEMA = "cgat.telomere-alignment-pin.v1"
DURABLE_SCHEMA = "cgat.telomere-alignment-durable.v1"
SUPPORTED_PLATFORMS = frozenset({"hifi", "ont"})
_VERSION_PROBE_TIMEOUTS = (15, 60)


def single_part_index_size_arg(genome_bp: int) -> str:
    """Return '8G' for <8 Gb genomes (byte-identical v1 cache keys); scale up for >=8 Gb."""
    if genome_bp < 8_000_000_000:
        return "8G"
    return f"{max(8, math.ceil(genome_bp / 1_000_000_000) + 1)}G"


def _fai_total_bp(fai_path: Path, fallback_bytes: int) -> int:
    try:
        total = 0
        parsed = False
        with fai_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                row = line.strip()
                if not row:
                    continue
                fields = row.split("\t")
                if len(fields) < 2:
                    return fallback_bytes
                total += int(fields[1])
                parsed = True
        return total if parsed else fallback_bytes
    except (OSError, ValueError):
        return fallback_bytes
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEADER_TAG_RE = re.compile(rb"^@[A-Z]{2}$")
_HEADER_FIELD_TAG_RE = re.compile(rb"^[A-Za-z][A-Za-z0-9]$")
_HD_VN_RE = re.compile(rb"^[0-9]+\.[0-9]+$")
_QNAME_RE = re.compile(rb"^[!-?A-~]{1,254}$")
_RNAME_RE = re.compile(rb"^(?:\*|[0-9A-Za-z!#$%&+./:;?@^_|~-][0-9A-Za-z!#$%&*+./:;=?@^_|~-]*)$")
_RNEXT_RE = re.compile(rb"^(?:\*|=|[0-9A-Za-z!#$%&+./:;?@^_|~-][0-9A-Za-z!#$%&*+./:;=?@^_|~-]*)$")
_CIGAR_RE = re.compile(rb"^(?:\*|(?:[0-9]+[MIDNSHPX=])+)$")
_SEQ_RE = re.compile(rb"^(?:\*|[A-Za-z=.]+)$")
_QUAL_RE = re.compile(rb"^(?:\*|[!-~]+)$")
_UINT_RE = re.compile(rb"^[0-9]+$")
_INT_RE = re.compile(rb"^-?[0-9]+$")
_OPT_TAG_RE = re.compile(rb"^[A-Za-z][A-Za-z0-9]:([AifZHB]):([\x20-\x7e]*)$")
_FLOAT_RE = re.compile(rb"^[-+]?(?:[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|[0-9]+\.?[0-9]*(?:[eE][-+]?[0-9]+)?)$")
_HEX_RE = re.compile(rb"^[0-9A-Fa-f]+$")
_ARRAY_RE = re.compile(
    rb"^[cCsSiIf](?:,[-+]?(?:[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|[0-9]+\.?[0-9]*(?:[eE][-+]?[0-9]+)?))*$"
)
_CHUNK_SIZE = 256 * 1024
_LOG_COPY_CHUNK = 64 * 1024
_DEFAULT_MIN_FREE_FLOOR = 16 * 1024 * 1024
_DEFAULT_MIN_FREE_CAP = 512 * 1024 * 1024
_SPACE_ERRNOS = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})
_RECEIPT_TOP_KEYS = frozenset({"schema", "schema_version", "key", "binding", "tool_versions", "artifact", "exit_codes"})

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[tuple[str, str], threading.Lock] = {}


class AlignmentCacheError(ValueError):
    """Fail-closed integrity or contract error in the telomere alignment cache."""


class CacheQuotaError(AlignmentCacheError):
    """Insufficient scratch headroom or configured cache quota exceeded."""


def _is_space_error(exc: OSError) -> bool:
    return exc.errno in _SPACE_ERRNOS


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _is_hex32(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX32_RE.fullmatch(value))


def _canonical_json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _open_regular_nofollow(path: Path, label: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AlignmentCacheError(f"{label} must not be a symlink: {path}") from exc
        raise AlignmentCacheError(f"{label} is missing or unreadable: {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AlignmentCacheError(f"{label} must be a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_regular_bytes_once(path: Path, label: str) -> bytes:
    fd = _open_regular_nofollow(path, label)
    try:
        with os.fdopen(fd, "rb", closefd=True) as stream:
            return stream.read()
    except OSError as exc:
        raise AlignmentCacheError(f"failed reading {label}: {path}: {exc}") from exc


def _file_identity(path: Path) -> tuple[int, int, int, int, int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns)


def _fingerprint_source(
    path: Path, label: str, *, allow_symlink: bool = False
) -> tuple[tuple[int, int, int, int, int, int], str, int]:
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


def _resolve_operand(path: Path, cwd: Path, label: str, *, prefer_cwd_relative: bool) -> tuple[Path, str]:
    raw = Path(path)
    if not str(raw):
        raise AlignmentCacheError(f"{label} path must not be empty")
    if not raw.is_absolute():
        actual = cwd / raw
        return actual, raw.as_posix()
    actual = raw
    if not prefer_cwd_relative:
        return actual, str(raw)
    try:
        rel = raw.relative_to(cwd).as_posix()
    except ValueError:
        try:
            rel = raw.resolve().relative_to(cwd.resolve()).as_posix()
        except ValueError:
            return actual, str(raw)
    candidate = cwd / rel
    if candidate.exists() and candidate.resolve() == raw.resolve():
        return actual, rel
    return actual, str(raw)


def _anchor_search_path(path_env: str | None, cwd: Path) -> str:
    """Anchor empty and relative PATH entries to the producer cwd to match native exec under cwd."""
    raw_path = os.defpath if path_env is None else path_env
    anchored: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if entry == "":
            anchored.append(str(cwd))
        elif not Path(entry).is_absolute():
            anchored.append(str((cwd / entry).resolve()))
        else:
            anchored.append(entry)
    return os.pathsep.join(anchored)


def _resolve_executable(binary: Path, cwd: Path, env: dict[str, str], label: str) -> tuple[Path, str]:
    raw_str = str(binary)
    if not raw_str:
        raise AlignmentCacheError(f"{label} executable path must not be empty")
    if os.sep in raw_str or (os.altsep and os.altsep in raw_str):
        candidate = Path(raw_str) if Path(raw_str).is_absolute() else (cwd / raw_str)
        if not candidate.exists():
            raise AlignmentCacheError(f"{label} executable not found: {candidate}")
        resolved = candidate.resolve(strict=True)
    else:
        search_path = _anchor_search_path(env.get("PATH"), cwd)
        found = shutil.which(raw_str, path=search_path)
        if not found:
            raise AlignmentCacheError(f"{label} executable not found on PATH: {raw_str}")
        resolved = Path(found).resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise AlignmentCacheError(f"{label} is not an executable regular file: {resolved}")
    return resolved, raw_str


def _probe_tool_version(actual_binary: Path, args: list[str], env: dict[str, str], cwd: Path, label: str) -> str:
    # Shared filesystem startup can stall even after prewarm. Retry only a
    # timed-out probe; a cache hit still needs a fresh, verified version.
    for attempt, timeout in enumerate(_VERSION_PROBE_TIMEOUTS, 1):
        try:
            proc = subprocess.run(
                [str(actual_binary), *args],
                executable=str(actual_binary),
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                env=env,
            )
            break
        except subprocess.TimeoutExpired as exc:
            if attempt == len(_VERSION_PROBE_TIMEOUTS):
                raise AlignmentCacheError(
                    f"failed to probe verified {label} version: timed out after {attempt} attempts; {exc}"
                ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise AlignmentCacheError(f"failed to probe verified {label} version: {exc}") from exc
    text = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0 or not text:
        raise AlignmentCacheError(
            f"unable to verify {label} version (exit={proc.returncode}, empty={not bool(text)})"
        )
    line = text.splitlines()[0].strip()[:200]
    if not line or line.lower() == "unknown":
        raise AlignmentCacheError(f"unverified {label} version string: {line!r}")
    return line


def _process_lock_for(cache_root: Path, name: str) -> threading.Lock:
    token = (str(cache_root.resolve()), name)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(token)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[token] = lock
        return lock


def _is_valid_header_value(val: bytes) -> bool:
    if not val:
        return False
    if any(b < 0x20 or b == 0x7F for b in val):
        return False
    try:
        val.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _dir_tree_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for root_dir, _, files in os.walk(path, followlinks=False):
        for name in files:
            p = Path(root_dir) / name
            if not p.is_symlink():
                try:
                    total += p.stat().st_size
                except FileNotFoundError:
                    pass
    return total


def _cache_committed_bytes(cache_root: Path) -> int:
    total = 0
    if not cache_root.is_dir():
        return 0
    for child in cache_root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if child.name == ".pins" or not child.name.startswith("."):
            total += _dir_tree_bytes(child)
    return total


def _ensure_cache_subdir(parent: Path, name: str, label: str) -> Path:
    if parent.is_symlink() or not parent.is_dir():
        raise AlignmentCacheError(f"alignment cache root is invalid or symlinked: {parent}")
    target = parent / name
    if target.is_symlink():
        raise AlignmentCacheError(f"alignment cache {label} must not be a symlink: {target}")
    try:
        target.mkdir(mode=0o700, exist_ok=False)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        if _is_space_error(exc):
            raise CacheQuotaError(f"out of disk space creating {label} {target}: {exc}") from exc
        raise AlignmentCacheError(f"unable to prepare {label} {target}: {exc}") from exc
    try:
        info = target.lstat()
    except OSError as exc:
        raise AlignmentCacheError(f"alignment cache {label} unreadable: {target}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise AlignmentCacheError(f"alignment cache {label} is not a regular directory: {target}")
    if created:
        try:
            sync_directories(parent)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space syncing parent of {label}: {exc}") from exc
            raise
    return target


@contextmanager
def _quota_lock_for_root(cache_root: Path) -> Iterator[None]:
    locks_dir = _ensure_cache_subdir(cache_root, ".locks", "locks dir")
    thread_lock = _process_lock_for(cache_root, "_quota")
    lock_path = locks_dir / "_quota.lock"
    if lock_path.is_symlink():
        raise AlignmentCacheError(f"alignment cache lock file must not be a symlink: {lock_path}")
    with thread_lock:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space creating quota lock {lock_path}: {exc}") from exc
            if exc.errno == errno.ELOOP:
                raise AlignmentCacheError(f"alignment cache lock file must not be a symlink: {lock_path}") from exc
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _release_reservation_resources(path: Path, fd_holder: list[int]) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    fd = fd_holder[0]
    if fd >= 0:
        fd_holder[0] = -1
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _write_reservation_payload(fd: int, payload: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(payload)
    written = 0
    while written < len(payload):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.ENOSPC, "short write on spool reservation")
        written += n
    os.ftruncate(fd, len(payload))


class _SpoolReservation:
    """Cross-process flock-backed live spool reservation under cache_root/.reservations."""

    def __init__(self, path: Path, fd: int, reserved_bytes: int, *, cache_root: Path | None = None) -> None:
        self.path = path
        self.reserved_bytes = int(reserved_bytes)
        self._cache_root = cache_root
        self._fd_holder = [fd]
        self._allocated = False
        self._released = False
        self._finalizer = weakref.finalize(self, _release_reservation_resources, path, self._fd_holder)

    def mark_allocated(self) -> None:
        """Mark spool bytes as physically written on disk so disk_usage() is not double-counted."""
        if self._released or self._allocated or self._fd_holder[0] < 0:
            return
        payload = (
            json.dumps(
                {"allocated": True, "pid": os.getpid(), "reserved_bytes": self.reserved_bytes},
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        try:
            if self._cache_root is not None:
                with _quota_lock_for_root(self._cache_root):
                    if not self._released and self._fd_holder[0] >= 0:
                        _write_reservation_payload(self._fd_holder[0], payload)
                        self._allocated = True
            else:
                _write_reservation_payload(self._fd_holder[0], payload)
                self._allocated = True
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space updating spool reservation: {exc}") from exc
            raise AlignmentCacheError(f"failed updating spool reservation {self.path}: {exc}") from exc

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._finalizer()


def _scan_spool_reservations(cache_root: Path) -> tuple[int, int]:
    """Return (live_reserved_bytes, live_pending_physical_bytes) and reclaim stale unlocked reservations.

    Ignores genuinely vanished records (ENOENT), but fails closed with AlignmentCacheError
    on any non-ENOENT read/open/lock error or corrupt/invalid live reservation metadata.
    """
    res_dir = cache_root / ".reservations"
    if res_dir.is_symlink():
        raise AlignmentCacheError(f"alignment cache reservations dir must not be a symlink: {res_dir}")
    if not res_dir.exists():
        return 0, 0
    if not res_dir.is_dir():
        raise AlignmentCacheError(f"alignment cache reservations path is not a directory: {res_dir}")
    live_reserved = 0
    live_pending_physical = 0
    for child in list(res_dir.iterdir()):
        if not child.name.endswith(".json"):
            continue
        if child.is_symlink():
            raise AlignmentCacheError(f"alignment cache reservation file must not be a symlink: {child}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            probe_fd = os.open(child, flags)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise AlignmentCacheError(f"alignment cache reservation file must not be a symlink: {child}") from exc
            raise AlignmentCacheError(f"failed opening live spool reservation {child}: {exc}") from exc
        try:
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Active holder holds LOCK_EX on this reservation; must read and validate strictly!
                try:
                    with os.fdopen(probe_fd, "rb", closefd=True) as stream:
                        probe_fd = -1
                        raw = stream.read()
                except OSError as exc:
                    raise AlignmentCacheError(f"failed reading live spool reservation {child}: {exc}") from exc
                try:
                    doc = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise AlignmentCacheError(f"corrupt live spool reservation JSON {child}: {exc}") from exc
                if (
                    not isinstance(doc, dict)
                    or type(doc.get("reserved_bytes")) is not int
                    or doc["reserved_bytes"] <= 0
                    or type(doc.get("pid")) is not int
                    or doc["pid"] <= 0
                    or type(doc.get("allocated")) is not bool
                ):
                    raise AlignmentCacheError(f"invalid live spool reservation metadata in {child}")
                live_reserved += doc["reserved_bytes"]
                if not doc["allocated"]:
                    live_pending_physical += doc["reserved_bytes"]
            except OSError as exc:
                raise AlignmentCacheError(f"failed probing lock on spool reservation {child}: {exc}") from exc
            else:
                # Lock succeeded immediately -> no live holder (stale reservation from dead process).
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(probe_fd)
                probe_fd = -1
                try:
                    child.unlink(missing_ok=True)
                except OSError:
                    pass
        finally:
            if probe_fd >= 0:
                try:
                    os.close(probe_fd)
                except OSError:
                    pass
    return live_reserved, live_pending_physical


def _create_spool_reservation(cache_root: Path, reserved_bytes: int) -> _SpoolReservation:
    """Create and LOCK_EX a live reservation file with allocated=False (caller holds _quota_lock_for_root)."""
    res_dir = _ensure_cache_subdir(cache_root, ".reservations", "reservations dir")
    res_path = res_dir / f"{os.getpid()}-{uuid.uuid4().hex}.json"
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(res_path, flags, 0o600)
    except OSError as exc:
        if _is_space_error(exc):
            raise CacheQuotaError(f"out of disk space creating spool reservation: {exc}") from exc
        raise AlignmentCacheError(f"failed creating spool reservation {res_path}: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        payload = (
            json.dumps(
                {"allocated": False, "pid": os.getpid(), "reserved_bytes": int(reserved_bytes)},
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        _write_reservation_payload(fd, payload)
        return _SpoolReservation(res_path, fd, int(reserved_bytes), cache_root=cache_root)
    except BaseException as exc:
        try:
            res_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        if isinstance(exc, OSError) and _is_space_error(exc):
            raise CacheQuotaError(f"out of disk space writing spool reservation: {exc}") from exc
        raise


class _SamEdges:
    """Collect receipt counts in C-sized chunks; minimap2/samtools own SAM syntax."""
    def __init__(self):
        self.total_bytes = self.header_lines = self.lines = 0
        self.prefix = self.last = b""

    def feed(self, chunk):
        if not chunk:
            return
        self.prefix = (self.prefix + chunk[:3])[:3]
        self.lines += chunk.count(b"\n")
        self.header_lines += chunk.count(b"\n@") + int(chunk.startswith(b"@") and self.last in (b"", b"\n"))
        self.last = chunk[-1:]
        self.total_bytes += len(chunk)

    def finish(self):
        if self.prefix not in (b"@HD", b"@SQ") or self.last != b"\n":
            raise AlignmentCacheError("missing SAM header or truncated final line")
        self.alignment_records = self.lines - self.header_lines


class _SamStreamValidator:
    """Streaming structural validator for literal ordered SAM byte streams.

    Validates SAM v1.6 header structure (@HD/@SQ/@PG/@RG/@CO) and alignment
    records (11 non-empty mandatory typed fields + optional TAG:TYPE:VALUE)
    without rewriting, normalizing, or reordering any bytes. Accepts valid
    UTF-8 pathnames in header fields (e.g. @PG CL) and genuine header-only
    zero-hit SAM streams containing at least one valid @SQ line.
    """

    def __init__(self) -> None:
        self.total_bytes = 0
        self.header_lines = 0
        self.sq_count = 0
        self.alignment_records = 0
        self._in_header = True
        self._line_index = 0
        self._buf = bytearray()

    def _validate_header_line(self, line: bytes) -> None:
        if not self._in_header:
            raise AlignmentCacheError("SAM header line appeared after alignment records")
        if len(line) < 4 or not _HEADER_TAG_RE.fullmatch(line[:3]) or line[3:4] != b"\t":
            raise AlignmentCacheError("SAM header line must start with @XX<TAB>")
        tag = line[:3]
        if self._line_index == 1 and tag not in (b"@HD", b"@SQ"):
            raise AlignmentCacheError("SAM stream must start with a valid @HD or @SQ header line")
        if tag == b"@CO":
            comment = line[4:]
            if b"\x00" in comment or b"\r" in comment:
                raise AlignmentCacheError("SAM @CO header contains invalid control bytes")
            try:
                comment.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise AlignmentCacheError("SAM @CO header contains invalid UTF-8") from exc
            self.header_lines += 1
            return

        fields = line.split(b"\t")[1:]
        if not fields:
            raise AlignmentCacheError(f"SAM {tag.decode('ascii')} header has no TAG:VALUE fields")
        seen_tags: dict[bytes, bytes] = {}
        for field in fields:
            if len(field) < 4 or field[2:3] != b":" or not _HEADER_FIELD_TAG_RE.fullmatch(field[:2]):
                raise AlignmentCacheError(f"SAM {tag.decode('ascii')} header contains malformed field")
            ftag, fval = field[:2], field[3:]
            if not _is_valid_header_value(fval):
                raise AlignmentCacheError(f"SAM {tag.decode('ascii')} header contains invalid field value")
            if ftag in seen_tags:
                raise AlignmentCacheError(
                    f"SAM {tag.decode('ascii')} header contains duplicate {ftag.decode('ascii')} tag"
                )
            seen_tags[ftag] = fval
        if tag == b"@HD":
            vn = seen_tags.get(b"VN")
            if not vn or not _HD_VN_RE.fullmatch(vn):
                raise AlignmentCacheError("SAM @HD header missing valid numeric VN tag")
        elif tag == b"@SQ":
            sn = seen_tags.get(b"SN")
            ln = seen_tags.get(b"LN")
            if not sn or sn == b"*" or not _RNAME_RE.fullmatch(sn):
                raise AlignmentCacheError("SAM @SQ header missing valid SN tag")
            if not ln or not _UINT_RE.fullmatch(ln):
                raise AlignmentCacheError("SAM @SQ header missing valid integer LN tag")
            ln_val = int(ln)
            if not 1 <= ln_val <= 2_147_483_647:
                raise AlignmentCacheError("SAM @SQ header LN out of range")
            self.sq_count += 1
        elif tag in (b"@PG", b"@RG"):
            if b"ID" not in seen_tags:
                raise AlignmentCacheError(f"SAM {tag.decode('ascii')} header missing required ID tag")
        self.header_lines += 1

    def _validate_alignment_line(self, line: bytes) -> None:
        if self._line_index == 1:
            raise AlignmentCacheError("SAM stream must start with a valid @HD or @SQ header line")
        self._in_header = False
        fields = line.split(b"\t")
        if len(fields) < 11:
            raise AlignmentCacheError("SAM alignment record has fewer than 11 mandatory tab-separated fields")
        qname, flag_b, rname, pos_b, mapq_b, cigar, rnext, pnext_b, tlen_b, seq, qual = fields[:11]
        if any(len(f) == 0 for f in fields[:11]):
            raise AlignmentCacheError("SAM alignment record contains an empty mandatory field")
        if not _QNAME_RE.fullmatch(qname):
            raise AlignmentCacheError("SAM alignment record has invalid QNAME")
        if not _UINT_RE.fullmatch(flag_b) or not 0 <= int(flag_b) <= 65535:
            raise AlignmentCacheError("SAM alignment record has invalid FLAG")
        if not _RNAME_RE.fullmatch(rname):
            raise AlignmentCacheError("SAM alignment record has invalid RNAME")
        if not _UINT_RE.fullmatch(pos_b) or not 0 <= int(pos_b) <= 2_147_483_647:
            raise AlignmentCacheError("SAM alignment record has invalid POS")
        if not _UINT_RE.fullmatch(mapq_b) or not 0 <= int(mapq_b) <= 255:
            raise AlignmentCacheError("SAM alignment record has invalid MAPQ")
        if not _CIGAR_RE.fullmatch(cigar):
            raise AlignmentCacheError("SAM alignment record has invalid CIGAR")
        if not _RNEXT_RE.fullmatch(rnext):
            raise AlignmentCacheError("SAM alignment record has invalid RNEXT")
        if not _UINT_RE.fullmatch(pnext_b) or not 0 <= int(pnext_b) <= 2_147_483_647:
            raise AlignmentCacheError("SAM alignment record has invalid PNEXT")
        if not _INT_RE.fullmatch(tlen_b) or not -2_147_483_647 <= int(tlen_b) <= 2_147_483_647:
            raise AlignmentCacheError("SAM alignment record has invalid TLEN")
        if not _SEQ_RE.fullmatch(seq):
            raise AlignmentCacheError("SAM alignment record has invalid SEQ")
        if not _QUAL_RE.fullmatch(qual):
            raise AlignmentCacheError("SAM alignment record has invalid QUAL")
        if seq != b"*" and qual != b"*" and len(qual) != len(seq):
            raise AlignmentCacheError("SAM alignment record SEQ and QUAL lengths differ")
        for opt in fields[11:]:
            match = _OPT_TAG_RE.fullmatch(opt)
            if not match:
                raise AlignmentCacheError("SAM alignment record has malformed optional tag")
            kind, val = match.group(1), match.group(2)
            if kind == b"A":
                if len(val) != 1 or not 33 <= val[0] <= 126:
                    raise AlignmentCacheError("SAM optional A tag must be a single printable ASCII character")
            elif kind == b"i":
                if not _INT_RE.fullmatch(val):
                    raise AlignmentCacheError("SAM optional i tag must be an integer")
            elif kind == b"f":
                if not _FLOAT_RE.fullmatch(val):
                    raise AlignmentCacheError("SAM optional f tag must be a float")
            elif kind == b"H":
                if not val or len(val) % 2 != 0 or not _HEX_RE.fullmatch(val):
                    raise AlignmentCacheError("SAM optional H tag must be even-length hex")
            elif kind == b"B":
                if not _ARRAY_RE.fullmatch(val):
                    raise AlignmentCacheError("SAM optional B tag has invalid numeric array syntax")
        self.alignment_records += 1

    def _validate_line(self, line: bytes) -> None:
        self._line_index += 1
        if not line:
            raise AlignmentCacheError("SAM stream contains an empty line")
        if line.startswith(b"@"):
            self._validate_header_line(line)
        else:
            self._validate_alignment_line(line)

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        pos = 0
        n = len(chunk)
        while pos < n:
            nl = chunk.find(b"\n", pos)
            if nl == -1:
                self._buf.extend(chunk[pos:])
                return
            if self._buf:
                self._buf.extend(chunk[pos:nl])
                line = bytes(self._buf)
                self._buf.clear()
            else:
                line = chunk[pos:nl]
            self._validate_line(line)
            pos = nl + 1

    def finish(self) -> None:
        if self.total_bytes == 0:
            raise AlignmentCacheError("SAM stream is empty")
        if self._buf:
            raise AlignmentCacheError("SAM stream is truncated (missing trailing newline)")
        if self.header_lines < 1 or self.sq_count < 1:
            raise AlignmentCacheError("SAM stream is missing required @HD/@SQ header lines")


class _HashingWriter:
    """Pass-through binary writer computing SHA-256 and enforcing an optional byte cap."""

    def __init__(self, wrapped: BinaryIO, *, max_bytes: int | None = None) -> None:
        self._wrapped = wrapped
        self._hasher = hashlib.sha256()
        self.byte_count = 0
        self._max_bytes = max_bytes

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        if self._max_bytes is not None and self.byte_count + len(raw) > self._max_bytes:
            raise CacheQuotaError(
                f"staged telomere SAM stream exceeds max_cache_bytes limit ({self._max_bytes} bytes)"
            )
        try:
            written = self._wrapped.write(raw)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"ran out of disk space writing cached SAM: {exc}") from exc
            raise
        if written is None:
            written = len(raw)
        self._hasher.update(raw[:written])
        self.byte_count += written
        return written

    def flush(self) -> None:
        try:
            self._wrapped.flush()
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"ran out of disk space flushing cached SAM: {exc}") from exc
            raise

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


def _resolve_pigz(env: dict[str, str] | None = None) -> str | None:
    if env is not None and env.get("PATH") is not None:
        return shutil.which("pigz", path=env["PATH"])
    return shutil.which("pigz")


def _close_pigz_resources(proc: subprocess.Popen[bytes]) -> None:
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


def _verify_sam_gzip_zero_padding_only(sam_path: Path) -> None:
    """Confirm trailing bytes after a gzip member are strictly zero padding, matching gzip.GzipFile."""
    fd = _open_regular_nofollow(sam_path, "cached SAM artifact")
    try:
        with os.fdopen(fd, "rb", closefd=True) as raw:
            fd = -1
            raw.seek(0, os.SEEK_END)
            if raw.tell() < 1:
                raise AlignmentCacheError(f"cached SAM artifact is empty: {sam_path}")
            raw.seek(-1, os.SEEK_END)
            if raw.read(1) != b"\x00":
                raise AlignmentCacheError(
                    f"cached SAM gzip has corrupt non-zero trailing bytes after trailer: {sam_path}"
                )
            raw.seek(0)
            try:
                with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
                    while stream.read(_CHUNK_SIZE):
                        pass
            except (OSError, EOFError, gzip.BadGzipFile) as exc:
                raise AlignmentCacheError(
                    f"cached SAM gzip has corrupt trailing bytes after trailer: {sam_path}: {exc}"
                ) from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class _PigzDecompressStream:
    """Zero-spool streaming gzip reader backed by parallel `pigz -dc -v`."""

    def __init__(self, proc: subprocess.Popen[bytes], *, sam_path: Path | None = None) -> None:
        assert proc.stdout is not None
        self._proc = proc
        self._sam_path = sam_path
        self._stdout = proc.stdout
        self._stderr = proc.stderr
        self._eof = False
        self._checked_exit = False
        self._closed = False
        self._finalizer = weakref.finalize(self, _close_pigz_resources, proc)

    def _check_exit(self) -> None:
        if self._checked_exit:
            return
        self._checked_exit = True
        err_bytes = b""
        try:
            if self._stderr is not None and not self._stderr.closed:
                err_bytes = self._stderr.read(4096)
        except OSError:
            pass
        for pipe in (self._stdout, self._stderr):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass
        rc = self._proc.wait()
        self._finalizer.detach()
        if rc == 0:
            return
        detail = err_bytes.decode("utf-8", errors="replace").strip()
        if "trailing junk" in detail.lower() and self._sam_path is not None:
            _verify_sam_gzip_zero_padding_only(self._sam_path)
            return
        suffix = f": {detail}" if detail else ""
        raise AlignmentCacheError(f"cached SAM pigz decompression failed with exit code {rc}{suffix}")

    def read(self, size: int = -1) -> bytes:
        if self._closed or self._eof:
            return b""
        data = self._stdout.read(size)
        if size is None or size < 0 or (size > 0 and not data):
            self._eof = True
            self._check_exit()
        return data

    def readline(self, size: int = -1) -> bytes:
        if self._closed or self._eof:
            return b""
        line = self._stdout.readline(size)
        if size != 0 and not line:
            self._eof = True
            self._check_exit()
        return line

    def fileno(self) -> int:
        return self._stdout.fileno()

    def readable(self) -> bool:
        return True

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                break
            yield line

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._eof and not self._checked_exit:
            self._check_exit()
        else:
            self._finalizer()

    def __enter__(self) -> "_PigzDecompressStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _close_owned_gzip_resources(gz: gzip.GzipFile, raw: BinaryIO) -> None:
    try:
        gz.close()
    except OSError:
        pass
    try:
        raw.close()
    except OSError:
        pass


class _OwnedGzipStream:
    """Zero-spool Python gzip fallback stream that closes its underlying nofollow fd."""

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self._gz = gzip.GzipFile(mode="rb", fileobj=raw)
        self._closed = False
        self._finalizer = weakref.finalize(self, _close_owned_gzip_resources, self._gz, raw)

    def read(self, size: int = -1) -> bytes:
        if self._closed:
            return b""
        try:
            return self._gz.read(size)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise AlignmentCacheError(f"cached SAM gzip decompression failed: {exc}") from exc

    def readline(self, size: int = -1) -> bytes:
        if self._closed:
            return b""
        try:
            return self._gz.readline(size)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise AlignmentCacheError(f"cached SAM gzip decompression failed: {exc}") from exc

    def readable(self) -> bool:
        return True

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                break
            yield line

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._finalizer()

    def __enter__(self) -> "_OwnedGzipStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _open_fast_sam_stream(
    sam_path: Path,
    *,
    compressed: bool,
    expected_stored_bytes: int = 0,
    threads: int = 4,
):
    """Open a validated zero-spool SAM stream using parallel `pigz -dc` or direct fd."""
    fd = _open_regular_nofollow(sam_path, "cached SAM artifact")
    try:
        st = os.fstat(fd)
        if st.st_size <= 0:
            raise AlignmentCacheError(f"cached SAM artifact is empty: {sam_path}")
        if expected_stored_bytes > 0 and st.st_size != expected_stored_bytes:
            raise AlignmentCacheError("cached SAM stored byte length mismatch")
        head = os.pread(fd, 4, 0)
        if compressed:
            if not head.startswith(b"\x1f\x8b"):
                raise AlignmentCacheError("cached SAM gzip header magic mismatch")
            pigz_bin = _resolve_pigz()
            if pigz_bin:
                pigz_threads = max(1, min(int(threads), 4))
                proc = subprocess.Popen(
                    [pigz_bin, "-dc", "-v", "-p", str(pigz_threads)],
                    executable=pigz_bin,
                    stdin=fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                os.close(fd)
                fd = -1
                return _PigzDecompressStream(proc, sam_path=sam_path)
            raw = os.fdopen(fd, "rb", closefd=True)
            fd = -1
            return _OwnedGzipStream(raw)
        if not (head[:3] in (b"@HD", b"@SQ") and (len(head) < 4 or head[3:4] == b"\t")):
            raise AlignmentCacheError("invalid cached SAM header")
        raw = os.fdopen(fd, "rb", closefd=True)
        fd = -1
        return raw
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _close_stream_resources(snapshot: BinaryIO, reservation: _SpoolReservation | None) -> None:
    try:
        snapshot.close()
    except OSError:
        pass
    if reservation is not None:
        reservation.release()


class _AuthenticatedSamStream:
    """Binary stream backed by an unlinked, pre-authenticated SAM snapshot fd."""

    def __init__(self, snapshot: BinaryIO, reservation: _SpoolReservation | None = None) -> None:
        self._snapshot = snapshot
        self._reservation = reservation
        self._closed = False
        self._finalizer = weakref.finalize(self, _close_stream_resources, snapshot, reservation)

    def read(self, size: int = -1) -> bytes:
        return self._snapshot.read(size)

    def readline(self, size: int = -1) -> bytes:
        return self._snapshot.readline(size)

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self._snapshot.readline()
            if not line:
                break
            yield line

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._finalizer()

    def __enter__(self) -> "_AuthenticatedSamStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _active_staging_bytes_for_root(cache_root: Path, *, exclude: Path | None = None) -> int:
    total = 0
    if not cache_root.is_dir():
        return 0
    for child in cache_root.iterdir():
        if not child.name.startswith(".staging-") or child.is_symlink() or not child.is_dir():
            continue
        if exclude is not None and child == exclude:
            continue
        total += _dir_tree_bytes(child)
    return total


def _materialize_authenticated_sam_snapshot(
    sam_path: Path,
    *,
    compressed: bool,
    expected_uncompressed_sha256: str,
    expected_stored_sha256: str,
    expected_uncompressed_bytes: int = 0,
    expected_stored_bytes: int = 0,
    cache_root: Path | None = None,
    min_free_bytes: int | None = None,
    max_cache_bytes: int | None = None,
) -> _AuthenticatedSamStream:
    """Authenticate stored and logical SAM bytes from one nofollow fd before exposing any byte.

    Always spools onto the intended scratch filesystem (never silently relocating to /tmp),
    reserves live spool bytes under cross-process quota accounting before allocation,
    holds the reservation until stream close, and releases fd + reservation on every failure.
    """
    fd = _open_regular_nofollow(sam_path, "cached SAM artifact")
    snapshot: BinaryIO | None = None
    reservation: _SpoolReservation | None = None
    try:
        if cache_root is not None:
            spool_dir = _ensure_cache_subdir(cache_root, ".spool", "spool dir")
        else:
            spool_dir = sam_path.parent
            if spool_dir.is_symlink() or not spool_dir.is_dir():
                raise AlignmentCacheError(f"cached SAM parent directory is invalid: {spool_dir}")

        needed_bytes = expected_uncompressed_bytes if expected_uncompressed_bytes > 0 else max(1, os.fstat(fd).st_size)
        spool_byte_cap: int | None = None

        if cache_root is not None:
            with _quota_lock_for_root(cache_root):
                live_reserved, live_pending_physical = _scan_spool_reservations(cache_root)
                usage = shutil.disk_usage(spool_dir)
                free_floor = min_free_bytes if min_free_bytes is not None else 0
                effective_free = usage.free - live_pending_physical
                if effective_free < needed_bytes + free_floor:
                    raise CacheQuotaError(
                        f"insufficient free space for authenticated SAM spool: "
                        f"effective_free={effective_free} (raw_free={usage.free}, pending={live_pending_physical}) "
                        f"< needed={needed_bytes + free_floor}"
                    )
                if max_cache_bytes is not None:
                    committed = _cache_committed_bytes(cache_root)
                    staging = _active_staging_bytes_for_root(cache_root)
                    remaining = max_cache_bytes - (committed + staging + live_reserved)
                    if remaining <= 0 or needed_bytes > remaining:
                        raise CacheQuotaError(
                            f"authenticated SAM spool ({needed_bytes} B) exceeds remaining "
                            f"max_cache_bytes ({remaining} B of {max_cache_bytes} B; "
                            f"committed={committed} B, staging={staging} B, live_reserved={live_reserved} B)"
                        )
                    spool_byte_cap = remaining
                reservation = _create_spool_reservation(cache_root, needed_bytes)
        else:
            usage = shutil.disk_usage(spool_dir)
            free_floor = min_free_bytes if min_free_bytes is not None else 0
            if usage.free < needed_bytes + free_floor:
                raise CacheQuotaError(
                    f"insufficient free space for authenticated SAM spool: "
                    f"free={usage.free} < needed={needed_bytes + free_floor}"
                )

        try:
            snapshot = tempfile.TemporaryFile(dir=spool_dir, prefix="cgat-sam-auth-")
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space creating authenticated SAM spool: {exc}") from exc
            raise AlignmentCacheError(f"failed creating authenticated SAM spool in {spool_dir}: {exc}") from exc

        validator = _SamStreamValidator()
        uncompressed_hasher = hashlib.sha256()
        spooled_bytes = 0
        with os.fdopen(fd, "rb", closefd=True) as raw:
            fd = -1
            stored_reader = _HashingReader(raw)
            stream: BinaryIO = (
                gzip.GzipFile(mode="rb", fileobj=stored_reader) if compressed else stored_reader  # type: ignore[assignment]
            )
            try:
                while True:
                    chunk = stream.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    spooled_bytes += len(chunk)
                    if spool_byte_cap is not None and spooled_bytes > spool_byte_cap:
                        raise CacheQuotaError(
                            f"authenticated SAM spool exceeded max_cache_bytes headroom ({spool_byte_cap} B)"
                        )
                    uncompressed_hasher.update(chunk)
                    validator.feed(chunk)
                    try:
                        snapshot.write(chunk)
                    except OSError as exc:
                        if _is_space_error(exc):
                            raise CacheQuotaError(f"out of disk space writing authenticated SAM spool: {exc}") from exc
                        raise
                if compressed:
                    while stored_reader.read(_CHUNK_SIZE):
                        pass
            finally:
                if compressed:
                    stream.close()

        validator.finish()
        if stored_reader.hexdigest() != expected_stored_sha256:
            raise AlignmentCacheError("cached SAM stored bytes checksum mismatch")
        if expected_stored_bytes > 0 and stored_reader.byte_count != expected_stored_bytes:
            raise AlignmentCacheError("cached SAM stored byte length mismatch")
        if uncompressed_hasher.hexdigest() != expected_uncompressed_sha256:
            raise AlignmentCacheError("cached SAM uncompressed bytes checksum mismatch")
        if expected_uncompressed_bytes > 0 and validator.total_bytes != expected_uncompressed_bytes:
            raise AlignmentCacheError("cached SAM uncompressed byte length mismatch")
        try:
            snapshot.flush()
            snapshot.seek(0)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space flushing authenticated SAM spool: {exc}") from exc
            raise
        if reservation is not None:
            reservation.mark_allocated()
        result_stream = _AuthenticatedSamStream(snapshot, reservation=reservation)
        snapshot = None
        reservation = None
        return result_stream
    except CacheQuotaError:
        raise
    except AlignmentCacheError:
        raise
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        if isinstance(exc, OSError) and _is_space_error(exc):
            raise CacheQuotaError(f"insufficient space materializing verified SAM snapshot: {exc}") from exc
        raise AlignmentCacheError(f"cached SAM stream authentication failed: {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if snapshot is not None:
            try:
                snapshot.close()
            except OSError:
                pass
        if reservation is not None:
            reservation.release()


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
    cache_root: Path | None = None
    min_free_bytes: int | None = None
    max_cache_bytes: int | None = None
    threads: int = 4

    def open_stream(self):
        """Authenticate stored and logical SAM bytes upfront in strict mode; zero-spool validated stream otherwise."""
        if not strict_verify():
            return _open_fast_sam_stream(
                self.sam_path,
                compressed=self.compressed,
                expected_stored_bytes=self.stored_bytes,
                threads=self.threads,
            )
        resolved_root = self.cache_root
        if resolved_root is None and self.sam_path.parent != self.sam_path:
            candidate = self.sam_path.parent.parent
            if (candidate / ".locks").is_dir():
                resolved_root = candidate
        return _materialize_authenticated_sam_snapshot(
            self.sam_path,
            compressed=self.compressed,
            expected_uncompressed_sha256=self.uncompressed_sha256,
            expected_stored_sha256=self.stored_sha256,
            expected_uncompressed_bytes=self.uncompressed_bytes,
            expected_stored_bytes=self.stored_bytes,
            cache_root=resolved_root,
            min_free_bytes=self.min_free_bytes,
            max_cache_bytes=self.max_cache_bytes,
        )


def _terminal_pool_covers(spec, fai, bed, reads, platform, mapper_sha, policy):
    """Use only terminal-safe evidence wide enough for every requested BED interval.

    The gap residual can discard an interior primary with a weak *secondary*
    terminal hit. ReadSubtraction records those hits (and unmapped/ambiguous
    reads) independently in terminal_safe_ids. Its distance is receipt-bound,
    not the primary-only seed_len + edge protection of filtered_*.fa.
    """
    receipt_path = Path(spec["ids_gz_path"]).parent / "read-subtraction.json"
    raw = _read_regular_bytes_once(receipt_path, "read-subtraction receipt")
    if hashlib.sha256(raw).hexdigest() != spec["read_subtraction_receipt_sha256"]:
        raise AlignmentCacheError("read-subtraction receipt SHA-256 mismatch")
    receipt = json.loads(raw)
    terminal = receipt.get("terminal_safe") or {}
    if terminal.get("sha256") != spec.get("ids_gz_sha256"):
        raise AlignmentCacheError("terminal IDs do not match read-subtraction receipt")
    distance = terminal.get("distance_bp")
    if (
        type(distance) is not int or distance <= 0
        or receipt.get("status") not in (None, "completed")
        or receipt.get("platform") != platform
        or receipt.get("mode") != "auto"
        or receipt.get("index_parts") != 1
        or receipt.get("fail_closed_reason") is not None
        or (receipt.get("parent_fasta") or {}).get("path") != str(reads.resolve())
        or (receipt.get("minimap2") or {}).get("sha256") != mapper_sha
        or spec["read_subtraction_policy"] != policy
    ):
        return False
    try:
        with fai.open("rb") as src:
            lengths = {
                name: int(n)
                for line in src
                if line.strip()
                for name, n, *_ in (line.split(b"\t"),)
            }
        with bed.open("rb") as src:
            for line in src:
                if not line.strip():
                    continue
                chrom, start, end, *_ = line.split(b"\t")
                lo, hi, n = int(start), int(end), lengths[chrom]
                if not 0 <= lo < hi <= n or (hi > distance and n - lo > distance):
                    return False
    except (KeyError, ValueError):
        return False
    return True


def _stream_subset_fasta(parent_fasta: Path, parent_fai: Path, ids_gz_path: Path, dst_pipe: BinaryIO) -> int:
    """Stream raw FASTA records for IDs in ``ids_gz_path`` from ``parent_fasta``+``.fai`` into ``dst_pipe``."""
    with gzip.open(ids_gz_path, "rb") as gz:
        wanted = {line.strip() for line in gz if line.strip()}
    if not wanted:
        return 0
    before = _file_identity(parent_fasta)
    emitted = 0
    with parent_fasta.open("rb") as fasta_fh, parent_fai.open("rb") as fai_fh:
        fd = fasta_fh.fileno()
        file_size = os.fstat(fd).st_size
        if file_size != before[2]:
            raise AlignmentCacheError(f"parent_fasta changed before subset stream: {parent_fasta}")
        rec_start = 0
        for row in fai_fh:
            row = row.rstrip(b"\r\n")
            if not row:
                continue
            parts = row.split(b"\t")
            if len(parts) < 5:
                raise AlignmentCacheError(f"malformed .fai row during subset stream: {parent_fai}")
            name = parts[0]
            length = int(parts[1])
            seq_off = int(parts[2])
            bases = int(parts[3])
            width = int(parts[4])
            eol = width - bases
            if length == 0:
                rec_end = seq_off
            else:
                if bases <= 0 or eol < 0 or eol > 2:
                    raise AlignmentCacheError(f"invalid .fai line geometry during subset stream: {parent_fai}")
                lines, tail = divmod(length - 1, bases)
                body_end = seq_off + lines * width + tail + 1
                if body_end > file_size:
                    raise AlignmentCacheError(f"truncated parent_fasta during subset stream: {parent_fasta}")
                rec_end = file_size if body_end == file_size else body_end + eol
                if rec_end > file_size:
                    raise AlignmentCacheError(f"invalid .fai record end during subset stream: {parent_fai}")
            if name in wanted:
                span = rec_end - rec_start
                raw = os.pread(fd, span, rec_start)
                if len(raw) != span or not raw.startswith(b">"):
                    raise AlignmentCacheError(f"corrupt FASTA header during subset stream: {parent_fasta}")
                hdr_id = raw[1 : seq_off - rec_start].split(None, 1)[0]
                if hdr_id != name:
                    raise AlignmentCacheError(f"FASTA header mismatch during subset stream: {parent_fasta}")
                dst_pipe.write(raw)
                if not raw.endswith(b"\n"):
                    dst_pipe.write(b"\n")
                emitted += 1
            rec_start = rec_end
    if emitted != len(wanted):
        raise AlignmentCacheError(
            f"subset stream emitted {emitted} records, expected {len(wanted)} from {ids_gz_path}"
        )
    if _file_identity(parent_fasta) != before:
        raise AlignmentCacheError(f"parent_fasta changed during subset stream: {parent_fasta}")
    return emitted


def _validate_receipt_dict(receipt: object) -> dict:
    if not isinstance(receipt, dict):
        raise AlignmentCacheError("producer receipt must be a JSON object")
    if set(receipt.keys()) != _RECEIPT_TOP_KEYS:
        raise AlignmentCacheError("producer receipt contains unexpected or missing top-level keys")
    if receipt.get("schema") != RECEIPT_SCHEMA or type(receipt.get("schema_version")) is not int or receipt["schema_version"] != 1:
        raise AlignmentCacheError("unsupported producer receipt schema")

    key = receipt.get("key")
    binding = receipt.get("binding")
    if not _is_hex64(key) or not isinstance(binding, dict):
        raise AlignmentCacheError("producer receipt missing valid key or binding")
    if binding.get("schema") not in (KEY_SCHEMA, KEY_SCHEMA_V2):
        raise AlignmentCacheError("unsupported producer receipt key binding schema")
    if binding.get("schema") == KEY_SCHEMA_V2:
        sp = binding.get("subset_pool")
        if (
            not isinstance(sp, dict)
            or not _is_hex64(sp.get("ids_gz_sha256"))
            or not _is_hex64(sp.get("read_subtraction_receipt_sha256"))
            or not isinstance(sp.get("read_subtraction_policy"), dict)
        ):
            raise AlignmentCacheError("producer receipt v2 has invalid subset_pool binding")
        pool_kind = sp.get("pool_kind")
        if pool_kind != "terminal_safe" or not _is_hex64(sp.get("parent_fai_sha256")):
            raise AlignmentCacheError("producer receipt v2 has invalid subset_pool binding")
    elif "subset_pool" in binding:
        raise AlignmentCacheError("producer receipt v1 must not contain subset_pool")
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
        *(("ref_fasta_sha256", "converted_fasta_sha256") if "input_stats" not in binding else ()),
        "ref_fai_sha256",
        "targets_bed_sha256",
        "conversion_binding_sha256",
        "mapper_binary_sha256",
        "samtools_binary_sha256",
    ):
        if not _is_hex64(binding.get(digest_field)):
            raise AlignmentCacheError(f"producer receipt has invalid {digest_field}")

    if "input_stats" in binding:
        stamps = binding["input_stats"]
        if (not isinstance(stamps, dict) or set(stamps) != {"ref_fasta", "converted_fasta"}
                or any(not isinstance(v,list) or len(v) != 2 or not all(type(n) is int for n in v) or v[0] < 1
                       for v in stamps.values())):
            raise AlignmentCacheError("invalid input stats")
    binding_versions = binding.get("tool_versions")
    top_versions = receipt.get("tool_versions")
    for label, vers in (("binding.tool_versions", binding_versions), ("tool_versions", top_versions)):
        if (
            not isinstance(vers, dict)
            or set(vers.keys()) != {"minimap2", "samtools"}
            or any(
                not isinstance(v, str) or not v.strip() or v.strip().lower() == "unknown"
                for v in vers.values()
            )
        ):
            raise AlignmentCacheError(f"producer receipt has invalid or unverified {label}")
    if top_versions != binding_versions:
        raise AlignmentCacheError("producer receipt tool_versions disagree with bound tool_versions")

    if fingerprint(binding) != key:
        raise AlignmentCacheError("producer receipt key does not match binding digest")

    artifact = receipt.get("artifact")
    if not isinstance(artifact, dict):
        raise AlignmentCacheError("producer receipt missing artifact section")
    expected_artifact_keys = {
        "filename",
        "compressed",
        "stored_sha256",
        "stored_bytes",
        "uncompressed_sha256",
        "uncompressed_bytes",
        "header_lines",
        "alignment_records",
    }
    if set(artifact.keys()) != expected_artifact_keys:
        raise AlignmentCacheError("producer receipt artifact section has unexpected or missing keys")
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
    if (
        not isinstance(exit_codes, dict)
        or set(exit_codes.keys()) != {"minimap2", "samtools"}
        or type(exit_codes["minimap2"]) is not int
        or type(exit_codes["samtools"]) is not int
        or exit_codes["minimap2"] != 0
        or exit_codes["samtools"] != 0
    ):
        raise AlignmentCacheError("producer receipt does not prove integer zero exit codes for both subprocesses")

    return receipt


def validate_producer_receipt(receipt_path: Path, expected_sha256: str) -> dict:
    """Cryptographically validate a producer receipt from one immutable read without requiring SAM on disk.

    Raises ValueError (AlignmentCacheError) on any checksum mismatch, symlink,
    malformed schema, unverified version, non-integer exit code, or key/binding inconsistency.
    """
    if not _is_hex64(expected_sha256):
        raise AlignmentCacheError("expected producer receipt SHA-256 must be a 64-char hex digest")
    path = Path(receipt_path)
    raw = _read_regular_bytes_once(path, "producer receipt")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256:
        raise AlignmentCacheError(
            f"producer receipt checksum mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    try:
        receipt = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AlignmentCacheError(f"invalid producer receipt JSON: {exc}") from exc
    return _validate_receipt_dict(receipt)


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
        pin_dir: Path | None = None,
    ) -> None:
        # Resolve user-selected HPC mounts once; retain leaf protections for
        # cache-owned records and locks, which must never overwrite other files.
        self.cache_root = Path(cache_root) if strict_verify() else Path(cache_root).resolve()
        if self.cache_root.is_symlink():
            raise AlignmentCacheError(f"alignment cache root must not be a symlink: {self.cache_root}")
        self.pin_dir = Path(pin_dir) if pin_dir is not None else (self.cache_root / ".pins")
        if not strict_verify():
            self.pin_dir = self.pin_dir.resolve()
        if self.pin_dir.is_symlink():
            raise AlignmentCacheError(f"alignment cache pin dir must not be a symlink: {self.pin_dir}")
        self.compress = bool(compress)
        self.compresslevel = int(compresslevel)
        if not 1 <= self.compresslevel <= 9:
            raise ValueError("compresslevel must be between 1 and 9")
        self.min_free_bytes = min_free_bytes
        self.max_cache_bytes = max_cache_bytes
        self._pinned_receipts_guard = threading.Lock()
        self._pinned_receipts: dict[str, str] = {}

    def _ensure_dir_safe(self, path: Path) -> None:
        if strict_verify() and path.is_symlink():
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
        if (strict_verify() and cursor.is_symlink()) or not cursor.is_dir():
            raise AlignmentCacheError(f"alignment cache parent is not a regular directory: {cursor}")
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700, exist_ok=False)
            except FileExistsError:
                pass
            except OSError as exc:
                if _is_space_error(exc):
                    raise CacheQuotaError(f"out of disk space creating cache directory {directory}: {exc}") from exc
                raise
            try:
                info = directory.lstat()
            except OSError as exc:
                raise AlignmentCacheError(f"alignment cache path unreadable: {directory}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise AlignmentCacheError(f"alignment cache path is not a regular directory: {directory}")
            try:
                sync_directories(directory.parent)
            except OSError as exc:
                if _is_space_error(exc):
                    raise CacheQuotaError(f"out of disk space syncing cache directory {directory.parent}: {exc}") from exc
                raise

    def _ensure_root(self) -> None:
        self._ensure_dir_safe(self.cache_root)
        self._ensure_dir_safe(self.cache_root / ".locks")
        self._ensure_dir_safe(self.pin_dir)

    def _pin_path(self, key: str) -> Path:
        return self.pin_dir / f"{key}.json"

    def _read_persisted_pin(self, key: str) -> str | None:
        if not strict_verify():
            self.pin_dir = self.pin_dir.resolve()
        if self.pin_dir.is_symlink():
            raise AlignmentCacheError(f"alignment cache pin dir must not be a symlink: {self.pin_dir}")
        path = self._pin_path(key)
        if not path.exists() and not path.is_symlink():
            return None
        raw = _read_regular_bytes_once(path, "alignment cache durability pin")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AlignmentCacheError(f"invalid alignment cache durability pin JSON: {exc}") from exc
        if (
            not isinstance(doc, dict)
            or set(doc.keys()) != {"schema", "key", "receipt_sha256"}
            or doc.get("schema") != PIN_SCHEMA
            or doc.get("key") != key
            or not _is_hex64(doc.get("receipt_sha256"))
        ):
            raise AlignmentCacheError("corrupt or invalid alignment cache durability pin")
        if raw != _canonical_json_bytes(doc):
            raise AlignmentCacheError("alignment cache durability pin is non-canonical")
        return doc["receipt_sha256"]

    def _write_persisted_pin(self, key: str, receipt_sha256: str) -> None:
        self._ensure_dir_safe(self.pin_dir)
        pin_doc = {"schema": PIN_SCHEMA, "key": key, "receipt_sha256": receipt_sha256}
        path = self._pin_path(key)
        if path.is_symlink():
            raise AlignmentCacheError(f"alignment cache durability pin must not be a symlink: {path}")
        try:
            durable_json(path, pin_doc)
        except OSError as exc:
            if _is_space_error(exc):
                raise AlignmentCacheError(
                    f"failed writing post-rename durability pin after cache entry became visible: {exc}"
                ) from exc
            raise

    @contextmanager
    def _named_lock(self, lock_name: str) -> Iterator[None]:
        self._ensure_root()
        thread_lock = _process_lock_for(self.cache_root, lock_name)
        lock_path = self.cache_root / ".locks" / f"{lock_name}.lock"
        if lock_path.is_symlink():
            raise AlignmentCacheError(f"alignment cache lock file must not be a symlink: {lock_path}")
        with thread_lock:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except OSError as exc:
                if _is_space_error(exc):
                    raise CacheQuotaError(f"out of disk space creating cache lock {lock_path}: {exc}") from exc
                if exc.errno == errno.ELOOP:
                    raise AlignmentCacheError(f"alignment cache lock file must not be a symlink: {lock_path}") from exc
                raise
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @contextmanager
    def _key_lock(self, key: str) -> Iterator[None]:
        with self._named_lock(key):
            yield

    @contextmanager
    def _quota_lock(self) -> Iterator[None]:
        # Always acquired strictly INSIDE _key_lock (never vice versa) to prevent deadlock.
        with self._named_lock("_quota"):
            yield

    def _cleanup_interrupted_staging(self, key: str) -> None:
        prefix = f".staging-{key}-"
        for child in list(self.cache_root.iterdir()):
            if child.name.startswith(prefix):
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
        try:
            sync_directories(self.cache_root)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"out of disk space syncing cache root after cleanup: {exc}") from exc
            raise

    def _committed_bytes(self) -> int:
        return _cache_committed_bytes(self.cache_root)

    def _write_entry_durable_marker(self, entry_dir: Path, key: str, publication_id: str, receipt_sha256: str) -> None:
        marker_path = entry_dir / ".durable"
        if marker_path.is_symlink():
            raise AlignmentCacheError(f"alignment cache durability marker must not be a symlink: {marker_path}")
        marker_doc = {
            "schema": DURABLE_SCHEMA,
            "key": key,
            "publication_id": publication_id,
            "receipt_sha256": receipt_sha256,
        }
        try:
            durable_json(marker_path, marker_doc)
            marker_path.chmod(marker_path.stat().st_mode & ~0o222)
            sync_directories(entry_dir)
        except OSError as exc:
            raise AlignmentCacheError(
                f"failed writing per-publication durability marker after cache entry became visible: {exc}"
            ) from exc

    def _validate_entry_durable_marker(self, entry_dir: Path, expected_key: str, expected_receipt_sha256: str) -> dict:
        marker_path = entry_dir / ".durable"
        if not marker_path.exists() and not marker_path.is_symlink():
            raise AlignmentCacheError(
                f"cached alignment entry {expected_key} is missing its per-publication durability marker"
            )
        raw = _read_regular_bytes_once(marker_path, "per-publication durability marker")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AlignmentCacheError(f"invalid per-publication durability marker JSON: {exc}") from exc
        if (
            not isinstance(doc, dict)
            or set(doc.keys()) != {"schema", "key", "publication_id", "receipt_sha256"}
            or doc.get("schema") != DURABLE_SCHEMA
            or doc.get("key") != expected_key
            or not _is_hex32(doc.get("publication_id"))
            or doc.get("receipt_sha256") != expected_receipt_sha256
        ):
            raise AlignmentCacheError("corrupt or mismatched per-publication durability marker")
        if raw != _canonical_json_bytes(doc):
            raise AlignmentCacheError("per-publication durability marker is non-canonical")
        return doc

    def _active_staging_bytes(self, *, exclude: Path | None = None) -> int:
        return _active_staging_bytes_for_root(self.cache_root, exclude=exclude)

    def _required_free_bytes(self, estimated_input_bytes: int) -> int:
        if self.min_free_bytes is not None:
            return self.min_free_bytes
        return max(_DEFAULT_MIN_FREE_FLOOR, min(estimated_input_bytes, _DEFAULT_MIN_FREE_CAP))

    def _check_pre_produce_quota_unlocked(self, estimated_input_bytes: int) -> int | None:
        """Caller holds _quota_lock. Returns remaining byte cap for this entry (or None)."""
        live_reserved, live_pending_physical = _scan_spool_reservations(self.cache_root)
        usage = shutil.disk_usage(self.cache_root)
        required = self._required_free_bytes(estimated_input_bytes)
        effective_free = usage.free - live_pending_physical
        if effective_free < required:
            raise CacheQuotaError(
                f"insufficient free space for telomere alignment cache: "
                f"effective_free={effective_free} (raw_free={usage.free}, pending={live_pending_physical}) "
                f"< required={required}"
            )
        if self.max_cache_bytes is None:
            return None
        used = self._committed_bytes() + self._active_staging_bytes() + live_reserved
        remaining = self.max_cache_bytes - used
        if remaining <= 0:
            raise CacheQuotaError(
                f"telomere alignment cache size quota reached: used={used} >= max={self.max_cache_bytes}"
            )
        return remaining

    def _validate_entry(
        self,
        entry_dir: Path,
        expected_key: str,
        expected_binding: dict,
        *,
        reused: bool,
        expected_receipt_sha256: str | None = None,
    ) -> CachedSamResult:
        if entry_dir.is_symlink() or not entry_dir.is_dir():
            raise AlignmentCacheError(f"cached alignment entry is invalid or symlinked: {entry_dir}")
        persisted_pin = self._read_persisted_pin(expected_key)
        if persisted_pin is None:
            raise AlignmentCacheError(
                f"cached alignment entry {expected_key} is missing its post-sync provenance pin"
            )
        receipt_path = entry_dir / "producer.json"
        raw_receipt = _read_regular_bytes_once(receipt_path, "producer receipt")
        receipt_sha = hashlib.sha256(raw_receipt).hexdigest()
        with self._pinned_receipts_guard:
            mem_pin = self._pinned_receipts.get(expected_key)
        if receipt_sha != persisted_pin:
            raise AlignmentCacheError(
                f"cached producer receipt checksum {receipt_sha} disagrees with persisted pin {persisted_pin}"
            )
        if expected_receipt_sha256 is not None and receipt_sha != expected_receipt_sha256:
            raise AlignmentCacheError(
                f"cached producer receipt checksum mismatch against expected digest: {receipt_sha} != {expected_receipt_sha256}"
            )
        if mem_pin is not None and receipt_sha != mem_pin:
            raise AlignmentCacheError(
                f"cached producer receipt changed since prior observation for key {expected_key}"
            )
        # Verify this specific publication completed its post-rename durability fence.
        self._validate_entry_durable_marker(entry_dir, expected_key, receipt_sha)
        try:
            receipt = json.loads(raw_receipt.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AlignmentCacheError(f"invalid producer receipt JSON: {exc}") from exc
        receipt = _validate_receipt_dict(receipt)
        if raw_receipt != _canonical_json_bytes(receipt):
            raise AlignmentCacheError("cached producer receipt is not in canonical serialized form (tampered bytes)")
        if receipt["key"] != expected_key or receipt["binding"] != expected_binding:
            raise AlignmentCacheError("cached alignment producer receipt does not match requested cache key")
        if receipt["tool_versions"] != expected_binding["tool_versions"]:
            raise AlignmentCacheError("cached alignment producer tool_versions do not match live runtime")

        artifact = receipt["artifact"]
        sam_name = artifact["filename"]
        stream_threads = max(1, min(int(expected_binding.get("threads", 4)), 4))
        if not strict_verify():
            path = entry_dir / sam_name
            if path.is_symlink() or not path.is_file() or path.stat().st_size != artifact["stored_bytes"]:
                raise AlignmentCacheError("cached SAM missing or resized")
            with (gzip.open(path, "rb") if artifact["compressed"] else path.open("rb")) as src:
                if src.read(3) not in (b"@HD", b"@SQ"):
                    raise AlignmentCacheError("invalid cached SAM header")
                if not artifact["compressed"]:
                    src.seek(-1, os.SEEK_END)
                    if src.read(1) != b"\n":
                        raise AlignmentCacheError("truncated SAM")
            return CachedSamResult(expected_key, path, artifact["compressed"], artifact["uncompressed_sha256"],
                                   artifact["stored_sha256"], receipt_path, receipt_sha, reused,
                                   artifact["uncompressed_bytes"], artifact["stored_bytes"], self.cache_root,
                                   self.min_free_bytes, self.max_cache_bytes, stream_threads)
        expected_entries = {"producer.json", sam_name, ".durable"}
        actual_entries = {p.name for p in entry_dir.iterdir()}
        if actual_entries != expected_entries:
            raise AlignmentCacheError(
                f"cached alignment entry contains unexpected or missing files: {sorted(actual_entries)}"
            )
        sam_path = entry_dir / sam_name
        fd = _open_regular_nofollow(sam_path, "cached SAM artifact")

        compressed = artifact["compressed"]
        validator = _SamStreamValidator()
        uncompressed_hasher = hashlib.sha256()
        try:
            with os.fdopen(fd, "rb", closefd=True) as raw:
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

        with self._pinned_receipts_guard:
            self._pinned_receipts.setdefault(expected_key, receipt_sha)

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
            cache_root=self.cache_root,
            min_free_bytes=self.min_free_bytes,
            max_cache_bytes=self.max_cache_bytes,
            threads=stream_threads,
        )

    def _stream_stderr_to_log(
        self,
        *,
        log_path: Path,
        key: str,
        minimap2_argv: list[str],
        samtools_argv: list[str],
        err_files: tuple[Path, Path],
    ) -> None:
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
                for err_file in err_files:
                    if not err_file.is_file():
                        continue
                    last_byte = b""
                    with err_file.open("rb") as src:
                        while True:
                            block = src.read(_LOG_COPY_CHUNK)
                            if not block:
                                break
                            log_out.write(block)
                            last_byte = block[-1:]
                    if last_byte and last_byte != b"\n":
                        log_out.write(b"\n")
                log_out.flush()
        finally:
            for err_file in err_files:
                err_file.unlink(missing_ok=True)

    def _produce_into_stage(
        self,
        *,
        stage_dir: Path,
        key: str,
        binding: dict,
        minimap2_argv: list[str],
        samtools_argv: list[str],
        actual_mapper: Path,
        actual_samtools: Path,
        cwd: Path,
        log_path: Path,
        proc_env: dict[str, str],
        max_entry_bytes: int | None,
        publication_id: str,
        has_prior_pin: bool = False,
        subset_stream: tuple[Path, Path, Path] | None = None,
    ) -> tuple[int, str]:
        sam_name = "alignment.sam.gz" if self.compress else "alignment.sam"
        sam_stage = stage_dir / sam_name
        # Keep transient diagnostic stderr files next to the caller's command log,
        # never inflating cache_root scratch bytes.
        log_path.parent.mkdir(parents=True, exist_ok=True)
        err_token = uuid.uuid4().hex
        mm_err_path = log_path.parent / f".tel-cache-mm-{err_token}.stderr"
        st_err_path = log_path.parent / f".tel-cache-st-{err_token}.stderr"
        pigz_err_path = log_path.parent / f".tel-cache-pigz-{err_token}.stderr"

        p_mm: subprocess.Popen[bytes] | None = None
        p_st: subprocess.Popen[bytes] | None = None
        p_pigz: subprocess.Popen[bytes] | None = None
        writer_thread: threading.Thread | None = None
        writer_error: list[BaseException] = []
        validator = _SamStreamValidator() if strict_verify() else _SamEdges()
        uncompressed_hasher = hashlib.sha256()

        try:
            with mm_err_path.open("wb") as mm_err, st_err_path.open("wb") as st_err:
                p_mm = subprocess.Popen(
                    minimap2_argv,
                    executable=str(actual_mapper),
                    cwd=cwd,
                    stdin=subprocess.PIPE if subset_stream is not None else None,
                    stdout=subprocess.PIPE,
                    stderr=mm_err,
                    env=proc_env,
                )
                assert p_mm.stdout is not None
                if subset_stream is not None:
                    assert p_mm.stdin is not None
                    s_fasta, s_fai, s_ids = subset_stream
                    mm_stdin = p_mm.stdin

                    def _feed_subset() -> None:
                        try:
                            _stream_subset_fasta(s_fasta, s_fai, s_ids, mm_stdin)
                        except BaseException as exc:
                            writer_error.append(exc)
                        finally:
                            try:
                                mm_stdin.close()
                            except OSError:
                                pass

                    writer_thread = threading.Thread(target=_feed_subset, daemon=True)
                    writer_thread.start()
                p_st = subprocess.Popen(
                    samtools_argv,
                    executable=str(actual_samtools),
                    cwd=cwd,
                    stdin=p_mm.stdout,
                    stdout=subprocess.PIPE,
                    stderr=st_err,
                    env=proc_env,
                )
                p_mm.stdout.close()
                assert p_st.stdout is not None

                with sam_stage.open("xb") as raw_out:
                    stored_writer = _HashingWriter(raw_out, max_bytes=max_entry_bytes)
                    if self.compress:
                        pigz_bin = _resolve_pigz(proc_env)
                        if pigz_bin:
                            pigz_threads = max(1, min(int(binding.get("threads", 1)), 4))
                            pigz_reader_error: list[BaseException] = []
                            rc_pigz = 0
                            with pigz_err_path.open("wb") as pigz_err:
                                p_pigz = subprocess.Popen(
                                    [pigz_bin, f"-{self.compresslevel}", "-n", "-p", str(pigz_threads), "-c"],
                                    executable=pigz_bin,
                                    cwd=cwd,
                                    stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE,
                                    stderr=pigz_err,
                                    env=proc_env,
                                )
                                assert p_pigz.stdin is not None and p_pigz.stdout is not None

                                def _drain_pigz() -> None:
                                    assert p_pigz is not None and p_pigz.stdout is not None
                                    try:
                                        while True:
                                            comp_chunk = p_pigz.stdout.read(_CHUNK_SIZE)
                                            if not comp_chunk:
                                                break
                                            stored_writer.write(comp_chunk)
                                    except BaseException as exc:
                                        pigz_reader_error.append(exc)
                                        try:
                                            p_pigz.stdout.close()
                                        except OSError:
                                            pass
                                        try:
                                            p_pigz.terminate()
                                        except OSError:
                                            pass

                                pigz_reader = threading.Thread(target=_drain_pigz, daemon=True)
                                pigz_reader.start()
                                feed_exc: BaseException | None = None
                                try:
                                    while True:
                                        chunk = p_st.stdout.read(_CHUNK_SIZE)
                                        if not chunk:
                                            break
                                        uncompressed_hasher.update(chunk)
                                        validator.feed(chunk)
                                        try:
                                            p_pigz.stdin.write(chunk)
                                        except (BrokenPipeError, OSError):
                                            break
                                except BaseException as exc:
                                    feed_exc = exc
                                    raise
                                finally:
                                    try:
                                        p_pigz.stdin.close()
                                    except (BrokenPipeError, OSError):
                                        pass
                                    if feed_exc is not None and p_pigz.poll() is None:
                                        try:
                                            p_pigz.terminate()
                                        except OSError:
                                            pass
                                    pigz_reader.join()
                                    try:
                                        p_pigz.stdout.close()
                                    except OSError:
                                        pass
                                    rc_pigz = p_pigz.wait()
                            if pigz_reader_error:
                                raise pigz_reader_error[0]
                            if rc_pigz != 0:
                                detail = ""
                                try:
                                    if pigz_err_path.is_file():
                                        detail = pigz_err_path.read_text(encoding="utf-8", errors="replace").strip()
                                except OSError:
                                    pass
                                suffix = f": {detail}" if detail else ""
                                raise RuntimeError(
                                    f"telomere alignment cache producer pigz failed with exit code {rc_pigz}{suffix}"
                                )
                        else:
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
                                try:
                                    gz_out.close()
                                except CacheQuotaError:
                                    raise
                                except OSError as exc:
                                    if _is_space_error(exc):
                                        raise CacheQuotaError(f"ran out of disk space closing gzip stream: {exc}") from exc
                                    raise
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
                if writer_thread is not None:
                    writer_thread.join()
                rc_st = p_st.wait()
                rc_mm = p_mm.wait()

            if writer_error:
                raise AlignmentCacheError(f"subset FASTA stream failed: {writer_error[0]}") from writer_error[0]
            # Check child exit codes BEFORE finally runs so secondary log-copy errors
            # can NEVER mask a nonzero minimap2/samtools exit code!
            if rc_mm != 0:
                raise RuntimeError(f"telomere alignment cache producer minimap2 failed with exit code {rc_mm}")
            if rc_st != 0:
                raise RuntimeError(f"telomere alignment cache producer samtools failed with exit code {rc_st}")
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"ran out of disk space while caching telomere SAM stream: {exc}") from exc
            raise
        finally:
            active_exc = sys.exc_info()[1]
            for proc in (p_pigz, p_st, p_mm):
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
            pigz_err_path.unlink(missing_ok=True)
            try:
                self._stream_stderr_to_log(
                    log_path=log_path,
                    key=key,
                    minimap2_argv=minimap2_argv,
                    samtools_argv=samtools_argv,
                    err_files=(mm_err_path, st_err_path),
                )
            except OSError:
                # Never mask a primary producer/integrity/quota failure, and never
                # misclassify a caller command-log write error as CacheQuotaError.
                if active_exc is None:
                    raise

        validator.finish()
        uncompressed_sha = uncompressed_hasher.hexdigest()
        stored_sha = stored_writer.hexdigest()

        receipt = {
            "schema": RECEIPT_SCHEMA,
            "schema_version": 1,
            "key": key,
            "binding": binding,
            "tool_versions": dict(binding["tool_versions"]),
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
                "minimap2": int(rc_mm),
                "samtools": int(rc_st),
            },
        }
        receipt_bytes = _canonical_json_bytes(receipt)
        staged_receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        durable_bytes = _canonical_json_bytes(
            {
                "schema": DURABLE_SCHEMA,
                "key": key,
                "publication_id": publication_id,
                "receipt_sha256": staged_receipt_sha,
            }
        )
        pin_bytes = (
            b""
            if has_prior_pin
            else _canonical_json_bytes({"schema": PIN_SCHEMA, "key": key, "receipt_sha256": staged_receipt_sha})
        )
        total_entry_bytes = stored_writer.byte_count + len(receipt_bytes) + len(durable_bytes) + len(pin_bytes)
        if max_entry_bytes is not None and total_entry_bytes > max_entry_bytes:
            raise CacheQuotaError(
                f"staged cache entry ({total_entry_bytes} bytes including receipt, durability marker, and pin) "
                f"exceeds max_cache_bytes limit ({max_entry_bytes} bytes)"
            )
        try:
            durable_json(stage_dir / "producer.json", receipt)
            for product in stage_dir.iterdir():
                product.chmod(product.stat().st_mode & ~0o222)
            sync_tree(stage_dir)
        except OSError as exc:
            if _is_space_error(exc):
                raise CacheQuotaError(f"ran out of disk space finalizing cache entry: {exc}") from exc
            raise
        return total_entry_bytes, staged_receipt_sha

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
        expected_receipt_sha256: str | None = None,
        subset_spec: dict | None = None,
        reuse_read_subtraction: bool = False,
    ) -> CachedSamResult:
        """Return a verified CachedSamResult, running the producer once on cache miss."""
        if self.cache_root.is_symlink():
            raise AlignmentCacheError(f"alignment cache root must not be a symlink: {self.cache_root}")
        if not strict_verify():
            self.pin_dir = self.pin_dir.resolve()
        if self.pin_dir.is_symlink():
            raise AlignmentCacheError(f"alignment cache pin dir must not be a symlink: {self.pin_dir}")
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
        if expected_receipt_sha256 is not None and not _is_hex64(expected_receipt_sha256):
            raise AlignmentCacheError("expected_receipt_sha256 must be a 64-char hex digest")

        cwd_path = Path(cwd).resolve()
        if not cwd_path.is_dir():
            raise AlignmentCacheError(f"working directory does not exist: {cwd}")
        log_path = Path(log_path)
        if not log_path.is_absolute():
            log_path = cwd_path / log_path
        proc_env = dict(os.environ) if env is None else dict(env)

        actual_ref, ref_arg = _resolve_operand(Path(ref_fasta), cwd_path, "ref_fasta", prefer_cwd_relative=True)
        actual_fai, _ = _resolve_operand(Path(ref_fai), cwd_path, "ref_fai", prefer_cwd_relative=True)
        actual_bed, bed_arg = _resolve_operand(Path(targets_bed), cwd_path, "targets_bed", prefer_cwd_relative=True)
        actual_reads, reads_arg = _resolve_operand(
            Path(converted_fasta), cwd_path, "converted_fasta", prefer_cwd_relative=False
        )
        actual_mapper, mapper_arg = _resolve_executable(Path(mapper), cwd_path, proc_env, "mapper")
        actual_samtools, samtools_arg = _resolve_executable(Path(samtools), cwd_path, proc_env, "samtools")

        source_specs = [
            ("ref_fasta", actual_ref, False),
            ("ref_fai", actual_fai, False),
            ("targets_bed", actual_bed, False),
            ("converted_fasta", actual_reads, False),
            ("mapper", actual_mapper, False),
            ("samtools", actual_samtools, False),
        ]
        identities: dict[str, tuple[Path, tuple[int, int, int, int, int, int]]] = {}
        digests: dict[str, str] = {}
        sizes: dict[str, int] = {}
        data_stats = {}
        for label, path, allow_symlink in source_specs:
            if not strict_verify() and label in {"ref_fasta", "converted_fasta"}:
                st = path.stat()
                data_stats[label] = [st.st_size, st.st_mtime_ns]
                sizes[label] = st.st_size
                continue
            ident, sha, size = _fingerprint_source(path, label, allow_symlink=allow_symlink or not strict_verify())
            identities[label] = (path, ident)
            digests[label] = sha
            sizes[label] = size

        def verify_sources_unchanged(phase: str, *, verify_digests: bool = True) -> None:
            if not strict_verify():
                return
            for label, (path, expected_ident) in identities.items():
                if path.is_symlink() or not path.is_file() or _file_identity(path) != expected_ident:
                    raise AlignmentCacheError(f"{label} changed during {phase}: {path}")
                if verify_digests and sha256_file(path) != digests[label]:
                    raise AlignmentCacheError(f"{label} content digest changed during {phase}: {path}")

        tool_versions = {
            "minimap2": _probe_tool_version(actual_mapper, ["--version"], proc_env, cwd_path, "minimap2"),
            "samtools": _probe_tool_version(actual_samtools, ["--version"], proc_env, cwd_path, "samtools"),
        }

        policy_flags = mapping_flags(mapper_policy)
        index_size_arg = single_part_index_size_arg(_fai_total_bp(actual_fai, sizes["ref_fasta"]))
        if subset_spec is None and reuse_read_subtraction:
            try:
                from refinement_read_subtraction import find_verified_terminal_safe_pool
            except ModuleNotFoundError:
                from .refinement_read_subtraction import find_verified_terminal_safe_pool
            baseline_lookup = actual_ref
            raw_parent = parent_lineage.get("parent_path")
            if isinstance(raw_parent, str) and raw_parent:
                cand_parent = Path(raw_parent)
                if not cand_parent.is_symlink() and cand_parent.is_file():
                    try:
                        if strict_verify():
                            if sha256_file(cand_parent) == digests.get("ref_fasta"):
                                baseline_lookup = cand_parent
                        else:
                            cand_st = cand_parent.stat()
                            if [cand_st.st_size, cand_st.st_mtime_ns] == data_stats.get("ref_fasta"):
                                baseline_lookup = cand_parent
                    except OSError:
                        pass
            subset_spec = find_verified_terminal_safe_pool(
                actual_reads,
                baseline_lookup,
                platform,
                policy=mapper_policy,
                allow_step3_reuse=True,
                threads=threads,
            )
        subset_binding = None
        subset_stream = None
        reads_operand = reads_arg
        estimated_reads_bytes = sizes["converted_fasta"]
        if subset_spec is not None:
            if not isinstance(subset_spec, dict) or subset_spec.get("pool_kind") != "terminal_safe":
                raise AlignmentCacheError("unsupported subset_spec for telomere alignment cache")
            ids_gz_path = Path(subset_spec["ids_gz_path"])
            if ids_gz_path.is_symlink() or not ids_gz_path.is_file():
                raise AlignmentCacheError(f"invalid subset ids_gz_path: {ids_gz_path}")
            ids_ident, ids_sha, _ = _fingerprint_source(ids_gz_path, "subset_ids_gz", allow_symlink=False)
            if subset_spec.get("ids_gz_sha256") and ids_sha != subset_spec["ids_gz_sha256"]:
                raise AlignmentCacheError("subset_ids_gz SHA-256 mismatch")
            rs_receipt_sha = subset_spec.get("read_subtraction_receipt_sha256")
            rs_policy = subset_spec.get("read_subtraction_policy")
            if not _is_hex64(rs_receipt_sha) or not isinstance(rs_policy, dict):
                raise AlignmentCacheError("subset_spec missing valid read_subtraction provenance")
            if not _terminal_pool_covers(
                subset_spec, actual_fai, actual_bed, actual_reads, platform, digests["mapper"], mapper_policy
            ):
                subset_spec = None  # No compatible coverage proof: use the full-library key and operand.
        if subset_spec is not None:
            identities["subset_ids_gz"] = (ids_gz_path, ids_ident)
            digests["subset_ids_gz"] = ids_sha
            parent_fai_path = Path(subset_spec["parent_fai_path"])
            if parent_fai_path.is_symlink() or not parent_fai_path.is_file():
                raise AlignmentCacheError(f"invalid subset parent_fai_path: {parent_fai_path}")
            pfai_ident, pfai_sha, _ = _fingerprint_source(parent_fai_path, "subset_parent_fai", allow_symlink=False)
            if subset_spec.get("parent_fai_sha256") and pfai_sha != subset_spec["parent_fai_sha256"]:
                raise AlignmentCacheError("subset_parent_fai SHA-256 mismatch")
            identities["subset_parent_fai"] = (parent_fai_path, pfai_ident)
            digests["subset_parent_fai"] = pfai_sha
            subset_binding = {
                "pool_kind": "terminal_safe",
                "ids_gz_sha256": ids_sha,
                "parent_fai_sha256": pfai_sha,
                "read_subtraction_receipt_sha256": rs_receipt_sha,
                "read_subtraction_policy": dict(rs_policy),
            }
            subset_stream = (actual_reads, parent_fai_path, ids_gz_path)
            reads_operand = "-"
        minimap2_argv = [
            mapper_arg,
            "-ax",
            "map-" + platform,
            "-I",
            index_size_arg,
            *policy_flags,
            "-t",
            str(threads),
            ref_arg,
            reads_operand,
        ]
        samtools_argv = [samtools_arg, "view", "-h", "-L", bed_arg, "-"]

        binding = {
            "schema": KEY_SCHEMA_V2 if subset_binding is not None else KEY_SCHEMA,
            "platform": platform,
            "minimap2_argv": minimap2_argv,
            "samtools_argv": samtools_argv,
            "threads": threads,
            "mapper_policy": dict(mapper_policy),
            **({"input_stats": data_stats} if data_stats else {"ref_fasta_sha256": digests["ref_fasta"],
                "converted_fasta_sha256": digests["converted_fasta"]}),
            "ref_fai_sha256": digests["ref_fai"],
            "targets_bed_sha256": digests["targets_bed"],
            "conversion_binding_sha256": fingerprint(conversion_binding),
            "mapper_binary_sha256": digests["mapper"],
            "samtools_binary_sha256": digests["samtools"],
            "tool_versions": tool_versions,
            "parent_lineage": dict(parent_lineage),
            "target_ends": list(target_ends),
            **({"subset_pool": subset_binding} if subset_binding is not None else {}),
        }
        key = fingerprint(binding)
        entry_dir = self.cache_root / key
        pin_file = self._pin_path(key)
        durable_marker = entry_dir / ".durable"

        # Unlocked fast path: only admit hits whose historical pin AND per-publication durability marker exist!
        if (
            (entry_dir.exists() or entry_dir.is_symlink())
            and (pin_file.exists() or pin_file.is_symlink())
            and (durable_marker.exists() or durable_marker.is_symlink())
        ):
            result = self._validate_entry(
                entry_dir,
                key,
                binding,
                reused=True,
                expected_receipt_sha256=expected_receipt_sha256,
            )
            verify_sources_unchanged("cache hit validation", verify_digests=True)
            return result

        estimated_input_bytes = sizes["ref_fasta"] + estimated_reads_bytes

        def _produce_and_publish_under_key_lock() -> CachedSamResult:
            # Re-check after acquiring locks (another worker may have published it).
            if entry_dir.exists() or entry_dir.is_symlink():
                result = self._validate_entry(
                    entry_dir,
                    key,
                    binding,
                    reused=True,
                    expected_receipt_sha256=expected_receipt_sha256,
                )
                verify_sources_unchanged("cache hit validation", verify_digests=True)
                return result

            prior_pin = self._read_persisted_pin(key)
            self._cleanup_interrupted_staging(key)

            if self.max_cache_bytes is not None:
                # Hold _quota_lock across the entire capped production so peak
                # (committed + staged) bytes across concurrent distinct keys NEVER
                # exceed max_cache_bytes.
                max_entry_bytes = self._check_pre_produce_quota_unlocked(estimated_input_bytes)
            else:
                with self._quota_lock():
                    max_entry_bytes = self._check_pre_produce_quota_unlocked(estimated_input_bytes)

            verify_sources_unchanged("pre-production check", verify_digests=True)

            stage_dir = self.cache_root / f".staging-{key}-{os.getpid()}-{uuid.uuid4().hex}"
            try:
                stage_dir.mkdir(mode=0o700, exist_ok=False)
            except OSError as exc:
                if _is_space_error(exc):
                    raise CacheQuotaError(f"out of disk space creating staging directory: {exc}") from exc
                raise

            publication_id = uuid.uuid4().hex
            renamed = False
            try:
                entry_total_bytes, staged_receipt_sha = self._produce_into_stage(
                    stage_dir=stage_dir,
                    key=key,
                    binding=binding,
                    minimap2_argv=minimap2_argv,
                    samtools_argv=samtools_argv,
                    actual_mapper=actual_mapper,
                    actual_samtools=actual_samtools,
                    cwd=cwd_path,
                    log_path=log_path,
                    proc_env=proc_env,
                    max_entry_bytes=max_entry_bytes,
                    publication_id=publication_id,
                    has_prior_pin=prior_pin is not None,
                    subset_stream=subset_stream,
                )
                verify_sources_unchanged("alignment production", verify_digests=True)

                # Verify supplied or previously persisted receipt pins BEFORE renaming
                # so a mismatched cold fill NEVER publishes an entry into entry_dir!
                if expected_receipt_sha256 is not None and staged_receipt_sha != expected_receipt_sha256:
                    raise AlignmentCacheError(
                        f"staged producer receipt checksum {staged_receipt_sha} does not match "
                        f"expected_receipt_sha256 {expected_receipt_sha256}"
                    )
                if prior_pin is not None and staged_receipt_sha != prior_pin:
                    raise AlignmentCacheError(
                        f"staged producer receipt checksum {staged_receipt_sha} disagrees with "
                        f"persisted provenance pin {prior_pin}"
                    )

                def _commit_under_quota_lock() -> None:
                    nonlocal renamed
                    live_reserved, live_pending_physical = _scan_spool_reservations(self.cache_root)
                    usage = shutil.disk_usage(self.cache_root)
                    required = self._required_free_bytes(estimated_input_bytes)
                    effective_free = usage.free - live_pending_physical
                    if effective_free < required:
                        raise CacheQuotaError(
                            f"insufficient free space before publishing cache entry: "
                            f"effective_free={effective_free} (raw_free={usage.free}, pending={live_pending_physical}) "
                            f"< required={required}"
                        )
                    if self.max_cache_bytes is not None:
                        committed = self._committed_bytes() + live_reserved
                        if committed + entry_total_bytes > self.max_cache_bytes:
                            raise CacheQuotaError(
                                f"committing cache entry ({entry_total_bytes} B) would exceed max_cache_bytes "
                                f"({self.max_cache_bytes} B, committed+reserved={committed} B)"
                            )
                    if entry_dir.exists() or entry_dir.is_symlink():
                        raise AlignmentCacheError("cache entry appeared unexpectedly under single-flight lock")
                    try:
                        stage_dir.rename(entry_dir)
                        renamed = True
                    except OSError as exc:
                        if _is_space_error(exc):
                            raise CacheQuotaError(f"out of disk space publishing cache entry: {exc}") from exc
                        raise
                    try:
                        sync_directories(self.cache_root)
                    except OSError as exc:
                        # Entry is ALREADY visible on disk without per-publication .durable marker; fail closed.
                        raise AlignmentCacheError(
                            f"post-rename directory fsync failed after cache entry became visible: {exc}"
                        ) from exc
                    # Write per-publication durability marker ONLY after directory fsync succeeded!
                    self._write_entry_durable_marker(entry_dir, key, publication_id, staged_receipt_sha)
                    if prior_pin is None:
                        self._write_persisted_pin(key, staged_receipt_sha)

                if self.max_cache_bytes is not None:
                    _commit_under_quota_lock()
                else:
                    with self._quota_lock():
                        _commit_under_quota_lock()
            finally:
                if not renamed and stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

            result = self._validate_entry(
                entry_dir,
                key,
                binding,
                reused=False,
                expected_receipt_sha256=expected_receipt_sha256,
            )
            verify_sources_unchanged("post-publish validation", verify_digests=True)
            return result

        with self._key_lock(key):
            if self.max_cache_bytes is not None:
                with self._quota_lock():
                    return _produce_and_publish_under_key_lock()
            return _produce_and_publish_under_key_lock()
